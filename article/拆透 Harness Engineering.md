研究完 Google ADK 2.0 和 LangChain / LangGraph 全家桶后，我意识到一个问题：**“怎么写好一个 Agent 循环与状态机”其实已经基本摸透了**，再横向去学第三个、第四个编排框架，边际收益已经很低。

真正让长周期自主 Agent（动辄跑 50~200 步）拉开差距的，是现在工程界热议的下一个核心层——**Harness Engineering（智能体装配架工程）**。

照旧用我最顺手的学习路径：**先读代表性开源项目（LangChain `deepagents`）的核心源码，再用 320 行纯 Python 零依赖手写一套兼容 Windows 的 `Mini-Harness`**。这篇笔记直接把底层设计思路和最核心的代码实现梳理出来。

---

### 一、 什么是 Harness？把 Agent 当作“操作系统”来设计

如果回顾近几年 AI 工程的重心迁移，脉络其实非常清晰：

- **Prompt Engineering**：怎么跟大模型说话；
- **Context Engineering**：往有限的上下文里放什么资料；
- **Harness Engineering**：给模型建一整间配套齐全的“办公室”——接通文件系统与沙箱、锁好权限边界、做好内存换页、装上自动质检传感器。

用计算机体系结构来类比，一句话就能看懂公式 **`Agent = Model + Harness`**：

- **Model（大模型）= CPU**
- **Context Window（上下文窗口）= RAM（昂贵、容量有限的内存）**
- **Agent Harness = 操作系统（OS）**
- **具体业务 Agent = 跑在 OS 上的 App**

我们之前写的 `Mini-ADK` 和 `Mini-LangGraph`，本质上解决的是**进程调度器**；而 **Harness** 要补齐的，是虚拟文件系统、内存换页、子进程隔离、安全权限与确定性反馈回路。

![harness架构](./images/harness-arch.png)
---

### 二、 拆解 `deepagents` 源码：顶级 Harness 共通的 4 个系统级设计

读完 `langchain-ai/deepagents` 源码后，发现它并没有另起炉灶造新运行时——入口 `create_deep_agent()` 本质上是一个**“OS 装机工厂”**，把各个系统中间件按严格顺序拼装好，最终编译成一张标准的 LangGraph 图。

剥开外壳，不管是 `deepagents` 还是 Claude Code / Codex，最值得“偷师”的都是这 **4 个系统级设计**：

1. **UNIX 挂载表思想（`CompositeBackend`）** 如果直接把本地目录丢给 Agent，框架自己产生的临时大文件、历史归档就会把用户的真实代码库弄得一团糟。 解法就是学 Linux 的 VFS 挂载表，按最长路径前缀把不同目录路由到不同存储后端：
    - `/workspace/` → 真实本地项目目录（`FilesystemBackend`）
    - `/memories/` → 跨会话持久记忆库（`StoreBackend`）
    - `/tmp/`（默认）→ 随会话回收的临时内存盘（`StateBackend`）
2. **RAM 换页与大结果卸载（Offloading + Compaction）** 把上下文当稀缺内存，把 VFS 当廉价硬盘：工具一旦吐出海量日志，中间件立刻将其落盘到 `/tmp/large_tool_results/`，对话里只留文件路径和预览，模型按需用 `grep` 翻阅；对话超水位时自动把冷历史归档并摘要压缩（底层还用 `DeltaChannel` 把长任务的快照体积从 O(N2) 压降到 O(N)）。
3. **子进程上下文隔离（Subagents）+ 技能渐进披露（`SKILL.md`）** 翻几十个文件查 Bug 这类脏活，派发给**独立上下文窗口的子 Agent**去干，只把 3 行结论带回主线程，防“上下文腐烂”；各种领域规范写进 `SKILL.md`，启动只往 Prompt 注入轻量索引，用到时才 `read_file` 加载全文。
4. **用 `HarnessProfile` 应对“2026 Harness 悖论”** 前沿模型越来越强，当年给弱模型拄的“冗长提示词拐杖”反而成了束缚，但**删掉多余提示词 ≠ 删掉操作系统**。通过 `HarnessProfile` 把模型差异（提示词后缀、裁剪工具）抽离为可插拔驱动，同时把重兵压在沙箱、权限和确定性校验这些硬核系统软件上。

---

### 三、 320 行手写 `Mini-Harness`：3 个最硬核的代码切片

为了彻底消化上面 4 点，我写了一个**零第三方依赖、无需 API Key 的单文件 `mini_harness.py`**（完整代码已放入 GitHub 仓库）。这里挑出工程含金量最高的 **3 个核心切片**拆解：

#### 切片 1：在 Windows 下落地“UNIX 挂载表”的 4 条安全防线

我本地是 Windows 系统，跨平台实现虚拟文件系统有几个极其隐蔽的暗坑。核心原则只有一条：**对大模型永远保持纯粹的 POSIX 虚拟路径，对底层磁盘做严格翻译与锁死。**

具体在代码里守住了 **4 道防线**：

1. **归一化并封杀盘符**：反斜杠 `\` 统一转 `/`，直接拒绝 `C:\` 盘符和 `\\server` UNC 路径，逼迫模型走 `/workspace/...`。
2. **防目录穿越与 Windows 软联接（Junction）逃逸**：拼接物理路径后强制调用 `Path.resolve()`，再用 `is_relative_to(self.root)` 锁死边界。
3. **Windows 权限必须大小写不敏感**：Linux 上 `.env` 和 `.ENV` 是两个文件，但在 Windows NTFS 上指向同一个文件！如果规则区分大小写，模型请求 `/workspace/.ENV` 就能直接绕过 `*.env` 护栏。
4. **全链路显式指定 UTF-8 编码**，防 Windows 默认 GBK 乱码。

pythoncontent_copy

```python
class LocalDiskBackend(VFSBackend):
    def _safe_physical_path(self, rel_path: str) -> Path:
        clean_rel = rel_path.lstrip("/")
        # 解析符号链接及 Windows NTFS 目录联接 (Junction)
        candidate = (self.root / Path(*clean_rel.split("/"))).resolve() if clean_rel else self.root
        # 🔥 核心安全锁：解析后的物理路径必须严格落在挂载根目录内！
        if not candidate.is_relative_to(self.root):
            raise PermissionError(f"检测到目录穿越或软链接逃逸！拒绝访问: {candidate}")
        return candidate

class PermissionGuard:
    """拒绝优先 + 大小写不敏感（严防 Windows 下用 .ENV 绕过 .env 拦截！）"""
    def __init__(self, deny_patterns: list[str]):
        self.deny_patterns = [pat.lower() for pat in deny_patterns]

    def check(self, vpath: str) -> None:
        lower_path, basename = vpath.lower(), posixpath.basename(vpath.lower())
        for pat in self.deny_patterns:
            if fnmatch.fnmatch(lower_path, pat) or fnmatch.fnmatch(basename, pat):
                raise PermissionError(f"🛡️ 安全护栏拒绝访问敏感路径: {vpath!r}")
```

#### 切片 2：大工具结果自动卸载（Offloading）

不需要业务工具自己操心截断，直接在 Harness 工具执行出口统一加一道内存换页拦截：

pythoncontent_copy

```python
def _maybe_offload(self, tool_name: str, raw_output: str) -> str:
    if len(raw_output) <= self.offload_threshold:
        return raw_output
    vpath = f"/tmp/large_tool_results/{tool_name}_{uuid.uuid4().hex[:6]}.txt"
    self.vfs.write(vpath, raw_output)  # 落盘到临时内存盘，绝不污染真实项目目录
    preview = raw_output[:110].replace("\n", " ")
    return (
        f"[输出过长已自动卸载] 完整内容已保存至 `{vpath}`。\n"
        f"请使用 `grep(path='{vpath}', keyword=...)` 或 `read_file` 按需查阅。\n"
        f"前 110 字符预览: {preview}..."
    )
```

#### 切片 3：独立子进程隔离 + 确定性 AST 传感器自纠

好的 Harness 不靠写 500 字 Prompt 求模型“别写语法错误”，而是用**确定性 Sensor（编译器/Linter/测试）**直接把报错喂回循环，逼着模型自己改对：

pythoncontent_copy

```python
def python_code_sensor(vpath: str, content: str) -> str | None:
    """写入 .py 文件后自动触发的确定性校验传感器"""
    if not vpath.endswith(".py"):
        return None
    try:
        ast.parse(content)
    except SyntaxError as exc:
        return f"SENSOR_FAILED (SyntaxError at line {exc.lineno}): {exc.msg}"
    if "eval(" in content:
        return "SENSOR_FAILED (SecurityRule): 禁止在业务代码中使用 eval()"
    return "SENSOR_PASSED: AST 语法与静态安全检查全部通过"
```

同时，主 Agent 通过 `spawn_subagent` 派生子实例时，**共享同一份 `self.vfs`（磁盘），但初始化全新的 `messages` 列表（RAM）**，实现完美的上下文隔离。

---

### 四、 运行实测：5 幕“操作系统级”大戏

在 Windows PowerShell 运行 `python mini_harness.py`，内置的模拟场景完整串联了整个闭环：

1. 主 Agent 把“查海量日志”的脏活派发给隔离 `subagent`；
2. `fetch_server_logs` 吐出超长日志 → 自动触发 **Offload 卸载**至 `/tmp/large_tool_results/` → 子 Agent 用 `grep` 精准定位根因；
3. 子 Agent 故意试探读取 `/workspace/.ENV`（大写绕过）和 `C:\Windows\win.ini` → 全部被 **PermissionGuard** 当场拦截；
4. 主 Agent 收到精炼结论，按需加载 `/memories/skills/python-rules/SKILL.md`，第一次故意写出缩进错误的 `calc.py` → 触发 **`ast.parse` 传感器报错** + 对话超水位触发 **Compaction 归档**；
5. 主 Agent 收到报错后自动修正代码并拿到 `SENSOR_PASSED`，真实 Windows 目录下的 `demo_workspace\calc.py` 被干净更新，且没有任何临时垃圾文件污染工作区！

![运行harness结果](./images/runharness.png)
---

### 五、 顺手附赠：切到官方 `deepagents` 时的 2 条保命提醒

如果后续直接上官方 `deepagents` 落地生产，有两条源码里极易踩的坑提前标出来：

1. **`CompositeBackend` 会剥离路由前缀**：挂载 `/memories/` 到 `StoreBackend` 后，底层存数据时的 key 要写 `"/AGENTS.md"` 而不是 `"/memories/AGENTS.md"`。
2. **文件权限策略拦不住 Shell `execute`**：`FilesystemPermission` 只守卫内置文件工具；一旦开放了 Shell 执行能力，模型可以直接 `cat .env` 绕过——**开了 Shell，容器/MicroVM 沙箱本身才是你唯一的安全边界！**

---

一路从 **Google ADK 2.0（事件流）** → **LangGraph 1.2（超步状态机）** → **Harness Engineering（Agent 操作系统）** 拆下来，整个现代 AI Agent 工程的三层架构拼图终于完整合拢了。

📦 **本文 320 行零依赖 `mini_harness.py` 及前序 `Mini-ADK` / `Mini-LangGraph` 源码均已开源**： `https://github.com/daliao/mini-adk-tutorial`

大家在落地长周期 Agent 时，最头疼的是上下文膨胀、权限沙箱还是自动化校验？欢迎评论区交流！