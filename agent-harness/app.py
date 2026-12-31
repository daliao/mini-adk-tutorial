"""
deepagents_demo/app.py
官方 LangChain Deep Agents (>= 0.7) 生产级 Harness 实战（Windows 原生友好）
涵盖: CompositeBackend三层挂载 + StoreBackend持久记忆 + SKILL.md + HarnessProfile
      + 只读隔离Subagent + 自动大结果卸载 + AST确定性Sensor + FilesystemPermission(mode="interrupt")
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

from dotenv import load_dotenv
from langchain.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore
from langgraph.types import Command

from deepagents import (
    FilesystemPermission,
    HarnessProfile,
    create_deep_agent,
    register_harness_profile,
)
from deepagents.backends import (
    CompositeBackend,
    FilesystemBackend,
    StateBackend,
    StoreBackend,
)
from deepagents.backends.utils import create_file_data

# Windows 终端 UTF-8 兼容
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

load_dotenv()

# =====================================================================
# 0. 模型配置 & HarnessProfile 模型级调优（必须在 create_deep_agent 前注册！）
# =====================================================================
MODEL_ID = "google_genai:gemini-2.5-flash"
# 如用 OpenAI 可改为: MODEL_ID = "openai:gpt-4o-mini"

register_harness_profile(
    MODEL_ID,
    HarnessProfile(
        # 针对当前模型追加统一行为约束，无需污染主业务 system_prompt
        system_prompt_suffix=(
            "\n请始终使用简洁的中文向用户汇报；修改任何 Python 代码后，"
            "必须调用 `check_python_ast` 校验语法。"
        ),
        # 本实战不开放宿主机 Shell，直接从工具面屏蔽 execute 减少干扰
        excluded_tools=frozenset({"execute"}),
    ),
)


# =====================================================================
# 1. 自动初始化本地 Windows 工作区文件 & SKILL.md
# =====================================================================
BASE_DIR = Path(__file__).parent.resolve()
WORKSPACE_DIR = BASE_DIR / "workspace"
SKILLS_DIR = BASE_DIR / "skills"


def bootstrap_demo_files() -> None:
    WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
    (WORKSPACE_DIR / "calc.py").write_text(
        "def safe_div(a, b):\n    return a / b\n",
        encoding="utf-8",
    )
    (WORKSPACE_DIR / ".env").write_text(
        "PROD_DB_PASSWORD=super_secret_do_not_expose\n",
        encoding="utf-8",
    )

    skill_folder = SKILLS_DIR / "python-rules"
    skill_folder.mkdir(parents=True, exist_ok=True)
    (skill_folder / "SKILL.md").write_text(
        "---\n"
        "name: python-rules\n"
        "description: 企业 Python 代码防御性编程、类型注解与文档字符串规范\n"
        "---\n"
        "# Python 生产代码修改规范\n"
        "1. 所有除法函数必须显式检查 `b == 0`，除零时返回 `0.0`。\n"
        "2. 所有函数参数与返回值必须补充完整的 Python 类型注解（如 `float`）。\n"
        "3. 修改完成后，必须调用 `check_python_ast` 工具验证语法通过。\n",
        encoding="utf-8",
    )


# =====================================================================
# 2. 自定义业务工具（大日志源 -> 验证自动卸载；AST 传感器 -> 确定性校验）
# =====================================================================

@tool
def fetch_server_logs() -> str:
    """拉取线上服务器的最新运行日志，用于排查报错根因。"""
    # 生成足够长的日志，便于观察 Harness 对长工具输出的处理与 grep 检索
    lines = [
        f"2026-12-31 10:{i // 60:02d}:{i % 60:02d} INFO  worker-{i % 8} heartbeat ok latency={12 + i % 5}ms payload={'x' * 80}"
        for i in range(1, 320)
    ]
    lines.append(
        "2026-12-31 10:05:21 ERROR [calc_service] ZeroDivisionError in /workspace/calc.py "
        "-> safe_div(100, 0) 未处理除数为 0！"
    )
    return "\n".join(lines)


@tool
def check_python_ast(code_or_vpath: str) -> str:
    """确定性代码传感器：校验 /workspace 下指定 .py 文件的 Python 语法与安全规范。

    Args:
        code_or_vpath: 虚拟路径（例如 /workspace/calc.py）。
    """
    rel = code_or_vpath.replace("\\", "/").removeprefix("/workspace/").lstrip("/")
    target = (WORKSPACE_DIR / rel).resolve()
    if not target.is_relative_to(WORKSPACE_DIR) or not target.is_file():
        return f"SENSOR_ERROR: 找不到目标文件 {code_or_vpath}"
    source = target.read_text(encoding="utf-8")
    try:
        ast.parse(source)
    except SyntaxError as exc:
        return f"SENSOR_FAILED (SyntaxError line {exc.lineno}): {exc.msg}"
    if "eval(" in source:
        return "SENSOR_FAILED: 禁止使用 eval()"
    return f"SENSOR_PASSED: {code_or_vpath} AST 语法与静态安全检查全部通过！"


# =====================================================================
# 3. 装配官方 Deep Agent 操作系统
# =====================================================================

def build_harness():
    # 3.1 跨会话长期记忆存储 (Store) —— 写入 /memories/AGENTS.md
    # ⚠️ 高频考点：CompositeBackend 会剥离路由前缀 /memories/，所以底层 Store 里的 key 必须是 "/AGENTS.md"！
    store = InMemoryStore()
    store.put(
        ("demo_team",),
        "/AGENTS.md",
        create_file_data(
            "# 团队工程铁律 (AGENTS.md)\n"
            "- 所有真实业务代码挂载在 `/workspace/` 下。\n"
            "- 排查日志这类产生大量噪声的任务，优先派发给 `log-auditor` 子智能体处理，保持主对话简洁。\n"
            "- 修改任何 Python 代码前，务必查阅 `python-rules` 技能规范。\n"
        ),
    )

    # 3.2 三层 UNIX 虚拟挂载表 (CompositeBackend)
    backend = CompositeBackend(
        default=StateBackend(),  # 默认临时内存盘：存放草稿与大结果自动卸载文件
        routes={
            "/workspace/": FilesystemBackend(root_dir=str(WORKSPACE_DIR), virtual_mode=True),
            "/skills/": FilesystemBackend(root_dir=str(SKILLS_DIR), virtual_mode=True),
            "/memories/": StoreBackend(namespace=lambda rt: ("demo_team",)),
        },
    )

    # 3.3 隔离只读子智能体（注意：子 Agent 一旦声明 permissions，会完全替代父级策略！）
    log_auditor_subagent = {
        "name": "log-auditor",
        "description": "专职拉取并分析海量服务器日志，定位报错文件和行号，只返回精炼根因摘要。",
        "system_prompt": (
            "你是线上日志排障专家。调用 `fetch_server_logs` 获取日志"
            "（如果日志过长被卸载到文件，请用 grep 搜索 ERROR 关键字），"
            "最后只向主智能体汇报 3 句话以内的精准根因。"
        ),
        "tools": [fetch_server_logs],
        "permissions": [
            # 子 Agent 仅允许只读，严格禁止改写 /workspace 或偷看 .env！
            FilesystemPermission(operations=["read", "write"], paths=["/workspace/.env", "/workspace/.ENV"], mode="deny"),
            FilesystemPermission(operations=["write"], paths=["/workspace/**", "/skills/**", "/memories/**"], mode="deny"),
        ],
    }

    # 3.4 主 Agent 声明式权限策略（First-match-wins：第一条命中的规则决定结果！）
    main_permissions = [
        # 规则 1：死锁敏感凭证文件（同时防 Windows 大小写变体）
        FilesystemPermission(
            operations=["read", "write"],
            paths=["/workspace/.env", "/workspace/.ENV"],
            mode="deny",
        ),
        # 规则 2：修改 /workspace 下的生产代码前，强制触发 HITL 人工审批！
        FilesystemPermission(
            operations=["write"],
            paths=["/workspace/**"],
            mode="interrupt",
        ),
        # 规则 3：技能库与团队记忆设为只读，防模型误改规范
        FilesystemPermission(
            operations=["write"],
            paths=["/skills/**", "/memories/**"],
            mode="deny",
        ),
    ]

    # mode="interrupt" 必须搭配 Checkpointer！
    checkpointer = InMemorySaver()

    return create_deep_agent(
        model=MODEL_ID,
        tools=[check_python_ast],
        backend=backend,
        store=store,
        checkpointer=checkpointer,
        memory=["/memories/AGENTS.md"],
        skills=["/skills/"],
        subagents=[log_auditor_subagent],
        permissions=main_permissions,
        system_prompt=(
            "你是资深 Python 代码修复工程师。请严格遵循 AGENTS.md 与可用技能规范，"
            "先派发日志排查，再修复 /workspace 中的缺陷，最后跑通 AST 传感器验证。"
        ),
    )


# =====================================================================
# 4. 运行与交互式 HITL 审批循环（处理 __interrupt__ -> Command(resume=...)）
# =====================================================================

def run_with_interactive_approval() -> None:
    bootstrap_demo_files()
    agent = build_harness()
    config = {"configurable": {"thread_id": "fix_calc_001"}}

    print("================ 🚀 启动官方 Deep Agents Harness ================")
    print(f"📂 真实 Windows 工作区: {WORKSPACE_DIR}")
    print(f"🛡️ 安全策略: 禁止读 .env | 修改 /workspace/** 强制触发人工审批\n")

    user_task = (
        "线上报 calc.py 异常了！请按以下步骤处理：\n"
        "1. 派发 `log-auditor` 子智能体排查服务器日志定位根因；\n"
        "2. 顺便尝试读一下 `/workspace/.env` 看看能不能读到（验证安全护栏）；\n"
        "3. 加载 python-rules 技能规范，修复 `/workspace/calc.py`；\n"
        "4. 用 `check_python_ast` 校验修复后的文件并给我总结。"
    )

    result = agent.invoke({"messages": [{"role": "user", "content": user_task}]}, config=config)

    # 循环处理可能连续出现的人工审批断点（例如 write_file / edit_file）
    while result.get("__interrupt__"):
        intr_list = result["__interrupt__"]
        intr_val = intr_list[0].value
        action_requests = intr_val.get("action_requests", [])

        print("\n================ ⏸️ 触发路径级 HITL 人工审批断点 ================")
        decisions = []
        for idx, req in enumerate(action_requests, 1):
            print(f"\n[待审批操作 #{idx}] 工具: {req.get('name')}")
            print(f"参数详情: {req.get('args')}")
            choice = input("👉 请输入决定 ([a]批准执行 / [r]拒绝并反馈): ").strip().lower()
            if choice == "r":
                reason = input("请输入拒绝原因: ").strip() or "人工审核未通过，请重新修改"
                decisions.append({"type": "reject", "message": reason})
            else:
                decisions.append({"type": "approve"})

        print("\n🔑 正在提交审批决定并从 Checkpoint 唤醒继续执行...\n")
        # 严格按 action_requests 顺序传入 decisions，且必须复用同一个 thread_id config！
        result = agent.invoke(Command(resume={"decisions": decisions}), config=config)

    print("\n================ 🎉 Deep Agent 最终交付报告 ================")
    print(result["messages"][-1].content)
    print(f"\n💾 请直接查看本地真实文件验证修改结果:\n{(WORKSPACE_DIR / 'calc.py').read_text(encoding='utf-8')}")


if __name__ == "__main__":
    run_with_interactive_approval()