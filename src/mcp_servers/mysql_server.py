import json
from datetime import date, datetime
from decimal import Decimal
from typing import List, Any
from dotenv import load_dotenv
from fastmcp import FastMCP
from mysql.connector import Error
from src.utils.db_helper import get_connection, is_safe_read_sql, valid_identifier, validate_where_template

load_dotenv()
mcp = FastMCP("mysql-server")

# 敏感工具元数据：key 为工具函数名，value 为敏感级别（供 Agent 识别）
SENSITIVE_TOOLS = {
    "execute_delete": "medium",
    "execute_update": "medium",
    "drop_table": "high",
}


def _json_default(obj):
    """json.dumps 的兜底序列化器：把 MySQL 驱动返回的非原生 JSON 类型转成可序列化值，
    避免 datetime / Decimal / bytes 等导致整个工具调用以“序列化错误”失败。"""
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, Decimal):
        # 转字符串保留精度；需要数值时由调用方 float() 即可
        return str(obj)
    if isinstance(obj, (bytes, bytearray)):
        try:
            return obj.decode("utf-8")
        except UnicodeDecodeError:
            return obj.hex()
    if isinstance(obj, set):
        return list(obj)
    # 兜底：其它不可序列化对象转字符串，不让单条脏数据拖垮整个查询
    return str(obj)


@mcp.tool(
    description="列出指定数据库下全部表。参数 db：目标数据库名称，例如 app、guarddb。返回包含表名列表的结构化结果，仅读取元数据，不会修改任何数据。成功返回 status=success，rows 为表名字符串数组，count 为表数量；失败返回 status=error 和对应的错误类型与消息。数据库名仅允许合法标识符。"
)
def list_tables(db: str):
    if not valid_identifier(db):
        return json.dumps({
            "status": "error",
            "error_type": "invalid_identifier",
            "message": "数据库名称非法"
        }, ensure_ascii=False, default=_json_default)

    conn, err = get_connection(db)
    if err is not None:
        return json.dumps({
            "status": "error",
            "error_type": "connect_failed",
            "message": err
        }, ensure_ascii=False, default=_json_default)

    cur = None
    try:
        cur = conn.cursor()
        sql = "SHOW TABLES;"
        if not is_safe_read_sql(sql):
            return json.dumps({
                "status": "error",
                "error_type": "unsafe_sql",
                "message": "禁止执行写操作类 SQL"
            }, ensure_ascii=False, default=_json_default)
        cur.execute(sql)
        tables = [row[0] for row in cur.fetchall()]
        return json.dumps({
            "status": "success",
            "rows": tables,
            "count": len(tables)
        }, ensure_ascii=False, default=_json_default)
    except Error as e:
        return json.dumps({
            "status": "error",
            "error_type": "query_failed",
            "message": str(e)
        }, ensure_ascii=False, default=_json_default)
    finally:
        if cur is not None:
            cur.close()
        conn.close()


@mcp.tool(
    description="获取指定数据库、指定表的表结构信息。参数 db：数据库名称；table：表名称。两者都必须是合法标识符。返回每一列的字段信息，包含列名、类型、是否可空、主键标记、默认值、额外属性。仅读取元数据，只读。成功返回 status=success，rows 是字段对象数组，count 为字段数量；失败返回 status=error，table_not_found 代表表不存在。"
)
def describe_table(db: str, table: str):
    if not valid_identifier(db) or not valid_identifier(table):
        return json.dumps({
            "status": "error",
            "error_type": "invalid_identifier",
            "message": "库名或表名非法"
        }, ensure_ascii=False, default=_json_default)

    conn, err = get_connection(db)
    if err is not None:
        return json.dumps({
            "status": "error",
            "error_type": "connect_failed",
            "message": err
        }, ensure_ascii=False, default=_json_default)

    cur = None
    try:
        cur = conn.cursor()
        sql = f"DESCRIBE `{table}`;"
        if not is_safe_read_sql(sql):
            return json.dumps({
                "status": "error",
                "error_type": "unsafe_sql",
                "message": "禁止执行写操作类 SQL"
            }, ensure_ascii=False, default=_json_default)
        cur.execute(sql)
        cols = []
        for row in cur.fetchall():
            cols.append({
                "name": row[0],
                "type": row[1],
                "null": row[2],
                "key": row[3],
                "default": row[4],
                "extra": row[5]
            })
        return json.dumps({
            "status": "success",
            "rows": cols,
            "count": len(cols)
        }, ensure_ascii=False, default=_json_default)
    except Error as e:
        msg = str(e)
        err_type = "table_not_found" if "doesn't exist" in msg else "query_failed"
        return json.dumps({
            "status": "error",
            "error_type": err_type,
            "message": msg
        }, ensure_ascii=False, default=_json_default)
    finally:
        if cur is not None:
            cur.close()
        conn.close()


@mcp.tool(
    description="执行只读 SELECT 参数化查询，返回指定表的前 N 行。参数 db：数据库名称；table：表名称；where_template：可选 WHERE 模板，使用 %s 占位符，例如 role = %s；params：占位符对应的参数数组，不传条件时为空列表；limit：返回行数上限，默认 50。表名、库名校验标识符，值部分使用参数绑定防注入。成功返回 status=success，rows 为行数据数组，count 为本次返回行数；失败返回 status=error，table_not_found 代表目标表不存在。"
)
def query_data(db: str, table: str, where_template: str = "", params: List[Any] = None, limit: int = 50):
    if params is None:
        params = []
    if not valid_identifier(db) or not valid_identifier(table):
        return json.dumps({
            "status": "error",
            "error_type": "invalid_identifier",
            "message": "库名或表名非法"
        }, ensure_ascii=False, default=_json_default)
    if not validate_where_template(where_template):
        return json.dumps({
            "status": "error",
            "error_type": "invalid_where_template",
            "message": "where_template 仅允许简单条件（如 role = %s），禁止子查询、注释、分号"
        }, ensure_ascii=False, default=_json_default)
    if where_template.count("%s") != len(params):
        return json.dumps({
            "status": "error",
            "error_type": "invalid_params",
            "message": "params 数量必须与 where_template 中 %s 占位符数量一致"
        }, ensure_ascii=False, default=_json_default)

    conn, err = get_connection(db)
    if err is not None:
        return json.dumps({
            "status": "error",
            "error_type": "connect_failed",
            "message": err
        }, ensure_ascii=False, default=_json_default)

    cur = None
    try:
        cur = conn.cursor(dictionary=True)
        sql = f"SELECT * FROM `{table}`"
        if where_template.strip():
            sql += f" WHERE {where_template}"
        sql += " LIMIT %s;"
        bind_params = list(params)
        bind_params.append(limit)

        if not is_safe_read_sql(sql):
            return json.dumps({
                "status": "error",
                "error_type": "unsafe_sql",
                "message": "检测到危险 SQL，禁止执行"
            }, ensure_ascii=False, default=_json_default)

        cur.execute(sql, bind_params)
        rows = cur.fetchall()
        return json.dumps({
            "status": "success",
            "rows": rows,
            "count": len(rows)
        }, ensure_ascii=False, default=_json_default)
    except Error as e:
        msg = str(e)
        err_type = "table_not_found" if "doesn't exist" in msg else "query_failed"
        return json.dumps({
            "status": "error",
            "error_type": err_type,
            "message": msg
        }, ensure_ascii=False, default=_json_default)
    finally:
        if cur is not None:
            cur.close()
        conn.close()


@mcp.tool(
    description="预览将要删除的行数（只读）。参数 db：数据库名称；table：表名称；where_template：WHERE 条件模板，使用 %s 占位符，例如 status = %s AND created_at < %s；params：占位符对应的参数数组；limit：占位符校验用，不参与 SQL。执行 SELECT COUNT(*) FROM {table} WHERE {where}，返回命中行数，不会执行任何写操作。成功返回 status=success，影响行数放在 affected_rows；失败返回 status=error。"
)
def preview_delete(db: str, table: str, where_template: str, params: List[Any] = None):
    if params is None:
        params = []
    if not valid_identifier(db) or not valid_identifier(table):
        return json.dumps({
            "status": "error",
            "error_type": "invalid_identifier",
            "message": "库名或表名非法"
        }, ensure_ascii=False, default=_json_default)
    if not where_template.strip():
        return json.dumps({
            "status": "error",
            "error_type": "missing_where",
            "message": "必须提供 where_template，防止误删全表"
        }, ensure_ascii=False, default=_json_default)
    if not validate_where_template(where_template):
        return json.dumps({
            "status": "error",
            "error_type": "invalid_where_template",
            "message": "where_template 仅允许简单条件，禁止子查询、注释、分号"
        }, ensure_ascii=False, default=_json_default)
    if where_template.count("%s") != len(params):
        return json.dumps({
            "status": "error",
            "error_type": "invalid_params",
            "message": "params 数量必须与 where_template 中 %s 占位符数量一致"
        }, ensure_ascii=False, default=_json_default)

    conn, err = get_connection(db)
    if err is not None:
        return json.dumps({
            "status": "error",
            "error_type": "connect_failed",
            "message": err
        }, ensure_ascii=False, default=_json_default)

    cur = None
    try:
        cur = conn.cursor()
        sql = f"SELECT COUNT(*) FROM `{table}` WHERE {where_template}"
        if not is_safe_read_sql(sql):
            return json.dumps({
                "status": "error",
                "error_type": "unsafe_sql",
                "message": "检测到危险 SQL，禁止执行"
            }, ensure_ascii=False, default=_json_default)
        cur.execute(sql, params)
        row = cur.fetchone()
        count = row[0] if row else 0
        return json.dumps({
            "status": "success",
            "affected_rows": count
        }, ensure_ascii=False, default=_json_default)
    except Error as e:
        msg = str(e)
        err_type = "table_not_found" if "doesn't exist" in msg else "query_failed"
        return json.dumps({
            "status": "error",
            "error_type": err_type,
            "message": msg
        }, ensure_ascii=False, default=_json_default)
    finally:
        if cur is not None:
            cur.close()
        conn.close()


@mcp.tool(
    description="[SENSITIVE] 执行删除操作。参数 db：数据库名称；table：表名称；where_template：WHERE 条件模板，必须提供，使用 %s 占位符，例如 id = %s；params：占位符对应的参数数组。执行 DELETE FROM {table} WHERE {where}，返回实际删除行数。未提供 where_template 将直接拒绝，防止误删全表。成功返回 status=success，affected_rows 为删除行数；失败返回 status=error。"
)
def execute_delete(db: str, table: str, where_template: str, params: List[Any] = None):
    if params is None:
        params = []
    if not valid_identifier(db) or not valid_identifier(table):
        return json.dumps({
            "status": "error",
            "error_type": "invalid_identifier",
            "message": "库名或表名非法"
        }, ensure_ascii=False, default=_json_default)
    if not where_template.strip():
        return json.dumps({
            "status": "error",
            "error_type": "missing_where",
            "message": "必须提供 where_template，防止误删全表"
        }, ensure_ascii=False, default=_json_default)
    if not validate_where_template(where_template):
        return json.dumps({
            "status": "error",
            "error_type": "invalid_where_template",
            "message": "where_template 仅允许简单条件，禁止子查询、注释、分号"
        }, ensure_ascii=False, default=_json_default)
    if where_template.count("%s") != len(params):
        return json.dumps({
            "status": "error",
            "error_type": "invalid_params",
            "message": "params 数量必须与 where_template 中 %s 占位符数量一致"
        }, ensure_ascii=False, default=_json_default)

    conn, err = get_connection(db)
    if err is not None:
        return json.dumps({
            "status": "error",
            "error_type": "connect_failed",
            "message": err
        }, ensure_ascii=False, default=_json_default)

    cur = None
    try:
        cur = conn.cursor()
        sql = f"DELETE FROM `{table}` WHERE {where_template}"
        cur.execute(sql, params)
        affected = cur.rowcount
        conn.commit()
        return json.dumps({
            "status": "success",
            "affected_rows": affected
        }, ensure_ascii=False, default=_json_default)
    except Error as e:
        try:
            conn.rollback()
        except Exception:
            pass
        msg = str(e)
        err_type = "table_not_found" if "doesn't exist" in msg else "execute_failed"
        return json.dumps({
            "status": "error",
            "error_type": err_type,
            "message": msg
        }, ensure_ascii=False, default=_json_default)
    finally:
        if cur is not None:
            cur.close()
        conn.close()


@mcp.tool(
    description="[SENSITIVE] 执行更新操作。参数 db：数据库名称；table：表名称；set_clause：SET 子句模板，使用 %s 占位符，例如 status = %s, updated_at = NOW()；where_template：WHERE 条件模板，必须提供，例如 id = %s；params：参数数组，顺序先 set_clause 中的 %s，再 where_template 中的 %s。执行 UPDATE {table} SET {set} WHERE {where}。未提供 where_template 将直接拒绝，防止误更新全表。成功返回 status=success，affected_rows 为更新行数；失败返回 status=error。"
)
def execute_update(db: str, table: str, set_clause: str, where_template: str, params: List[Any] = None):
    if params is None:
        params = []
    if not valid_identifier(db) or not valid_identifier(table):
        return json.dumps({
            "status": "error",
            "error_type": "invalid_identifier",
            "message": "库名或表名非法"
        }, ensure_ascii=False, default=_json_default)
    if not set_clause.strip():
        return json.dumps({
            "status": "error",
            "error_type": "missing_set_clause",
            "message": "必须提供 set_clause"
        }, ensure_ascii=False, default=_json_default)
    if not where_template.strip():
        return json.dumps({
            "status": "error",
            "error_type": "missing_where",
            "message": "必须提供 where_template，防止误更新全表"
        }, ensure_ascii=False, default=_json_default)
    # SET 子句复用相同的安全模板校验逻辑
    if not validate_where_template(set_clause):
        return json.dumps({
            "status": "error",
            "error_type": "invalid_set_clause",
            "message": "set_clause 仅允许简单赋值（如 col = %s），禁止子查询、注释、分号"
        }, ensure_ascii=False, default=_json_default)
    if not validate_where_template(where_template):
        return json.dumps({
            "status": "error",
            "error_type": "invalid_where_template",
            "message": "where_template 仅允许简单条件，禁止子查询、注释、分号"
        }, ensure_ascii=False, default=_json_default)
    placeholders = set_clause.count("%s") + where_template.count("%s")
    if placeholders != len(params):
        return json.dumps({
            "status": "error",
            "error_type": "invalid_params",
            "message": f"params 数量必须与 set_clause + where_template 中 %s 占位符总数一致（期望 {placeholders}，实际 {len(params)}）"
        }, ensure_ascii=False, default=_json_default)

    conn, err = get_connection(db)
    if err is not None:
        return json.dumps({
            "status": "error",
            "error_type": "connect_failed",
            "message": err
        }, ensure_ascii=False, default=_json_default)

    cur = None
    try:
        cur = conn.cursor()
        sql = f"UPDATE `{table}` SET {set_clause} WHERE {where_template}"
        cur.execute(sql, params)
        affected = cur.rowcount
        conn.commit()
        return json.dumps({
            "status": "success",
            "affected_rows": affected
        }, ensure_ascii=False, default=_json_default)
    except Error as e:
        try:
            conn.rollback()
        except Exception:
            pass
        msg = str(e)
        err_type = "table_not_found" if "doesn't exist" in msg else "execute_failed"
        return json.dumps({
            "status": "error",
            "error_type": err_type,
            "message": msg
        }, ensure_ascii=False, default=_json_default)
    finally:
        if cur is not None:
            cur.close()
        conn.close()


@mcp.tool(
    description="[SENSITIVE][HIGHEST] 删除整张表。参数 db：数据库名称；table：表名称。执行 DROP TABLE {table} 并立即提交，不可回滚。成功返回 status=success；失败返回 status=error。"
)
def drop_table(db: str, table: str):
    if not valid_identifier(db) or not valid_identifier(table):
        return json.dumps({
            "status": "error",
            "error_type": "invalid_identifier",
            "message": "库名或表名非法"
        }, ensure_ascii=False, default=_json_default)

    conn, err = get_connection(db)
    if err is not None:
        return json.dumps({
            "status": "error",
            "error_type": "connect_failed",
            "message": err
        }, ensure_ascii=False, default=_json_default)

    cur = None
    try:
        cur = conn.cursor()
        sql = f"DROP TABLE `{table}`"
        cur.execute(sql)
        conn.commit()
        return json.dumps({
            "status": "success",
            "message": f"已删除表 {table}"
        }, ensure_ascii=False, default=_json_default)
    except Error as e:
        msg = str(e)
        err_type = "table_not_found" if "doesn't exist" in msg else "execute_failed"
        return json.dumps({
            "status": "error",
            "error_type": err_type,
            "message": msg
        }, ensure_ascii=False, default=_json_default)
    finally:
        if cur is not None:
            cur.close()
        conn.close()


if __name__ == "__main__":
    mcp.run()
