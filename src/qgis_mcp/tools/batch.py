"""Batch tools."""

from typing import Any

from qgis_mcp.tools.base import BaseToolset, Context
from qgis_mcp.validation import validate_batch_commands


class BatchToolset(BaseToolset):
    """MCP toolset for executing validated command batches."""

    domain = "batch"

    def register(self) -> None:
        mcp = self.mcp
        _send = self._send
        blocked_commands = self.context.batch_blocked_commands
        timeout_long = self.context.timeout_long

        @mcp.tool(
            title="Batch Commands",
            description="Execute multiple commands in a single round-trip. Each command is "
            '{"type": "<command_name>", "params": {...}}. Destructive commands '
            f"({', '.join(sorted(blocked_commands))}) and high-risk processing algorithms "
            "are not allowed in batch, call them individually.",
        )
        async def batch_commands(
            ctx: Context, commands: list[dict], instance: str | None = None
        ) -> list[dict[str, Any]]:
            validate_batch_commands(commands, blocked_commands=blocked_commands)
            return await _send(
                "batch", {"commands": commands}, timeout=timeout_long, instance=instance
            )
