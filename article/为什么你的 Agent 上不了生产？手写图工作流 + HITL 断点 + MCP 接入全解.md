在上一篇，我们用 300 行纯 Python 复刻出了 `Mini-ADK` 的核心内核，跑通了 ReAct 推理循环、4 级状态隔离和安全护栏。

但如果你拿这样的 ReAct 智能体直接去接企业核心业务，上线第一周大概率就会撞上 **3 座大山**：

1. **流程失控**：遇到复杂审批流，纯靠大模型自由发挥，动不动就跳步、幻觉、白烧 Token。
2. **不敢放行高危操作**：遇到大额打款、删表、发正式邮件，必须让 Agent **原地冻结**，等老板两小时后在手机上点“批准”，再从断点精确继续——哪怕期间服务器重启、请求落到了另一台机器上！
3. **工具生态孤岛**：公司内部有几十个系统，难道每接一个都要自己手写一遍 Python 胶水工具吗？

今天，我们**一行不动 Step 2 的 `mini_adk.py` 底座**，直接做增量扩展，亲手攻克这三座大山，把 `Mini-ADK` 升级到 **ADK 2.0 生产级形态**！

---

### 一、 范式转移：为什么 ADK 2.0 全面拥抱图工作流？

早期的 Agent 框架迷信“给大模型一个 Prompt + 一堆工具，让它自己悟”。

但企业级工程讲究的是**确定性**。这也是 Google ADK 演进到 **2.0 版本**时最核心的变革——将原生图工作流（Workflow Runtime）推到了台前。

请牢记一条能帮你省下 70% Token 成本的黄金心法：

> 💡 **能用确定性代码路由的，绝不交给 LLM 路由！**

把“金额是否超过 1000 元”、“审批是否通过”这类硬逻辑锁死在代码边里，让大模型只专攻“读懂自然语言、做非结构化分析”这件事，系统瞬间就变得**又聪明、又便宜、又稳如老狗**。

来看我们要实现的真实企业场景——**采购审批自动化工作流**：

```mermaid
flowchart TD
    A["用户发起采购请求"] --> B["① parse_request<br/>解析采购意图"]
    B --> C1["②A check_budget<br/>并发查部门预算"]
    B --> C2["②B check_compliance<br/>并发查合规黑名单"]
    C1 --> D["Fan-in 汇总合并<br/>(隔离 delta 防竞态)"]
    C2 --> D
    D --> E{"确定性条件路由<br/>金额 > 1000 ?"}
    E -- "否 (小额自动放行)" --> H["⑤ execute_payment<br/>自动打款"]
    E -- "是 (超标拦截)" --> F["③ human_approval<br/>⏸️ HITL 人工审批断点"]
    F -. "首次触发: 保存 Checkpoint 冻结退出" .-> P["💾 持久化至 SessionService<br/>(等待数小时后跨机唤醒)"]
    P -. "CFO 点击批准/驳回: resume_async" .-> F
    F -- "批准" --> H
    F -- "驳回" --> G["④ reject_notice<br/>发送驳回通知"]
    H --> Z(["END"])
    G --> Z
```

---

### 二、 切片 1：并发扇出/扇入（Fan-out / Fan-in）如何防脏数据？

在我们的图引擎 `GraphAgent`（见仓库 `mini_adk_v2.py`）里，节点既可以是普通 Python 函数，也可以直接嵌套一个 `LlmAgent`，还支持并发节点。

很多同学自己写并行节点时，容易把同一个 `state` 字典直接传给 `asyncio.gather()` 里的所有并发分支——这在异步高并发下极易引发状态覆盖和脏写。

看看 `Mini-ADK v2` 是怎么优雅解决的：**每个并发分支分配独立的 `branch_delta`，全部跑完后再统一 Fan-in 合并！**

```python
def add_parallel_node(self, node_name: str, branches: list[Callable]) -> GraphAgent:
    async def _fan_out_fan_in(ctx: NodeContext) -> dict[str, Any]:
        async def _run_branch(fn: Callable):
            # 🔥 核心防竞态：每个分支只往自己的独立 delta 写增量
            branch_delta: dict[str, Any] = {}
            branch_ctx = NodeContext(
                InvocationContext("", _SnapshotSession(ctx.state._base), None),
                branch_delta,
            )
            res = fn(branch_ctx)
            if inspect.isawaitable(res):
                res = await res
            return fn.__name__, res, branch_delta

        # 并发扇出 (Fan-out)
        results = await asyncio.gather(*[_run_branch(fn) for fn in branches])

        # 统一扇入汇总 (Fan-in)
        summary = {}
        for b_name, res, b_delta in results:
            summary[b_name] = res
            for k, v in b_delta.items():
                ctx.state[k] = v
        return summary
```

---

### 三、 切片 2：高阶分水岭——HITL 人工审批断点与跨机恢复

**Human-in-the-Loop（人机协同）** 是区分“玩具框架”和“企业级框架”的真正分水岭。

千万不要用 `input()` 或者 `while True: sleep(5)` 去傻等人类审批——那样会占死服务器连接，一旦服务重启，整个流程直接灰飞烟灭。

正确的工业级姿势是 **“状态落盘 + 优雅退出 + 精准唤醒”**：

1. **定义中断原语 `Interrupt`**：节点需要人工介入时，直接 `return Interrupt(reason=..., payload=...)`。
2. **保存 Checkpoint 并释放协程**：`GraphAgent` 捕获到 `Interrupt` 后，把当前停留的节点名写入 `state_delta["__workflow_checkpoint__"]`，`yield` 出去交给 `Runner` 持久化落盘，然后直接 `return` 结束本次请求！

```python
# 在 GraphAgent 执行循环中：
if isinstance(result, Interrupt):
    # 🔥 将断点作为普通 state_delta 随 Event 落盘，彻底无状态化！
    actions.state_delta[CHECKPOINT_KEY] = {
        "paused_node": current_node,
        "reason": result.reason,
        "payload": result.payload,
    }
    yield Event(
        author=f"{self.name}:{current_node}",
        content=Content(role="model", parts=[Part(text=f"⏸️ [流程挂起] {result.reason}")]),
        actions=actions,
        invocation_id=ctx.invocation_id,
    )
    return  # 立刻释放服务器线程/协程！
```

3. **3 小时后精准唤醒**：当 CFO 在钉钉/网页上点了“同意”，业务后端调用 `runner.resume_async(user_id, session_id, {"approved": True})`。  
    `GraphAgent` 启动时先检查 `session.state["__workflow_checkpoint__"]`，**直接跳过前面已经跑完的解析和并发检查，从 `human_approval` 节点原地续跑！**

> 💡 **架构师视角思考**：因为 Checkpoint 是跟着 `state_delta` 存进数据库（`SessionService`）的，所以在 K8s 多实例集群中，**哪怕第一次请求打在机器 A 挂起，3 小时后审批回调打在机器 B，依然能无缝恢复执行！**

本地运行 `python mini_adk_v2.py`，你可以直观看到第一阶段挂起落盘、第二阶段精准续跑并自动清空 Checkpoint 的全过程：

![运行mini_adk_v2结果](./images/run-adk-v2-snapshot.png)

---

### 四、 切片 3：55 行代码零侵入接入标准 MCP 生态

解决了编排和人工审批，最后一座大山是**工具生态**。

现在全行业都在统一到 **MCP（Model Context Protocol）** 协议。不管外部是数据库、GitHub、本地文件系统还是企业 CRM，只要对方提供了 MCP Server，我们的框架就能直接白嫖。

在官方 ADK 里，这是靠 `McpToolset` 实现的。它的底层原理其实非常纯粹，就干 **3 件事**（完整 55 行代码见仓库 `mcp_adapter.py`）：

1. **连接握手**：通过 `stdio` 或 `SSE/HTTP` 连上远程 MCP Server。
2. **动态发现 + 白名单过滤**：调用 `session.list_tools()` 拉取工具清单，并用 **`tool_filter`** 过滤掉不需要的高危工具（**生产必备安全防线！**）。
3. **协议适配**：把远程 MCP 工具包装成框架内部认识的工具对象，直接塞进 `LlmAgent(tools=mcp_tools)`——**Agent 核心代码一行都不用改！**

```python
class McpRemoteTool(FunctionTool):
    """将单个远程 MCP 工具适配成 Mini-ADK 认识的工具对象"""
    def __init__(self, mcp_session: ClientSession, mcp_tool_meta: Any):
        self.mcp_session = mcp_session
        self.name = mcp_tool_meta.name
        self.description = mcp_tool_meta.description or ""
        # 直接复用 MCP Server 返回的标准 JSON Schema，无需 inspect 推导
        self.schema = {
            "name": self.name,
            "description": self.description,
            "parameters": mcp_tool_meta.inputSchema,
        }

    async def execute(self, args: dict[str, Any], tool_context: ToolContext) -> dict[str, Any]:
        res = await self.mcp_session.call_tool(self.name, arguments=args)
        texts = [getattr(item, "text", str(item)) for item in res.content]
        return {"is_error": res.isError, "content": "\n".join(texts)}
```

---

### 五、 彩蛋：写完代码后，我闻到了一处“架构坏味道”

如果你细心看了上面的 `McpRemoteTool`，一定会发现一处很别扭的地方：  
**它被迫继承了 `FunctionTool`，却故意跳过了 `super().__init__()`！**

为什么？因为我们在上一篇写 `LlmAgent` 时，偷懒硬编码了 `isinstance(t, FunctionTool)`。

如果你打算把 `Mini-ADK` 继续打磨成真正的开源框架，**第一件要做的架构重构**就是：抽离出一个极简的抽象基类 **`BaseTool`**（只规定 `name`、`schema` 和 `async def execute()`），让 `FunctionTool`、`McpRemoteTool`、`AgentTool`、`OpenApiTool` 全部平等继承 `BaseTool`。

回头去翻官方 `google/adk-python` 的 `tools/base_tool.py`——你会会心一笑：**官方源码正是这么干的！** 这就是“手写一遍轮子”带来的最深层架构直觉。

---

### ⏭️ 下期终章预告

到这里，我们的 `Mini-ADK` 已经能推理、能画图、能并发、能人工挂起恢复、还能接全网 MCP 工具了。

但上线前还缺最后两件**“保命装备”**——**调用链追踪（Tracing）**和**自动化轨迹评测（Evaluation）**。

在最后一篇（第 4 篇）里，我将带你：

1. 体验事件驱动架构的终极红利：**一行不改内核，外挂 Tracing 瀑布流与 CI/CD 自动化回归评测**。
2. **回归官方 Google ADK 2.0 真机实战**：搭建一个完整的多智能体差旅审批助手，逛一遍官方 `adk web` 调试器，并送上我亲测总结的 **ADK 2.0 五大真实“暗坑”备忘录**！

📦 **本篇完整代码已上传 GitHub**：  
`https://github.com/daliao/mini-adk-tutorial`（文件：`mini_adk_v2.py` & `mcp_adapter.py`）

觉得有启发，欢迎 **点赞 / 收藏 / 转发**，我们大结局见！