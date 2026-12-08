"""GuardDBAgent 终端入口：主循环捕获审批中断，展示卡片，由用户决定是否恢复。"""
import json

from src.agent.agent import Agent


def show_card(card: dict) -> None:
    """把审批卡片渲染成终端可读的文本。"""
    print("\n" + "=" * 56)
    print("检测到敏感操作，需要人工审批")
    print("-" * 56)
    print(f"说明: {card.get('message', '')}")
    for tool in card.get("tools", []):
        args = json.dumps(tool.get("args", {}), ensure_ascii=False)
        print(f"工具: {tool['name']}  风险等级: {tool['risk']}")
        print(f"参数: {args}")
    print("=" * 56)


def ask_approval(card: dict) -> bool:
    show_card(card)
    while True:
        answer = input("是否批准执行？[y/N]: ").strip().lower()
        if answer in {"y", "yes"}:
            return True
        if answer in {"", "n", "no"}:
            return False
        print("请输入 y 或 n")


def main() -> None:
    agent = Agent()
    thread_id = "cli"
    print("GuardDBAgent 已启动，输入问题开始对话，输入 exit 退出。")
    while True:
        try:
            query = input("\n你> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not query:
            continue
        if query.lower() in {"exit", "quit", "q"}:
            break

        result = agent.start(query, thread_id)
        # 主循环：捕获中断 -> 展示审批卡片 -> 用户决定 -> 恢复执行（可能再次中断）
        while result["status"] == "interrupted":
            approved = ask_approval(result["card"])
            result = agent.resume(thread_id, approved)
            print("已批准，继续执行。" if approved else "已拒绝，敏感操作已取消。")
        print(f"\n助手> {result['answer']}")


if __name__ == "__main__":
    main()
