"""GuardDBAgent 入口：启动 MySQL MCP Server（默认 stdio 传输）。"""
from src.mcp_servers.mysql_server import mcp

if __name__ == "__main__":
    mcp.run()
