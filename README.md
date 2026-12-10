复盘笔记
Day1:完成MCPServer相关代码
（1）在mysql中创建测试guarddb库，表users,notes,orders
（2）定义工具：list_tables(db)：列出 app 库的所有表
describe_table(db, table)：返回表结构（列名、类型）
query_data(db, table, where, limit)：条件查询，默认 limit 50
（3）验证MCP Server是否正常工作（mcp inspector）
遇到的问题：测试MCP联通时失败；同时激活了两个环境变量；Error未导入报错；is_safe_read_sql子串匹配问题；
Day2:完成mcp server中的写操作的工具补充；搭建langgraph Agent骨架
理解langgraph和ReAct，思考行动观察+节点和边
Day3:(1)加入checkpoint状态快照 （`InMemorySaver` 存在进程内存里，进程退出即丢失。如果要跨进程/重启保留，换成 SQLite 版本），加入参数thread_id，默认值为default，用于区分不同会话的状态快照,改善消息注入问题，存在thread时不再加系统提示
（2）加入敏感词前置拦截：模型想直接调用敏感工具时，不交给 tools 节点执行，把拦截说明写回回答，并要求先向用户确认，获得明确确认后再继续
（3）实现interrupt核心逻辑并编写用户判断交互逻辑。
用户第一次发问题->approved=None->新建/续上消息；碰到敏感操作->interrupt->返回用户确认->审批卡片->继续执行； 用户审批（传approved值）->approved有值->走else;恢复之后图继续执行也可能再次中断再跑中断流程或者无中断直接返回结果。中断必须从发生在任何副作用之前，agent.py中的164-189行先筛敏感调用interrupt，后面才遍历执行其他节点
Day4:(1)实现确定性规则，新增文件guardrails.py,做物理熔断：空条件删除/更新，高危操作，生产库操作（2）设计并实现幂等性防重，记录已执行的写操作指纹，重复则跳过，无指纹则生成并在执行后记录
Day5:（1）补全错误结构化处理传给大模型去纠错（2）加上执行日志
（3）增加web界面，展示审批卡片，用户可点击审批/拒绝按钮
问题：报错"EventLoop is closed",解决：在agent.py中Agent类内部维护了一个常驻的EventLoop，保证审批中断后eventloop不关闭，resume时继续存在eventloop
