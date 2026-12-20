# GuardDB Agent 🛡️

> 具备纵深安全护栏的数据库自然语言操作智能体（基于 LangGraph + MCP + MySQL）

## 📌 项目简介

GuardDB Agent 是一个面向**高危数据库运维场景**的自主 Agent 项目。

它允许用户通过自然语言查询和修改 MySQL 数据库，但在面对 `DELETE`、`UPDATE`、`DROP TABLE` 等高危写操作时，系统不会盲目信任大模型的输出，而是强制执行**确定性规则熔断 → 幂等指纹校验 → Human-in-the-Loop（人工审批中断）**三层安全防线，确保 Agent 的自主性始终处于可控边界内。

> **定位说明**：日常单次 SQL 操作命令行足够高效，本项目并非替代命令行工具，而是以“可验证、可回滚”的 MySQL 沙盒为载体，验证**生产级高危操作 Agent 必须解决的工程护栏模式**（审批中断、断点恢复、幂等防重、Prompt Injection 防御）。该架构可平滑迁移至运维重启、财务审批等高危场景。

---

## 系统架构
用户指令
  → LangGraph Agent Node
    → Tools Node 安检
      → 1. 规则熔断 (check_tool_call)
        → 命中危险规则 → 拦截并返回
        → 通过 ↓
      → 2. 幂等校验 (MD5 指纹)
        → 已执行 → 跳过
        → 新操作 ↓
      → 3. 敏感工具审批
        → 高危操作 → interrupt 中断 → resume 恢复
        → 普通只读 ↓
      → 调用 MySQL
        → 返回结果

## 环境准备
Python 3.11+

本地 MySQL 8.0+（或 Docker 启动）

大模型 API Key（支持 OpenAI 兼容协议，如 DeepSeek / 通义千问 / GLM）