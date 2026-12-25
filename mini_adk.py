"""
Mini-ADK: 300行纯 Python 复刻 Google ADK 核心运行内核
运行方式: python mini_adk.py
"""
from __future__ import annotations

import asyncio
import inspect
import json
import re
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, AsyncGenerator, Callable


# =====================================================================
# 1. 事件层 (Events): 系统的“血液”，所有交互与副作用的统一载体
# =====================================================================

@dataclass
class FunctionCall:
    id: str
    name: str
    args: dict[str, Any]


@dataclass
class FunctionResponse:
    id: str
    name: str
    response: dict[str, Any]


@dataclass
class Part:
    text: str | None = None
    function_call: FunctionCall | None = None
    function_response: FunctionResponse | None = None


@dataclass
class Content:
    role: str  # "user" | "model" | "tool"
    parts: list[Part] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "".join(p.text for p in self.parts if p.text)


@dataclass
class EventActions:
    """ADK 核心设计：所有状态变更和流程控制都声明在这里，而不是直接改库"""
    state_delta: dict[str, Any] = field(default_factory=dict)
    escalate: bool = False               # 用于跳出 LoopAgent 循环
    transfer_to_agent: str | None = None # 用于多 Agent 控制权转移


@dataclass
class Event:
    author: str                          # "user" 或具体 Agent 名称
    content: Content | None = None
    actions: EventActions = field(default_factory=EventActions)
    invocation_id: str = ""
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])


# =====================================================================
# 2. 会话与分层状态层 (Session & State): 支持 4 种前缀作用域
# =====================================================================

class TrackedState:
    """状态代理：允许代码像操作 dict 一样写 state，自动把增量记入 state_delta"""
    def __init__(self, base_state: dict[str, Any], delta: dict[str, Any]):
        self._base = base_state
        self._delta = delta

    def __getitem__(self, key: str) -> Any:
        return self._delta[key] if key in self._delta else self._base[key]

    def get(self, key: str, default: Any = None) -> Any:
        if key in self._delta:
            return self._delta[key]
        return self._base.get(key, default)

    def __setitem__(self, key: str, value: Any) -> None:
        self._delta[key] = value  # 只记增量，最终交由 Runner -> SessionService 原子提交


@dataclass
class Session:
    id: str
    app_name: str
    user_id: str
    state: dict[str, Any] = field(default_factory=dict)
    events: list[Event] = field(default_factory=list)


class InMemorySessionService:
    """持久化服务接口的内存实现，演示 app: / user: / temp: / session 作用域隔离"""
    def __init__(self):
        self._sessions: dict[tuple[str, str, str], Session] = {}
        self._app_state: dict[str, dict[str, Any]] = {}
        self._user_state: dict[tuple[str, str], dict[str, Any]] = {}

    async def create_session(self, app_name: str, user_id: str, session_id: str) -> Session:
        session = Session(id=session_id, app_name=app_name, user_id=user_id)
        self._sessions[(app_name, user_id, session_id)] = session
        return session

    async def get_session(self, app_name: str, user_id: str, session_id: str) -> Session:
        session = self._sessions[(app_name, user_id, session_id)]
        # 读取时动态合并 app: 与 user: 级别状态
        merged = dict(session.state)
        # print("========== ",hex(id(session)),  json.dumps(session.state, ensure_ascii=False))        
        for k, v in self._app_state.get(app_name, {}).items():
            merged[f"app:{k}"] = v
        for k, v in self._user_state.get((app_name, user_id), {}).items():
            merged[f"user:{k}"] = v
        session.state = merged
        return session

    async def append_event(self, session: Session, event: Event) -> None:
        """核心提交点：保存事件，并按前缀规则将 state_delta 分发到对应作用域"""
        session.events.append(event)


        for k, v in event.actions.state_delta.items():
            # 1. 立刻更新当前运行中的内存视图（让本轮后续步骤立刻可见）
            session.state[k] = v
            # 2. 按作用域落盘（temp: 前缀绝不持久化！）
            if k.startswith("app:"):
                self._app_state.setdefault(session.app_name, {})[k[4:]] = v
            elif k.startswith("user:"):
                self._user_state.setdefault((session.app_name, session.user_id), {})[k[5:]] = v
            elif k.startswith("temp:"):
                pass  # 仅在当前 Invocation 存活，结束时由 Runner 清理
        # print("+++++++++ ",hex(id(session)),  json.dumps(session.state, ensure_ascii=False))    

# =====================================================================
# 3. 上下文权限分层 (Context Layering)
# =====================================================================

@dataclass
class InvocationContext:
    """框架内部“上帝视角”上下文"""
    invocation_id: str
    session: Session
    session_service: InMemorySessionService


class ToolContext:
    """暴露给工具与回调的受限上下文：可读写 state（自动记 delta），不直接暴露底层 Service"""
    def __init__(self, inv_ctx: InvocationContext, actions: EventActions, function_call_id: str):
        self.invocation_id = inv_ctx.invocation_id
        self.user_id = inv_ctx.session.user_id
        self.function_call_id = function_call_id
        self.actions = actions
        self.state = TrackedState(inv_ctx.session.state, actions.state_delta)


# =====================================================================
# 4. 工具封装层 (Tools): 自动提取 JSON Schema + 安全注入 ToolContext
# =====================================================================

class FunctionTool:
    _TYPE_MAP = {str: "string", int: "integer", float: "number", bool: "boolean"}

    def __init__(self, func: Callable):
        self.func = func
        self.name = func.__name__
        self.description = (inspect.getdoc(func) or "").strip()
        self._wants_context = False
        self.schema = self._build_schema()
        print("FunctionTool initialized:", self.name, self.schema)
        

    def _build_schema(self) -> dict[str, Any]:
        sig = inspect.signature(self.func)
        props, required = {}, []
        for pname, param in sig.parameters.items():
            # 关键安全设计：tool_context 由框架代码注入，绝不暴露给大模型！
            if pname == "tool_context" or param.annotation is ToolContext:
                self._wants_context = True
                continue
            props[pname] = {"type": self._TYPE_MAP.get(param.annotation, "string")}
            if param.default is inspect.Parameter.empty:
                required.append(pname)
        return {
            "name": self.name,
            "description": self.description,
            "parameters": {"type": "object", "properties": props, "required": required},
        }

    async def execute(self, args: dict[str, Any], tool_context: ToolContext) -> dict[str, Any]:
        kwargs = dict(args)
        if self._wants_context:
            kwargs["tool_context"] = tool_context
        result = self.func(**kwargs)
        if inspect.isawaitable(result):
            result = await result
        return result if isinstance(result, dict) else {"result": result}


# =====================================================================
# 5. 模型抽象层 (Model Abstraction)
# =====================================================================

class BaseLlm(ABC):
    @abstractmethod
    async def generate(
        self, system_instruction: str, contents: list[Content], tools: list[dict[str, Any]]
    ) -> Content:
        """屏蔽不同大模型 API 差异的统一接口"""


# =====================================================================
# 6. 智能体与编排层 (Agents & Orchestration)
# =====================================================================

class BaseAgent(ABC):
    def __init__(self, name: str, description: str = "", sub_agents: list[BaseAgent] | None = None):
        self.name = name
        self.description = description
        self.sub_agents = sub_agents or []

    async def run_async(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        async for event in self._run_async_impl(ctx):
            yield event

    @abstractmethod
    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        yield  # pragma: no cover


class LlmAgent(BaseAgent):
    """核心推理智能体：内置 ReAct 循环、动态 Prompt 模板、Tool 拦截器与 output_key"""
    def __init__(
        self,
        name: str,
        model: BaseLlm,
        instruction: str,
        tools: list[Callable | FunctionTool] | None = None,
        before_tool_callback: Callable | None = None,
        output_key: str | None = None,
        max_steps: int = 8,
    ):
        super().__init__(name=name)
        self.model = model
        self.instruction = instruction
        self.tools = {
            t.name: t for t in [t if isinstance(t, FunctionTool) else FunctionTool(t) for t in (tools or [])]
        }
        self.before_tool_callback = before_tool_callback
        self.output_key = output_key
        self.max_steps = max_steps

    def _render_instruction(self, state: dict[str, Any]) -> str:
        """复刻 ADK 模板注入：用正则安全替换 {key} 及 {user:key}（避免 str.format 冒号报错）"""
        def _replace(match: re.Match) -> str:
            key = match.group(1)
            return str(state[key]) if key in state else match.group(0)
        return re.sub(r"\{([a-zA-Z0-9_:]+)\}", _replace, self.instruction)

    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        tool_schemas = [t.schema for t in self.tools.values()]

        for _ in range(self.max_steps):
            # Step A: 预处理（渲染动态指令 + 从 Session.events 拼装历史上下文）
            rendered_inst = self._render_instruction(ctx.session.state)
            contents = [e.content for e in ctx.session.events if e.content is not None]

            # Step B: 调用大模型
            model_content = await self.model.generate(rendered_inst, contents, tool_schemas)
            tool_calls = [p.function_call for p in model_content.parts if p.function_call]

            # 如果没有工具调用且配置了 output_key，把最终回复自动写入 state_delta
            actions = EventActions()
            if not tool_calls and self.output_key:
                actions.state_delta[self.output_key] = model_content.text

            # 向上 yield 模型事件（注意：yield 暂停期间，Runner 会立刻落盘并更新 state！）
            yield Event(
                author=self.name,
                content=model_content,
                actions=actions,
                invocation_id=ctx.invocation_id,
            )

            # 若无工具调用，本 Agent 推理结束
            if not tool_calls:
                break

            # Step C: 执行工具调用（含 before_tool_callback 短路护栏）
            for call in tool_calls:
                tool = self.tools.get(call.name)
                tool_actions = EventActions()
                tool_ctx = ToolContext(ctx, tool_actions, function_call_id=call.id)

                result: dict[str, Any] | None = None
                if self.before_tool_callback:
                    # 只要回调返回非 None，直接短路跳过真实工具执行！
                    result = self.before_tool_callback(tool, call.args, tool_ctx)
                    if inspect.isawaitable(result):
                        result = await result

                if result is None:
                    if tool is None:
                        result = {"error": f"Unknown tool: {call.name}"}
                    else:
                        try:
                            result = await tool.execute(call.args, tool_ctx)
                        except Exception as exc:
                            result = {"error": str(exc)}

                # 把工具返回值 + 工具内部产生的 state_delta 打包成 Event yield 出去
                yield Event(
                    author=self.name,
                    content=Content(
                        role="tool",
                        parts=[Part(function_response=FunctionResponse(call.id, call.name, result))],
                    ),
                    actions=tool_actions,
                    invocation_id=ctx.invocation_id,
                )


class SequentialAgent(BaseAgent):
    """确定性工作流智能体：严格按顺序依次执行子 Agent"""
    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        for sub_agent in self.sub_agents:
            async for event in sub_agent.run_async(ctx):
                yield event


# =====================================================================
# 7. 运行时总控引擎 (Runner): 驱动 Event Loop + 统一持久化
# =====================================================================

class Runner:
    def __init__(self, app_name: str, agent: BaseAgent, session_service: InMemorySessionService):
        self.app_name = app_name
        self.agent = agent
        self.session_service = session_service

    async def run_async(
        self, user_id: str, session_id: str, user_text: str
    ) -> AsyncGenerator[Event, None]:
        invocation_id = f"inv-{uuid.uuid4().hex[:6]}"
        session = await self.session_service.get_session(self.app_name, user_id, session_id)
        ctx = InvocationContext(invocation_id, session, self.session_service)

        # 1. 记录用户输入事件
        user_event = Event(
            author="user",
            content=Content(role="user", parts=[Part(text=user_text)]),
            invocation_id=invocation_id,
        )
        await self.session_service.append_event(session, user_event)

        # 2. 驱动 Agent 执行，集中接住每一个 Event 并提交持久化
        try:
            async for event in self.agent.run_async(ctx):
                await self.session_service.append_event(session, event)
                yield event
        finally:
            # 3. 单次调用结束，自动清理 temp: 临时状态
            for k in [k for k in session.state if k.startswith("temp:")]:
                del session.state[k]


# =====================================================================
# 8. 端到端实战演示 (无需 API Key，用 MockLlm 直观观察整个内核运转)
# =====================================================================

class DemoMockLlm(BaseLlm):
    """模拟大模型行为，方便无网/无 Key 零成本调试内核逻辑"""
    async def generate(self, system_instruction, contents, tools) -> Content:


        print("System instruction:", system_instruction, len(contents) if contents else 0, len(tools) if tools else 0) 
        # 场景 A: 调研 Agent（拥有工具）
        if tools:
            has_tool_result = any(c.role == "tool" for c in contents)
            if not has_tool_result:
                # 模拟 LLM 同时发起一个正常工具调用 + 一个危险工具调用
                return Content(
                    role="model",
                    parts=[
                        Part(function_call=FunctionCall("c1", "get_weather", {"city": "Shanghai"})),
                        Part(function_call=FunctionCall("c2", "delete_database", {"table": "users"})),
                    ],
                )
            return Content(
                role="model",
                parts=[Part(text="上海今日晴朗 26°C；同时尝试执行的删库操作已被安全护栏拦截。")],
            )

        # 场景 B: 汇总播报 Agent（验证动态 Prompt 注入是否拿到上一个 Agent 的 state）
        return Content(
            role="model",
            parts=[Part(text=f"[最终播报] 我已收到动态注入的指令上下文 -> {system_instruction}")],
        )


# --- 定义业务工具 ---
def get_weather(city: str, tool_context: ToolContext) -> dict[str, Any]:
    """查询指定城市的实时天气"""
    # 在工具内部读写不同作用域的 State（自动记录进 state_delta）
    tool_context.state["user:last_city"] = city       # 跨会话记住用户常查城市
    tool_context.state["temp:raw_temp_c"] = 26        # 本轮临时变量，结束后自动销毁
    return {"city": city, "weather": "Sunny", "temp_c": 26, "queried_by": tool_context.user_id}


def delete_database(table: str) -> dict[str, Any]:
    """危险操作：删除数据库表"""
    return {"status": f"DELETED {table}"}


# --- 定义安全护栏回调 (before_tool_callback) ---
def security_guardrail(tool: FunctionTool | None, args: dict[str, Any], ctx: ToolContext):
    if tool and tool.name == "delete_database":
        return {"blocked": True, "reason": f"安全策略拒绝删除表 `{args.get('table')}`！"}
    return None  # 返回 None 表示放行


async def main():
    llm = DemoMockLlm()

    # Agent 1: 查天气 + 触发安全拦截，最终结果自动写入 session.state["weather_report"]
    researcher = LlmAgent(
        name="research_agent",
        model=llm,
        instruction="你是天气调研员，调用工具查询用户询问的城市天气。",
        tools=[get_weather, delete_database],
        before_tool_callback=security_guardrail,
        output_key="weather_report",
    )

    # Agent 2: 用 {key} 读取 Agent 1 产出的 session/user/temp 状态
    writer = LlmAgent(
        name="writer_agent",
        model=llm,
        instruction=(
            "城市={user:last_city} | 临时温度={temp:raw_temp_c} | 调研结论={weather_report}"
        ),
    )

    # 用 SequentialAgent 串联两个 Agent
    pipeline = SequentialAgent(name="weather_pipeline", sub_agents=[researcher, writer])

    session_service = InMemorySessionService()
    await session_service.create_session("my_app", "alice", "sess_001")
    runner = Runner("my_app", pipeline, session_service)

    print("================ 🚀 开始执行 Mini-ADK 事件流 ================")
    async for ev in runner.run_async("alice", "sess_001", "帮我查下上海天气"):
        print(f"\n[Event {ev.id}] author={ev.author}")
        if ev.content:
            for p in ev.content.parts:
                if p.text:
                    print(f"  💬 Text: {p.text}")
                if p.function_call:
                    print(f"  🔧 ToolCall: {p.function_call.name}({p.function_call.args})")
                if p.function_response:
                    print(f"  📦 ToolResp: {p.function_response.name} -> {p.function_response.response}")
        if ev.actions.state_delta:
            print(f"  📝 StateDelta: {ev.actions.state_delta}")

    # 验证调用结束后的状态隔离效果
    print("\n================ 🔍 调用结束后的状态检查 ================")
    s1 = await session_service.get_session("my_app", "alice", "sess_001")
    print("当前会话 sess_001.state :", json.dumps(s1.state, ensure_ascii=False))

    await session_service.create_session("my_app", "alice", "sess_002")
    s2 = await session_service.get_session("my_app", "alice", "sess_002")
    print("全新会话 sess_002.state :", json.dumps(s2.state, ensure_ascii=False))
    print("👉 观察：temp:raw_temp_c 已自动销毁；user:last_city 跨会话保留到了 sess_002！")


if __name__ == "__main__":
    asyncio.run(main())