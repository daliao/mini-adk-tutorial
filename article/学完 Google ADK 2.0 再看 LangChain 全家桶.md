刚学完 Google ADK 2.0，顺手把 LangChain 全家桶（LangChain / LangGraph / Deep Agents）也按“看源码 → 手写 Mini 内核 → 实战”的套路过了一遍。

不聊表层 API，这篇文章直接对比两者在底层调度、状态并发、容错机制上的核心分野，并附上一份技术选型指南。

---

### 一、 底层心脏的分野：“传接力棒” vs “盯公告栏”

这是两个框架的基因分水岭：

- **Google ADK：命令式事件流（传接力棒）** 心脏是 `Runner` 驱动的异步 `Event Loop`。Agent 和工具绝不直接改库，所有消息和状态增量（`state_delta`）都打包成 `Event` 通过 `yield` 向上冒泡，由 `Runner` 集中落盘，再顺着边把控制权交给下一节点。 **特点**：极其符合后端工程直觉，心智负担低，1 天就能看懂并魔改内核。
- **LangGraph：Pregel 超步状态机（盯公告栏）** 脱胎于 Google Pregel 图计算论文。`.compile()` 会把你画的“边”彻底消灭，全部降维成 **Channel（通道）**。引擎按事务性的 **Super-step（超步）** 循环推进：**Plan（比对通道版本号找出激活节点）→ Execute（并发读同一份不可变快照）→ Update（屏障合并、涨版本号、拍快照落盘）**。 **特点**：主动支付了“图论抽象复杂度税”，但换来了顶级的并发安全、细粒度容错与原生时间旅行。

![ADK Event Loop vs LangGraph Pregel Super-step 对比](./images/adkvslanggraph.png)

---

### 二、 三大生产硬指标直球对决

#### 1. 状态与并发：业务语义分层 vs 数学强约束

- **Google ADK 赢在“业务顺手”**：原生拆出 **Session / State / Memory / Artifacts（文件柜）** 四层，并提供神级 **4 级状态前缀**（无前缀单会话、`temp:` 本轮用完即焚、`user:` 跨会话用户共享、`app:` 全局共享），配合 `{user:city}` 模板注入极度丝滑。
- **LangGraph 赢在“并发铁律”**：普通字段（`LastValue`）如果被同一超步的两个并行节点同时写入，**直接抛 `InvalidUpdateError` 拒绝脏写**；必须显式声明 `Annotated[list, operator.add]` Reducer 才能并发归约，天然适配动态 Map-Reduce（`Send` API）。

#### 2. 容错与人工审批（HITL）：Pending Writes 是真王炸

假设并发跑了 `收费征信接口` 和 `人工审批`，审批触发挂起等待 3 小时：

- **LangGraph** 靠 **Pending Writes（挂起写入）**，征信跑完立刻暂存落盘；3 小时后恢复时**直接跳过征信复用结果，绝不重复扣费！** 配合基于 `ContextVar` + `GraphInterrupt` 异常的动态 `interrupt()` 与不可变快照链，天然支持任意回溯分叉的 **Time-Travel（时间旅行）**。 _(代价：唤醒时会从节点第一行重跑，`interrupt()` 前绝不能写发邮件/扣款代码，也不能被 `except Exception:` 吞掉。)_
- **Google ADK 2.0** 同样支持工作流 Checkpoint 与长耗时审批工具，且原始 `Event` 流天然就是一份高可读的**审计日志**；但在超步内局部容错免重跑和图形化分叉调试上，LangGraph 目前更硬核。

#### 3. 工程生态速查表

|维度|Google ADK (2.0)|LangChain 1.x + LangGraph 1.2|
|:--|:--|:--|
|**护栏与拦截**|全局 `Plugins` + `Callbacks`（返回非 `None` 短路）+ 四级权限 `Context`|有序洋葱模型 `Middleware`（内置 PII 脱敏、摘要、限流 + `@wrap_tool_call`）|
|**开放协议**|`McpToolset`（含白名单）+ **重押 A2A 跨组织智能体互联**|1.4+ 原生内置 `langchain.mcp`（MCP 反问补参直接映射为 `interrupt()`）|
|**多语言支持**|**全线一等公民**（Python / TS / Go / Java / Kotlin）|Python 与 TypeScript 为绝对主力|
|**调试与评测**|**纯开源本地闭环**（`adk web` + `adk eval`，零云依赖）|**LangGraph Studio** + **LangSmith**（商业级观测评测标杆）|
|**AI 辅助研发**|官方 **`agents-cli`**（7 大 Skills 赋能 Coding Agent 端到端构建部署）|社区生态与模板最庞大（注意防范 AI 写出废弃的旧版 API）|

---

### 三、 最新升维：从“框架之争”走向“Harness（装配架）之争”

做最终选型前，必须看清一个最新演进：**LangChain 官方已经把自家生态彻底切成了三层架构**：

1. **Runtime（运行时）— `LangGraph`**：负责持久化、超步并发、Checkpoint 与 HITL（让循环活下去）。
2. **Framework（框架）— `LangChain`**：负责模型/工具抽象、`create_agent` 与 Middleware（给你搭循环的积木）。
3. **Harness（智能体装配架）— `Deep Agents`（`deepagents`）**：跑在 LangGraph 之上的“精装房”。

为什么多出一个 **Harness 层**？因为企业任务其实分两种：

- **确定性流程**（审批流、工单处理）：该用 **ADK `Workflow`** 或 **LangGraph `StateGraph`** 把节点和边锁死。
- **开放式长周期任务**（深度调研、自主改代码，动辄跑 50~200 步）：流程无法提前画死，普通 ReAct 很快就会上下文爆炸和目标漂移。

**`Deep Agents`** 正是为后者而生——它把 Claude Code / Manus 式的最佳实践直接打包开箱即用：**虚拟文件系统卸载大段工具输出、独立上下文窗口派生子智能体（防主对话污染）、自动摘要压缩、以及 `AGENTS.md` 记忆与 `SKILL.md` 按需技能加载**。

对比来看，两大生态路线非常鲜明：

- **LangChain 走“清晰三层解耦”**：按任务形态从 `LangGraph` / `LangChain` / `Deep Agents` 逐层选用。
- **Google ADK 走“全栈一体化”**：把 Event Loop、Workflow、Artifacts 文件柜、Skills 渐进披露收拢在统一多语言 SDK 内，再配 `agents-cli` 打通研发到云端部署。

---

### 四、 企业选型决策指南（直接对号入座）

![2026 企业 Agent 技术栈三向选型决策树](./images/opttree.png)

- **✅ 首选 Google ADK 2.0**：
    1. 核心生产栈是 **Java / Go** 或多语言企业后端；
    2. 重度使用 **GCP / Gemini 生态**，或需要 **A2A 跨团队智能体互联**；
    3. 数据合规要求高，需要**零商业 SaaS 绑定、纯开源本地调试与评测闭环（`adk web` + `adk eval`）**。
- **✅ 首选 LangGraph 1.2 + LangChain 1.x**：
    1. Python / TS 主力团队，业务存在**复杂循环、动态 Map-Reduce、强并发归约**；
    2. 长周期任务对 **Pending Writes 断点免重跑** 和 **Time-Travel** 有强诉求；
    3. 喜欢即插即用的 **Middleware 积木**，且愿意用 **LangSmith** 换取顶级可观测与评测体验。
- **✅ 直接考察 LangChain `Deep Agents`（Harness 层）**：
    - 任务目标高度开放、步骤极长（如深度研究助手、自主编码/数据分析 Agent），不想自己从零造文件系统卸载和子 Agent 隔离轮子时，直接用 Harness 层事半功倍。

---

### 五、 彩蛋：如果你打算自研内部 Agent 底座，该怎么“缝合”？

最顶级的内部框架方案，其实是**取两家之精华**：

- **从 Google ADK 偷走**：4 层记忆 + `temp:/user:/app:` 状态前缀、防凭证泄露的 `ToolContext` 权限隔离、统一 `Event` 审计流与 `BaseTool` / MCP / A2A 适配。
- **从 LangGraph & Deep Agents 偷走**：并发写入的 Reducer 强校验、Pending Writes 局部容错落盘、洋葱模型 `Middleware`，以及长任务的大结果文件卸载机制。

---

框架每半年都会迭代，但底层的 **事件溯源、超步状态机、并发归约、断点持久化与上下文工程**，是未来 5 年都不过时的架构基本功。

📦 **本文手写的零依赖 `Mini-ADK` 与 `Mini-LangGraph` 完整源码已开源**： `https://github.com/daliao/mini-adk-tutorial`

你们团队目前落地 Agent 选的是哪一套？踩过哪些印象最深的坑？欢迎评论区硬核交流！
