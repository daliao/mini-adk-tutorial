# 用 Agent 自动造 Agent！Google 开源 agents-cli 实战：给 Claude Code / Codex 装上 ADK 专家技能

在前面 4 篇连载里，我们从零拆解了 Google ADK 的源码、手写了 300 行 `Mini-ADK`、攻克了图工作流 / HITL / MCP，并亲手跑通了官方 ADK 2.0 实战。

但很多同学在真实项目里用 AI 编程助手（如 **Claude Code、Codex、Antigravity、Gemini CLI**）帮忙写 ADK 代码时，一定遇到过这几个扎心的痛点：

1. **API 幻觉**：AI 编程助手经常把旧版 API 和新版混着写，甚至把回调参数名写错。
2. **只管写不管上线**：AI 帮你写完一个 `agent.py` 就拍拍屁股走人了，后面的**项目脚手架、Eval 评测集、Terraform 基础设施、Cloud Run 部署和可观测性埋点**，还是得人肉一行行啃文档。

为了彻底消灭这层工程摩擦，Google 开源了 **`google/agents-cli`**。今天这篇番外篇，带你用最短时间吃透它的设计哲学与端到端实战！

---

### 一、 厘清定位：`agents-cli` 和 `ADK`、Coding Agent 到底是什么关系？

新手最容易把这三者搞混，一句话就能说透：

*   **ADK**：是**智能体开发框架**（造车用的发动机和底盘）。
*   **Claude Code / Codex / Antigravity**：是**通用 AI 编程助手**（全能但未必精通 ADK 生产最佳实践的工程师）。
*   **`agents-cli`**：**它本身不是 Coding Agent，而是专门喂给 Coding Agent 用的“CLI 工具箱 + 7 套领域技能包（Agent Skills）”**。

它的使命只有一个：把你的通用编程助手，瞬间改造成一位精通 **设计 → 脚手架 → 编写 ADK 代码 → 本地调试 → 自动化评测 → 云端部署与可观测性** 的全栈 ADK 架构师。

![架构图：Coding Agent + agents-cli 驱动端到端 ADLC](./images/agentcli-arch.png)

---

### 二、 核心灵魂：它给你的 Coding Agent 装了哪 7 项“技能”？

装完 `agents-cli` 后，最核心的动作不是多了一个命令行工具，而是往你本机的 Coding Agent 里自动注入了 **7 个结构化的 Agent Skills**。当你在对话框提需求时，Coding Agent 会按需激活对应的 Skill：

1. **`google-agents-cli-workflow`**（总控导演）
   教 Coding Agent 严格走完标准研发流：先澄清需求写设计文档，再建项目，遵循代码保护规则与模型选型。
2. **`google-agents-cli-scaffold`**（脚手架专家）
   负责初始化新项目（`create`）、升级模板（`upgrade`），甚至通过 **`enhance`** 给**已有的老 Agent 项目**一键补齐部署与 CI/CD 能力。
3. **`google-agents-cli-adk-code`**（ADK 编码专家）
   涵盖 Python、Go（以及实验性的 Java、Kotlin、TypeScript）的 ADK 正统写法：Tools、Callbacks、State、子智能体、图工作流、MCP 接入、Live 实时语音与官方代码配方库。
4. **`google-agents-cli-eval`**（评测工程师）
   指导编写评测用例、配置 **LLM-as-a-Judge** 指标与自适应评分标准（Adaptive Rubrics），跑对比测试，甚至基于失败案例自动迭代优化指令。
5. **`google-agents-cli-deploy`**（运维部署专家）
   一键打通 **Agent Runtime、Cloud Run、GKE** 部署目标，自动生成 Terraform 基础设施、配置 CI/CD、IAM 权限与密钥管理。
6. **`google-agents-cli-publish`**（企业发布）
   负责将上线后的 Agent 注册到 Gemini Enterprise 与 Agent Registry 中。
7. **`google-agents-cli-observability`**（可观测性专家）
   配置调用链追踪、日志、Token 与成本监控，支持对接 Google Cloud Trace 以及 **Phoenix、MLflow、Arize、Weave、AgentOps** 等 OpenTelemetry 生态工具。

> 💡 **架构师延伸洞察**：我们在前几篇反复提到“不要把海量文档一股脑全塞进 Prompt”。`agents-cli` 的 7 大技能包正是 **渐进式披露（Progressive Disclosure）** 的绝佳教科书案例——平时只暴露轻量触发描述，只有当你要写评测或做部署时，Coding Agent 才动态加载对应 Skill 的详细规约！

---

### 三、 5 分钟端到端实战：真正只需手敲“一条安装命令”

#### 1. 环境前提
本地准备好 **Python 3.11+**、**`uv`**、**Node.js**（用于安装 Skills），以及任意一款支持 Skills 的 Coding Agent（如 Antigravity、Claude Code、Codex 等）。

本地开发、调试、跑评测**不需要 Google Cloud 账号**，一个免费申请的 Google AI Studio Gemini API Key 就能跑通全流程；只有最后真要部署上云时才需要 GCP 与 Terraform。

#### 2. 安装（你唯一需要手动执行的 CLI 命令）
```bash
uvx google-agents-cli setup
```
这条命令会自动安装 `agents-cli` 工具本体、ADK Python 依赖，并把上述 **7 个 Skills 自动注入到你电脑上已安装的 Coding Agent 中**。如果你只想先装技能包体验，也可以直接跑 `npx skills add google/agents-cli`。

#### 3. 打开你的 Coding Agent，用自然语言“指挥造车”
打开 Claude Code / Codex / Antigravity，直接对它说：

> "Use agents-cli to build an ADK agent that reviews corporate travel requests, checks budget limits, and blocks business-class bookings."

接下来你会看到极其丝滑的一幕：
1. **先设计、再写码**：它会自动激活 `workflow` 和 `scaffold` 技能，先向你澄清几个关键问题（工具清单、预期输入输出、评判成功的标准），然后生成一份结构化的 **`DESIGN_SPEC.md`**。
2. **自动搭工程与写代码**：它替你执行 `agents-cli create` 和 `agents-cli install` 初始化规范目录，再激活 `adk-code` 技能写出干净的 `app/agent.py`、工具函数与安全回调。
3. **本地热重载调试**：填入 `.env` 中的 `GEMINI_API_KEY` 后，让它执行 `agents-cli playground` —— 自动拉起我们第 4 篇逛过的 **ADK Web UI**（Python 项目原生支持热重载）。
4. **同一个会话里直接评测 & 上线**：测试满意后，继续在对话框里发两句话即可完成闭环：
   * *"Write evals for this agent and run them."*（自动写评测集并执行 `agents-cli eval run`）
   * *"Deploy this to Cloud Run."*（自动执行 `agents-cli scaffold enhance --deployment-target cloud_run` 并完成 `agents-cli deploy`）

---

### 四、 三个值得关注的进阶亮点（附 Windows 实测避坑）

#### 1. 老项目也能直接用，不绑定 Coding Agent
*   如果你已经按照我们第 4 篇手动写好了 `corp_trip_copilot`，不需要推倒重来——运行 **`agents-cli scaffold enhance`** 就能给老项目无痛加上部署和 CI/CD 能力。
*   如果你习惯纯终端手动掌控一切，也可以不用任何 Coding Agent，直接在终端里手敲 `agents-cli create / playground / eval / deploy`。

#### 2. 不止于 ADK：开放的扩展体系（Extensions）
现实中的研发团队往往不止用一套框架。`agents-cli` 引入了官方扩展目录（`google/agents-cli-extensions`），除了内置 ADK 多语言模板外，还提供了一等公民支持的 **LangChain / LangGraph** 与 **Claude Agent SDK** 模板——团队可以用同一套命令面统一管评测、监控和部署，无需为每个框架维护几套割裂的流水线。

#### 3. 抢先尝鲜：`Agents CLI 2.0 alpha` 的 Agent Command Center
官方已经放出了 2.0 alpha 预览版，推出了全新的 **Agent Command Center（ACC）**——一个可视化统一管理本地与云端已部署 Agent 的控制台，可以直接在里面扫描本地项目、查看健康状态、阶段与延迟指标。

不想影响现有 1.x 环境的话，可以直接用 `uvx` 临时免安装体验：

```bash
# macOS / Linux 可直接运行：
uvx 'google-agents-cli>=2.0.0a0' ui
```

> ⚠️ **Windows 实测避坑小贴士（亲测踩过！）**：
> 1. 目前 `v2.0.0a2` 仍处于 alpha 预览期，在 Windows PowerShell 下直接跑 `ui` 子命令时，受系统代理探活或后台守护进程兼容性影响，**很容易误报 `Error: A process that is not an ACC hub holds port 8090`**（哪怕 8090 端口实际完全空闲）。
> 2. 此时如果按报错提示直接敲 `agents-cli hub serve --port-fallback`，又会误调到本机原本安装的旧版 `v1.x` 导致找不到 `hub` 命令！
> 3. **正确的一步到位姿势**：直接用 `uvx` 指定 2.0 版本在前台启动即可稳稳跑通：
> ```powershell
> uvx 'google-agents-cli>=2.0.0a0' hub serve --port-fallback
> ```
> 启动后浏览器打开 `http://localhost:8090/`，就能看到它自动发现了你本地的 `corp_trip_copilot` 项目！

![Agent Command Center 浏览器实机截图](./images/run-agentcli-snapshot.png)

---

### 五、 总结：为什么“先懂 Mini-ADK，再用 `agents-cli`”才是降维打击？

看到这里，可能有同学会问：“既然 `agents-cli` 一句话就能让 AI 帮我生成代码、写评测、发上线，那我们前面 4 篇辛辛苦苦看源码、手写 300 行 `Mini-ADK` 还有意义吗？”

**不仅有意义，而且这正是区分“AI 提示词操作员”和“真正 Agent 架构师”的核心壁垒！**

*   **没有底层认知直接用 `agents-cli`**：AI 给你生成了 `Workflow`、`ToolContext`、`state_delta` 和 20 条 Eval 评测，一旦线上报了个并发状态覆盖 Bug，或者安全护栏莫名短路，你连从哪里下断点都不知道。
*   **吃透前 4 篇内核再用 `agents-cli`**：AI 帮你把 90% 的脚手架、模板代码和 Terraform 脏活累活 10 分钟干完；而你站在架构师视角**审阅 `DESIGN_SPEC.md`、把关安全护栏与 State 作用域、设计高质量的轨迹回归用例**——效率直接拉满 10 倍，同时心里稳得一批！
*   **一条额外的生产工程规范**：Agent Skills 不是普通文档，而是会被你的 Coding Agent 直接执行的代码/命令指令。团队在生产使用时，建议像管理代码依赖一样对待 Skills——定期通过 `agents-cli update` 有计划地升级和 Review，别在黑盒里盲目放权。

---

🔗 **相关开源仓库**：
*   Google 官方 `agents-cli`：`https://github.com/google/agents-cli`
*   本系列配套 `Mini-ADK` 源码：`https://github.com/daliao/mini-adk-tutorial`

如果你把 `agents-cli` 接入自己的 Claude Code 或 Codex 跑通了第一个 ADK 项目，欢迎在评论区分享你的实战体验！觉得整个系列有收获，别忘了 **点赞 / 在看 / 收藏合集**~

---
