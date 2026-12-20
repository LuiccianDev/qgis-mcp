"""Project Management tools."""

from typing import Any

from mcp.types import ToolAnnotations

from qgis_mcp.tools.base import BaseToolset, Context
from qgis_mcp.validation import CreateNewProjectParams, LoadProjectParams, SaveProjectParams


class ProjectToolset(BaseToolset):
    """MCP toolset for loading, creating, and saving QGIS projects."""

    domain = "project"

    def register(self) -> None:
        mcp = self.mcp
        _send = self._send
        _confirm_destructive = self._confirm_destructive
        make_project_response = self.context.make_project_response

        @mcp.tool(
            title="Load Project",
            annotations=ToolAnnotations(destructiveHint=True),
            description="Load a QGIS project from a .qgs/.qgz file path. Replaces the open project; "
            "unsaved changes to it are lost. Layers whose source is missing are kept as unavailable "
            "and listed in 'unavailable_layers'.",
        )
        async def load_project(
            ctx: Context, path: str, instance: str | None = None
        ) -> list | dict[str, Any]:
            validated = self.validate(LoadProjectParams, path=path)
            if not await _confirm_destructive(
                ctx,
                f"Load project '{validated.path}'? Unsaved changes to the open project will be lost.",
            ):
                return {"ok": False, "message": "Cancelled by user"}
            await ctx.info(f"Loading project: {validated.path}")
            result = await _send("load_project", {"path": validated.path}, instance=instance)
            return make_project_response(result)

        @mcp.tool(
            title="Create New Project",
            annotations=ToolAnnotations(destructiveHint=True),
            description="Create a new empty QGIS project and save it to the given path. Replaces the "
            "open project; unsaved changes to it are lost.",
        )
        async def create_new_project(
            ctx: Context, path: str, instance: str | None = None
        ) -> list | dict[str, Any]:
            validated = self.validate(CreateNewProjectParams, path=path)
            if not await _confirm_destructive(
                ctx,
                f"Create new project at '{validated.path}'? Unsaved changes to the open project "
                "will be lost and any existing file at that path will be overwritten.",
            ):
                return {"ok": False, "message": "Cancelled by user"}
            result = await _send("create_new_project", {"path": validated.path}, instance=instance)
            return make_project_response(result)

        @mcp.tool(
            title="Save Project",
            annotations=ToolAnnotations(destructiveHint=True, idempotentHint=True),
            description="Save the current project. Optionally specify a new path.",
        )
        async def save_project(
            ctx: Context, path: str | None = None, instance: str | None = None
        ) -> dict:
            validated = self.validate(SaveProjectParams, path=path)
            confirm_msg = (
                f"Save project to '{validated.path}'? Existing files at this path will be overwritten."
                if validated.path is not None
                else "Save the current project? The existing project file will be overwritten."
            )
            if not await _confirm_destructive(ctx, confirm_msg):
                return {"ok": False, "message": "Cancelled by user"}
            params = {"path": validated.path} if validated.path is not None else {}
            return await _send("save_project", params, instance=instance)
