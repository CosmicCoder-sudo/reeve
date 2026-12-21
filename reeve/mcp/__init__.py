"""MCP (Model Context Protocol) client: external tool servers over stdio."""

from reeve.mcp.client import McpClient, McpError, close_all_clients, get_client

__all__ = ["McpClient", "McpError", "close_all_clients", "get_client"]
