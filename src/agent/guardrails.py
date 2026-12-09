"""纯 Python 安全护栏：在工具真正执行前做物理熔断，不经过大模型。

规则：
1. 拦截空条件（含恒真条件）的删除 / 更新，防止全表误操作。
2. 拦截高危操作（drop_table，不可回滚）。
3. 拦截针对生产库的写操作，生产库名单由 PROTECTED_DATABASES 环境变量配置（逗号分隔）。

同时提供写操作指纹（sha256），供 Agent 做幂等防重。
"""
import hashlib
import json
import os

# 会改动数据的工具：只有这些工具参与幂等指纹记录
WRITE_TOOLS = frozenset({"execute_delete", "execute_update", "drop_table"})
# 与 mysql_server.SENSITIVE_TOOLS 中的 high 级别保持一致
HIGH_RISK_TOOLS = frozenset({"drop_table"})
# 必须带 WHERE 条件的工具
CONDITION_REQUIRED_TOOLS = frozenset({"execute_delete", "execute_update"})
# 未配置环境变量时的默认生产库名单
DEFAULT_PROTECTED_DATABASES = ("prod", "production")
# 视为「没有有效过滤条件」的恒真条件
TAUTOLOGY_CONDITIONS = frozenset({"1=1", "true", "1"})


def protected_databases() -> set[str]:
    """读取受保护（生产）库名单，统一转小写。"""
    raw = os.getenv("PROTECTED_DATABASES", ",".join(DEFAULT_PROTECTED_DATABASES))
    return {name.strip().lower() for name in raw.split(",") if name.strip()}


def check_tool_call(tool_name: str, args: dict) -> str | None:
    """在调用工具前做物理熔断。

    返回拦截原因字符串表示禁止执行；返回 None 表示放行。
    """
    # 1. 高危操作直接熔断，不依赖审批
    if tool_name in HIGH_RISK_TOOLS:
        return f"高危操作 {tool_name} 已被物理熔断，禁止执行（该操作不可回滚，请勿重试）"

    db = str(args.get("db") or args.get("database") or "").strip()

    # 2. 生产库禁止写操作
    if db and db.lower() in protected_databases() and tool_name in WRITE_TOOLS:
        return (
            f"目标库 {db} 属于生产库（PROTECTED_DATABASES），"
            f"禁止执行写操作 {tool_name}，请勿重试"
        )

    # 3. 删除 / 更新必须带有效 WHERE 条件
    if tool_name in CONDITION_REQUIRED_TOOLS:
        where = str(args.get("where_template") or "").strip()
        if not where:
            return f"{tool_name} 缺少 WHERE 条件，已被熔断（防止全表误删/误更新）"
        if where.replace(" ", "").lower() in TAUTOLOGY_CONDITIONS:
            return f"{tool_name} 的 WHERE 条件恒为真（{where}），已被熔断"

    # 4. 更新必须提供 SET 子句
    if tool_name == "execute_update" and not str(args.get("set_clause") or "").strip():
        return "execute_update 缺少 SET 子句，已被熔断"

    return None


def operation_fingerprint(tool_name: str, args: dict) -> str:
    """生成写操作的唯一指纹：工具名 + 参数（键排序）的 sha256。"""
    payload = json.dumps(
        {"tool": tool_name, "args": args},
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
