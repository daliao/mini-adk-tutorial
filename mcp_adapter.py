"""
mcp_adapter.py: 为 Mini-ADK 接入标准 MCP (Model Context Protocol) 生态
安装依赖: pip install mcp
"""
from __future__ import annotations

from contextlib import AsyncExitStack
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from mini_adk import FunctionTool, ToolContext


class McpRemoteTool(FunctionTool):
    """将单个远程 MCP 工具适配成 Mini-ADK 认识的 FunctionTool"""
    def __init__(self, mcp_session: ClientSession, mcp_tool_meta: Any):
        # 注意：不调用父类 inspect 逻辑，直接复用 MCP Server 提供的标准 JSON Schema
        self.mcp_session = mcp_session
        self.name = mcp_tool_meta.name
        self.description = mcp_tool_meta.description or ""
        self.schema = {
            "name": self.name,
            "description": self.description,
            "parameters": mcp_tool_meta.inputSchema,
        }

    async def execute(self, args: dict[str, Any], tool_context: ToolContext) -> dict[str, Any]:
        # 转发给远程 MCP Server 执行，并将结果统一序列化为 dict
        res = await self.mcp_session.call_tool(self.name, arguments=args)
        texts = [getattr(item, "text", str(item)) for item in res.content]
        return {"is_error": res.isError, "content": "\n".join(texts)}


class McpToolset:
    """
    管理 MCP 连接生命周期与工具白名单过滤（参考 Google ADK McpToolset 设计）
    用法示例:
        async with McpToolset("npx", ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"],
                              tool_filter={"read_file", "list_directory"}) as mcp_tools:
            agent = LlmAgent(name="file_agent", model=llm, instruction="...", tools=mcp_tools)
    """
    def __init__(
        self,
        command: str,
        args: list[str],
        env: dict[str, str] | None = None,
        tool_filter: set[str] | None = None,  # 生产必备安全白名单！
    ):
        self._server_params = StdioServerParameters(command=command, args=args, env=env)
        self._tool_filter = tool_filter
        self._exit_stack = AsyncExitStack()

    async def __aenter__(self) -> list[FunctionTool]:
        read_stream, write_stream = await self._exit_stack.enter_async_context(
            stdio_client(self._server_params)
        )
        session = await self._exit_stack.enter_async_context(
            ClientSession(read_stream, write_stream)
        )
        await session.initialize()

        # 动态拉取 MCP Server 暴露的全部工具，并执行白名单过滤
        tools_resp = await session.list_tools()
        adapted: list[FunctionTool] = []
        for meta in tools_resp.tools:
            if self._tool_filter is not None and meta.name not in self._tool_filter:
                continue
            adapted.append(McpRemoteTool(session, meta))
        return adapted

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self._exit_stack.aclose()  # 优雅关闭子进程与 IO 流，防止僵尸进程泄漏