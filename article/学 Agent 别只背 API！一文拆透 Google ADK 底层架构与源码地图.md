最近在系统学习 AI Agent 开发。

我发现一个很普遍的痛点：很多人用各种开源框架写了十几个 Demo，但**一换框架就从头迷茫，一上真实复杂业务就彻底失控**。

原因很简单——我们只记住了“怎么调 API”，却没看清现代 Agent 框架底层到底是怎么运转的。

为了把这件事彻底吃透，我深度研究了 Google 开源的企业级框架 **ADK（Agent Development Kit，Apache 2.0 开源）**，不仅梳理了它的核心源码地图，还结合 AI 用 300 行纯 Python 复刻了一个精简版 `Mini-ADK`。

接下来我会用 **4 篇连载**，带你用“逆向工程”的视角把 ADK 彻底拆干净。今天是第 1 篇：**建立宏观认知，看懂 ADK 的运行时内核与源码地图**。

---

### 一、 为什么是 Google ADK？

很多人初看 ADK，以为它只是“又一个调大模型的封装库”。但其实它的核心定位非常硬核：**Code-First（代码优先）的全栈软件工程框架**。

它试图解决一个很现实的矛盾：
*   纯靠 Prompt 让大模型自由发挥（传统 ReAct），**灵活但极度不可控**，线上动不动就跳步、幻觉、烧干 Token。
*   全靠硬编码写死业务流程，**可控但不够智能**。

ADK（尤其是演进到 **ADK 2.0** 后）给出的答案是：**把确定性的流程控制还给代码，把非结构化的理解与推理留给大模型**。同时把开发、编排、可视化调试、自动化评测和云端部署打包成了一套完整的工程闭环。

---

### 二、 一图看懂 ADK 运行时（Runtime）

初学 ADK，很容易被几十个类名绕晕。其实把外壳剥干净，ADK 底层运转的逻辑非常纯粹——就是由 **Runner（执行引擎）** 驱动的 **Event Loop（事件循环）**：

```text
用户输入 (User Input)
       │
       ▼
┌───────────────────────────────────────────────────────────┐
│                  ADK Runtime (Runner)                     │
│  ┌─────────────┐    Event (事件流)    ┌────────────────┐   │
│  │  Agent 编排  │ ◄──────────────────► │  外部/底层服务  │   │
│  │ - LlmAgent  │                      │ - SessionSvc   │   │
│  │ - Workflow  │   ◄── Callbacks ──►  │ - MemorySvc    │   │
│  │ - Graph节点 │     (生命周期拦截)     │ - ArtifactSvc  │   │
│  └──────┬──────┘                      └────────────────┘   │
│         │ 调用                                             │
│   ┌─────┴─────┐                                           │
│   ▼           ▼                                           │
│ [LLMs]     [Tools / MCP / A2A]                            │
└───────────────────────────────────────────────────────────┘
       │
       ▼
流式返回最终结果 (Streaming Output / Events)
```

你只需要死死记住 **3 个核心名词**：

1. **Invocation（单次调用）**：从接收用户的一条消息，到最终生成回复的完整生命周期。
2. **Event（事件）**：系统内部通信的“血液”。用户提问、LLM 思考、工具调用、工具返回、状态变更，**全部**被包装成 `Event` 流转。
3. **Runner（运行器）**：总控引擎，负责把 Agent、用户请求和底层存储服务串联起来，跑通整个事件循环。

---

### 三、 新手最容易混淆：四层数据与记忆模型

在看源码前，必须先理清 ADK 的数据分层。**强烈建议收藏下面这张对比表**，它能帮你避开 80% 的内存泄漏和上下文爆炸坑：

|核心概念|角色类比|作用范围与生命周期|典型存储内容|
|:--|:--|:--|:--|
|**Session**|单次对话线程|绑定 `app_name + user_id + session_id`|完整对话历史 `events` + 当前 `state`|
|**State**|随手草稿本（短期工作记忆）|挂载在 Session 内的键值字典，靠**前缀**控作用域|当前订单号、中间推理结果、用户偏好|
|**Memory**|长期大脑档案|跨多个 Session 持久化，支持语义检索|用户几个月前提过的习惯、历史背景|
|**Artifacts**|独立文件柜|版本化的二进制对象存储|PDF 报告、图片、音频、大体积 CSV|

这里有一个**高频精华设计**——**State 的 4 种作用域前缀**：

- **无前缀**（如 `state["current_step"]`）：仅限**当前 Session** 有效。
- **`temp:`**（如 `state["temp:raw_sql"]`）：仅限**本次单轮调用**有效，回复结束自动销毁，绝不落盘。
- **`user:`**（如 `state["user:timezone"]`）：跨会话持久化，**该用户**的所有新老对话共享。
- **`app:`**（如 `state["app:feature_flags"]`）：全局共享，**整个应用**下的所有用户可见。

而且在 Agent 的提示词（`instruction`）里直接写 `{user:timezone}`，ADK 会在运行时自动把状态值注入进去，极其丝滑！

> 💡 **避坑提醒**：`session.state` 里只能存字符串、数字、字典等可序列化基础类型。**千万别往里塞数据库连接、对象实例或大文件**（大文件请走 Artifacts）。

---

### 四、 拒绝盲人摸象：`adk-python` 源码精读地图

直接去 GitHub 拉下 `google/adk-python` 源码后，你会看到十几个目录。

读大型开源框架最忌讳从头翻到尾。第一遍精读，**你只需要盯住这 5 个标 🔥 的内核目录**，其余 `cli/`、`tools/`、`models/` 统统先跳过：

```text
src/google/adk/
├── 🔥 runners.py               # 【心脏】总控执行引擎，负责拉起会话、驱动事件循环与持久化
├── 🔥 events/                  # 【血液】Event 模型 & EventActions（状态变更/流程跳转指令）
├── 🔥 agents/                  # 【骨架】BaseAgent / LlmAgent / 分层上下文模型
├── 🔥 flows/llm_flows/         # 【大脑】真正的 ReAct 循环、Prompt 拼装 (contents.py) 与工具调度
├── 🔥 sessions/                # 【记忆】Session 模型与持久化接口规范
│
├── ⚙️ workflow/ & plugins/     # 【进阶】ADK 2.0 图工作流引擎 & 全局插件体系
└── 📦 tools/ & models/ & cli/  # 【外围】各类适配器与本地调试 UI（用到再看）
```

顺着这 5 个模块，一条用户消息在 ADK 内部会走完清晰的 **7 步流转**：

1. `Runner.run_async()` 取出 Session，打包 `InvocationContext`，存入用户输入事件。
2. `BaseAgent` 触发 `before_agent_callback`（如回调返回内容则直接短路跳过）。
3. `LlmAgent` 本身很薄，把核心循环委托给 `flows/llm_flows/base_llm_flow.py`。
4. `BaseLlmFlow` 进入 ReAct 异步循环：**预处理流水线（拼指令/历史/工具）→ 调模型 → 后处理（并发调工具）**。
5. 过程中产生的每一个 `Event`，通过 Python 异步生成器一路向上 `yield` 冒泡。
6. **`Runner` 集中接住每一个完整 Event，统一调用 `session_service.append_event()` 落盘**。
7. 当模型不再请求工具调用时，循环退出，收尾返回。

---

### 五、 源码里最值得“偷师”的 4 个架构精髓

如果你未来也想设计自己的 Agent 框架，这 4 个设计模式含金量极高：

1. **事件溯源与 `EventActions`（执行与落盘解耦）**  
    工具和 Agent **从不直接偷偷改数据库**。所有状态变更（`state_delta`）、控制权转移（`transfer_to_agent`）、跳出循环（`escalate`），全都声明在 `Event.actions` 里，一路 `yield` 回 `Runner` 原子化提交。这是实现**时间旅行调试和断点恢复**的基石。
2. **Processor 处理器流水线**  
    `BaseLlmFlow` 没有把拼 Prompt、塞历史、挂载工具、上下文压缩全揉在一个大函数里，而是拆成有序的 `request_processors` 和 `response_processors` 管道，扩展性极强。
3. **上下文权限分层（防呆防误改）**  
    框架内部是上帝视角的 `InvocationContext`，给动态指令只暴露只读的 `ReadonlyContext`，给回调和工具暴露受限的 `CallbackContext / ToolContext`——既安全又防误用。
4. **双层切面拦截与短路（Plugins + Callbacks）**  
    支持应用级 Plugin 和 Agent 级 Callback 两层钩子。只要任意一个 `before_tool_callback` 返回非 `None` 值，就会**直接短路替代真实工具执行**——做安全护栏、Mock 测试、缓存拦截简直不要太爽！

---

### 🗺️ 系列连载预告

把架构看透只是热身，**光看不写等于白学**！后续 3 篇我将带你真正动手实战：

- **第 2 篇（下期）**：抛开一切框架，用 **300 行纯 Python 从零手写 `Mini-ADK`**，把今天讲的 4 个精髓全敲出来！
- **第 3 篇**：跨越生产鸿沟——手写 ADK 2.0 风格**图工作流 + HITL 人工审批断点 + MCP 生态接入**。
- **第 4 篇**：补齐追踪（Tracing）与评测（Evaluation）闭环，回归**官方 Google ADK 2.0 真机实战与 5 大暗坑避雷**。

完整配套代码仓库已整理好，欢迎点个关注追更 👇  
`GitHub：https://github.com/daliao/mini-adk-tutorial`
