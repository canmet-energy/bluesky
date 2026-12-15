"""Vendored hbix API clients (REST and MCP). Do not edit the two client modules;
refresh them from the gateway (see .github/copilot-instructions.md)."""

from .hbix_client import HbixClient
from .hbix_mcp_client import MCPClient

__all__ = ["HbixClient", "MCPClient"]
