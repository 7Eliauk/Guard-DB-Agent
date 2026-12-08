"""最小 ReAct Agent 循环：LangGraph 编排「思考 → 调工具 → 观察 → 再思考」。

MCP Server 通过 stdio 子进程启动；其工具定义（JSON Schema）在运行时转换为
LangChain `bind_tools` 可识别的函数定义，工具调用则由 MCP 客户端真正执行。
"""
import asyncio
import os
import sys
from pathlib import Path
from typing import Any, Callable

from dotenv import load_dotenv
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.runnables.config import var_child_runnable_config
from langchain_openai import ChatOpenAI
from langgraph.graph import START, MessagesState, StateGraph
from langgraph.prebuilt import tools_condition
from langgraph.types import Command, interrupt
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from langgraph.checkpoint.sqlite import SqliteSaver
from src.agent.prompts import SYSTEM_PROMPT
from src.mcp_servers.mysql_server import SENSITIVE_TOOLS

PROJECT_ROOT = Path(__file__).resolve().parents[2]

#总的思路：1.启动对话（启动MCP Server)2.翻译图纸：mcp_tool_to_bindable将格式转换3.开始干活：node1 agent决定调工具还是给回答
#4.条件判断 conditional edge 5.执行干活 node2 tools 6.循环 拿到工具调用结果思考下一步是调用还是给结果（工具调用结果经过format_tool_result处理）
def mcp_tool_to_bindable(tool: Any) -> dict:
    """把 MCP 工具的 JSON Schema 转成 LangChain bind_tools 接受的函数定义。"""
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description or "",
            # FastMCP 生成的 inputSchema 即为标准 JSON Schema，可直接透传
            "parameters": getattr(tool, "input_schema", None)
            or getattr(tool, "inputSchema", None)
            or {"type": "object", "properties": {}},
        },
    }

#“剥洋葱”，把MCP返回的复杂的，带对象的包裹的返回结果拆成大模型能够理解的大白话
def format_tool_result(result: Any) -> str:
    """把 MCP CallToolResult 的内容合并成文本，供 ToolMessage 使用。"""
    parts = []
    for item in getattr(result, "content", []) or []:
        text = getattr(item, "text", None)
        parts.append(text if text is not None else str(item))
    content = "\n".join(parts) if parts else "(空结果)"
    is_error = getattr(result, "is_error", None) or getattr(result, "isError", False)
    if is_error:
        content = f"[工具执行出错] {content}"
    return content


def message_text(message: Any) -> str:
    """提取 AIMessage 的文本内容（content 可能是字符串或内容块列表）。"""
    content = message.content
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            block.get("text", "") if isinstance(block, dict) else str(block)
            for block in content
        )
    return str(content)


class Agent:
    """同步门面：每次 run 内部启动一次 MCP 会话并执行 LangGraph。"""

    def __init__(self, system_prompt: str = SYSTEM_PROMPT):
        load_dotenv()
        self.system_prompt = system_prompt
        self.llm = ChatOpenAI(
            model=os.getenv("LLM_MODEL", "gpt-4o-mini"),
            api_key=os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY"),
            base_url=os.getenv("LLM_BASE_URL") or None,
            temperature=0,
        )
        # stdio 方式启动本项目自带的 MySQL MCP Server
        self.server_params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "src.mcp_servers.mysql_server"],
            cwd=str(PROJECT_ROOT),
            env={**os.environ},
        )
        # 状态持久化：以 thread_id 为键保存每个会话的 messages，支持多轮记忆
        self.checkpointer = SqliteSaver("agent.db")
    #启动对话 审批卡片
    def start(self, user_query: str, thread_id: str = "default") -> dict:
        """执行一轮对话，返回 {"status": "done", "answer": ...}
        或 {"status": "interrupted", "card": 审批卡片}。"""
        return asyncio.run(self._invoke(user_query, thread_id))

    def resume(self, thread_id: str, approved: bool) -> dict:
        """按审批结果恢复被 interrupt 暂停的图，返回值同 start()。"""
        return asyncio.run(self._invoke(None, thread_id, approved=approved))

    def run(
        self,
        user_query: str,
        thread_id: str = "default",
        on_approval: Callable[[dict], bool] | None = None,
    ) -> str:
        """一步到位的入口：遇中断用 on_approval 决定是否恢复，不传回调则默认拒绝。"""
        result = self.start(user_query, thread_id)
        while result["status"] == "interrupted":
            approved = bool(on_approval(result["card"])) if on_approval else False
            result = self.resume(thread_id, approved)
        return result["answer"]

    #两层async with就是先建管道再建会话，用完再销毁
    async def _invoke(
        self, user_query: str | None, thread_id: str, approved: bool | None = None
    ) -> dict:
        async with stdio_client(self.server_params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()

                # MCP 工具定义 -> LangChain bind_tools 格式
                mcp_tools = (await session.list_tools()).tools
                llm_with_tools = self.llm.bind_tools(
                    [mcp_tool_to_bindable(tool) for tool in mcp_tools]
                )

                graph = self._build_graph(llm_with_tools, session)
                # checkpointer 通过 thread_id 区分会话，并自动读写历史消息
                config = {
                    "configurable": {"thread_id": thread_id},
                    "recursion_limit": 20,
                }
                if approved is None:
                    # 新一轮对话：首轮注入系统提示，后续续接该 thread 的历史消息
                    snapshot = await graph.aget_state(config)
                    new_messages = []
                    if not snapshot.values.get("messages"):
                        new_messages.append(SystemMessage(content=self.system_prompt))
                    new_messages.append(HumanMessage(content=user_query))
                    result = await graph.ainvoke({"messages": new_messages}, config=config)
                else:
                    # approved有值说明已经点了批准或拒绝，控制指令command返回approved值给node2的interrupt(card)让图继续往下跑
                    result = await graph.ainvoke(Command(resume=approved), config=config)

        #如果返回结果里面还有interrupt说明还存在敏感操作再次触发中断逻辑，若没有则返回结果
        if result.get("__interrupt__"):
            return {"status": "interrupted", "card": result["__interrupt__"][0].value}
        return {"status": "done", "answer": message_text(result["messages"][-1])}

    def _build_graph(self, llm_with_tools: Any, session: ClientSession):
        async def agent_node(state: MessagesState):
            """Node 1：模型决定输出文本或 tool_calls。"""
            response: AIMessage = await llm_with_tools.ainvoke(state["messages"])
            return {"messages": [response]}

        async def tools_node(state: MessagesState, config: RunnableConfig):
            """Node 2：解析 tool_calls，通过 stdio MCP 会话真正执行并回填 ToolMessage。"""
            last = state["messages"][-1]
            # 敏感工具审批：执行前先 interrupt 抛出审批卡片，批准后才继续。
            # interrupt 恢复时会从本节点开头重新执行，所以必须先中断、后执行任何工具。
            sensitive_calls = [
                call for call in last.tool_calls if call["name"] in SENSITIVE_TOOLS
            ]
            approved = True
            if sensitive_calls:
                card = {
                    "type": "approval_request",
                    "message": f"检测到 {len(sensitive_calls)} 个敏感操作，需要人工审批",
                    "tools": [
                        {
                            "name": call["name"],
                            "risk": SENSITIVE_TOOLS[call["name"]],
                            "args": call.get("args") or {},
                        }
                        for call in sensitive_calls
                    ],
                }
                #上下文局部绑定的写法，set(config)存入上下文返回token,interrupt(card)抛出中断等用户决定即返回值再转布尔值
                #最后重置token，恢复上下文以免污染
                token = var_child_runnable_config.set(config)
                try:
                    approved = bool(interrupt(card))
                finally:
                    var_child_runnable_config.reset(token)
            #跟据返回的approved值来判断rejected_ids是空集合还是调id
            rejected_ids = set() if approved else {call["id"] for call in sensitive_calls}

            tool_messages = []
            for call in last.tool_calls:
                if call["id"] in rejected_ids:
                    content = f"[已拒绝] 用户未批准执行 {call['name']}，操作已取消"
                else:
                    try:
                        result = await session.call_tool(call["name"], call.get("args") or {})
                        content = format_tool_result(result)
                    except Exception as exc:  # 工具不存在、连接中断等
                        content = f"[工具调用异常] {type(exc).__name__}: {exc}"
                tool_messages.append(
                    ToolMessage(
                        content=content,
                        tool_call_id=call["id"],
                        name=call["name"],
                    )
                )
            return {"messages": tool_messages}

        builder = StateGraph(MessagesState)
        builder.add_node("agent", agent_node)
        builder.add_node("tools", tools_node)
        builder.add_edge(START, "agent")
        # 条件边：有 tool_calls 走 tools，否则直接结束
        builder.add_conditional_edges("agent", tools_condition)
        builder.add_edge("tools", "agent")
        return builder.compile(checkpointer=self.checkpointer)
