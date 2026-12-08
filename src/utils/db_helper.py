import os
import re
from dotenv import load_dotenv
import mysql.connector
from mysql.connector import Error

load_dotenv()

# 只允许的只读语句前缀
READ_PREFIXES = {"select", "show", "describe", "desc", "explain"}

# 写操作关键字（按词边界匹配，避免表名/列名包含子串时误报，例如 user_updates）
DANGER_KEYWORDS = {"insert", "update", "delete", "drop", "alter", "create", "truncate", "rename", "replace"}
_DANGER_RE = re.compile(r"\b(" + "|".join(DANGER_KEYWORDS) + r")\b", re.IGNORECASE)

def get_connection(db_name: str):
    try:
        conn = mysql.connector.connect(
            host=os.getenv("MYSQL_HOST"),
            port=int(os.getenv("MYSQL_PORT", "3306")),
            user=os.getenv("MYSQL_USER"),
            password=os.getenv("MYSQL_PASSWORD"),
            database=db_name,
            connect_timeout=5,
            use_pure=True,  # C 扩展在当前环境会抛 RuntimeError 掩盖真实错误，改用纯 Python 实现
        )
        return conn, None
    except Error as e:
        return None, str(e)

def is_safe_read_sql(sql: str) -> bool:
    if not sql or not sql.strip():
        return False
    # 首词必须是只读语句
    first = sql.strip().lstrip("(").lower().split(None, 1)[0]
    if first not in READ_PREFIXES:
        return False
    # 整条语句不得出现写操作关键字（词边界匹配，防止子串误报）
    return _DANGER_RE.search(sql) is None

# 简易标识符白名单校验（库名、表名）
def valid_identifier(name: str) -> bool:
    # 只允许字母、数字、下划线，防止标识符注入
    return name.isidentifier()

# WHERE 模板校验：只允许简单条件（标识符 + 比较符 + %s，可用 AND/OR/NOT 组合），
# 阻止通过 where_template 注入子查询、联合、注释、分号等
_WHERE_FORBIDDEN_RE = re.compile(
    r"(;|--|#|/\*|\*/|\b(select|union|insert|update|delete|drop|alter|create|truncate|exec|call|grant)\b)",
    re.IGNORECASE,
)
_WHERE_ALLOWED_RE = re.compile(r"^[\w\s`.,()<>=!%+\-*/]+$")

def validate_where_template(template: str) -> bool:
    if not template.strip():
        return True
    if _WHERE_FORBIDDEN_RE.search(template):
        return False
    return _WHERE_ALLOWED_RE.match(template) is not None
