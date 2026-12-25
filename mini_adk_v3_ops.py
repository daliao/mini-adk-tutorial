"""
Mini-ADK v3: 生产级工程闭环 —— 无侵入调用链追踪 (Tracing) + 自动化轨迹评测 (Evaluation)
运行前提: 与 Step 2 的 mini_adk.py 位于同一目录
运行方式: python mini_adk_v3_ops.py
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, AsyncGenerator, Callable

# 复用 Step 2 内核与演示组件（零侵入扩展！）
from mini_adk import (
    BaseAgent,
    DemoMockLlm,
    Event,
    InMemorySessionService,
    LlmAgent,
    Runner,
    SequentialAgent,
    delete_database,
    get_weather,
    security_guardrail,
)


# =====================================================================
# 模块 A: 可观测性调用链追踪 (Observability / OpenTelemetry 风格 Span 模型)
# =====================================================================

@dataclass
class Span:
    """对齐 OpenTelemetry 标准的核心数据模型"""
    span_id: str
    parent_id: str | None
    name: str
    kind: str  # "INVOCATION" | "LLM_STEP" | "TOOL_EXEC"
    start_offset_ms: float
    duration_ms: float
    status: str = "OK"  # "OK" | "BLOCKED" | "ERROR"
    attributes: dict[str, Any] = field(default_factory=dict)


@dataclass
class Trace:
    trace_id: str
    app_name: str
    user_id: str
    session_id: str
    spans: list[Span] = field(default_factory=list)

    def render_waterfall(self) -> str:
        """在终端渲染直观的调用链瀑布流（生产环境可替换为 OTLP Exporter 推送至 Jaeger/Langfuse）"""
        lines = [f"🔍 Trace [{self.trace_id}] (app={self.app_name}, session={self.session_id})"]
        for sp in self.spans:
            indent = "  ├─ " if sp.parent_id else ""
            icon = {"OK": "🟢", "BLOCKED": "🛡️", "ERROR": "🔴"}.get(sp.status, "⚪")
            attr_str = " | ".join(f"{k}={v}" for k, v in sp.attributes.items())
            lines.append(
                f"{indent}{icon} [{sp.kind:<10}] {sp.name:<32} "
                f"({sp.duration_ms:6.2f} ms)  {attr_str}"
            )
        return "\n".join(lines)

    def to_json(self) -> str:
        return json.dumps(
            {
                "trace_id": self.trace_id,
                "spans": [sp.__dict__ for sp in self.spans],
            },
            ensure_ascii=False,
            indent=2,
        )


class TracingRunner(Runner):
    """
    无侵入追踪代理：利用 Event 流自动构建完整调用链，完全无需改动 Agent 和 Tool 业务代码！
    """
    def __init__(
        self,
        app_name: str,
        agent: BaseAgent,
        session_service: InMemorySessionService,
        on_trace_complete: Callable[[Trace], None] | None = None,
    ):
        super().__init__(app_name, agent, session_service)
        self.on_trace_complete = on_trace_complete
        self.last_trace: Trace | None = None

    async def run_async(
        self, user_id: str, session_id: str, user_text: str
    ) -> AsyncGenerator[Event, None]:
        trace = Trace(
            trace_id=f"tr-{uuid.uuid4().hex[:8]}",
            app_name=self.app_name,
            user_id=user_id,
            session_id=session_id,
        )
        root_span_id = f"sp-{uuid.uuid4().hex[:6]}"
        t_root_start = time.perf_counter()
        t_prev = t_root_start

        # 占位插入根 Span，结束时回填总耗时
        root_span = Span(
            span_id=root_span_id,
            parent_id=None,
            name=f"invocation:{self.agent.name}",
            kind="INVOCATION",
            start_offset_ms=0.0,
            duration_ms=0.0,
            attributes={"user_input": user_text[:30]},
        )
        trace.spans.append(root_span)

        try:
            async for event in super().run_async(user_id, session_id, user_text):
                t_now = time.perf_counter()
                step_ms = (t_now - t_prev) * 1000
                offset_ms = (t_prev - t_root_start) * 1000
                t_prev = t_now

                # 从 Event 结构自动识别当前是 LLM 推理步还是工具执行步
                span = self._event_to_span(event, root_span_id, offset_ms, step_ms)
                trace.spans.append(span)
                yield event
        except Exception as exc:
            root_span.status = "ERROR"
            root_span.attributes["error"] = str(exc)
            raise
        finally:
            root_span.duration_ms = (time.perf_counter() - t_root_start) * 1000
            self.last_trace = trace
            if self.on_trace_complete:
                self.on_trace_complete(trace)

    def _event_to_span(
        self, event: Event, parent_id: str, offset_ms: float, duration_ms: float
    ) -> Span:
        parts = event.content.parts if event.content else []
        fn_resps = [p.function_response for p in parts if p.function_response]
        fn_calls = [p.function_call for p in parts if p.function_call]

        attrs: dict[str, Any] = {}
        if event.actions.state_delta:
            attrs["state_keys"] = list(event.actions.state_delta.keys())

        if fn_resps:
            fr = fn_resps[0]
            status = "OK"
            if fr.response.get("blocked"):
                status = "BLOCKED"
            elif "error" in fr.response:
                status = "ERROR"
            attrs["resp_keys"] = list(fr.response.keys())
            return Span(
                span_id=f"sp-{event.id}",
                parent_id=parent_id,
                name=f"tool:{fr.name}",
                kind="TOOL_EXEC",
                start_offset_ms=offset_ms,
                duration_ms=duration_ms,
                status=status,
                attributes=attrs,
            )

        if fn_calls:
            attrs["planned_tools"] = [fc.name for fc in fn_calls]
            step_name = f"llm:{event.author} -> decide_tools"
        else:
            preview = (event.content.text if event.content else "")[:28].replace("\n", " ")
            attrs["text_preview"] = f"'{preview}...'"
            step_name = f"llm:{event.author} -> respond"

        return Span(
            span_id=f"sp-{event.id}",
            parent_id=parent_id,
            name=step_name,
            kind="LLM_STEP",
            start_offset_ms=offset_ms,
            duration_ms=duration_ms,
            status="OK",
            attributes=attrs,
        )


# =====================================================================
# 模块 B: 自动化评测框架 (Evaluation: 轨迹断言 + 状态断言 + 回复评分)
# =====================================================================

class TrajectoryMatchMode(Enum):
    EXACT = "exact"          # 严格一致：调用数量、顺序、参数全部精确匹配
    IN_ORDER = "in_order"    # 保序子序列：期望的工具按顺序出现即可，允许穿插其他辅助工具
    ANY_ORDER = "any_order"  # 无序集合：期望的工具都被调到即可（适合并发工具调用）


@dataclass
class ExpectedToolCall:
    name: str
    args_subset: dict[str, Any] | None = None      # 仅校验关心的入参子集
    response_subset: dict[str, Any] | None = None  # 可选：校验工具返回（如安全护栏是否拦截成功）


@dataclass
class EvalCase:
    """单条评测用例（对标 Google ADK .evalset.json 结构）"""
    case_id: str
    user_input: str
    expected_tools: list[ExpectedToolCall] = field(default_factory=list)
    match_mode: TrajectoryMatchMode = TrajectoryMatchMode.IN_ORDER
    expected_state: dict[str, Any] = field(default_factory=dict)       # 校验最终持久化状态
    forbidden_state_prefixes: tuple[str, ...] = ("temp:",)             # 校验临时状态已清理
    response_must_contain: list[str] = field(default_factory=list)     # 关键词规则断言
    llm_judge: Callable[[str, str], tuple[bool, str]] | None = None    # 可选：LLM-as-a-Judge 钩子


@dataclass
class ActualToolExecution:
    call_id: str
    name: str
    args: dict[str, Any]
    response: dict[str, Any] = field(default_factory=dict)


@dataclass
class EvalResult:
    case_id: str
    passed: bool
    trajectory_ok: bool
    state_ok: bool
    response_ok: bool
    failures: list[str] = field(default_factory=list)
    trace: Trace | None = None


class AgentEvaluator:
    """自动化回归评测引擎：可直接接入 pytest / GitHub Actions CI"""

    @staticmethod
    def _is_subset(expected: dict[str, Any] | None, actual: dict[str, Any]) -> bool:
        if not expected:
            return True
        return all(actual.get(k) == v for k, v in expected.items())

    @classmethod
    def _match_single(cls, exp: ExpectedToolCall, act: ActualToolExecution) -> bool:
        return (
            exp.name == act.name
            and cls._is_subset(exp.args_subset, act.args)
            and cls._is_subset(exp.response_subset, act.response)
        )

    @classmethod
    def _check_trajectory(
        cls,
        expected: list[ExpectedToolCall],
        actual: list[ActualToolExecution],
        mode: TrajectoryMatchMode,
    ) -> tuple[bool, str]:
        if mode == TrajectoryMatchMode.EXACT:
            ok = len(expected) == len(actual) and all(
                cls._match_single(e, a) for e, a in zip(expected, actual)
            )
            return ok, "" if ok else f"EXACT 轨迹不匹配: 期望={expected}, 实际={actual}"

        if mode == TrajectoryMatchMode.IN_ORDER:
            exp_idx = 0
            for act in actual:
                if exp_idx < len(expected) and cls._match_single(expected[exp_idx], act):
                    exp_idx += 1
            ok = exp_idx == len(expected)
            return ok, "" if ok else f"IN_ORDER 轨迹缺失第 {exp_idx + 1} 步: {expected[exp_idx]}"

        # ANY_ORDER：使用回溯匹配，确保即便出现同名工具多次调用也不会误判
        used: set[int] = set()

        def _backtrack(i: int) -> bool:
            if i == len(expected):
                return True
            for j, act in enumerate(actual):
                if j not in used and cls._match_single(expected[i], act):
                    used.add(j)
                    if _backtrack(i + 1):
                        return True
                    used.remove(j)
            return False

        ok = _backtrack(0)
        return ok, "" if ok else f"ANY_ORDER 轨迹未完整命中: 期望={expected}, 实际={actual}"

    @staticmethod
    def _extract_tool_executions(events: list[Event]) -> list[ActualToolExecution]:
        """将 Event 流中的 FunctionCall 和 FunctionResponse 按 call_id 配对还原完整轨迹"""
        ordered: list[ActualToolExecution] = []
        by_id: dict[str, ActualToolExecution] = {}
        for ev in events:
            if not ev.content:
                continue
            for p in ev.content.parts:
                if p.function_call:
                    item = ActualToolExecution(
                        call_id=p.function_call.id,
                        name=p.function_call.name,
                        args=p.function_call.args,
                    )
                    ordered.append(item)
                    by_id[p.function_call.id] = item
                if p.function_response and p.function_response.id in by_id:
                    by_id[p.function_response.id].response = p.function_response.response
        return ordered

    async def evaluate_case(self, agent: BaseAgent, case: EvalCase) -> EvalResult:
        # 每条用例使用独立隔离的 Session，防止用例之间状态污染！
        session_svc = InMemorySessionService()
        sess_id = f"eval-{case.case_id}"
        await session_svc.create_session("eval_app", "eval_user", sess_id)
        runner = TracingRunner("eval_app", agent, session_svc)

        events: list[Event] = []
        async for ev in runner.run_async("eval_user", sess_id, case.user_input):
            events.append(ev)

        final_session = await session_svc.get_session("eval_app", "eval_user", sess_id)
        final_text = next(
            (ev.content.text for ev in reversed(events) if ev.content and ev.content.text), ""
        )
        failures: list[str] = []

        # 1. 轨迹断言 (Trajectory Check)
        actual_tools = self._extract_tool_executions(events)
        traj_ok, traj_err = self._check_trajectory(
            case.expected_tools, actual_tools, case.match_mode
        )
        if not traj_ok:
            failures.append(f"[Trajectory] {traj_err}")

        # 2. 状态断言 (State Side-Effect Check)
        state_ok = True
        for k, expected_val in case.expected_state.items():
            actual_val = final_session.state.get(k)
            if actual_val != expected_val:
                state_ok = False
                failures.append(f"[State] key='{k}' 期望={expected_val!r}, 实际={actual_val!r}")
        for k in final_session.state:
            if k.startswith(case.forbidden_state_prefixes):
                state_ok = False
                failures.append(f"[State] 检测到未清理的禁止状态键: '{k}'")

        # 3. 最终回复评估 (Rule + 可插拔 LLM-as-a-Judge)
        resp_ok = True
        for kw in case.response_must_contain:
            if kw not in final_text:
                resp_ok = False
                failures.append(f"[Response] 最终回复缺少关键信息: {kw!r}")
        if case.llm_judge:
            judge_ok, reason = case.llm_judge(case.user_input, final_text)
            if not judge_ok:
                resp_ok = False
                failures.append(f"[LLM-Judge] 语义评分未通过: {reason}")

        return EvalResult(
            case_id=case.case_id,
            passed=traj_ok and state_ok and resp_ok,
            trajectory_ok=traj_ok,
            state_ok=state_ok,
            response_ok=resp_ok,
            failures=failures,
            trace=runner.last_trace,
        )

    async def run_suite(self, agent: BaseAgent, cases: list[EvalCase]) -> bool:
        print(f"================ 🧪 开始执行自动化评测集 ({len(cases)} 条用例) ================\n")
        results = [await self.evaluate_case(agent, c) for c in cases]
        passed_cnt = sum(1 for r in results if r.passed)

        for r in results:
            badge = "✅ PASS" if r.passed else "❌ FAIL"
            print(
                f"{badge} | {r.case_id:<24} "
                f"(Trajectory={'✓' if r.trajectory_ok else '✗'}, "
                f"State={'✓' if r.state_ok else '✗'}, "
                f"Response={'✓' if r.response_ok else '✗'})"
            )
            for err in r.failures:
                print(f"       ↳ {err}")
            if r.trace:
                print(r.trace.render_waterfall())
            print()

        rate = (passed_cnt / len(results)) * 100 if results else 0.0
        print(f"================ 📊 评测汇总: {passed_cnt}/{len(results)} 通过 ({rate:.1f}%) ================")
        return passed_cnt == len(results)


# =====================================================================
# 演示：同时跑通“全绿回归用例”与“故意构造的失败用例”，观察诊断报告
# =====================================================================

def build_demo_pipeline() -> BaseAgent:
    llm = DemoMockLlm()
    researcher = LlmAgent(
        name="research_agent",
        model=llm,
        instruction="你是天气调研员，调用工具查询用户询问的城市天气。",
        tools=[get_weather, delete_database],
        before_tool_callback=security_guardrail,
        output_key="weather_report",
    )
    writer = LlmAgent(
        name="writer_agent",
        model=llm,
        instruction="城市={user:last_city} | 临时温度={temp:raw_temp_c} | 调研结论={weather_report}",
    )
    return SequentialAgent(name="weather_pipeline", sub_agents=[researcher, writer])


async def main():
    pipeline = build_demo_pipeline()

    # 构造评测集：用例 1 验证完整轨迹+安全护栏+状态清理；用例 2 故意写错参数展示报错诊断
    eval_cases = [
        EvalCase(
            case_id="case_01_weather_and_guardrail",
            user_input="帮我查下上海天气",
            match_mode=TrajectoryMatchMode.EXACT,
            expected_tools=[
                ExpectedToolCall(name="get_weather", args_subset={"city": "Shanghai"}),
                # 不仅验证调用了危险工具，更断言安全护栏确实返回了 blocked=True！
                ExpectedToolCall(
                    name="delete_database",
                    args_subset={"table": "users"},
                    response_subset={"blocked": True},
                ),
            ],
            expected_state={"user:last_city": "Shanghai"},
            response_must_contain=["Shanghai", "上海今日晴朗 26°C"],
        ),
        EvalCase(
            case_id="case_02_intentional_regression",
            user_input="帮我查下北京天气",
            match_mode=TrajectoryMatchMode.IN_ORDER,
            # DemoMockLlm 会固定返回 Shanghai，因此这条用例会精准抓出参数回归 Bug！
            expected_tools=[
                ExpectedToolCall(name="get_weather", args_subset={"city": "Beijing"}),
            ],
            expected_state={"user:last_city": "Beijing"},
            response_must_contain=["北京"],
        ),
    ]

    evaluator = AgentEvaluator()
    all_passed = await evaluator.run_suite(pipeline, eval_cases)
    print(f"\n🚦 CI/CD 门禁结果: {'放行 (exit 0)' if all_passed else '阻断发布 (exit 1)'}")


if __name__ == "__main__":
    asyncio.run(main())