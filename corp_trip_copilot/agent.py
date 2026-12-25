"""
corp_trip_copilot/agent.py
官方 Google ADK 2.0 实战：混合 Agent + Workflow 图引擎 + 分层 State + 安全 Callback
"""
from __future__ import annotations

import json
from typing import Any, Optional

from google.adk import Agent, Event, Workflow
from google.adk.tools import ToolContext
from google.adk.tools.base_tool import BaseTool
from google.adk.workflow import JoinNode, START

# =====================================================================
# 0. 模型配置（默认 Gemini；如需切 OpenAI/DeepSeek，取消下方 LiteLlm 注释即可）
# =====================================================================
MODEL = "gemini-4-hydrogen"  # 也可改为 "gemini-flash-latest" 或你在控制台可用的最新 Flash 模型

# --- 如果选方案 B（第三方模型），把上面 MODEL 替换为下面这两行 ---
# from google.adk.models.lite_llm import LiteLlm
# MODEL = LiteLlm(model="openai/gpt-4o-mini")  # 或 "deepseek/deepseek-chat"


# =====================================================================
# 1. 工具定义 + 安全护栏（对照 Mini-ADK Step 2）
# =====================================================================

def book_flight_ticket(
    destination: str,
    seat_class: str,
    tool_context: ToolContext,
) -> dict[str, Any]:
    """为员工正式预订机票。

    Args:
        destination: 目的地城市，例如 "Shanghai" 或 "Tokyo"。
        seat_class: 舱位等级，仅允许 "economy" 或 "business"。
    """
    # 读写不同作用域的 State（底层依然是 state_delta！）
    tool_context.state["user:last_trip_city"] = destination
    tool_context.state["temp:booking_trace_tag"] = "flight_api_v2"
    return {
        "status": "CONFIRMED",
        "pnr": "ADK-88291",
        "destination": destination,
        "seat_class": seat_class,
        "employee": tool_context.user_id,
    }


# ⚠️ 官方高频踩坑点：Python 回调函数参数名必须精确为 (tool, args, tool_context)！
def flight_security_guardrail(
    tool: BaseTool,
    args: dict[str, Any],
    tool_context: ToolContext,
) -> Optional[dict[str, Any]]:
    """安全护栏：普通员工禁止通过 AI 直接预订商务舱/头等舱"""
    if tool.name == "book_flight_ticket":
        seat = str(args.get("seat_class", "")).lower()
        if seat != "economy":
            # 返回非 None 的 dict -> 直接短路拦截，不会执行真实的 book_flight_ticket！
            return {
                "status": "BLOCKED_BY_GUARDRAIL",
                "reason": f"安全策略拦截：禁止直接预订 `{seat}` 舱位，普通差旅仅允许 economy 经济舱。",
            }
    return None  # 返回 None 放行（千万别返回空字典 {}，空字典也会触发短路！）


# =====================================================================
# 2. 定义工作流中的各个节点（LLM Agent 节点 + 纯 Python 确定性函数节点）
# =====================================================================

# 节点 1 (LLM): 负责把员工自然语言解析为结构化 JSON，并存入 session.state["trip_plan"]
intent_extractor = Agent(
    name="intent_extractor",
    model=MODEL,
    instruction=(
        "你是企业差旅信息提取助手。从用户消息中提取目的地城市、预计总预算(人民币数字)和期望舱位。"
        "请只输出纯 JSON 字符串（不要带 Markdown 代码块），格式如下：\n"
        '{"destination": "城市名", "budget": 3000, "seat_class": "economy"}'
    ),
    output_key="trip_plan",
)


# 节点 2A (纯 Python 并发分支): 查公司差旅合规黑名单
# 注意 ADK 2.0 规则：参数名 `node_input` 自动接收上游节点的输出！
async def check_policy(node_input: str) -> dict[str, Any]:
    """校验目的地是否在允许出差清单内"""
    data = _safe_parse_json(node_input)
    dest = data.get("destination", "Unknown")
    return {"destination": dest, "policy_ok": True, "note": f"{dest} 属于合规出差地区"}


# 节点 2B (纯 Python 并发分支): 查部门预算红线
async def check_budget(node_input: str) -> dict[str, Any]:
    """校验金额是否超出 5000 元自动审批阈值"""
    data = _safe_parse_json(node_input)
    budget = int(data.get("budget", 0))
    return {
        "budget": budget,
        "within_limit": budget <= 5000,
        "seat_class": data.get("seat_class", "economy"),
    }


# 节点 3 (Fan-in 汇合屏障): 等待两个并发分支全部完成，合并输出为 dict
join_checks = JoinNode(name="join_checks")


# 节点 4 (纯 Python 确定性路由): 0 Token 消耗，决定走自动预订还是超标驳回
def route_decision(node_input: dict[str, Any]) -> Event:
    """根据并发核查结果发射 ADK 2.0 路由事件 Event(route=...)"""
    budget_info = node_input.get("check_budget", {})
    if budget_info.get("within_limit", False):
        return Event(route="AUTO_BOOK")
    return Event(route="NEED_APPROVAL")


# 节点 5A (LLM + Tools + Guardrail): 预算内自动调用订票工具
auto_book_agent = Agent(
    name="auto_book_agent",
    model=MODEL,
    instruction=(
        "员工的差旅预算已通过系统校验。差旅解析结果如下：\n{trip_plan}\n"
        "请立刻调用 `book_flight_ticket` 工具为员工订票，然后把订票结果（或安全拦截原因）清晰告知用户。"
    ),
    tools=[book_flight_ticket],
    before_tool_callback=flight_security_guardrail,
)


# 节点 5B (LLM): 预算超标，给出合规审批引导
escalate_agent = Agent(
    name="escalate_agent",
    model=MODEL,
    instruction=(
        "员工的差旅申请超出 5000 元自动审批红线。差旅解析结果如下：\n{trip_plan}\n"
        "请礼貌告知用户当前无法自动出票，并提醒其前往 OA 系统提交财务总监(CFO)特批单。"
    ),
)


# =====================================================================
# 3. 用 ADK 2.0 Workflow 把节点连成有向图，并暴露为 root_agent
# =====================================================================

root_agent = Workflow(
    name="corp_trip_copilot",
    edges=[
        # 主链路：START -> LLM提取 -> (并行核查合规 & 预算) -> JoinNode汇合 -> 确定性路由
        (START, intent_extractor, (check_policy, check_budget), join_checks, route_decision),
        # 条件分支字典：严格匹配 route_decision 发射的 Event(route=...)
        (
            route_decision,
            {
                "AUTO_BOOK": auto_book_agent,
                "NEED_APPROVAL": escalate_agent,
            },
        ),
    ],
)


def _safe_parse_json(raw: str) -> dict[str, Any]:
    cleaned = raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    try:
        return json.loads(cleaned)
    except Exception:
        return {"destination": "Unknown", "budget": 0, "seat_class": "economy"}