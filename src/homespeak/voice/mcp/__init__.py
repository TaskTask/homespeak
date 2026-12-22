# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Remote MCP servers on agent turns (#84, D113): settings.py (`mcp:` in voice.yaml), client.py (streamable HTTP),
tools.py (the per-agent tools and their gates)."""
from .settings import McpConfigError, Server, is_token_name, parse_mcp, token_name

__all__ = ["McpConfigError", "Server", "is_token_name", "parse_mcp", "token_name"]
