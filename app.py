"""Streamlit Web 入口：像 ChatGPT 一样对话，敏感操作触发时在网页上显示审批卡片。"""
import uuid

import streamlit as st

from src.agent.agent import Agent

st.set_page_config(page_title="GuardDBAgent", layout="centered")


def new_thread_id() -> str:
    return f"web-{uuid.uuid4().hex[:8]}"


# 会话级状态：Agent 实例、展示消息、待审批卡片、会话 id
if "agent" not in st.session_state:
    try:
        st.session_state.agent = Agent()
    except Exception as exc:
        st.error(f"Agent 初始化失败：{type(exc).__name__}: {exc}")
        st.stop()
if "messages" not in st.session_state:
    st.session_state.messages = []
if "pending_card" not in st.session_state:
    st.session_state.pending_card = None
if "thread_id" not in st.session_state:
    st.session_state.thread_id = new_thread_id()


def handle_result(result: dict) -> None:
    """完成则追加回答；中断则挂起审批卡片。"""
    if result["status"] == "interrupted":
        st.session_state.pending_card = result["card"]
    else:
        st.session_state.pending_card = None
        st.session_state.messages.append(
            {"role": "assistant", "content": result["answer"]}
        )


def error_text(exc: BaseException) -> str:
    """展开 ExceptionGroup 等聚合异常，避免网页只显示一个空壳。"""
    inner = getattr(exc, "exceptions", None)
    if inner:
        return "; ".join(error_text(e) for e in inner)
    return f"{type(exc).__name__}: {exc}"


def render_approval_card() -> None:
    """渲染审批卡片：展示工具、风险与参数，由用户决定批准或拒绝。"""
    card = st.session_state.pending_card
    with st.chat_message("assistant"):
        with st.container(border=True):
            st.markdown("**检测到敏感操作，需要人工审批**")
            st.caption(card.get("message", ""))
            for tool in card.get("tools", []):
                st.markdown(f"工具 `{tool['name']}`　风险 `{tool['risk']}`")
                st.json(tool.get("args") or {}, expanded=True)
            approve_col, reject_col = st.columns(2)
            approved = approve_col.button(
                "批准执行", type="primary", use_container_width=True
            )
            rejected = reject_col.button("拒绝执行", use_container_width=True)
            if approved or rejected:
                st.session_state.pending_card = None
                try:
                    with st.spinner("正在执行..." if approved else "正在取消..."):
                        result = st.session_state.agent.resume(
                            st.session_state.thread_id, approved
                        )
                except Exception as exc:
                    st.session_state.messages.append(
                        {
                            "role": "assistant",
                            "content": f"恢复执行失败：{error_text(exc)}",
                        }
                    )
                else:
                    handle_result(result)
                st.rerun()


st.title("GuardDBAgent")
st.caption("MySQL 安全助手：查询、分析，敏感写操作需人工审批")

with st.sidebar:
    st.subheader("会话")
    st.code(st.session_state.thread_id, language=None)
    if st.button("新建对话", use_container_width=True):
        st.session_state.messages = []
        st.session_state.pending_card = None
        st.session_state.thread_id = new_thread_id()
        st.rerun()
    st.caption("删除/更新/删表属于敏感操作，触发时会在对话区弹出审批卡片。")

# 渲染历史消息
for message in st.session_state.messages:
    with st.chat_message(message["role"]):
        st.markdown(message["content"])

if st.session_state.pending_card is not None:
    # 有未处理的审批时，锁定输入，先完成审批
    render_approval_card()
    st.info("请先处理上方的审批卡片，再继续对话。")
else:
    prompt = st.chat_input("输入你的数据库问题或操作，例如：guarddb 里有哪些表？")
    if prompt:
        st.session_state.messages.append({"role": "user", "content": prompt})
        try:
            with st.spinner("思考中..."):
                result = st.session_state.agent.start(
                    prompt, st.session_state.thread_id
                )
        except Exception as exc:
            st.session_state.messages.append(
                {"role": "assistant", "content": f"调用失败：{error_text(exc)}"}
            )
        else:
            handle_result(result)
        st.rerun()
