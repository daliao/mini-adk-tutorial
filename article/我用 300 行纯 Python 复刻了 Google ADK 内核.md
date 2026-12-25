正在学习 Agent 开发，研究了 Google ADK，由 AI 写了精简版 Mini-ADK，一起来拆解底层！

在上一篇里，我们拆解了 Google ADK 的源码地图和 4 个核心架构精髓。很多同学看完可能会觉得：“概念听懂了，但落实到代码里，异步事件循环、状态增量落盘、工具安全隔离到底长什么样？”

为了彻底打通“纸上谈兵”到“手写内核”的最后一公里，我把 `google/adk-python` 最核心的 5 个模块浓缩成了一个**单文件 `mini_adk.py`**：

- ✅ **约 300 行纯 Python**，零第三方依赖
- ✅ **无需 API Key**（内置 `DemoMockLlm`，复制下来 `python mini_adk.py` 直接跑通）
- ✅ 完整复刻了 **EventActions 状态溯源、4 级作用域 State、自动 Schema 提取、安全护栏短路拦截、顺序多 Agent 编排**

为了手机端阅读体验，正文我不直接贴 300 行长代码，而是**把最核心的 3 段“神来之笔”切片拆给你看**（完整可运行代码见文末 GitHub 仓库）。

---

### 一、 300 行内核的 7 层清晰骨架

写框架最怕面条代码。`mini_adk.py` 严格按照 ADK 的分层思想，自底向上切成了 7 个干净的模块：

1. **Events 层**：`Content / Part / Event / EventActions`（系统的血液）
2. **Session & State 层**：`TrackedState` + `InMemorySessionService`（4 种前缀作用域隔离）
3. **Context 层**：`InvocationContext`（内部）vs `ToolContext`（暴露给工具）
4. **Tools 层**：`FunctionTool`（利用 `inspect` 自动推导 JSON Schema）
5. **Model 层**：`BaseLlm` 抽象接口（屏蔽不同大模型 API 差异）
6. **Agents 层**：`BaseAgent` / `LlmAgent` / `SequentialAgent`
7. **Runner 层**：总控引擎，驱动事件循环并统一落盘

接下来，直接看其中最精妙的 **3 个代码切片**！

---

### 二、 切片 1：`TrackedState` + 协程 `yield`（状态溯源的秘密）

初学者写框架，最容易在工具函数里直接去改全局字典甚至直接写数据库。一旦系统变复杂，根本查不清是谁在什么时候把状态改脏的。

ADK 的解法非常优雅：**写操作只记增量（`state_delta`），由 `Runner` 集中提交**。

```python
class TrackedState:
    """像操作普通 dict 一样写 state，底层自动把变更记入 state_delta"""
    def __init__(self, base_state: dict[str, Any], delta: dict[str, Any]):
        self._base = base_state
        self._delta = delta

    def __setitem__(self, key: str, value: Any) -> None:
        self._delta[key] = value  # 只记录增量意图，绝不偷偷直接改库！
```

那问题来了：如果工具只写了 `state_delta`，紧跟在后面的下一个 Agent 怎么立刻读到最新状态呢？

秘密全在 Python 的 **`AsyncGenerator` 协程挂起机制** 里！看 `Runner` 的核心循环：

```python
class Runner:
    async def run_async(self, user_id: str, session_id: str, user_text: str):
        ...
        try:
            # 每当 Agent 内部执行 yield event 时，协程立刻暂停！
            async for event in self.agent.run_async(ctx):
                # Runner 立刻接住事件，原子化合并 state_delta 并落盘
                await self.session_service.append_event(session, event)
                yield event
        finally:
            # 单次调用结束，自动清理所有 temp: 临时状态
            for k in [k for k in session.state if k.startswith("temp:")]:
                del session.state[k]
```

**细品一下这个闭环**：

1. 上游 `research_agent` 执行 `yield Event(..., state_delta={"weather_report": "..."})` 后立刻暂停。
2. 控制权交回 `Runner`，`Runner` 当场调用 `append_event()` 把增量合并进 `session.state`（同时按 `app:` / `user:` / `temp:` 前缀分流落盘）。
3. 协程恢复，下游 `writer_agent` 启动时，`session.state` 里已经是热乎的最新数据了！

> _[Agent yield 暂停 -> Runner 落盘更新 -> 唤醒下游的时序简图]_
![agent时序图](images/agent-timeseq.png)

---

### 三、 切片 2：`FunctionTool` 如何对大模型隐藏敏感上下文？

实战中有一条血泪铁律：**`user_id`、JWT Token、租户信息等敏感参数，绝对不能靠 Prompt 嘱咐大模型传给工具！**（否则极易遭遇提示词注入越权）。

在我们的 `FunctionTool` 里，只需几行 `inspect` 代码，就能优雅实现**“对 LLM 隐身，对代码自动注入”**：

```python
class FunctionTool:
    def _build_schema(self) -> dict[str, Any]:
        sig = inspect.signature(self.func)
        props, required = {}, []
        for pname, param in sig.parameters.items():
            # 🔥 安全隔离：遇到 tool_context 直接跳过，绝不放进给大模型的 Schema！
            if pname == "tool_context" or param.annotation is ToolContext:
                self._wants_context = True
                continue
            props[pname] = {"type": self._TYPE_MAP.get(param.annotation, "string")}
            if param.default is inspect.Parameter.empty:
                required.append(pname)
        return {"name": self.name, "description": self.description,
                "parameters": {"type": "object", "properties": props, "required": required}}
```

这样一来，开发者写业务工具时既爽又安全：

```python
def get_weather(city: str, tool_context: ToolContext) -> dict[str, Any]:
    """查询指定城市的实时天气"""
    tool_context.state["user:last_city"] = city  # 跨会话记住用户常查城市
    tool_context.state["temp:raw_temp_c"] = 26   # 本轮临时变量，结束自动销毁
    return {"city": city, "temp_c": 26, "queried_by": tool_context.user_id}
```

大模型眼里只能看到 `city` 一个参数；真正执行时，框架代码把带有真实 `user_id` 的 `tool_context` 悄悄塞进去。

---

### 四、 切片 3：`before_tool_callback` 现场拦截“删库跑路”

企业用 Agent 最怕大模型发疯调了高危接口。看看我们复刻的短路护栏有多简洁：

```python
# 业务方只需写一个极简的拦截函数
def security_guardrail(tool: FunctionTool | None, args: dict[str, Any], ctx: ToolContext):
    if tool and tool.name == "delete_database":
        return {"blocked": True, "reason": f"安全策略拒绝删除表 `{args.get('table')}`！"}
    return None  # 返回 None 表示放行
```

在 `LlmAgent` 的执行循环里，只要 `before_tool_callback` 返回了**非 `None` 结果**，框架就会直接跳过 `await tool.execute(...)`，把拦截提示打包成标准 `FunctionResponse` 喂回给大模型。大模型看到报错后，会自动礼貌地向用户解释“操作已被安全策略拒绝”。

---

### 五、 跑起来看效果：状态隔离眼见为实

在 `mini_adk.py` 里，我串联了一个 `SequentialAgent`（`research_agent` → `writer_agent`），并模拟模型同时发起了 `get_weather("Shanghai")` 和危险操作 `delete_database("users")`。

本地终端运行 `python mini_adk.py`，重点看最后的状态校验输出：

```text
================ 🔍 调用结束后的状态检查 ================
当前会话 sess_001.state : {"user:last_city": "Shanghai", "weather_report": "..."}
全新会话 sess_002.state : {"user:last_city": "Shanghai"}
👉 观察：temp:raw_temp_c 已自动销毁；user:last_city 跨会话保留到了 sess_002！
```

> _[本地跑通 `python mini_adk.py` 的截图]_
![运行mini_adk结果](images/run-adk-snapshot.png)

不仅如此，由于我们做了 `BaseLlm` 抽象层，想把里面的 `DemoMockLlm` 换成真实的 **OpenAI / DeepSeek / 通义千问**，只需要写一个 **25 行的 `OpenAiLlm` 子类**，一行 Agent 和 Runner 代码都不用改！（适配器代码也放在仓库里了）

---

### 🎯 留给你的两个小练手（欢迎评论区交作业！）

拉下 `mini_adk.py` 跑通后，强烈建议你亲手改两处代码，改完之后你对 Agent 框架的理解会上一个大台阶：

1. **实现 `LoopAgent`（约 15 行）**：继承 `BaseAgent`，循环执行 `sub_agents`，检测到任意 `event.actions.escalate == True` 或达到 `max_iterations` 时退出。
2. **工具并发执行（约 5 行）**：把 `LlmAgent` 里串行执行工具的 `for call in tool_calls` 改成 `asyncio.gather()` 并发执行！

---

### ⏭️ 下期预告

虽然这个 300 行内核已经很优雅，但一旦上真实企业生产环境，马上会遇到三座大山：

- 复杂审批流怎么用**确定性有向图**控死，不让 LLM 乱跳步？
- 遇到大额转账需要老板审批，怎么**挂起冻结流程**，3 小时后哪怕换台服务器也能精准唤醒（**HITL Checkpoint**）？
- 怎么零侵入接入全网标准的 **MCP 工具生态**？

下一篇，我们直接把 `Mini-ADK` 升级到 **v2（ADK 2.0 风格图引擎 + HITL + MCP）**！

📦 **完整 300 行可运行源码已上传 GitHub**：  
`https://github.com/daliao/mini-adk-tutorial`（文件：`mini_adk.py`）

觉得有收获的话，欢迎 **点赞 / 在看 / 收藏**，我们第 3 篇见！