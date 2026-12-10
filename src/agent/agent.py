"""最小 ReAct Agent 循环：LangGraph 编排「思考 → 调工具 → 观察 → 再思考」。

MCP Server 通过 stdio 子进程启动；其工具定义（JSON Schema）在运行时转换为
LangChain `bind_tools` 可识别的函数定义，工具调用则由 MCP 客户端真正执行。
"""
import asyncio
import json
import operator
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Callable

from dotenv import load_dotenv
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.runnables.config import var_child_runnable_config
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import START, MessagesState, StateGraph
from langgraph.prebuilt import tools_condition
from langgraph.types import Command, interrupt
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from src.agent.guardrails import WRITE_TOOLS, check_tool_call, operation_fingerprint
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
    is_error = getattr(result, "is_error", None)
    if is_error is None:  # 兼容旧版 MCP SDK 的 isError 字段
        is_error = getattr(result, "isError", False)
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


def log_tool_call(call: dict, thread_id: str | None) -> None:
    """每收到一个 tool_call 打印一行结构化日志。"""
    record = {
        "event": "tool_call",
        "time": datetime.now().isoformat(timespec="seconds"),
        "thread_id": thread_id,
        "tool": call["name"],
        "call_id": call["id"],
        "risk": SENSITIVE_TOOLS.get(call["name"], "low"),
        "args": call.get("args") or {},
    }
    print(json.dumps(record, ensure_ascii=False, default=str), flush=True)


def tool_error_content(
    error_type: str,
    tool_name: str,
    message: str,
    *,
    retryable: bool,
    hint: str,
) -> str:
    """把错误封装成结构化 JSON 文本，作为 ToolMessage 内容喂给大模型，而不是直接抛出。"""
    return json.dumps(
        {
            "ok": False,
            "error_type": error_type,
            "tool": tool_name,
            "message": message,
            "retryable": retryable,
            "hint": hint,
        },
        ensure_ascii=False,
    )


class AgentState(MessagesState):
    """在消息之外记录已成功执行过的写操作指纹，用于幂等防重。"""

    executed_fingerprints: Annotated[list[str], operator.add]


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
        # 状态持久化：每次 _invoke 内打开 AsyncSqliteSaver，数据落盘到 agent.db，
        # thread_id 作为会话键，支持多轮记忆和跨进程恢复
        self.checkpoint_path = "agent.db"
        # 复用同一个事件循环：LLM 的 httpx 连接、aiosqlite 连接都绑定在建连时的循环上，
        # 每次 asyncio.run 新建循环会导致后续调用报 "Event loop is closed"
        self._loop = asyncio.new_event_loop()

    def _run_async(self, coro):
        """在常驻事件循环上执行协程，保证多次 start/resume 复用同一循环。"""
        if self._loop.is_closed():
            self._loop = asyncio.new_event_loop()
        return self._loop.run_until_complete(coro)

    #启动对话 审批卡片
    def start(self, user_query: str, thread_id: str = "default") -> dict:
        """执行一轮对话，返回 {"status": "done", "answer": ...}
        或 {"status": "interrupted", "card": 审批卡片}。"""
        return self._run_async(self._invoke(user_query, thread_id))

    def resume(self, thread_id: str, approved: bool) -> dict:
        """按审批结果恢复被 interrupt 暂停的图，返回值同 start()。"""
        return self._run_async(self._invoke(None, thread_id, approved=approved))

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

                graph_config = {
                    "configurable": {"thread_id": thread_id},
                    "recursion_limit": 20,
                }
                # SqliteSaver 只有同步实现，图走 ainvoke，必须用异步版 AsyncSqliteSaver
                async with AsyncSqliteSaver.from_conn_string(
                    self.checkpoint_path
                ) as checkpointer:
                    graph = self._build_graph(llm_with_tools, session, checkpointer)
                    if approved is None:
                        # 新一轮对话：首轮注入系统提示，后续续接该 thread 的历史消息
                        snapshot = await graph.aget_state(graph_config)
                        new_messages = []
                        if not snapshot.values.get("messages"):
                            new_messages.append(SystemMessage(content=self.system_prompt))
                        new_messages.append(HumanMessage(content=user_query))
                        result = await graph.ainvoke(
                            {"messages": new_messages}, config=graph_config
                        )
                    else:
                        # approved有值说明已经点了批准或拒绝，控制指令command返回approved值给node2的interrupt(card)让图继续往下跑
                        result = await graph.ainvoke(
                            Command(resume=approved), config=graph_config
                        )

        #如果返回结果里面还有interrupt说明还存在敏感操作再次触发中断逻辑，若没有则返回结果
        if result.get("__interrupt__"):
            return {"status": "interrupted", "card": result["__interrupt__"][0].value}
        return {"status": "done", "answer": message_text(result["messages"][-1])}

    def _build_graph(self, llm_with_tools: Any, session: ClientSession, checkpointer: Any):
        async def agent_node(state: MessagesState):
            """Node 1：模型决定输出文本或 tool_calls。"""
            response: AIMessage = await llm_with_tools.ainvoke(state["messages"])
            return {"messages": [response]}

        async def tools_node(state: AgentState, config: RunnableConfig):
            """Node 2：先物理熔断 + 幂等检查 + 敏感审批，再通过 MCP 真正执行工具。"""
            last = state["messages"][-1]
            executed = set(state.get("executed_fingerprints") or [])
            # 每当模型要求调用工具，打印一行结构化日志（含工具名、风险、参数、会话）
            thread_id = (config.get("configurable") or {}).get("thread_id")
            for call in last.tool_calls:
                log_tool_call(call, thread_id)
            # interrupt 恢复时会从本节点开头重新执行，所以必须把所有检查放在执行之前
            #三个筐：blocked装被安全规则拦截的工具请求；duplicate装因为重复而被跳过的工具请求；pending装通过安检准备去审批的请求
            blocked: dict[str, str] = {}
            duplicate: dict[str, str] = {}
            pending: list[tuple[Any, str | None]] = []
            for call in last.tool_calls:
                args = call.get("args") or {}
                # 1. 物理熔断：命中则放进blocked筐里，continue直接不执行
                reason = check_tool_call(call["name"], args)
                if reason:
                    blocked[call["id"]] = reason
                    continue
                # 2. 幂等检查：如果是写操作跟据名字和参数生成MD5指纹，已成功执行过则塞进duplicated并跳过，都没有触发则塞进appending准备审批
                fingerprint = (
                    operation_fingerprint(call["name"], args)
                    if call["name"] in WRITE_TOOLS
                    else None
                )
                if fingerprint and fingerprint in executed:
                    duplicate[call["id"]] = fingerprint
                    continue
                pending.append((call, fingerprint))

            # 3. 敏感工具审批：只针对通过熔断和幂等检查的调用
            sensitive_calls = [call for call, _ in pending if call["name"] in SENSITIVE_TOOLS]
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
            pending_fingerprints = {call["id"]: fp for call, fp in pending}

            tool_messages = []
            new_fingerprints = []
            for call in last.tool_calls:
                call_id = call["id"]
                if call_id in blocked:
                    content = tool_error_content(
                        "guardrail_blocked",
                        call["name"],
                        blocked[call_id],
                        retryable=False,
                        hint="不要原样重试；请调整参数或目标库，并向用户说明原因",
                    )
                elif call_id in duplicate:
                    content = tool_error_content(
                        "duplicate_operation",
                        call["name"],
                        f"相同操作此前已成功执行（指纹 {duplicate[call_id][:12]}），本次未重复执行",
                        retryable=False,
                        hint="该操作已完成，无需再次执行",
                    )
                elif call_id in rejected_ids:
                    content = tool_error_content(
                        "user_rejected",
                        call["name"],
                        "用户未批准执行该敏感操作，操作已取消",
                        retryable=False,
                        hint="除非用户明确要求，否则不要再次发起该操作",
                    )
                else:
                    try:
                        result = await session.call_tool(call["name"], call.get("args") or {})
                        content = format_tool_result(result)
                        is_error = getattr(result, "is_error", None)
                        if is_error is None:  # 兼容旧版 MCP SDK 的 isError 字段
                            is_error = getattr(result, "isError", False)
                        if is_error:
                            content = tool_error_content(
                                "tool_error",
                                call["name"],
                                content,
                                retryable=True,
                                hint="请检查参数、条件或表结构后重试",
                            )
                        fingerprint = pending_fingerprints.get(call_id)
                        if fingerprint and not is_error:
                            # 执行成功后才记录指纹，失败的操作允许重试
                            new_fingerprints.append(fingerprint)
                    except Exception as exc:  # 工具不存在、连接中断等
                        content = tool_error_content(
                            "tool_exception",
                            call["name"],
                            f"{type(exc).__name__}: {exc}",
                            retryable=True,
                            hint="可稍后重试；若持续失败，请检查 MCP Server 与数据库连接",
                        )
                tool_messages.append(
                    ToolMessage(
                        content=content,
                        tool_call_id=call_id,
                        name=call["name"],
                    )
                )
            return {"messages": tool_messages, "executed_fingerprints": new_fingerprints}

        builder = StateGraph(AgentState)
        builder.add_node("agent", agent_node)
        builder.add_node("tools", tools_node)
        builder.add_edge(START, "agent")
        # 条件边：有 tool_calls 走 tools，否则直接结束
        builder.add_conditional_edges("agent", tools_condition)
        builder.add_edge("tools", "agent")
        return builder.compile(checkpointer=checkpointer)
