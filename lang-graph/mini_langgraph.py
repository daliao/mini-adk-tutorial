"""
Mini-LangGraph: 280行纯 Python 复刻 LangGraph Pregel 超步引擎核心内核
核心特性: Channel/Reducer + Pregel Super-step + Pending Writes + interrupt()异常挂起 + Time-Travel
运行方式: python mini_langgraph.py
"""
from __future__ import annotations

import asyncio
import contextvars
import copy
import inspect
import operator
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Annotated, Any, Callable, TypedDict, get_args, get_origin, get_type_hints

START = "__start__"
END = "__end__"

class _MissingType:
    """防 deepcopy 失效的单例空值哨兵"""
    def __copy__(self): return self
    def __deepcopy__(self, memo): return self

_MISSING = _MissingType()


# =====================================================================
# 1. 控制原语与异常 (Errors & Control Primitives)
# =====================================================================

class InvalidUpdateError(Exception):
    """无 Reducer 的普通字段在同一 Super-step 被多个并行节点同时写入时抛出"""


class GraphInterrupt(Exception):
    """interrupt() 底层抛出的特殊信号异常（绝不能被业务代码 except Exception 吞掉！）"""
    def __init__(self, payload: Any):
        super().__init__(f"GraphInterrupt: {payload}")
        self.payload = payload


@dataclass
class Command:
    """既可用于人工唤醒 Command(resume=...)，也可用于节点动态更新并跳转 Command(update=..., goto=...)"""
    update: dict[str, Any] | None = None
    goto: str | None = None
    resume: Any = _MISSING


@dataclass
class _Scratchpad:
    """挂在当前异步任务上下文里的草稿纸：用计数器精准匹配每次 interrupt() 的恢复值"""
    resume_values: list[Any] = field(default_factory=list)
    _idx: int = 0

    def next_resume(self) -> Any:
        i = self._idx
        self._idx += 1
        return self.resume_values[i] if i < len(self.resume_values) else _MISSING


_CURRENT_SCRATCHPAD: contextvars.ContextVar[_Scratchpad] = contextvars.ContextVar("scratchpad")


def interrupt(payload: Any) -> Any:
    """
    复刻 LangGraph 真实 interrupt() 源码逻辑（仅需 8 行！）：
    - 有对应的 resume 值 -> 直接返回该值，继续往下执行
    - 没有 resume 值   -> 抛出 GraphInterrupt 穿透调用栈，交回 Pregel 挂起存盘
    """
    scratchpad = _CURRENT_SCRATCHPAD.get()
    val = scratchpad.next_resume()
    if val is not _MISSING:
        return val
    raise GraphInterrupt(payload)


# =====================================================================
# 2. 通道层 (Channels): 状态字段、Reducer、普通边、汇合屏障的统一抽象
# =====================================================================

class BaseChannel(ABC):
    @abstractmethod
    def update(self, values: list[Any]) -> bool:
        """应用本轮写入，若通道值发生有效更新（可触发下游）则返回 True"""

    @abstractmethod
    def get(self) -> Any: ...

    @abstractmethod
    def checkpoint(self) -> Any: ...

    @abstractmethod
    def from_checkpoint(self, saved: Any) -> BaseChannel: ...


class LastValue(BaseChannel):
    """普通状态字段：同一个 Super-step 最多允许写入 1 次，并发写冲突直接报错！"""
    def __init__(self, name: str):
        self.name = name
        self.value: Any = _MISSING

    def update(self, values: list[Any]) -> bool:
        if not values:
            return False
        if len(values) > 1:
            raise InvalidUpdateError(
                f"字段 '{self.name}' 在同一超步收到 {len(values)} 个并发写入，请使用 Annotated 指定 Reducer！"
            )
        self.value = copy.deepcopy(values[0])
        return True

    def get(self) -> Any:
        return self.value

    def checkpoint(self) -> Any:
        return _MISSING if self.value is _MISSING else copy.deepcopy(self.value)

    def from_checkpoint(self, saved: Any) -> LastValue:
        ch = LastValue(self.name)
        ch.value = _MISSING if saved is _MISSING else copy.deepcopy(saved)
        return ch


class BinaryOperatorAggregate(BaseChannel):
    """Reducer 聚合通道（如 Annotated[list[str], operator.add]）：安全合并并发写入"""
    def __init__(self, op: Callable[[Any, Any], Any]):
        self.op = op
        self.value: Any = _MISSING

    def update(self, values: list[Any]) -> bool:
        if not values:
            return False
        for v in values:
            self.value = copy.deepcopy(v) if self.value is _MISSING else self.op(self.value, v)
        return True

    def get(self) -> Any:
        return self.value

    def checkpoint(self) -> Any:
        return _MISSING if self.value is _MISSING else copy.deepcopy(self.value)

    def from_checkpoint(self, saved: Any) -> BinaryOperatorAggregate:
        ch = BinaryOperatorAggregate(self.op)
        ch.value = _MISSING if saved is _MISSING else copy.deepcopy(saved)
        return ch


class EphemeralValue(BaseChannel):
    """用完即焚的瞬时通道：LangGraph 普通“边”的底层真相"""
    def __init__(self):
        self.value: Any = _MISSING

    def update(self, values: list[Any]) -> bool:
        if not values:
            self.value = _MISSING
            return False
        self.value = values[-1]
        return True

    def get(self) -> Any:
        return self.value

    def checkpoint(self) -> Any:
        return self.value

    def from_checkpoint(self, saved: Any) -> EphemeralValue:
        ch = EphemeralValue()
        ch.value = saved
        return ch


class NamedBarrierValue(BaseChannel):
    """多路汇合屏障通道：LangGraph Fan-in 汇聚边 add_edge([A, B], C) 的底层真相"""
    def __init__(self, names: set[str]):
        self.names = set(names)
        self.seen: set[str] = set()

    def update(self, values: list[Any]) -> bool:
        # 若上一轮已满足触发过，本轮自动重置屏障
        if self.names.issubset(self.seen):
            self.seen.clear()
        for v in values:
            self.seen.add(v)
        return self.names.issubset(self.seen)  # 全部上游报到完毕才 bump 版本号！

    def get(self) -> Any:
        return self.names.issubset(self.seen)

    def checkpoint(self) -> Any:
        return set(self.seen)

    def from_checkpoint(self, saved: Any) -> NamedBarrierValue:
        ch = NamedBarrierValue(self.names)
        ch.seen = set(saved) if (saved is not _MISSING and saved) else set()
        return ch


# =====================================================================
# 3. 持久化与时间旅行层 (Checkpointer + Pending Writes)
# =====================================================================

@dataclass
class Checkpoint:
    id: str
    parent_id: str | None
    step: int
    channel_values: dict[str, Any]
    channel_versions: dict[str, int]
    versions_seen: dict[str, dict[str, int]]
    # 🔥 核心容错设计：保存当前超步已完成节点的输出，兄弟节点中断/报错恢复时绝不重跑！
    pending_writes: dict[str, list[tuple[str, Any]]] = field(default_factory=dict)
    interrupts: list[dict[str, Any]] = field(default_factory=list)


class InMemorySaver:
    """内存版 Checkpointer：按 thread_id 存储不可变快照链，原生支持 Time-Travel 回溯"""
    def __init__(self):
        self._storage: dict[str, list[Checkpoint]] = {}

    def put(self, thread_id: str, cp: Checkpoint) -> None:
        self._storage.setdefault(thread_id, []).append(copy.deepcopy(cp))

    def get(self, thread_id: str, checkpoint_id: str | None = None) -> Checkpoint | None:
        history = self._storage.get(thread_id, [])
        if not history:
            return None
        if checkpoint_id is None:
            return copy.deepcopy(history[-1])
        for cp in history:
            if cp.id == checkpoint_id:
                return copy.deepcopy(cp)
        raise ValueError(f"Checkpoint '{checkpoint_id}' not found in thread '{thread_id}'")

    def get_state_history(self, thread_id: str) -> list[Checkpoint]:
        return [copy.deepcopy(cp) for cp in self._storage.get(thread_id, [])]


# =====================================================================
# 4. Pregel 超步运行时内核 (Plan -> Execute -> Update)
# =====================================================================

@dataclass
class PregelNode:
    name: str
    func: Callable[[dict[str, Any]], Any]
    triggers: list[str] = field(default_factory=list)
    static_edge_writes: list[tuple[str, Any]] = field(default_factory=list)
    conditional_router: Callable[[dict[str, Any]], str] | None = None


class Pregel:
    def __init__(
        self,
        nodes: dict[str, PregelNode],
        channel_specs: dict[str, BaseChannel],
        state_keys: list[str],
        checkpointer: InMemorySaver | None = None,
    ):
        self.nodes = nodes
        self.channel_specs = channel_specs
        self.state_keys = state_keys
        self.checkpointer = checkpointer

    def _restore_channels(self, cp: Checkpoint) -> dict[str, BaseChannel]:
        return {
            name: spec.from_checkpoint(cp.channel_values.get(name, _MISSING))
            for name, spec in self.channel_specs.items()
        }

    def _read_state(self, channels: dict[str, BaseChannel]) -> dict[str, Any]:
        return {
            k: copy.deepcopy(channels[k].get())
            for k in self.state_keys
            if channels[k].get() is not _MISSING
        }

    def _plan_tasks(self, cp: Checkpoint) -> list[PregelNode]:
        """Plan 阶段：比对 Channel 版本号，找出本轮 Super-step 需激活的全部节点"""
        triggered = []
        for name, node in self.nodes.items():
            seen = cp.versions_seen.get(name, {})
            if any(cp.channel_versions.get(ch, 0) > seen.get(ch, 0) for ch in node.triggers):
                triggered.append(node)
        return triggered

    async def ainvoke(
        self,
        input_data: dict[str, Any] | Command,
        config: dict[str, Any] | None = None,
        recursion_limit: int = 25,
    ) -> dict[str, Any]:
        cfg = (config or {}).get("configurable", {})
        thread_id = cfg.get("thread_id", f"tmp-{uuid.uuid4().hex[:6]}")
        cp_id = cfg.get("checkpoint_id")

        # 1. 加载或初始化 Checkpoint
        saved = self.checkpointer.get(thread_id, cp_id) if self.checkpointer else None
        if saved is None:
            cp = Checkpoint(
                id=f"cp-{uuid.uuid4().hex[:6]}", parent_id=None, step=0,
                channel_values={}, channel_versions={}, versions_seen={},
            )
        else:
            cp = saved

        channels = self._restore_channels(cp)
        resume_values: list[Any] = []

        # 2. 处理入口输入：区分普通初始输入 vs Command(resume=...) 唤醒
        if isinstance(input_data, Command) and input_data.resume is not _MISSING:
            resume_values = [input_data.resume]
        elif isinstance(input_data, dict):
            init_writes: list[tuple[str, Any]] = [(START, True)]
            init_writes.extend((k, v) for k, v in input_data.items() if k in channels)
            self._apply_writes(channels, cp.channel_versions, init_writes)
            cp.channel_values = {k: ch.checkpoint() for k, ch in channels.items()}
            cp.pending_writes.clear()
            cp.interrupts.clear()

        # 3. Pregel Super-step 主循环
        for _ in range(recursion_limit):
            tasks = self._plan_tasks(cp)
            if not tasks:
                return self._read_state(channels)

            # 本轮超步所有并行节点共享同一份不可变状态快照！
            state_snapshot = self._read_state(channels)

            async def _run_node(node: PregelNode):
                # 🔥 Pending Writes 命中：跳过已成功跑过的兄弟节点，绝不重跑！
                if node.name in cp.pending_writes:
                    print(f"  ⚡ [PendingWrites 命中] 跳过已完成的并行节点 '{node.name}'，直接复用落盘结果！")
                    return node.name, cp.pending_writes[node.name], None

                token = _CURRENT_SCRATCHPAD.set(_Scratchpad(resume_values=list(resume_values)))
                try:
                    out = node.func(copy.deepcopy(state_snapshot))
                    if inspect.isawaitable(out):
                        out = await out
                except GraphInterrupt as gi:
                    return node.name, None, gi.payload
                finally:
                    _CURRENT_SCRATCHPAD.reset(token)

                # 整理节点产出：区分 Command 动态跳转 vs 普通 dict 返回
                writes: list[tuple[str, Any]] = []
                if isinstance(out, Command):
                    for k, v in (out.update or {}).items():
                        writes.append((k, v))
                    if out.goto and out.goto != END:
                        writes.append((f"branch:to:{out.goto}", node.name))
                else:
                    out_dict = out or {}
                    for k, v in out_dict.items():
                        writes.append((k, v))
                    writes.extend(node.static_edge_writes)
                    if node.conditional_router:
                        preview = {**state_snapshot, **out_dict}
                        target = node.conditional_router(preview)
                        if target and target != END:
                            writes.append((f"branch:to:{target}", node.name))
                return node.name, writes, None

            # Execute 阶段：并发执行本轮全部激活节点
            results = await asyncio.gather(*[_run_node(n) for n in tasks])
            resume_values = []  # 唤醒载荷只消费一次

            # 先收集成功节点的 pending_writes 与中断信号
            new_pending = dict(cp.pending_writes)
            step_interrupts: list[dict[str, Any]] = []
            for n_name, n_writes, intr_payload in results:
                if intr_payload is not None:
                    step_interrupts.append({"node": n_name, "value": intr_payload})
                elif n_writes is not None:
                    new_pending[n_name] = n_writes

            # 🔥 若本步发生 interrupt -> 冻结当前超步，把兄弟节点的 pending_writes 一起存盘退出！
            if step_interrupts:
                paused_cp = Checkpoint(
                    id=f"cp-{uuid.uuid4().hex[:6]}",
                    parent_id=cp.id,
                    step=cp.step,
                    channel_values={k: ch.checkpoint() for k, ch in channels.items()},
                    channel_versions=dict(cp.channel_versions),
                    versions_seen=copy.deepcopy(cp.versions_seen),
                    pending_writes=new_pending,
                    interrupts=step_interrupts,
                )
                if self.checkpointer:
                    self.checkpointer.put(thread_id, paused_cp)
                return {**self._read_state(channels), "__interrupt__": step_interrupts}

            # Update 阶段：本步全部节点成功 -> 记录 versions_seen + 屏障合并全部 writes
            new_seen = copy.deepcopy(cp.versions_seen)
            for node in tasks:
                new_seen.setdefault(node.name, {})
                for ch in node.triggers:
                    new_seen[node.name][ch] = cp.channel_versions.get(ch, 0)

            all_writes = [w for w_list in new_pending.values() for w in w_list]
            new_versions = dict(cp.channel_versions)
            self._apply_writes(channels, new_versions, all_writes)

            # 生成全新不可变 Checkpoint 并持久化（绝不覆写旧快照，保证 Time-Travel 安全）
            cp = Checkpoint(
                id=f"cp-{uuid.uuid4().hex[:6]}",
                parent_id=cp.id,
                step=cp.step + 1,
                channel_values={k: ch.checkpoint() for k, ch in channels.items()},
                channel_versions=new_versions,
                versions_seen=new_seen,
                pending_writes={},
                interrupts=[],
            )
            if self.checkpointer:
                self.checkpointer.put(thread_id, cp)

        raise RuntimeError(f"超出最大超步限制 recursion_limit={recursion_limit}")

    @staticmethod
    def _apply_writes(
        channels: dict[str, BaseChannel],
        versions: dict[str, int],
        writes: list[tuple[str, Any]],
    ) -> None:
        grouped: dict[str, list[Any]] = {k: [] for k in channels}
        for ch_name, val in writes:
            if ch_name in grouped:
                grouped[ch_name].append(val)
        for ch_name, vals in grouped.items():
            if channels[ch_name].update(vals):
                versions[ch_name] = versions.get(ch_name, 0) + 1


# =====================================================================
# 5. 编译层 (StateGraph): 把开发者画的“节点与边”编译降维成 Channels + Pregel
# =====================================================================

class StateGraph:
    def __init__(self, state_schema: type):
        self.state_schema = state_schema
        self._node_funcs: dict[str, Callable] = {}
        self._edges: list[tuple[str | list[str], str]] = []
        self._cond_edges: dict[str, Callable[[dict[str, Any]], str]] = {}

    def add_node(self, name: str, func: Callable) -> StateGraph:
        self._node_funcs[name] = func
        return self

    def add_edge(self, source: str | list[str], target: str) -> StateGraph:
        self._edges.append((source, target))
        return self

    def add_conditional_edges(self, source: str, router: Callable[[dict[str, Any]], str]) -> StateGraph:
        self._cond_edges[source] = router
        return self

    def compile(self, checkpointer: InMemorySaver | None = None) -> Pregel:
        # 1. 解析 TypedDict + Annotated[T, reducer] 生成状态 Channels
        hints = get_type_hints(self.state_schema, include_extras=True)
        # print(hints)
        channels: dict[str, BaseChannel] = {START: EphemeralValue()}
        state_keys: list[str] = []
        for field_name, hint in hints.items():
            state_keys.append(field_name)
            if get_origin(hint) is Annotated and len(get_args(hint)) >= 2 and callable(get_args(hint)[1]):
                channels[field_name] = BinaryOperatorAggregate(get_args(hint)[1])
            else:
                channels[field_name] = LastValue(field_name)

        # 2. 为每个节点预建触发通道 branch:to:<name>
        pregel_nodes: dict[str, PregelNode] = {}
        for name, fn in self._node_funcs.items():
            ch_name = f"branch:to:{name}"
            channels[ch_name] = EphemeralValue()
            pregel_nodes[name] = PregelNode(
                name=name, func=fn, triggers=[ch_name], conditional_router=self._cond_edges.get(name)
            )

        # 3. 将所有“边”降维编译为 Channel 订阅与写入
        for src, dst in self._edges:
            if dst == END:
                continue
            if isinstance(src, list):
                # 🔥 Fan-in 汇聚边 -> 编译成 NamedBarrierValue 通道！
                barrier_ch = f"join:{'+'.join(src)}:{dst}"
                channels[barrier_ch] = NamedBarrierValue(set(src))
                pregel_nodes[dst].triggers.append(barrier_ch)
                for s in src:
                    pregel_nodes[s].static_edge_writes.append((barrier_ch, s))
            elif src == START:
                pregel_nodes[dst].triggers.append(START)
            else:
                pregel_nodes[src].static_edge_writes.append((f"branch:to:{dst}", src))

        return Pregel(pregel_nodes, channels, state_keys, checkpointer=checkpointer)


# =====================================================================
# 6. 端到端实战演示：并行核查 + Pending Writes 免重跑 + interrupt() + Time-Travel
# =====================================================================

class OrderState(TypedDict):
    item: str
    amount: int
    credit_ok: bool
    cfo_approved: bool
    # 🔥 使用 Annotated + operator.add 声明 Reducer，允许多个并行节点同时追加日志！
    logs: Annotated[list[str], operator.add]
    final_status: str


EXPENSIVE_API_CALL_COUNT = 0


def parse_order(state: OrderState) -> dict[str, Any]:
    print("  [parse_order] 解析采购单...")
    return {"logs": [f"收到采购单: {state['item']} (¥{state['amount']})"]}


async def expensive_credit_check(state: OrderState) -> dict[str, Any]:
    """并行分支 A：模拟昂贵的外部风控接口（用来验证 Pending Writes 绝不重跑！）"""
    global EXPENSIVE_API_CALL_COUNT
    EXPENSIVE_API_CALL_COUNT += 1
    print(f"  [expensive_credit_check] 💰 调用昂贵外部征信接口 (第 {EXPENSIVE_API_CALL_COUNT} 次实际扣费调用)")
    await asyncio.sleep(0.1)
    return {"credit_ok": True, "logs": ["征信核查通过(AAA级)"]}


def human_approval(state: OrderState) -> dict[str, Any]:
    """并行分支 B：演示 interrupt() 动态挂起 + 唤醒时从第一行重跑！"""
    print("  [human_approval] 🔄 进入审批节点第一行（观察唤醒时本行会重新执行）")
    # 🔥 核心：直接像普通函数一样拿返回值，无需改函数签名！
    decision = interrupt({"ask": f"是否批准采购 {state['item']} (¥{state['amount']})?"})
    approved = bool(decision.get("approved"))
    return {
        "cfo_approved": approved,
        "logs": [f"CFO 审批结果: {'批准' if approved else '驳回'} ({decision.get('note', '')})"],
    }


def finalize(state: OrderState) -> dict[str, Any]:
    """Fan-in 汇聚节点：只有当 credit_check 和 human_approval 都完成时才被 NamedBarrierValue 唤醒"""
    if state.get("credit_ok") and state.get("cfo_approved"):
        status = f"💸 已自动打款 ¥{state['amount']}"
    else:
        status = "🚫 采购单已关闭（未获批准）"
    print(f"  [finalize] 汇合完成 -> {status}")
    return {"final_status": status, "logs": [f"终态: {status}"]}


async def main():
    builder = StateGraph(OrderState)
    builder.add_node("parse_order", parse_order)
    builder.add_node("expensive_credit_check", expensive_credit_check)
    builder.add_node("human_approval", human_approval)
    builder.add_node("finalize", finalize)

    builder.add_edge(START, "parse_order")
    # Fan-out：同时触发两个并行节点
    builder.add_edge("parse_order", "expensive_credit_check")
    builder.add_edge("parse_order", "human_approval")
    # Fan-in：用列表语法编译出 NamedBarrierValue，等待两者全部完成再进 finalize！
    builder.add_edge(["expensive_credit_check", "human_approval"], "finalize")
    builder.add_edge("finalize", END)

    saver = InMemorySaver()
    graph = builder.compile(checkpointer=saver)
    print(f"📦 编译后的图对象: {graph}")
    
    cfg = {"configurable": {"thread_id": "order_888"}}

    print("================ 🎬 阶段 1：启动工作流（并发执行 + 触发 interrupt 挂起） ================")
    res1 = await graph.ainvoke({"item": "H200 GPU 集群", "amount": 50000}, cfg)
    print(f"⏸️ 流程已暂停，中断信息: {res1.get('__interrupt__')}")

    # 记下挂起时的 Checkpoint ID，待会用来演示 Time-Travel 时间旅行！
    paused_cp = saver.get("order_888")
    assert paused_cp is not None

    print("\n================ 🎬 阶段 2：CFO 首次点击【驳回】（验证 Pending Writes 不重跑） ================")
    res2 = await graph.ainvoke(Command(resume={"approved": False, "note": "预算暂缓"}), cfg)
    print(f"📋 最终状态: {res2['final_status']}")
    print(f"📝 Reducer 并发合并后的完整日志: {res2['logs']}")

    print("\n================ 🎬 阶段 3：⏳ Time-Travel 时间旅行（回到断点改点【批准】分叉重跑！） ================")
    fork_cfg = {"configurable": {"thread_id": "order_888", "checkpoint_id": paused_cp.id}}
    res3 = await graph.ainvoke(Command(resume={"approved": True, "note": "紧急特批放行"}), fork_cfg)
    print(f"📋 分叉新时间线最终状态: {res3['final_status']}")
    print(f"📝 分叉新时间线日志: {res3['logs']}")

    print(f"\n================ 📊 关键指标验证 ================")
    print(f"💰 昂贵征信接口累计真实调用次数: {EXPENSIVE_API_CALL_COUNT} 次（历经 1 次挂起 + 2 次不同审批分叉，全程只扣费 1 次！）")
    print(f"🗂️ Checkpointer 共保存不可变历史快照数: {len(saver.get_state_history('order_888'))} 个")


if __name__ == "__main__":
    asyncio.run(main())