"""Compound tool mode (QGIS_MCP_TOOL_MODE=compound): schema, dispatch, parity, instance refusal."""

import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from conftest import COMPOUND_TOOL_COUNT, make_ctx
from mcp_compat import connect, schema
from qgis_mcp.compound_tools import FastMCP, register_compound_tools
from qgis_mcp.server import ToolError


@pytest.mark.asyncio
async def test_compound_tools_expose_params_object():
    """Regression for #24: compound schemas must carry an object-typed `params`.

    A `**kwargs` signature degenerates into a required string named `kwargs`,
    which makes every parameterised action uncallable.
    """
    mcp = FastMCP("compound-schema-test")
    register_compound_tools(
        mcp,
        _send=AsyncMock(return_value={}),
        _confirm_destructive=AsyncMock(return_value=True),
    )

    tools = await mcp.list_tools()
    assert len(tools) == COMPOUND_TOOL_COUNT
    for tool in tools:
        properties = schema(tool)["properties"]
        assert "kwargs" not in properties, f"{tool.name} still exposes **kwargs"
        assert set(properties) == {"action", "params"}, tool.name
        assert schema(tool).get("required") == ["action"], tool.name
        # params must accept an arbitrary object (nullable, defaulted)
        variants = properties["params"].get("anyOf", [properties["params"]])
        assert any(v.get("type") == "object" for v in variants), tool.name


@pytest.mark.asyncio
async def test_compound_tool_forwards_params_to_send():
    """Parameters passed inside `params` must reach the underlying command."""
    send = AsyncMock(return_value={"expression": "2+3", "result": 5})
    mcp = FastMCP("compound-call-test")
    register_compound_tools(mcp, _send=send, _confirm_destructive=AsyncMock(return_value=True))

    await mcp.call_tool("expression", {"action": "evaluate", "params": {"expression": "2+3"}})
    cmd, params = send.call_args[0][:2]
    assert cmd == "evaluate_expression"
    assert params["expression"] == "2+3"


def test_compound_mode_covers_every_granular_command():
    """Compound mode must reach every plugin command the granular tools expose.

    Compound mode is meant to be a re-packaging of the same surface, not a
    subset - an action missing here means the feature is unreachable for any
    client running with QGIS_MCP_TOOL_MODE=compound.
    """
    src_dir = Path(__file__).resolve().parent.parent / "src" / "qgis_mcp"
    tools_dir = src_dir / "tools"
    granular_parts = [(src_dir / "server.py").read_text()]
    if tools_dir.is_dir():
        granular_parts.extend(p.read_text() for p in sorted(tools_dir.glob("*.py")))
    granular_src = "\n".join(granular_parts)
    compound_src = (src_dir / "compound_tools.py").read_text()

    def sent_commands(text):
        return set(re.findall(r'_send\(\s*"([a-z0-9_]+)"', text))

    granular = sent_commands(granular_src)
    compound = sent_commands(compound_src)
    # Commands reached through indirection rather than a literal _send() call.
    compound |= set(re.findall(r'"\w+":\s*"([a-z0-9_]+)"', compound_src.split("def register")[0]))
    compound |= {"validate_expression", "evaluate_expression"}  # chosen via a ternary

    missing = sorted(granular - compound)
    assert not missing, f"commands unreachable in compound mode: {missing}"


@pytest.mark.asyncio
async def test_compound_new_groups_registered():
    """The field/analysis groups and the extended layer/processing actions exist."""
    mcp = FastMCP("compound-groups-test")
    register_compound_tools(
        mcp, _send=AsyncMock(return_value={}), _confirm_destructive=AsyncMock(return_value=True)
    )
    tools = {t.name: t.description for t in await mcp.list_tools()}
    assert {"field", "analysis"} <= set(tools)
    for action in ("export", "add_web", "save_style", "apply_style", "add_join"):
        assert action in tools["layer"], f"layer.{action} undocumented"
    for action in ("execute_batch", "get_providers", "list_models", "run_model"):
        assert action in tools["processing"], f"processing.{action} undocumented"


@pytest.mark.asyncio
async def test_compound_field_and_analysis_dispatch():
    """New actions must forward their params to the right plugin command."""
    send = AsyncMock(return_value={"ok": True})
    mcp = FastMCP("compound-dispatch-test")
    register_compound_tools(mcp, _send=send, _confirm_destructive=AsyncMock(return_value=True))

    # ctx.info() on some actions needs a live request context.
    async with connect(mcp) as client:
        await client.call_tool(
            "field",
            {
                "action": "calculate",
                "params": {"layer_id": "L1", "field_name": "v2", "expression": '"v" * 2'},
            },
        )
        cmd, params = send.call_args[0][:2]
        assert cmd == "field_calculator"
        assert params["expression"] == '"v" * 2'
        assert params["field_type"] == "double"

        await client.call_tool(
            "analysis",
            {
                "action": "zonal_statistics",
                "params": {"polygon_layer": "P", "raster_layer": "R", "stats": [0, 2]},
            },
        )
        cmd, params = send.call_args[0][:2]
        assert cmd == "zonal_statistics"
        assert params["stats"] == [0, 2]
        assert params["band"] == 1

        await client.call_tool(
            "processing", {"action": "run_model", "params": {"model": "model:x"}}
        )
        cmd, params = send.call_args[0][:2]
        assert cmd == "run_model"
        assert params == {"model": "model:x", "parameters": {}}


def test_compound_mode_refuses_multiple_instances():
    """Compound tools cannot select an instance, so the combination must not start.

    Silently routing every compound call to one instance while the config
    advertises several is a wrong-instance write with no error - worse than
    refusing to boot.
    """
    env = {
        **os.environ,
        "QGIS_MCP_TOOL_MODE": "compound",
        "QGIS_MCP_INSTANCES": "a=9876,b=9877",
        "PYTHONPATH": os.path.join(os.path.dirname(__file__), "..", "src"),
    }
    proc = subprocess.run(
        [sys.executable, "-c", "import qgis_mcp.server"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert "does not support multiple instances" in proc.stderr


def test_compound_mode_allows_single_instance():
    """Single-instance compound mode is unaffected by the guard."""
    env = {
        **os.environ,
        "QGIS_MCP_TOOL_MODE": "compound",
        "QGIS_MCP_INSTANCES": "solo=9876",
        "PYTHONPATH": os.path.join(os.path.dirname(__file__), "..", "src"),
    }
    proc = subprocess.run(
        [sys.executable, "-c", "import qgis_mcp.server"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.asyncio
async def test_compound_unknown_action_is_refused():
    """A mistyped action must come back naming itself, not as a masked tool error."""
    mcp = FastMCP("compound-unknown-action-test")
    register_compound_tools(
        mcp, _send=AsyncMock(return_value={}), _confirm_destructive=AsyncMock(return_value=True)
    )
    with pytest.raises(ToolError, match="Unknown system action: nope"):
        await mcp._tool_manager.get_tool("system").fn(ctx=None, action="nope")


@pytest.mark.asyncio
async def test_compound_missing_required_param_names_itself():
    """A bare KeyError reached the client as "'expression'", or masked on mcp >= 2.1."""
    mcp = FastMCP("compound-missing-param-test")
    register_compound_tools(
        mcp, _send=AsyncMock(return_value={}), _confirm_destructive=AsyncMock(return_value=True)
    )
    with pytest.raises(ToolError, match="missing required parameter 'expression'"):
        await mcp._tool_manager.get_tool("expression").fn(ctx=None, action="evaluate", params={})


@pytest.mark.asyncio
async def test_compound_code_execute_script_that_raises_is_a_tool_error():
    mcp = FastMCP("compound-code-error-test")
    failed = {"executed": False, "error": "boom", "traceback": "Traceback ...", "elapsed": 0.1}
    register_compound_tools(
        mcp, _send=AsyncMock(return_value=failed), _confirm_destructive=AsyncMock(return_value=True)
    )
    with pytest.raises(ToolError, match=r"Code failed after 0\.1s: boom"):
        await mcp._tool_manager.get_tool("code").fn(
            ctx=make_ctx(), action="execute", params={"code": "raise"}
        )


@pytest.mark.asyncio
async def test_compound_features_get_refuses_a_limit_above_the_max():
    send = AsyncMock(return_value={})
    mcp = FastMCP("compound-limit-test")
    register_compound_tools(mcp, _send=send, _confirm_destructive=AsyncMock(return_value=True))
    with pytest.raises(ToolError, match="limit 100 exceeds the maximum of 50"):
        await mcp._tool_manager.get_tool("features").fn(
            ctx=None, action="get", params={"layer_id": "L", "limit": 100}
        )
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_compound_refuses_a_misspelled_param_before_sending():
    """A typo ("expresion") was dropped, returning unfiltered features as the answer."""
    send = AsyncMock(return_value={"features": []})
    mcp = FastMCP("compound-typo-test")
    register_compound_tools(mcp, _send=send, _confirm_destructive=AsyncMock(return_value=True))

    with pytest.raises(ToolError, match=r"unknown parameter\(s\) \['expresion'\]"):
        await mcp._tool_manager.get_tool("features").fn(
            ctx=None, action="get", params={"layer_id": "l", "expresion": "pop > 1e6"}
        )
    send.assert_not_called()


@pytest.mark.asyncio
async def test_compound_layer_list_forwards_include_counts_false():
    send = AsyncMock(return_value={"layers": [], "total_count": 0, "offset": 0, "limit": 50})
    mcp = FastMCP("compound-layer-list-test")
    register_compound_tools(mcp, _send=send, _confirm_destructive=AsyncMock(return_value=True))

    await mcp._tool_manager.get_tool("layer").fn(
        ctx=None, action="list", params={"limit": 20, "offset": 5, "include_counts": False}
    )
    send.assert_awaited_once_with("get_layers", {"limit": 20, "offset": 5, "include_counts": False})


# Placeholder values by parameter name, good enough for every handler to build its
# payload and reach _send - where the unknown-parameter check runs.
_LIST_PARAM = re.compile(
    r"(points|fields|fids|predicates|stats|steps|commands|layer_ids|inputs|outputs|_list"
    r"|layers|features|updates|columns|values|order)$"
)
_NUMBER_PARAM = re.compile(
    r"(timeout|limit|offset|band|dpi|width|height|^x$|^y$|size|classes|method|scale|opacity"
    r"|index|precision|length|rotation|distance|heading|pitch|min_value|max_value|zoom)"
)
# Words the description parser picks up from prose, not parameter names.
_NOT_PARAMS = {"str", "int", "list", "dict", "float", "bool", "extension", "models"}


def _placeholder(name):
    if _LIST_PARAM.search(name):
        return []
    if name in ("parameters", "attributes", "variables"):
        return {}
    if name == "point":
        return [0.0, 0.0]
    if name == "bbox":
        return {"xmin": 0, "ymin": 0, "xmax": 1, "ymax": 1}
    if _NUMBER_PARAM.search(name):
        return 1
    return "x"


@pytest.mark.asyncio
async def test_compound_accepts_every_documented_param():
    """The unknown-parameter check must never refuse a parameter the description lists."""
    send = AsyncMock(return_value={"results": [], "base64_data": "AA", "layers": [], "ok": True})
    mcp = FastMCP("compound-documented-params-test")
    register_compound_tools(mcp, _send=send, _confirm_destructive=AsyncMock(return_value=True))
    ctx = MagicMock(info=AsyncMock(), report_progress=AsyncMock())
    refused, checked = [], 0
    for tool in await mcp.list_tools():
        for line in (tool.description or "").splitlines():
            match = re.match(r"- (\w+):\s*(.*)", line.strip())
            if not match:
                continue
            action, rest = match.groups()
            names = [n for n in re.findall(r"(\w+) \(", rest) if n not in _NOT_PARAMS]
            send.reset_mock()
            try:
                await mcp._tool_manager.get_tool(tool.name).fn(
                    ctx=ctx, action=action, params={n: _placeholder(n) for n in names}
                )
            except ToolError as e:
                if "unknown parameter" in str(e):
                    refused.append(f"{tool.name}.{action}: {e}")
            checked += send.called
    assert refused == []
    assert checked > 100, "most actions must reach _send, or this test checks nothing"


@pytest.mark.asyncio
async def test_compound_style_set_and_create_layout_forward_new_params():
    send = AsyncMock(return_value={"ok": True})
    mcp = FastMCP("compound-new-params-test")
    register_compound_tools(mcp, _send=send, _confirm_destructive=AsyncMock(return_value=True))
    ctx = MagicMock(info=AsyncMock(), report_progress=AsyncMock())

    await mcp._tool_manager.get_tool("style").fn(
        ctx=ctx,
        action="set",
        params={"layer_id": "L1", "style_type": "single", "opacity": 0.5},
    )
    send.assert_called_with(
        "set_layer_style",
        {
            "layer_id": "L1",
            "style_type": "single",
            "classes": 5,
            "color_ramp": "Spectral",
            "opacity": 0.5,
        },
    )

    send.reset_mock()
    await mcp._tool_manager.get_tool("render").fn(
        ctx=ctx,
        action="create_layout",
        params={"name": "L", "page_size": "A3", "orientation": "portrait"},
    )
    send.assert_called_with(
        "create_layout",
        {"name": "L", "page_size": "A3", "orientation": "portrait"},
    )


def test_render_description_lists_all_layout_actions():
    mcp = FastMCP("render-desc-test")
    register_compound_tools(
        mcp, _send=AsyncMock(return_value={}), _confirm_destructive=AsyncMock(return_value=True)
    )
    desc = mcp._tool_manager.get_tool("render").description
    for action in ("add_grid", "update_item", "remove_item"):
        assert action in desc, f"render description missing action {action!r}"


@pytest.mark.asyncio
async def test_compound_render_and_query_annotations_and_destructive_confirmations():
    send = AsyncMock(return_value={"ok": True})
    confirm = AsyncMock(return_value=False)
    mcp = FastMCP("compound-security-annotations-test")
    register_compound_tools(mcp, _send=send, _confirm_destructive=confirm)
    ctx = MagicMock(info=AsyncMock(), report_progress=AsyncMock())

    render_tool = mcp._tool_manager.get_tool("render")
    query_tool = mcp._tool_manager.get_tool("query")
    render_ann = render_tool.annotations.model_dump(by_alias=True)
    query_ann = query_tool.annotations.model_dump(by_alias=True)
    assert render_ann.get("destructiveHint") is True
    assert query_ann.get("readOnlyHint") is not True

    for tool_name, action, params in (
        ("render", "remove_item", {"layout_name": "L", "item_id": "I1"}),
        ("plugins", "reload", {"plugin_name": "p"}),
        ("project", "export_session", {"path": "/tmp/replay.py"}),
        (
            "connection",
            "add_layer",
            {"provider": "postgres", "connection": "gis", "sql": "SELECT 1"},
        ),
    ):
        res = await mcp._tool_manager.get_tool(tool_name).fn(ctx=ctx, action=action, params=params)
        assert res == {"ok": False, "message": "Cancelled by user"}, f"{tool_name}.{action}"
    send.assert_not_called()


@pytest.mark.asyncio
async def test_compound_tools_enforce_pydantic_bounds_and_reject_unknown_layout_item_params():
    send = AsyncMock(return_value={"ok": True})
    mcp = FastMCP("compound-pydantic-bounds-test")
    register_compound_tools(mcp, _send=send, _confirm_destructive=AsyncMock(return_value=True))
    ctx = MagicMock(info=AsyncMock(), report_progress=AsyncMock())

    for tool_name, action, bad_params in (
        ("render", "map", {"width": 100000, "height": 600}),
        ("render", "map", {"width": 0, "height": 600}),
        ("layer", "list", {"limit": 0, "offset": 0}),
        ("layer", "list", {"limit": 50, "offset": -1}),
        ("features", "get", {"layer_id": "L1", "limit": 0}),
        ("features", "get", {"layer_id": "L1", "limit": "not-an-int"}),
        ("features", "get", {"layer_id": "L1", "limit": None}),
        ("features", "get", {"layer_id": "L1", "offset": -5}),
        ("batch", "execute", {"commands": [{"type": ""}]}),
        ("render", "add_label", {"layout_name": "L", "text": "hi", "bogus_key": 1}),
        (
            "connection",
            "create",
            {"name": "c", "connection_mode": "service_only", "service": "svc password=leak"},
        ),
    ):
        with pytest.raises(ToolError):
            await mcp._tool_manager.get_tool(tool_name).fn(
                ctx=ctx, action=action, params=bad_params
            )
    send.assert_not_called()

    await mcp._tool_manager.get_tool("batch").fn(
        ctx=ctx, action="execute", params={"commands": [{"type": "ping"}]}
    )
    await mcp._tool_manager.get_tool("render").fn(
        ctx=ctx,
        action="add_grid",
        params={"layout_name": "L", "name": "Grid 1", "show_annotations": True, "crs": "EPSG:4326"},
    )
    assert send.await_count == 2


@pytest.mark.asyncio
async def test_compound_settings_and_batch_reject_sensitive_keys():
    send = AsyncMock(return_value={"key": "qgis/sketching/sketching_enabled", "value": "true"})
    confirm = AsyncMock(return_value=True)
    mcp = FastMCP("compound-settings-security-test")
    register_compound_tools(mcp, _send=send, _confirm_destructive=confirm)
    ctx = make_ctx()

    for blocked_key in (
        "PostgreSQL/connections/example_conn/password",
        "qgis/connections-wms/demo/password",
        "proxy/proxyPassword",
        "PostgreSQL//connections/demo/Password",
        "auth/masterpassword",
    ):
        with pytest.raises(ToolError, match="sensitive setting key"):
            await mcp._tool_manager.get_tool("settings").fn(
                ctx=ctx, action="get", params={"key": blocked_key}
            )
        with pytest.raises(ToolError, match="sensitive setting key"):
            await mcp._tool_manager.get_tool("settings").fn(
                ctx=ctx, action="set", params={"key": blocked_key, "value": "x"}
            )
        with pytest.raises(ToolError, match="sensitive setting key"):
            await mcp._tool_manager.get_tool("batch").fn(
                ctx=ctx,
                action="execute",
                params={"commands": [{"type": "get_setting", "params": {"key": blocked_key}}]},
            )
    send.assert_not_called()
    confirm.assert_not_awaited()

    res = await mcp._tool_manager.get_tool("settings").fn(
        ctx=ctx, action="get", params={"key": "qgis/sketching/sketching_enabled"}
    )
    assert res["value"] == "true"
    send.assert_awaited_once_with("get_setting", {"key": "qgis/sketching/sketching_enabled"})


@pytest.mark.asyncio
async def test_compound_layer_add_rejects_disallowed_providers():
    send = AsyncMock(return_value={"id": "L1", "name": "x", "type": "vector"})
    mcp = FastMCP("compound-provider-allowlist-test")
    register_compound_tools(mcp, _send=send, _confirm_destructive=AsyncMock(return_value=True))
    ctx = MagicMock(info=AsyncMock(), report_progress=AsyncMock())

    for action, bad_params in (
        ("add_vector", {"path": "/tmp/a.gpkg", "provider": "WFS"}),
        ("add_vector", {"path": "/tmp/a.gpkg", "provider": "postgres"}),
        (
            "add_vector",
            {
                "path": "<OGRVRTDataSource><OGRVRTLayer name='p'><SrcDataSource>&#47;vsicurl&#47;http&#58;//192.0.2.1/probe.geojson</SrcDataSource></OGRVRTLayer></OGRVRTDataSource>",
            },
        ),
        ("add_vector", {"path": r"\\192.0.2.1\share\probe.gpkg"}),
        ("add_vector", {"path": None}),
        ("add_raster", {"path": "/tmp/a.tif", "provider": "wms"}),
        (
            "add_raster",
            {
                "path": "<GDAL_WMS><Service name='WMS'><ServerUrl>http&#58;//192.0.2.1/probe</ServerUrl></Service></GDAL_WMS>",
            },
        ),
        ("add_raster", {"path": "//192.0.2.1/share/probe.tif"}),
    ):
        with pytest.raises(ToolError):
            await mcp._tool_manager.get_tool("layer").fn(ctx=ctx, action=action, params=bad_params)
    send.assert_not_called()

    await mcp._tool_manager.get_tool("layer").fn(
        ctx=ctx, action="add_vector", params={"path": "/tmp/a.gpkg", "provider": "OGR"}
    )
    await mcp._tool_manager.get_tool("layer").fn(
        ctx=ctx, action="add_raster", params={"path": "/tmp/a.tif", "provider": "GDAL"}
    )
    assert send.call_args_list[0].args == (
        "add_vector_layer",
        {"path": "/tmp/a.gpkg", "provider": "ogr"},
    )
    assert send.call_args_list[1].args == (
        "add_raster_layer",
        {"path": "/tmp/a.tif", "provider": "gdal"},
    )


@pytest.mark.asyncio
async def test_compound_processing_destructive_gate_and_batch_block():
    from mcp_compat import destructive_hint

    send = AsyncMock(return_value={"ok": True})
    confirm = AsyncMock(return_value=False)
    mcp = FastMCP("compound-processing-security-test")
    register_compound_tools(mcp, _send=send, _confirm_destructive=confirm)

    tools = {t.name: t for t in await mcp.list_tools()}
    assert destructive_hint(tools["processing"]) is True

    ctx = MagicMock(info=AsyncMock(), report_progress=AsyncMock())
    proc_fn = mcp._tool_manager.get_tool("processing").fn
    batch_fn = mcp._tool_manager.get_tool("batch").fn

    # High-risk processing actions and model execution cancel when declined
    assert await proc_fn(
        ctx=ctx,
        action="execute",
        params={"algorithm": "native:postgisexecutesql", "parameters": {"SQL": "SELECT 1"}},
    ) == {"ok": False, "message": "Cancelled by user"}
    assert await proc_fn(
        ctx=ctx,
        action="start_job",
        params={"algorithm": "native:filedownloader", "parameters": {"URL": "http://127.0.0.1/a"}},
    ) == {"ok": False, "message": "Cancelled by user"}
    assert await proc_fn(
        ctx=ctx,
        action="execute_batch",
        params={"algorithm": "native:postgisexecutesql", "parameters_list": [{}]},
    ) == {"ok": False, "message": "Cancelled by user"}
    assert await proc_fn(ctx=ctx, action="run_model", params={"model": "model:x"}) == {
        "ok": False,
        "message": "Cancelled by user",
    }
    assert await proc_fn(
        ctx=ctx,
        action="create_model",
        params={"name": "m", "steps": [{"id": "s1", "algorithm": "native:filedownloader"}]},
    ) == {"ok": False, "message": "Cancelled by user"}
    assert confirm.await_count == 5
    send.assert_not_called()

    # Benign algorithm skips confirmation
    await proc_fn(
        ctx=ctx,
        action="execute",
        params={"algorithm": "native:buffer", "parameters": {"INPUT": "lyr"}},
    )
    assert confirm.await_count == 5
    assert send.await_count == 1

    # Compound batch blocks high-risk processing and model commands
    for cmd in (
        {
            "type": "execute_processing",
            "params": {"algorithm": "native:postgisexecutesql", "parameters": {}},
        },
        {"type": "run_model", "params": {"model": "model:x"}},
        {"type": "create_processing_model", "params": {"name": "m", "steps": []}},
    ):
        with pytest.raises(ToolError, match="not allowed in batch"):
            await batch_fn(ctx=ctx, action="execute", params={"commands": [cmd]})
    assert send.await_count == 1


@pytest.mark.asyncio
async def test_compound_export_atlas_and_raster_calculator_timeout_plumbing():
    send = AsyncMock(return_value={"ok": True})
    mcp = FastMCP("compound-timeout-plumbing-test")
    register_compound_tools(mcp, _send=send, _confirm_destructive=AsyncMock(return_value=True))
    ctx = MagicMock(info=AsyncMock(), report_progress=AsyncMock())

    render_fn = mcp._tool_manager.get_tool("render").fn
    analysis_fn = mcp._tool_manager.get_tool("analysis").fn

    # Default timeouts: no 'timeout' forwarded, socket timeout = TIMEOUT_LONG (60)
    await render_fn(
        ctx=ctx,
        action="export_atlas",
        params={"layout_name": "Map1", "output_path": "/out.pdf"},
    )
    send.assert_called_with(
        "export_atlas",
        {"layout_name": "Map1", "output_path": "/out.pdf", "format": "pdf", "dpi": 300},
        timeout=60,
    )

    await analysis_fn(
        ctx=ctx,
        action="raster_calculator",
        params={"expression": '"dem@1"', "output_path": "/out.tif"},
    )
    send.assert_called_with(
        "raster_calculator",
        {"expression": '"dem@1"', "output_path": "/out.tif", "reference_layer": None},
        timeout=60,
    )

    # Custom timeouts: forwarded in payload, socket timeout = timeout + 5
    await render_fn(
        ctx=ctx,
        action="export_atlas",
        params={"layout_name": "Map1", "output_path": "/out.pdf", "timeout": 180},
    )
    send.assert_called_with(
        "export_atlas",
        {
            "layout_name": "Map1",
            "output_path": "/out.pdf",
            "format": "pdf",
            "dpi": 300,
            "timeout": 180,
        },
        timeout=185,
    )

    await analysis_fn(
        ctx=ctx,
        action="raster_calculator",
        params={"expression": '"dem@1"', "output_path": "/out.tif", "timeout": 120},
    )
    send.assert_called_with(
        "raster_calculator",
        {
            "expression": '"dem@1"',
            "output_path": "/out.tif",
            "reference_layer": None,
            "timeout": 120,
        },
        timeout=125,
    )

    # Out-of-range timeouts rejected via checked_timeout
    with pytest.raises(ToolError, match="timeout"):
        await render_fn(
            ctx=ctx,
            action="export_atlas",
            params={"layout_name": "Map1", "output_path": "/out.pdf", "timeout": 0},
        )
    with pytest.raises(ToolError, match="timeout"):
        await analysis_fn(
            ctx=ctx,
            action="raster_calculator",
            params={"expression": '"dem@1"', "output_path": "/out.tif", "timeout": 601},
        )


@pytest.mark.asyncio
async def test_compound_batch_enforces_limits_and_shared_param_validation():
    from qgis_mcp.protocol import MAX_BATCH_COMMANDS

    send = AsyncMock(return_value=[])
    confirm = AsyncMock(return_value=True)
    mcp = FastMCP("compound-batch-validation-test")
    register_compound_tools(mcp, _send=send, _confirm_destructive=confirm)
    ctx = make_ctx()
    batch_fn = mcp._tool_manager.get_tool("batch").fn

    with pytest.raises(ToolError, match=f"maximum of {MAX_BATCH_COMMANDS}"):
        await batch_fn(
            ctx=ctx,
            action="execute",
            params={"commands": [{"type": "ping"}] * (MAX_BATCH_COMMANDS + 1)},
        )

    for bad_commands in (
        "not-a-list",
        [{"type": ["ping"]}],
        [{"type": "ping", "model_cls": "x"}],
        [{"type": "ping", "self": "x"}],
        [{"type": "render_map", "params": {"width": 10001}}],
        [
            {
                "type": "export_layout",
                "params": {"layout_name": "Map1", "path": "/tmp/a.pdf", "dpi": 1},
            }
        ],
    ):
        with pytest.raises(ToolError):
            await batch_fn(ctx=ctx, action="execute", params={"commands": bad_commands})

    send.assert_not_called()


@pytest.mark.asyncio
async def test_compound_raster_exact_stats_forwarding():
    """layer:get_raster_info and style:set_raster default exact_stats=False and forward True."""
    send = AsyncMock(return_value={"ok": True})
    mcp = FastMCP("compound-raster-stats-test")
    register_compound_tools(mcp, _send=send, _confirm_destructive=AsyncMock(return_value=True))

    await mcp.call_tool("layer", {"action": "get_raster_info", "params": {"layer_id": "dem"}})
    assert send.call_args[0][:2] == (
        "get_raster_info",
        {"layer_id": "dem", "exact_stats": False},
    )

    await mcp.call_tool(
        "layer",
        {"action": "get_raster_info", "params": {"layer_id": "dem", "exact_stats": True}},
    )
    assert send.call_args[0][:2] == (
        "get_raster_info",
        {"layer_id": "dem", "exact_stats": True},
    )

    await mcp.call_tool(
        "style",
        {
            "action": "set_raster",
            "params": {"layer_id": "dem", "style_type": "singleband_pseudocolor"},
        },
    )
    assert send.call_args[0][0] == "set_raster_style"
    assert send.call_args[0][1]["exact_stats"] is False

    await mcp.call_tool(
        "style",
        {
            "action": "set_raster",
            "params": {
                "layer_id": "dem",
                "style_type": "multiband_color",
                "exact_stats": True,
            },
        },
    )
    assert send.call_args[0][0] == "set_raster_style"
    assert send.call_args[0][1]["exact_stats"] is True


@pytest.mark.asyncio
async def test_compound_connection_layout_and_3d_timeout_propagation():
    send = AsyncMock(return_value={"ok": True, "base64_data": "iVBOR=="})
    mcp = FastMCP("compound-timeout-propagation-test")
    register_compound_tools(mcp, _send=send, _confirm_destructive=AsyncMock(return_value=True))
    ctx = make_ctx()
    conn_fn = mcp._tool_manager.get_tool("connection").fn
    canvas_fn = mcp._tool_manager.get_tool("canvas").fn
    render_fn = mcp._tool_manager.get_tool("render").fn

    # connection:import_layer defaults to 60s, forwards explicit timeout + 5s socket grace
    await conn_fn(
        ctx=ctx,
        action="import_layer",
        params={"layer_id": "l1", "provider": "postgres", "connection": "pg", "table": "t"},
    )
    assert send.call_args == (
        (
            "import_layer_to_connection",
            {
                "layer_id": "l1",
                "provider": "postgres",
                "connection": "pg",
                "table": "t",
                "schema": None,
                "overwrite": False,
            },
        ),
        {"timeout": 60},
    )

    await conn_fn(
        ctx=ctx,
        action="import_layer",
        params={
            "layer_id": "l1",
            "provider": "postgres",
            "connection": "pg",
            "table": "t",
            "timeout": 90,
        },
    )
    assert send.call_args[0][1]["timeout"] == 90
    assert send.call_args[1]["timeout"] == 95

    # connection:execute_sql forwards explicit timeout + 5s socket grace
    await conn_fn(
        ctx=ctx,
        action="execute_sql",
        params={"provider": "postgres", "connection": "pg", "sql": "SELECT 1", "timeout": 120},
    )
    assert send.call_args == (
        (
            "execute_connection_sql",
            {
                "provider": "postgres",
                "connection": "pg",
                "sql": "SELECT 1",
                "limit": 100,
                "timeout": 120,
            },
        ),
        {"timeout": 125},
    )

    # render:export_layout defaults to 60s and uses timeout + 5s without forwarding timeout key
    await render_fn(
        ctx=ctx,
        action="export_layout",
        params={"layout_name": "Map1", "path": "/tmp/a.png", "format": "png"},
    )
    assert send.call_args == (
        (
            "export_layout",
            {"layout_name": "Map1", "path": "/tmp/a.png", "format": "png", "dpi": 300},
        ),
        {"timeout": 60},
    )

    await render_fn(
        ctx=ctx,
        action="export_layout",
        params={"layout_name": "Map1", "path": "/tmp/a.png", "timeout": 150},
    )
    assert "timeout" not in send.call_args[0][1]
    assert send.call_args[1]["timeout"] == 155

    # canvas:screenshot_3d defaults to 60s and uses timeout + 5s without forwarding timeout key
    await canvas_fn(ctx=ctx, action="screenshot_3d", params={"dpi": 150})
    assert send.call_args == (("get_3d_screenshot", {"dpi": 150}), {"timeout": 60})

    await canvas_fn(ctx=ctx, action="screenshot_3d", params={"dpi": 150, "timeout": 100})
    assert send.call_args == (("get_3d_screenshot", {"dpi": 150}), {"timeout": 105})

    # Invalid timeout rejected before send
    send.reset_mock()
    for fn, action, params in (
        (
            conn_fn,
            "import_layer",
            {
                "layer_id": "l1",
                "provider": "postgres",
                "connection": "pg",
                "table": "t",
                "timeout": 0,
            },
        ),
        (
            conn_fn,
            "execute_sql",
            {"provider": "postgres", "connection": "pg", "sql": "SELECT 1", "timeout": 601},
        ),
        (
            render_fn,
            "export_layout",
            {"layout_name": "Map1", "path": "/tmp/a.png", "timeout": -1},
        ),
        (canvas_fn, "screenshot_3d", {"dpi": 96, "timeout": True}),
    ):
        with pytest.raises(ToolError, match="timeout"):
            await fn(ctx=ctx, action=action, params=params)
    send.assert_not_called()
