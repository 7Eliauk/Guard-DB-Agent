# GuardDB Agent 🛡️

> 具备纵深安全护栏的数据库自然语言操作智能体（基于 LangGraph + MCP + MySQL）

## 📌 项目简介

GuardDB Agent 是一个面向**高危数据库运维场景**的自主 Agent 项目。

它允许用户通过自然语言查询和修改 MySQL 数据库，但在面对 `DELETE`、`UPDATE`、`DROP TABLE` 等高危写操作时，系统不会盲目信任大模型的输出，而是强制执行**确定性规则熔断 → 幂等指纹校验 → Human-in-the-Loop（人工审批中断）**三层安全防线，确保 Agent 的自主性始终处于可控边界内。

> **定位说明**：日常单次 SQL 操作命令行足够高效，本项目并非替代命令行工具，而是以“可验证、可回滚”的 MySQL 沙盒为载体，验证**生产级高危操作 Agent 必须解决的工程护栏模式**（审批中断、断点恢复、幂等防重、Prompt Injection 防御）。该架构可平滑迁移至运维重启、财务审批等高危场景。

---

## 🧠 系统架构

```mermaid
flowchart TD
    U[用户自然语言指令] --> A[LangGraph Agent Node]
    A -->|只读工具 / 写工具 / 高危工具| T[Tools Node 安检流水线]
    
    subgraph 纵深安全防线
        T --> S1{1. 规则熔断层<br/>check_tool_call}
        S1 -->|命中危险规则<br/>空WHERE / 1=1 / DROP核心表| B[直接拦截并返回 ToolMessage]
        S1 -->|通过| S2{2. 幂等校验层<br/>MD5 操作指纹}
        S2 -->|指纹已存在于<br/>executed_fingerprints| D[幂等跳过，不重复执行]
        S2 -->|新操作| S3{3. 敏感工具审批<br/>SENSITIVE_TOOLS}
    end

    S3 -->|高危操作| I[interrupt 中断<br/>生成审批卡片 + 预览影响行数]
    I -->|等待人工 y/n| R[Command resume 断点恢复]
    R -->|拒绝| J[记录 rejected_ids，返回已拒绝]
    R -->|批准| E
    S3 -->|普通只读| E[通过 stdio 调用 MCP Server]
    E --> M[(MySQL 数据库)]
    M --> A

环境准备
Python 3.11+

本地 MySQL 8.0+（或 Docker 启动）

大模型 API Key（支持 OpenAI 兼容协议，如 DeepSeek / 通义千问 / GLM）