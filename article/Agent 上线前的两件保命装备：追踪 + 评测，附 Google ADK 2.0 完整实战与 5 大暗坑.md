# Agent 上线前的两件保命装备：追踪 + 评测，附 Google ADK 2.0 完整实战与 5 大暗坑

你有没有遇到过这种崩溃瞬间？

为了优化一个边缘场景，你改了两句系统提示词（Prompt），肉眼跟 Agent 聊了三轮觉得“嗯，变聪明了！”然后自信上线——结果半小时后业务方杀过来：**上周好好的核心工具调用，全被你改崩了！**

很多团队的 Agent 永远停留在 Demo 阶段，缺的不是更强的模型，而是上线前的两件**“保命装备”**：

- **Tracing（仪表盘）**：Agent 答错了或慢了，一眼看穿是哪步模型抽风、哪个工具报错、还是状态被写脏了。
- **Evaluation（安全带）**：每次改 Prompt 或换模型前，自动跑一遍回归测试集，把 Bug 拦在 CI/CD 门禁之外。

作为《从零吃透 Google ADK》的收官篇，今天我们分三步走完闭环：

1. **一行不改 `mini_adk.py`**，外挂出生产级 Tracing 瀑布图与轨迹评测引擎。
2. **回归官方 Google ADK 2.0 真机实战**，亲手跑通带 `adk web` 可视化界面的企业级项目。
3. 奉上**官方 ADK 2.0 实战 5 大暗坑** + **自研 Agent 框架的 8 大核心架构清单**！

---

### 一、 事件驱动架构的终极红利：零侵入外挂 Tracing & Eval

还记得第 1、2 篇里我们死磕的**事件驱动（Event-Driven）架构**吗？

因为 Agent 执行过程中的每一次思考、工具调用、拦截与状态变更，全都作为标准 `Event` 流了出来，我们现在可以直接继承 `Runner` 写一个 `TracingRunner`——**业务 Agent 和 Tool 代码一个字都不用改**，就能自动把 Event 流翻译成符合 **OpenTelemetry 标准**的 `Trace` 和 `Span`！

```mermaid
flowchart LR
    subgraph Core ["Mini-ADK 核心 (一行代码不改!)"]
        A["Agent & Workflow"] -- "yield Event 流" --> R["Runner 事件循环"]
    end

    R -- "无侵入拦截" --> T["TracingRunner<br/>📡 调用链追踪"]
    R -- "隔离 Session 运行" --> E["AgentEvaluator<br/>🧪 自动化评测引擎"]

    T --> T1["Span 瀑布流<br/>(耗时 / 状态 / 拦截标记)"]
    T1 -. "生产对接" .-> T2["OpenTelemetry<br/>Langfuse / Jaeger"]

    E --> E1["1. 工具轨迹断言<br/>EXACT / IN_ORDER / ANY_ORDER"]
    E --> E2["2. State 副作用断言<br/>持久化键 & temp: 已清理"]
    E --> E3["3. 回复质量评估<br/>规则 + LLM-as-a-Judge"]

    E1 & E2 & E3 --> CI{"🚦 CI/CD 发布门禁<br/>(pytest)"}
    CI -- "全绿" --> OK["✅ 放行上线 (exit 0)"]
    CI -- "回归失败" --> NO["❌ 阻断发版 (exit 1)"]
```

在仓库的 `mini_adk_v3_ops.py` 中，我们的 `AgentEvaluator` 对标官方 Google ADK Evaluation，设计了**三层立体断言**：

```python
EvalCase(
    case_id="case_01_weather_and_guardrail",
    user_input="帮我查下上海天气",
    # 1. 工具轨迹断言：支持 EXACT(精确) / IN_ORDER(保序) / ANY_ORDER(无序并发)
    match_mode=TrajectoryMatchMode.EXACT,
    expected_tools=[
        ExpectedToolCall(name="get_weather", args_subset={"city": "Shanghai"}),
        # 🔥 连安全护栏是否真的触发拦截 (blocked=True) 也能写进自动化回归测试！
        ExpectedToolCall(
            name="delete_database",
            args_subset={"table": "users"},
            response_subset={"blocked": True},
        ),
    ],
    # 2. 状态副作用断言：校验持久化结果（并默认断言 temp:* 临时键已清理干净）
    expected_state={"user:last_city": "Shanghai"},
    # 3. 最终回复断言（支持关键词 + 可插拔 LLM-as-a-Judge 语义裁判）
    response_must_contain=["Shanghai", "上海今日晴朗 26°C"],
)
```

运行 `python mini_adk_v3_ops.py`，我们故意构造了一条参数错误用例，立刻能看到精准的 Diff 诊断报告 + 毫秒级调用链瀑布流，以及 CI 门禁阻断效果：

![运行mini_adk_v3结果](./images/run-adk-v3-snapshot.png)

---

### 二、 双向贯通：Mini-ADK vs 官方 `google-adk` 2.0 映射表

亲手把内核和工程闭环都写过一遍后，现在切回官方 **`google-adk` 2.0**，你会发现所有官方 API 瞬间变得无比透明：

|我们手写的 `Mini-ADK`|官方 `google-adk` 2.0 真实 API|核心说明|
|:--|:--|:--|
|`LlmAgent`|`from google.adk import Agent`|`Agent` 支持直接写 `{key}` 动态注入 State|
|`SequentialAgent` / `GraphAgent`|`from google.adk import Workflow`<br>`from google.adk.workflow import START, JoinNode`|**ADK 2.0 主推**：原生有向图编排引擎|
|`add_parallel_node`|`edges` 中的元组 `(fn_a, fn_b)` + `JoinNode`|声明式 Fan-out 并发扇出 + Fan-in 汇合屏障|
|`add_conditional_edge`|节点返回 `Event(route="KEY")` + 路由字典|纯代码确定性分流，0 Token 消耗|
|`before_tool_callback`|`before_tool_callback` + `ToolContext`|返回非 `None` 字典直接短路拦截|
|`TracingRunner` + `AgentEvaluator`|内置 **`adk web`** + **`adk eval`**|网页聊完可一键导出 `.evalset.json` 回归集|

---

### 三、 官方 ADK 2.0 真机实战：企业差旅合规助手

我们在仓库的 `corp_trip_copilot/` 目录下，用官方 `google-adk` 2.0 搭了一个非常贴近真实业务的混合架构：  
**LLM 提取员工差旅意图 → 并发核查合规与预算（纯 Python）→ `JoinNode` 汇合 → 纯代码条件分流（≤5000 元进自动订票 Agent + 商务舱安全护栏；>5000 元直接引导 CFO 审批）**。

看看官方 ADK 2.0 用 `Workflow` 把整个图串起来有多简洁：

```python
from google.adk import Agent, Event, Workflow
from google.adk.workflow import JoinNode, START

# 纯 Python 确定性路由节点：0 Token 消耗，彻底杜绝幻觉跳步
def route_decision(node_input: dict[str, Any]) -> Event:
    budget_info = node_input.get("check_budget", {})
    if budget_info.get("within_limit", False):
        return Event(route="AUTO_BOOK")
    return Event(route="NEED_APPROVAL")

# 暴露给官方 CLI 的根入口变量 root_agent
root_agent = Workflow(
    name="corp_trip_copilot",
    edges=[
        # 主链路：START -> LLM提取 -> (并行查合规 & 查预算) -> JoinNode汇合 -> 确定性路由
        (START, intent_extractor, (check_policy, check_budget), join_checks, route_decision),
        # 条件分支字典：精准匹配 Event(route=...)
        (
            route_decision,
            {
                "AUTO_BOOK": auto_book_agent,    # 内置 book_flight_ticket + 商务舱安全护栏
                "NEED_APPROVAL": escalate_agent, # 超标走人工特批引导
            },
        ),
    ],
)
```

在仓库根目录执行 `adk web --port 8000`，打开浏览器就能进入官方可视化调试台：

- 点 **Events / State 面板**：亲眼看着 `actions.stateDelta` 更新 `user:last_trip_city`，而 `temp:` 状态在回复后自动消失。
- 点 **Trace 面板**：能看到 `check_policy` 和 `check_budget` 并行重叠执行的真实耗时瀑布图。
- 点 **Eval 面板**：把一条聊得完美的对话直接点一下存成 `.evalset.json`，下次直接命令行 `adk eval` 跑回归！

![运行mini_adk_v4结果](./images/run-adk-v4-snapshot.png)

---

### 四、 全网稀缺干货：官方 ADK 2.0 实战 5 大真实“暗坑”

如果你准备在项目里直接上手官方 `google-adk` 2.0，下面这 5 个我踩过/核实过的坑，建议直接贴在工位旁：

1. **回调函数参数名必须一字不差**：ADK Python 底层是用**关键字参数（kwargs）**调回调函数的！`before_tool_callback` 必须精确写成 `(tool, args, tool_context)`——如果你顺手把 `tool_context` 简写成 `ctx`，运行直接炸 `TypeError`。
2. **回调放行必须 `return None`，千万别 `return {}`**：官方用 `is not None` 判断是否短路覆写。如果你不小心返回了空字典 `{}`，真实工具会被直接跳过！
3. **`START` 和 `JoinNode` 的导入路径**：`Agent`、`Workflow`、`Event` 可以直接 `from google.adk import ...`，但 `START` 和 `JoinNode` 必须从 `google.adk.workflow` 导入。
4. **图函数节点的 `node_input` 参数魔法**：在 ADK 2.0 `Workflow` 的纯 Python 节点里，参数名必须叫 **`node_input`** 才会自动接收上一个节点的返回值；如果起别的名字，ADK 会默认去 `state` 里按同名 key 查找，找不到直接抛 `ValueError`。
5. **切换非 Gemini 模型的工具限制**：通过 `LiteLlm` 接入 OpenAI / DeepSeek / Claude 时，自定义函数工具和 MCP 工具都能完美跑通，但官方内置的 `google_search` Grounding 工具仅支持 Gemini 模型。

---

### 五、 终章彩蛋：如果你也要自研一套 Agent 框架，必须盯紧这 8 个维度

写完这 4 篇连载，如果你也蠢蠢欲动，想为自己团队或开源社区打造一套专属的 Agent 框架，我把这次深度研究的精华浓缩成了这份 **8 维架构检查清单** 送给你：

1. **事件驱动内核**：一切皆 `Event`，由 `Runner` 驱动流式事件循环。
2. **双轨混合编排**：同时支持 LLM 自主推理 + 确定性有向图工作流。
3. **四层状态隔离**：严格拆分 Session / State（分作用域）/ Memory / Artifacts，且存储接口 SPI 化。
4. **开放工具与渐进披露**：自动提取 Schema、兼容 **MCP / A2A** 协议、工具多时支持按需加载（Skills）。
5. **模型抽象与高可用**：屏蔽多厂商 API 差异，内建重试、超时、模型降级回退与大小模型路由。
6. **切面护栏与 HITL**：生命周期 Callback 短路拦截、敏感凭证不入 Prompt、支持无状态 Checkpoint 挂起恢复。
7. **现代并发模型**：Python 全链路 `asyncio`（Java 21+ 可重点考察虚拟线程 + 结构化并发），兼顾异步长任务回调。
8. **开发者体验闭环**：从第一天起内置 OpenTelemetry 追踪、可视化调试器与轨迹回归评测。

---

### 🎉 完结撒花

《从零吃透 Google ADK：源码拆解与手写 Mini-ADK 实战》4 篇连载到这里就正式收官啦！

从**读透源码地图** → **300 行纯 Python 手写内核** → **图工作流 + HITL + MCP** → **追踪评测 + 官方 ADK 2.0 实战**，希望能帮你真正跳出“调包侠”循环，建立起一套受用长久的 Agent 架构底层思维。

📦 **全系列 4 篇完整源码 + 官方实战项目（欢迎点个 ⭐ Star 收藏备用）**：  
`https://github.com/daliao/mini-adk-tutorial`

如果你在运行代码或自研框架的路上遇到任何问题，欢迎在评论区留言交流！下一系列你想看我拆解什么技术（比如 **A2A 跨服务智能体协议实战**，或是 **Java 版 Agent 框架架构对比**）？评论区告诉我！