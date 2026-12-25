"""
Mini-ADK v2: 确定性图工作流 (Graph Workflow) + 并发扇出/扇入 + HITL 断点挂起与恢复
运行前提: 与 Step 2 的 mini_adk.py 位于同一目录
运行方式: python mini_adk_v2.py
"""
from __future__ import annotations

import asyncio
import inspect
import uuid
from dataclasses import dataclass
from typing import Any, AsyncGenerator, Callable

# 直接复用 Step 2 的微型内核！
from mini_adk import (
    BaseAgent,
    Content,
    Event,
    EventActions,
    InMemorySessionService,
    InvocationContext,
    Part,
    Runner,
    TrackedState,
)


# =====================================================================
# 1. 工作流原语：中断信号 (Interrupt) 与节点上下文 (NodeContext)
# =====================================================================

@dataclass
class Interrupt:
    """HITL 核心原语：节点返回此对象时，引擎自动保存 Checkpoint 并冻结流程"""
    reason: str
    payload: dict[str, Any]


class NodeContext:
    """暴露给图节点的上下文：可读写 state（自动记 delta），并可接收人工唤醒数据"""
    def __init__(self, inv_ctx: InvocationContext, delta: dict[str, Any], resume_payload: Any = None):
        self.user_id = inv_ctx.session.user_id
        self.state = TrackedState(inv_ctx.session.state, delta)
        self.resume_payload = resume_payload  # 仅在从 HITL 断点恢复时有值


# =====================================================================
# 2. 图工作流智能体 (GraphAgent): 复刻 ADK 2.0 Workflow Runtime 精髓
# =====================================================================

END = "__END__"
CHECKPOINT_KEY = "__workflow_checkpoint__"


class GraphAgent(BaseAgent):
    """
    确定性有向图引擎：
    - 节点既可以是纯 Python 函数，也可以是并发节点，甚至嵌套 LlmAgent
    - 路由由确定性代码控制（Conditional Edge）
    - 原生支持 HITL Checkpoint 持久化与精准断点续传
    """
    def __init__(self, name: str, entry_node: str):
        super().__init__(name=name)
        self.entry_node = entry_node
        self.nodes: dict[str, Callable | BaseAgent] = {}
        self.edges: dict[str, str | Callable[[dict[str, Any]], str]] = {}

    def add_node(self, node_name: str, handler: Callable | BaseAgent) -> GraphAgent:
        self.nodes[node_name] = handler
        return self

    def add_parallel_node(self, node_name: str, branches: list[Callable]) -> GraphAgent:
        """Fan-out / Fan-in：并发执行多个分支函数，并安全合并它们的 state_delta"""
        async def _fan_out_fan_in(ctx: NodeContext) -> dict[str, Any]:
            async def _run_branch(fn: Callable):
                branch_delta: dict[str, Any] = {}
                # 每个并发分支隔离各自的 delta，避免并发修改主 state 引发竞态
                branch_ctx = NodeContext(
                    InvocationContext("", _SnapshotSession(ctx.state._base), None),  # type: ignore
                    branch_delta,
                )
                res = fn(branch_ctx)
                if inspect.isawaitable(res):
                    res = await res
                return fn.__name__, res, branch_delta

            results = await asyncio.gather(*[_run_branch(fn) for fn in branches])
            summary = {}
            for b_name, res, b_delta in results:
                summary[b_name] = res
                for k, v in b_delta.items():
                    ctx.state[k] = v  # Fan-in 汇总合并
            return summary

        self.nodes[node_name] = _fan_out_fan_in
        return self

    def add_edge(self, source: str, target: str) -> GraphAgent:
        self.edges[source] = target
        return self

    def add_conditional_edge(self, source: str, router: Callable[[dict[str, Any]], str]) -> GraphAgent:
        self.edges[source] = router
        return self

    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        # 1. 检查是否存在未完成的 HITL Checkpoint！
        checkpoint = ctx.session.state.get(CHECKPOINT_KEY)
        if checkpoint:
            current_node = checkpoint["paused_node"]
            resume_payload = ctx.session.state.get("temp:resume_payload")
        else:
            current_node = self.entry_node
            resume_payload = None

        # 2. 图执行主循环
        while current_node and current_node != END:
            handler = self.nodes[current_node]

            # 情况 A：节点本身是一个子 Agent（如 LlmAgent）
            if isinstance(handler, BaseAgent):
                async for event in handler.run_async(ctx):
                    yield event
            else:
                # 情况 B：节点是确定性代码函数 / Fan-out 并发节点 / HITL 节点
                actions = EventActions()
                node_ctx = NodeContext(ctx, actions.state_delta, resume_payload=resume_payload)
                resume_payload = None  # 唤醒载荷只消费一次，防止误传给后续节点

                result = handler(node_ctx)
                if inspect.isawaitable(result):
                    result = await result

                # 🔥 关键：如果节点返回 Interrupt，立刻保存 Checkpoint 并优雅终止流！
                if isinstance(result, Interrupt):
                    actions.state_delta[CHECKPOINT_KEY] = {
                        "paused_node": current_node,
                        "reason": result.reason,
                        "payload": result.payload,
                    }
                    yield Event(
                        author=f"{self.name}:{current_node}",
                        content=Content(
                            role="model",
                            parts=[Part(text=f"⏸️ [流程挂起等待人工介入] {result.reason} | 详情={result.payload}")],
                        ),
                        actions=actions,
                        invocation_id=ctx.invocation_id,
                    )
                    return  # 释放服务器线程/协程，等待几小时甚至几天后的外部唤醒

                # 如果此前处于恢复状态且本节点已通过，清除 Checkpoint
                if ctx.session.state.get(CHECKPOINT_KEY):
                    actions.state_delta[CHECKPOINT_KEY] = None

                yield Event(
                    author=f"{self.name}:{current_node}",
                    content=Content(role="model", parts=[Part(text=f"✅ 节点完成 -> {result}")]),
                    actions=actions,
                    invocation_id=ctx.invocation_id,
                )

            # 3. 计算下一个节点（此时 Runner 已将上一步 state_delta 落盘，state 是最新值！）
            edge = self.edges.get(current_node, END)
            current_node = edge(ctx.session.state) if callable(edge) else edge


@dataclass
class _SnapshotSession:
    state: dict[str, Any]
    user_id: str = ""


# =====================================================================
# 3. 扩展 Runner：增加 resume_async() 支持从断点无缝唤醒
# =====================================================================

class WorkflowRunner(Runner):
    async def resume_async(
        self, user_id: str, session_id: str, resume_payload: dict[str, Any]
    ) -> AsyncGenerator[Event, None]:
        """人工审批完成后调用此方法，从 Session 中的 Checkpoint 精准续跑"""
        invocation_id = f"resume-{uuid.uuid4().hex[:6]}"
        session = await self.session_service.get_session(self.app_name, user_id, session_id)
        ctx = InvocationContext(invocation_id, session, self.session_service)

        # 通过 temp: 作用域注入审批结果（仅本次唤醒有效，结束自动销毁）
        resume_event = Event(
            author="human_approver",
            content=Content(role="user", parts=[Part(text=f"人工审批输入: {resume_payload}")]),
            actions=EventActions(state_delta={"temp:resume_payload": resume_payload}),
            invocation_id=invocation_id,
        )
        await self.session_service.append_event(session, resume_event)

        try:
            async for event in self.agent.run_async(ctx):
                await self.session_service.append_event(session, event)
                yield event
        finally:
            for k in [k for k in session.state if k.startswith("temp:")]:
                del session.state[k]


# =====================================================================
# 4. 实战演示：企业采购审批流（体验并发 + 条件路由 + 挂起 + 恢复）
# =====================================================================

def parse_request(ctx: NodeContext):
    """节点 1：模拟解析采购请求（实际业务这里可换成 LlmAgent 做结构化抽取）"""
    ctx.state["item"] = "GPU 服务器集群"
    ctx.state["amount"] = 50000
    return {"parsed_item": "GPU 服务器集群", "amount": 50000}


async def check_budget(ctx: NodeContext):
    """并发分支 A：异步查预算"""
    await asyncio.sleep(0.2)
    ctx.state["budget_ok"] = True
    return "预算充足 (剩余 200,000)"


async def check_compliance(ctx: NodeContext):
    """并发分支 B：异步查合规"""
    await asyncio.sleep(0.2)
    ctx.state["compliance_ok"] = True
    return "供应商合规通过"


def human_approval(ctx: NodeContext):
    """节点 3：HITL 人工审批断点！"""
    # 首次执行时 resume_payload 为 None -> 主动抛出 Interrupt 冻结工作流
    if ctx.resume_payload is None:
        return Interrupt(
            reason="采购金额超过 1,000 元，需要财务总监(CFO)审批",
            payload={"item": ctx.state["item"], "amount": ctx.state["amount"]},
        )

    # 唤醒后继续执行：记录审批结果
    approved = bool(ctx.resume_payload.get("approved"))
    ctx.state["cfo_approved"] = approved
    ctx.state["cfo_comment"] = ctx.resume_payload.get("comment", "")
    return f"收到 CFO 审批决定: {'批准' if approved else '驳回'}"


def execute_payment(ctx: NodeContext):
    """节点 4a：自动打款"""
    return f"💸 已向供应商打款 {ctx.state['amount']} 元，采购项目：{ctx.state['item']}"


def reject_notice(ctx: NodeContext):
    """节点 4b：驳回通知"""
    return f"🚫 采购申请已驳回，原因：{ctx.state.get('cfo_comment')}"


def build_purchase_workflow() -> GraphAgent:
    g = GraphAgent(name="purchase_flow", entry_node="parse_request")
    g.add_node("parse_request", parse_request)
    g.add_parallel_node("parallel_checks", [check_budget, check_compliance])
    g.add_node("human_approval", human_approval)
    g.add_node("execute_payment", execute_payment)
    g.add_node("reject_notice", reject_notice)

    g.add_edge("parse_request", "parallel_checks")
    # 条件路由 1：金额 > 1000 必须过人工审批，小额直接打款
    g.add_conditional_edge(
        "parallel_checks",
        lambda state: "human_approval" if state["amount"] > 1000 else "execute_payment",
    )
    # 条件路由 2：根据人类审批结果分流
    g.add_conditional_edge(
        "human_approval",
        lambda state: "execute_payment" if state.get("cfo_approved") else "reject_notice",
    )
    g.add_edge("execute_payment", END)
    g.add_edge("reject_notice", END)
    return g


async def main():
    session_service = InMemorySessionService()
    await session_service.create_session("corp_app", "bob", "order_999")
    runner = WorkflowRunner("corp_app", build_purchase_workflow(), session_service)

    print("================ 🎬 第一阶段：员工发起采购，触发 HITL 挂起 ================")
    async for ev in runner.run_async("bob", "order_999", "申请采购 5 万元 GPU 服务器"):
        print(f"[{ev.author}] {ev.content.text if ev.content else ''}")

    # 模拟真实世界：请求已经彻底结束，HTTP 连接断开，过了 3 个小时……
    s = await session_service.get_session("corp_app", "bob", "order_999")
    print(f"\n💾 此时持久化存储中的 Checkpoint: {s.state.get(CHECKPOINT_KEY)}")
    print("⏳ (模拟等待 3 小时，CFO 在手机端点击了【批准】...)\n")

    print("================ 🎬 第二阶段：从 Checkpoint 精准唤醒继续执行 ================")
    # 注意：不会重复执行 parse_request 和 parallel_checks，直接从 human_approval 恢复！
    async for ev in runner.resume_async(
        "bob", "order_999", {"approved": True, "comment": "项目急需，同意采购"}
    ):
        print(f"[{ev.author}] {ev.content.text if ev.content else ''}")

    s_after = await session_service.get_session("corp_app", "bob", "order_999")
    print(f"\n🧹 执行完毕后的 Checkpoint 状态: {s_after.state.get(CHECKPOINT_KEY)}")


if __name__ == "__main__":
    asyncio.run(main())