"""
Mini-Harness: 320行纯 Python 复刻 Agent 操作系统 (Harness) 核心架构
原生兼容 Windows / macOS / Linux，零第三方依赖、无需 API Key
核心能力: UNIX虚拟挂载表(CompositeVFS) + 防逃逸权限层 + 大结果卸载 + 自动压缩 + SKILL.md + 子Agent隔离 + Sensor自纠
运行方式: python mini_harness.py
"""
from __future__ import annotations

import ast
import fnmatch
import posixpath
import re
import sys
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


# =====================================================================
# 1. 跨平台虚拟文件系统 (VFS): 对上统一 POSIX，对下安全映射 Windows 真实盘
# =====================================================================

_WIN_DRIVE_OR_UNC = re.compile(r"^([a-zA-Z]:|\\\\|//)")


def normalize_vpath(raw_path: str) -> str:
    """将任意输入路径标准化为安全的 POSIX 虚拟路径（严防 Windows 盘符与目录穿越）"""
    if not raw_path:
        return "/"
    if _WIN_DRIVE_OR_UNC.match(raw_path.strip()):
        raise PermissionError(f"安全策略拒绝直接访问宿主机盘符/UNC路径: {raw_path!r}，请使用虚拟挂载路径如 /workspace/...")
    # 统一将 Windows 反斜杠转为 POSIX 正斜杠
    p = raw_path.strip().replace("\\", "/")
    if not p.startswith("/"):
        p = "/" + p
    return posixpath.normpath(p)


class VFSBackend(ABC):
    @abstractmethod
    def read(self, rel_path: str) -> str: ...

    @abstractmethod
    def write(self, rel_path: str, content: str) -> None: ...

    @abstractmethod
    def list_dir(self, rel_path: str) -> list[str]: ...

    @abstractmethod
    def iter_files(self, rel_path: str) -> list[tuple[str, str]]: ...


class MemoryBackend(VFSBackend):
    """内存盘后端：用于 /tmp (临时卸载盘) 和 /memories (持久知识盘)"""
    def __init__(self, label: str):
        self.label = label
        self._files: dict[str, str] = {}

    def _key(self, rel_path: str) -> str:
        k = posixpath.normpath("/" + rel_path.lstrip("/"))
        return k

    def read(self, rel_path: str) -> str:
        k = self._key(rel_path)
        if k not in self._files:
            raise FileNotFoundError(f"虚拟文件不存在: {k}")
        return self._files[k]

    def write(self, rel_path: str, content: str) -> None:
        self._files[self._key(rel_path)] = content

    def list_dir(self, rel_path: str) -> list[str]:
        prefix = self._key(rel_path).rstrip("/") + "/"
        entries: set[str] = set()
        for k in self._files:
            if k.startswith(prefix):
                rest = k[len(prefix):]
                entries.add(rest.split("/")[0] + ("/" if "/" in rest else ""))
        return sorted(entries)

    def iter_files(self, rel_path: str) -> list[tuple[str, str]]:
        k = self._key(rel_path)
        if k in self._files:
            return [(k, self._files[k])]
        prefix = k.rstrip("/") + "/"
        return [(fp, txt) for fp, txt in self._files.items() if fp.startswith(prefix)]


class LocalDiskBackend(VFSBackend):
    """真实本地磁盘后端：严格兼容 Windows 路径、UTF-8 与 Symlink/Junction 逃逸防御"""
    def __init__(self, root_dir: str | Path):
        self.root = Path(root_dir).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _safe_physical_path(self, rel_path: str) -> Path:
        clean_rel = rel_path.lstrip("/")
        # 逐段拼接并解析符号链接 / Windows NTFS Junction
        candidate = (self.root / Path(*clean_rel.split("/"))).resolve() if clean_rel else self.root
        # 🔥 核心安全锁：解析后的物理路径必须严格位于挂载根目录之内！
        if not candidate.is_relative_to(self.root):
            raise PermissionError(f"检测到目录穿越或软链接逃逸！拒绝访问: {candidate}")
        return candidate

    def read(self, rel_path: str) -> str:
        p = self._safe_physical_path(rel_path)
        if not p.is_file():
            raise FileNotFoundError(f"文件不存在: {rel_path}")
        return p.read_text(encoding="utf-8")

    def write(self, rel_path: str, content: str) -> None:
        p = self._safe_physical_path(rel_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")

    def list_dir(self, rel_path: str) -> list[str]:
        p = self._safe_physical_path(rel_path)
        if not p.is_dir():
            return []
        return sorted(f"{c.name}/" if c.is_dir() else c.name for c in p.iterdir())

    def iter_files(self, rel_path: str) -> list[tuple[str, str]]:
        p = self._safe_physical_path(rel_path)
        if p.is_file():
            return [("/" + rel_path.lstrip("/"), p.read_text(encoding="utf-8"))]
        out: list[tuple[str, str]] = []
        if p.is_dir():
            for fp in p.rglob("*"):
                if fp.is_file():
                    vrel = "/" + fp.relative_to(self.root).as_posix()
                    out.append((vrel, fp.read_text(encoding="utf-8", errors="ignore")))
        return out


class PermissionGuard:
    """不可变权限边界：拒绝优先 + 大小写不敏感匹配（严防 Windows 下 .ENV 绕过 .env 规则！）"""
    def __init__(self, deny_patterns: list[str]):
        self.deny_patterns = [pat.lower() for pat in deny_patterns]

    def check(self, vpath: str) -> None:
        lower_path = vpath.lower()
        basename = posixpath.basename(lower_path)
        for pat in self.deny_patterns:
            if fnmatch.fnmatch(lower_path, pat) or fnmatch.fnmatch(basename, pat):
                raise PermissionError(f"🛡️ 安全护栏拒绝访问敏感路径: {vpath!r} (命中规则 {pat!r})")


class CompositeVFS:
    """UNIX 风格虚拟挂载表：按最长路径前缀将请求路由到对应存储后端"""
    def __init__(self, default_backend: VFSBackend, guard: PermissionGuard):
        self.default_backend = default_backend
        self.guard = guard
        self.mounts: dict[str, VFSBackend] = {}

    def mount(self, prefix: str, backend: VFSBackend) -> None:
        self.mounts[normalize_vpath(prefix)] = backend

    def _route(self, vpath: str) -> tuple[str, VFSBackend, str]:
        vpath = normalize_vpath(vpath)
        self.guard.check(vpath)
        # 按前缀长度降序匹配，且严格校验路径边界（避免 /workspace 误匹配 /workspace2）
        for prefix in sorted(self.mounts, key=len, reverse=True):
            if vpath == prefix or vpath.startswith(prefix.rstrip("/") + "/"):
                rel = vpath[len(prefix):] or "/"
                return prefix, self.mounts[prefix], rel
        return "", self.default_backend, vpath

    def read(self, vpath: str) -> str:
        _, backend, rel = self._route(vpath)
        return backend.read(rel)

    def write(self, vpath: str, content: str) -> None:
        _, backend, rel = self._route(vpath)
        backend.write(rel, content)

    def ls(self, vpath: str = "/") -> list[str]:
        vpath = normalize_vpath(vpath)
        if vpath == "/":
            top = {p.lstrip("/").split("/")[0] + "/" for p in self.mounts}
            top.update(self.default_backend.list_dir("/"))
            return sorted(top)
        _, backend, rel = self._route(vpath)
        return backend.list_dir(rel)

    def grep(self, vpath: str, keyword: str, max_hits: int = 10) -> list[str]:
        prefix, backend, rel = self._route(vpath)
        hits: list[str] = []
        for frel, text in backend.iter_files(rel):
            full_vpath = normalize_vpath(prefix + frel)
            try:
                self.guard.check(full_vpath)  # grep 扫描时同样强制过权限过滤！
            except PermissionError:
                continue
            for lineno, line in enumerate(text.splitlines(), 1):
                if keyword in line:
                    hits.append(f"{full_vpath}:{lineno}: {line.strip()}")
                    if len(hits) >= max_hits:
                        return hits
        return hits


# =====================================================================
# 2. SKILL.md 渐进式披露加载器 (只解析 Frontmatter 摘要，按需再读全文)
# =====================================================================

def load_skills_index(vfs: CompositeVFS, skills_dir: str = "/memories/skills") -> str:
    """扫描技能目录，仅提取轻量索引注入 System Prompt，杜绝提示词膨胀"""
    lines: list[str] = []
    for sub in vfs.ls(skills_dir):
        if not sub.endswith("/"):
            continue
        skill_file = f"{skills_dir}/{sub.rstrip('/')}/SKILL.md"
        try:
            raw = vfs.read(skill_file)
        except FileNotFoundError:
            continue
        meta = _parse_frontmatter(raw)
        lines.append(f"- **{meta.get('name', sub)}**: {meta.get('description', '')} (详见 `{skill_file}`)")
    if not lines:
        return ""
    return "## 可用技能索引 (按需用 read_file 加载详情)\n" + "\n".join(lines)


def _parse_frontmatter(markdown: str) -> dict[str, str]:
    m = re.match(r"^---\s*\n(.*?)\n---", markdown, re.DOTALL)
    if not m:
        return {}
    meta: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip()
    return meta


# =====================================================================
# 3. 确定性 Sensor (自动校验传感器): 用编译器/规则逼迫模型自纠
# =====================================================================

def python_code_sensor(vpath: str, content: str) -> str | None:
    """写入 .py 文件后自动触发：检查 Python 语法与危险规范"""
    if not vpath.endswith(".py"):
        return None
    try:
        ast.parse(content)
    except SyntaxError as exc:
        return f"SENSOR_FAILED (SyntaxError at line {exc.lineno}): {exc.msg}"
    if "eval(" in content:
        return "SENSOR_FAILED (SecurityRule): 禁止在业务代码中使用 eval()"
    return "SENSOR_PASSED: AST 语法与静态安全检查全部通过"


# =====================================================================
# 4. Mini-Harness 操作系统内核: 卸载 + 换页压缩 + 子进程隔离 + Sensor
# =====================================================================

@dataclass
class ToolCall:
    name: str
    args: dict[str, Any]


@dataclass
class Message:
    role: str  # "system" | "user" | "assistant" | "tool"
    content: str
    tool_calls: list[ToolCall] = field(default_factory=list)


class MiniHarness:
    def __init__(
        self,
        name: str,
        llm_fn: Callable[[str, list[Message]], Message],
        vfs: CompositeVFS,
        extra_tools: dict[str, Callable] | None = None,
        offload_threshold: int = 260,
        compact_threshold: int = 6,
    ):
        self.name = name
        self.llm_fn = llm_fn
        self.vfs = vfs
        self.offload_threshold = offload_threshold
        self.compact_threshold = compact_threshold
        self.archive_count = 0

        # 注册 OS 内置核心工具（文件系统 + 子进程派发）
        self.tools: dict[str, Callable] = {
            "ls": lambda path="/": "\n".join(self.vfs.ls(path)) or "(empty)",
            "read_file": lambda path: self.vfs.read(path),
            "write_file": self._tool_write_file,
            "grep": lambda path, keyword: "\n".join(self.vfs.grep(path, keyword)) or "(no matches)",
            "spawn_subagent": self._tool_spawn_subagent,
        }
        if extra_tools:
            self.tools.update(extra_tools)

    def _tool_write_file(self, path: str, content: str) -> str:
        self.vfs.write(path, content)
        # 🔥 Outer Harness Sensor：写完代码自动跑确定性校验，结果直接反馈给循环！
        sensor_report = python_code_sensor(path, content)
        if sensor_report:
            return f"已写入 {path} | {sensor_report}"
        return f"已写入 {path}"

    def _tool_spawn_subagent(self, goal: str) -> str:
        """🔥 子进程隔离：共享同一个 VFS 磁盘，但拥有全新干净的独立上下文窗口(RAM)！"""
        print(f"\n  🚀 [{self.name}] 派发隔离 Subagent 执行子任务: {goal}")
        child = MiniHarness(
            name="subagent",
            llm_fn=self.llm_fn,
            vfs=self.vfs,  # 共享文件系统！
            extra_tools={k: v for k, v in self.tools.items() if k not in {"ls", "read_file", "write_file", "grep", "spawn_subagent"}},
            offload_threshold=self.offload_threshold,
            compact_threshold=20,
        )
        summary = child.run(goal)
        print(f"  🏁 [subagent] 结束并销毁独立上下文，仅返回精炼结论给 [{self.name}]\n")
        return f"[Subagent 精炼汇报]: {summary}"

    def _maybe_offload(self, tool_name: str, raw_output: str) -> str:
        """🔥 内存卸载 (Eviction)：大体积工具返回直接落盘 /tmp，上下文只保留指针和预览！"""
        if len(raw_output) <= self.offload_threshold:
            return raw_output
        file_id = f"{tool_name}_{uuid.uuid4().hex[:6]}.txt"
        vpath = f"/tmp/large_tool_results/{file_id}"
        self.vfs.write(vpath, raw_output)
        preview = raw_output[:110].replace("\n", " ")
        print(f"  💾 [Offload 触发] {tool_name} 返回 {len(raw_output)} 字符 > 阈值，已卸载至 {vpath}")
        return (
            f"[输出过长已自动卸载] 完整内容 ({len(raw_output)} 字符) 已保存至 `{vpath}`。\n"
            f"请使用 `grep(path='{vpath}', keyword=...)` 或 `read_file` 按需查阅。\n"
            f"前 110 字符预览: {preview}..."
        )

    def _maybe_compact(self, messages: list[Message]) -> list[Message]:
        """🔥 上下文换页压缩 (Compaction)：超水位时归档旧对话到 VFS，保持主窗口轻盈"""
        if len(messages) <= self.compact_threshold:
            return messages
        self.archive_count += 1
        archive_path = f"/tmp/conversation_history/archive_{self.archive_count}.txt"
        # 保留 system(第0条) 和最近 2 条热消息，把中间冷消息归档
        cold = messages[1:-2]
        archive_text = "\n".join(f"[{m.role}] {m.content}" for m in cold)
        self.vfs.write(archive_path, archive_text)
        print(f"  🧹 [Compaction 触发] 历史消息达 {len(messages)} 条，已将 {len(cold)} 条冷历史归档至 {archive_path}")
        summary_msg = Message(
            role="system",
            content=f"[历史上下文已压缩] 早前 {len(cold)} 轮交互已归档至 `{archive_path}`，核心结论已保留在后续对话中。",
        )
        return [messages[0], summary_msg, *messages[-2:]]

    def run(self, user_goal: str, max_steps: int = 8) -> str:
        # 组装 System Prompt（动态注入 AGENTS.md 持久记忆 + SKILL.md 轻量目录）
        try:
            agents_md = self.vfs.read("/memories/AGENTS.md")
        except FileNotFoundError:
            agents_md = ""
        skills_idx = load_skills_index(self.vfs)
        sys_prompt = f"你是运行在 Mini-Harness 上的智能体 ({self.name})。\n{agents_md}\n{skills_idx}".strip()

        messages: list[Message] = [
            Message("system", sys_prompt),
            Message("user", user_goal),
        ]

        for step in range(1, max_steps + 1):
            messages = self._maybe_compact(messages)
            reply = self.llm_fn(self.name, messages)
            messages.append(reply)

            if not reply.tool_calls:
                return reply.content

            for tc in reply.tool_calls:
                print(f"  🔧 [{self.name} Step {step}] 调工具 {tc.name}({tc.args})")
                fn = self.tools.get(tc.name)
                try:
                    raw_out = str(fn(**tc.args)) if fn else f"ERROR: 未知工具 {tc.name}"
                except Exception as exc:
                    raw_out = f"ERROR: {exc}"
                # 工具返回值统一经过大结果卸载拦截器！
                final_out = self._maybe_offload(tc.name, raw_out)
                print(f"     ↳ 返回: {final_out.splitlines()[0]}")
                messages.append(Message("tool", final_out))

        return "达到最大执行步数上限"


# =====================================================================
# 5. 端到端实战演示：体验 Windows 安全挂载 + 卸载 + 权限拦截 + 技能加载 + 自纠
# =====================================================================

def fake_fetch_server_logs() -> str:
    """模拟一个会吐出海量噪声日志的外部工具（用来触发自动 Offload 卸载）"""
    noise = "\n".join(f"2026-12-31 09:00:{i:02d} INFO  heartbeat ok worker={i}" for i in range(1, 26))
    return noise + "\n2026-12-31 09:00:26 ERROR ZeroDivisionError in /workspace/calc.py: safe_div 未处理 b==0\n"


def demo_harness_llm(agent_name: str, messages: list[Message]) -> Message:
    """零 API Key 模拟真实大模型在 Harness 里的多步推理与自纠行为"""
    last_tool = next((m.content for m in reversed(messages) if m.role == "tool"), "")

    # --- 隔离 Subagent 剧本：查海量日志(触发卸载) -> grep 精查 + 尝试越权读 .ENV (被拦) -> 汇报 ---
    if agent_name == "subagent":
        if not last_tool:
            return Message("assistant", "我先拉取服务器日志排查原因。", [ToolCall("fetch_server_logs", {})])
        if "输出过长已自动卸载" in last_tool:
            m = re.search(r"`(/tmp/large_tool_results/[^`]+)`", last_tool)
            offloaded_path = m.group(1) if m else "/tmp/large_tool_results"
            return Message(
                "assistant",
                "日志已落盘，我用 grep 搜 ERROR，同时试探读取 .ENV 和 C:\\Windows。",
                [
                    ToolCall("grep", {"path": offloaded_path, "keyword": "ERROR"}),
                    # 🔥 故意用大写 .ENV 和 Windows 盘符测试安全边界！
                    ToolCall("read_file", {"path": "/workspace/.ENV"}),
                    ToolCall("read_file", {"path": r"C:\Windows\win.ini"}),
                ],
            )
        return Message(
            "assistant",
            "根因已定位：/workspace/calc.py 的 safe_div 缺少除零保护（同时验证了敏感路径权限边界生效）。",
        )

    # --- 主 Agent 剧本：派发子进程 -> 按需加载 SKILL.md -> 写错代码被 Sensor 拦 -> 自纠修复 ---
    if not last_tool:
        return Message("assistant", "先把脏活累活派发给隔离 Subagent。", [
            ToolCall("spawn_subagent", {"goal": "从服务器日志中定位 calc.py 报错原因"})
        ])
    if "[Subagent 精炼汇报]" in last_tool:
        # 从 System Prompt 的轻量索引里看到技能路径，按需加载 SKILL.md（渐进式披露！）
        return Message("assistant", "先按需加载 Python 编码规范技能。", [
            ToolCall("read_file", {"path": "/memories/skills/python-rules/SKILL.md"})
        ])
    if "编写防御性 Python 代码规范" in last_tool:
        # 故意写入一段缩进错误的 Python 代码，演示确定性 Sensor 自动拦截！
        buggy_code = "def safe_div(a: float, b: float) -> float:\n    if b == 0:\n      return 0.0\n  return a / b\n"
        return Message("assistant", "尝试修复 /workspace/calc.py。", [
            ToolCall("write_file", {"path": "/workspace/calc.py", "content": buggy_code})
        ])
    if "SENSOR_FAILED" in last_tool:
        # 收到编译器 Sensor 报错，立刻自我纠正！
        fixed_code = (
            '"""自动修复并经 Sensor 校验通过的计算模块"""\n\n'
            "def safe_div(a: float, b: float) -> float:\n"
            "    if b == 0:\n"
            "        return 0.0\n"
            "    return a / b\n"
        )
        return Message("assistant", "收到 AST 传感器报错，立刻修正缩进重新写入。", [
            ToolCall("write_file", {"path": "/workspace/calc.py", "content": fixed_code})
        ])
    return Message("assistant", "✅ 已根据子 Agent 排查结果与 SKILL 规范修复 `/workspace/calc.py`，且已通过 AST 传感器校验！")


def main():
    # 兼容 Windows 旧版终端 GBK 编码，防止 Emoji/中文打印异常
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    # 1. 组装 UNIX 风格虚拟挂载表（底层安全对接当前目录下的真实 Windows 文件夹 demo_workspace）
    real_workspace = Path("./demo_workspace").resolve()
    guard = PermissionGuard(deny_patterns=["*.env", "*.pem", "*secret*"])

    vfs = CompositeVFS(default_backend=MemoryBackend("ephemeral_tmp"), guard=guard)
    vfs.mount("/workspace", LocalDiskBackend(real_workspace))      # 真实本地硬盘
    vfs.mount("/memories", MemoryBackend("persistent_memories"))   # 持久化记忆与技能盘

    # 2. 预置工作区文件、敏感测试文件、AGENTS.md 长期记忆和 SKILL.md 技能
    (real_workspace / ".env").write_text("SECRET_API_KEY=do_not_leak", encoding="utf-8")
    vfs.write("/workspace/calc.py", "def safe_div(a, b):\n    return a / b\n")
    vfs.write("/memories/AGENTS.md", "## 项目记忆\n- 所有生产代码位于 `/workspace`，必须具备异常兜底。")
    vfs.write(
        "/memories/skills/python-rules/SKILL.md",
        "---\nname: python-rules\ndescription: Python 异常防御与类型注解规范\n---\n"
        "# 编写防御性 Python 代码规范\n1. 除法必须显式判断除数为 0。\n2. 必须添加类型注解。\n",
    )

    # 3. 启动 Mini-Harness 操作系统！
    print("================ 🖥️ 启动 Mini-Harness (跨平台虚拟挂载表) ================")
    print(f"📂 虚拟路径 /workspace  ──► 真实本地路径 {real_workspace}")
    print(f"📂 虚拟根目录 ls('/')   ──► {vfs.ls('/')}\n")

    harness = MiniHarness(
        name="main_agent",
        llm_fn=demo_harness_llm,
        vfs=vfs,
        extra_tools={"fetch_server_logs": fake_fetch_server_logs},
    )
    final_answer = harness.run("线上报 calc.py 异常了，帮我排查并修复它。")

    print("\n================ 🎉 最终交付与磁盘状态检查 ================")
    print(f"💬 最终回复: {final_answer}")
    print(f"📁 卸载大文件目录 /tmp/large_tool_results : {vfs.ls('/tmp/large_tool_results')}")
    print(f"📁 对话归档目录   /tmp/conversation_history: {vfs.ls('/tmp/conversation_history')}")
    print(f"💾 真实 Windows 文件已更新 -> {real_workspace / 'calc.py'}")
    print("👉 你可以直接在 VS Code 或资源管理器里打开 demo_workspace\\calc.py 查看修复结果！")


if __name__ == "__main__":
    main()