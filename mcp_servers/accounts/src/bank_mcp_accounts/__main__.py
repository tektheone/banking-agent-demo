"""Run the accounts MCP server over streamable HTTP (see bank_mcp_common.run_server for settings)."""

from bank_mcp_common import run_server

from bank_mcp_accounts.server import create_server

DEFAULT_PORT = 8101


def main() -> None:
    run_server(create_server, DEFAULT_PORT)


if __name__ == "__main__":
    main()
