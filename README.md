# 🚀 Mini-ADK Tutorial：从零吃透 Google ADK 底层架构

> 正在学习 Agent 开发，研究了 Google ADK（Agent Development Kit），结合 AI 亲手复刻了一套零依赖精简版 **Mini-ADK**，并对照官方 **ADK 2.0** 完成企业级实战。

本项目是《从零吃透 Google ADK：源码拆解与手写 Mini-ADK 实战》系列教程的官方配套代码仓库。**所有核心内核代码均仅使用 Python 标准库（零第三方依赖、无需 API Key）即可直接运行**，帮助你跳过繁杂的 API 封装，直击现代企业级 Agent 框架的底层灵魂。

---

## 📂 仓库目录结构

```text
mini-adk-tutorial/
├── mini_adk.py                # [第2篇] 300行纯Python内核：Event/Runner/4级State/Schema提取/安全护栏
├── mini_adk_v2.py             # [第3篇] ADK 2.0 风格确定性图工作流：Fan-out/Fan-in + HITL 断点挂起恢复
├── mcp_adapter.py             # [第3篇] 55行零侵入接入标准 MCP (Model Context Protocol) 生态
├── mini_adk_v3_ops.py         # [第4篇] 生产工程闭环：无侵入调用链 Tracing + 自动化轨迹评测 Evaluation
└── corp_trip_copilot/         # [第4篇] 官方 Google ADK 2.0 真机实战项目（支持 adk web 可视化调试）
    ├── __init__.py
    ├── .env.example
    └── agent.py
```    

--- 
    
## ⚡ 30 秒快速体验（零依赖、无需 API Key）

环境要求：**Python 3.10+**

```bash
git clone https://github.com/daliao/mini-adk-tutorial.git
cd mini-adk-tutorial

# 1. 运行核心 ReAct 引擎 + 4级作用域 State + 删库安全护栏演示
python mini_adk.py

# 2. 运行确定性图工作流 + 并发扇出/扇入 + HITL 人工审批断点挂起与唤醒
python mini_adk_v2.py

# 3. 运行无侵入 Tracing 瀑布图 + 自动化轨迹/状态回归评测（CI 门禁演示）
python mini_adk_v3_ops.py
```

---

## 🔌 进阶：连接真实生态（可选）

### 1. 接入标准 MCP Server

```bash
pip install mcp
# 参考 mcp_adapter.py 中的 McpToolset 用法，通过 tool_filter 白名单安全挂载外部工具
```

### 2. 运行官方 Google ADK 2.0 实战项目（带可视化 Web 调试器）

```bash
pip install "google-adk[eval]"
cp corp_trip_copilot/.env.example corp_trip_copilot/.env
# 在 .env 中填入你的 GOOGLE_API_KEY（或安装 litellm 接入 OpenAI/DeepSeek）

# 在仓库根目录启动官方可视化调试界面
adk web --port 8000
```

打开浏览器访问 `http://localhost:8000`，选择 `corp_trip_copilot` 即可观察官方的 Events、State、Trace 与 Eval 面板。

---

## 📚 配套连载文章目录

- **第 1 篇**：[学 Agent 别只背 API！一文拆透 Google ADK 底层架构与源码地图](/article/学%20Agent%20别只背%20API！一文拆透%20Google%20ADK%20底层架构与源码地图.md)
- **第 2 篇**：[我用 300 行纯 Python 复刻了 Google ADK 内核！](/article/我用%20300%20行纯%20Python%20复刻了%20Google%20ADK%20内核.md)
- **第 3 篇**：[为什么你的 Agent 上不了生产？手写图工作流 + HITL 断点 + MCP 接入全解](/article/为什么你的%20Agent%20上不了生产？手写图工作流%20+%20HITL%20断点%20+%20MCP%20接入全解.md)
- **第 4 篇**：[Agent 上线前的两件保命装备：追踪 + 评测，附 Google ADK 2.0 完整实战与 5 大暗坑](/article/Agent%20上线前的两件保命装备：追踪%20+%20评测，附%20Google%20ADK%202.0%20完整实战与%205%20大暗坑.md)
- **第 5 篇 (番外篇)**：[用 Agent 自动造 Agent！Google 开源 agents-cli 实战：给 Claude Code / Codex 装上 ADK 专家技能](/article/Google%20开源%20agents-cli%20实战.md)
- **第 6 篇 (番外篇)**：[学完 Google ADK 2.0 再看 LangChain 全家桶](/article/学完%20Google%20ADK%202.0%20再看%20LangChain%20全家桶.md)
- **第 7 篇 (番外篇)**：[拆透 Harness Engineering](/article/拆透%20Harness%20Engineering.md)

--- 

## 🤝 参与贡献与交流

如果你在学习过程中实现了文末的课后练手题（如 `LoopAgent`、并发工具调用、`BaseTool` 抽象重构），非常欢迎提交 PR 或在 Issue 中交流！

如果这份笔记对你有帮助，欢迎点个 ⭐ **Star** 支持一下~


--- 

声明：本项目为个人学习 Google ADK 的开源教学笔记与精简复刻实现，非 Google 官方项目。
