复盘笔记
Day1:完成MCPServer相关代码
（1）在mysql中创建测试guarddb库，表users,notes,orders
（2）定义工具：list_tables(db)：列出 app 库的所有表
describe_table(db, table)：返回表结构（列名、类型）
query_data(db, table, where, limit)：条件查询，默认 limit 50
（3）验证MCP Server是否正常工作（mcp inspector）
遇到的问题：测试MCP联通时失败；同时激活了两个环境变量；Error未导入报错；is_safe_read_sql子串匹配问题；