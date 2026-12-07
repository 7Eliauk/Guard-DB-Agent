"""最小 ReAct Agent 循环：LangGraph 编排「思考 → 调工具 → 观察 → 再思考」。

MCP Server 通过 stdio 子进程启动；其工具定义（JSON Schema）在运行时转换为
LangChain `bind_tools` 可识别的函数定义，工具调用则由 MCP 客户端真正执行。
"""
import asyncio
import os
import sys
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_openai import ChatOpenAI
from langgraph.graph import START, MessagesState, StateGraph
from langgraph.prebuilt import tools_condition
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from src.agent.prompts import SYSTEM_PROMPT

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

    def run(self, user_query: str) -> str:
        """接受用户问题，规划调用工具，返回最终回答。"""
        return asyncio.run(self._run(user_query))
    #两层async with就是先建管道再建会话，用完再销毁
    async def _run(self, user_query: str) -> str:
        async with stdio_client(self.server_params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()

                # MCP 工具定义 -> LangChain bind_tools 格式
                mcp_tools = (await session.list_tools()).tools
                llm_with_tools = self.llm.bind_tools(
                    [mcp_tool_to_bindable(tool) for tool in mcp_tools]
                )

                graph = self._build_graph(llm_with_tools, session)
                result = await graph.ainvoke(
                    {
                        "messages": [
                            SystemMessage(content=self.system_prompt),
                            HumanMessage(content=user_query),
                        ]
                    },
                    config={"recursion_limit": 20},
                )

        return message_text(result["messages"][-1])

    def _build_graph(self, llm_with_tools: Any, session: ClientSession):
        async def agent_node(state: MessagesState):
            """Node 1：模型决定输出文本或 tool_calls。"""
            response: AIMessage = await llm_with_tools.ainvoke(state["messages"])
            return {"messages": [response]}

        async def tools_node(state: MessagesState):
            """Node 2：解析 tool_calls，通过 stdio MCP 会话真正执行并回填 ToolMessage。"""
            last = state["messages"][-1]
            tool_messages = []
            for call in last.tool_calls:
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
        return builder.compile()
