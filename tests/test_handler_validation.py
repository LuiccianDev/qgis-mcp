"""Unit tests for shared validators, deadline constructors, and hardened handlers."""

import math
import sys
from unittest.mock import MagicMock

import pytest

# ---------------------------------------------------------------------------
# Named cap constants & limits.py alignment with src/qgis_mcp/validation.py
# ---------------------------------------------------------------------------


def test_limits_constants_align_with_mcp_validation_bounds(plugin_handlers):
    from qgis_listener import limits

    assert limits.MAX_TIMEOUT == 600.0
    assert limits.MIN_LAYER_LIMIT == 1
    assert limits.MAX_LAYER_LIMIT == 500
    assert limits.MAX_LAYER_OFFSET == 100_000
    assert limits.MIN_MESSAGE_LOG_LIMIT == 1
    assert limits.MAX_MESSAGE_LOG_LIMIT == 1000
    assert limits.MIN_UNDO_STEPS == 1
    assert limits.MAX_UNDO_STEPS == 1000
    assert limits.MIN_3D_DPI == 10
    assert limits.MAX_3D_DPI == 600
    assert limits.MIN_LAYOUT_TABLE_ROWS == 1
    assert limits.MAX_LAYOUT_TABLE_ROWS == 1000
    assert limits.MIN_RASTER_CLASSES == 1
    assert limits.MAX_RASTER_CLASSES == 100
    assert limits.MAX_FONT_SIZE == 500.0


# ---------------------------------------------------------------------------
# Deadline constructors: CooperativeDeadline & ResponsiveFeedback
# ---------------------------------------------------------------------------

_BAD_TIMEOUTS = [
    "inf",
    "-inf",
    "nan",
    float("inf"),
    float("-inf"),
    float("nan"),
    0,
    -1,
    -0.5,
    True,
    False,
    601,
    1e12,
    "not-a-number",
    None,
]


@pytest.mark.parametrize("bad_budget", _BAD_TIMEOUTS)
def test_responsive_feedback_rejects_invalid_budget(plugin_handlers, bad_budget):
    base = plugin_handlers.base
    with pytest.raises(base.CommandError, match="timeout"):
        base.ResponsiveFeedback(bad_budget)


@pytest.mark.parametrize("bad_timeout", _BAD_TIMEOUTS)
def test_cooperative_deadline_rejects_invalid_timeout(plugin_handlers, bad_timeout):
    base = plugin_handlers.base
    with pytest.raises(base.CommandError, match="timeout"):
        base.CooperativeDeadline("op", timeout=bad_timeout)


@pytest.mark.parametrize("bad_interval", [0, -0.1, "nan", "inf", True, 601, "bad"])
def test_cooperative_deadline_rejects_invalid_pump_interval(plugin_handlers, bad_interval):
    base = plugin_handlers.base
    with pytest.raises(base.CommandError, match="pump_interval"):
        base.CooperativeDeadline("op", timeout=10.0, pump_interval=bad_interval)


def test_deadline_constructors_accept_valid_bounds(plugin_handlers):
    base = plugin_handlers.base
    fb = base.ResponsiveFeedback(600)
    assert fb.budget == 600.0
    dl = base.CooperativeDeadline("op", timeout=0.5, pump_interval=0.05)
    assert dl.timeout == 0.5


# ---------------------------------------------------------------------------
# Timeout validation in export_atlas & raster_calculator
# ---------------------------------------------------------------------------

_BAD_HANDLER_TIMEOUTS = ["inf", "nan", -1, 0, True, False, 601, 1e12, "bad"]


@pytest.mark.parametrize("bad_timeout", _BAD_HANDLER_TIMEOUTS)
def test_export_atlas_rejects_invalid_timeout_before_execution(
    plugin_handlers, monkeypatch, bad_timeout
):
    layout_mod = plugin_handlers.layout
    base_mod = plugin_handlers.base

    class Server(layout_mod.LayoutHandlers, base_mod.HandlerBase):
        pass

    server = Server()
    get_layout = MagicMock(side_effect=AssertionError("_get_layout must not be called"))
    monkeypatch.setattr(server, "_get_layout", get_layout)

    with pytest.raises(base_mod.CommandError, match="timeout"):
        server.export_atlas("Map1", "/tmp/out.pdf", timeout=bad_timeout)

    get_layout.assert_not_called()


@pytest.mark.parametrize("bad_timeout", _BAD_HANDLER_TIMEOUTS)
def test_raster_calculator_rejects_invalid_timeout_before_execution(
    plugin_handlers, monkeypatch, bad_timeout
):
    proc_mod = plugin_handlers.processing
    base_mod = plugin_handlers.base

    class Server(proc_mod.ProcessingHandlers, base_mod.HandlerBase):
        pass

    server = Server()
    entries_mock = MagicMock(side_effect=AssertionError("_raster_calc_entries must not be called"))
    monkeypatch.setattr(server, "_raster_calc_entries", entries_mock)

    with pytest.raises(base_mod.CommandError, match="timeout"):
        server.raster_calculator('"dem@1" * 2', "/tmp/out.tif", timeout=bad_timeout)

    entries_mock.assert_not_called()


# ---------------------------------------------------------------------------
# Layout item geometry, font_size, and max_rows
# ---------------------------------------------------------------------------

_BAD_COORDS = ["inf", "nan", float("nan"), True, -100001.0, 100001.0, "bad"]
_BAD_SIZES = ["inf", "nan", float("inf"), True, 0, -5, 0.05, 100001.0, "bad"]


@pytest.fixture
def layout_server(plugin_handlers, monkeypatch):
    layout_mod = plugin_handlers.layout
    base_mod = plugin_handlers.base

    class Server(layout_mod.LayoutHandlers, base_mod.HandlerBase):
        pass

    server = Server()
    layout = MagicMock()
    monkeypatch.setattr(server, "_get_layout", MagicMock(return_value=layout))
    monkeypatch.setattr(server, "_layer", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr(server, "_get_vector_layer", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr(server, "_find_layout_map", MagicMock(return_value=None))
    return server, layout


@pytest.mark.parametrize(
    ("method", "extra_args"),
    [
        ("add_layout_label", {"text": "Title"}),
        ("add_layout_legend", {}),
        ("add_layout_scalebar", {}),
        ("add_layout_picture", {"path": "/tmp/logo.png"}),
        ("add_layout_table", {"layer_id": "v1"}),
    ],
)
@pytest.mark.parametrize(
    ("param", "bad_value"),
    [
        ("x", "inf"),
        ("x", True),
        ("x", 100001),
        ("y", "nan"),
        ("y", -100001),
        ("width", 0),
        ("width", -10),
        ("width", True),
        ("height", "inf"),
        ("height", 100001),
    ],
)
def test_add_layout_items_reject_invalid_geometry(
    plugin_handlers, layout_server, method, extra_args, param, bad_value
):
    server, layout = layout_server
    kwargs = {"layout_name": "L1", **extra_args, param: bad_value}

    with pytest.raises(plugin_handlers.base.CommandError, match=param):
        getattr(server, method)(**kwargs)

    layout.addLayoutItem.assert_not_called()
    layout.addMultiFrame.assert_not_called()


@pytest.mark.parametrize("bad_font", [0, -1, True, False, "nan", "inf", 501, "abc"])
def test_add_layout_label_and_style_label_reject_invalid_font_size(
    plugin_handlers, layout_server, bad_font
):
    server, layout = layout_server
    with pytest.raises(plugin_handlers.base.CommandError, match="font_size"):
        server.add_layout_label("L1", "Hello", font_size=bad_font)
    layout.addLayoutItem.assert_not_called()

    with pytest.raises(plugin_handlers.base.CommandError, match="font_size"):
        plugin_handlers.layout.LayoutHandlers._style_label(MagicMock(), "#000000", bad_font)


def test_style_label_accepts_valid_font_size_on_modern_and_legacy_paths(plugin_handlers):
    layout_cls = plugin_handlers.layout.LayoutHandlers

    # Modern QgsTextFormat path
    fmt = MagicMock()
    modern_label = MagicMock()
    modern_label.textFormat.return_value = fmt
    layout_cls._style_label(modern_label, "#112233", 14.5)
    fmt.setSize.assert_called_once_with(14.5)
    modern_label.setTextFormat.assert_called_once_with(fmt)

    # Legacy fallback path (no setTextFormat)
    font = MagicMock()

    class LegacyLabel:
        def setFontColor(self, c):
            self.color = c

        def font(self):
            return font

        def setFont(self, f):
            self.applied_font = f

    legacy = LegacyLabel()
    layout_cls._style_label(legacy, "#112233", 0.5)
    font.setPointSize.assert_called_once_with(1)


@pytest.mark.parametrize("bad_rows", [0, -5, True, False, 1.5, "abc", 1001])
def test_add_layout_table_rejects_invalid_max_rows(plugin_handlers, layout_server, bad_rows):
    server, layout = layout_server
    with pytest.raises(plugin_handlers.base.CommandError, match="max_rows"):
        server.add_layout_table("L1", "v1", max_rows=bad_rows)
    layout.addMultiFrame.assert_not_called()


def test_add_layout_table_accepts_valid_inputs(plugin_handlers, layout_server, monkeypatch):
    server, _layout = layout_server
    table = MagicMock()
    frame = MagicMock()
    frame.uuid.return_value = "frame-uuid"
    table_cls = MagicMock()
    table_cls.create.return_value = table
    monkeypatch.setattr(
        sys.modules["qgis.core"], "QgsLayoutItemAttributeTable", table_cls, raising=False
    )
    monkeypatch.setattr(
        sys.modules["qgis.core"], "QgsLayoutFrame", lambda _l, _t: frame, raising=False
    )

    res = server.add_layout_table("L1", "v1", x=5, y=10, width=100, height=50, max_rows=25)
    assert res == {"ok": True, "uuid": "frame-uuid"}
    table.setMaximumNumberOfFeatures.assert_called_once_with(25)


# ---------------------------------------------------------------------------
# Layer handlers: set_layer_property, set_layer_labeling, get_layers
# ---------------------------------------------------------------------------


@pytest.fixture
def layers_env(plugin_handlers, monkeypatch):
    layers_mod = plugin_handlers.layers
    base_mod = plugin_handlers.base

    layer = MagicMock()
    layer.id.return_value = "lid"
    layer.name.return_value = "Roads"

    project = MagicMock()
    project.mapLayers.return_value = {"lid": layer}
    project.mapLayer.return_value = layer
    monkeypatch.setattr(layers_mod, "QgsProject", MagicMock(instance=lambda: project))
    monkeypatch.setattr(base_mod, "QgsProject", MagicMock(instance=lambda: project))

    class Server(layers_mod.LayerHandlers, base_mod.HandlerBase):
        iface = MagicMock()

    server = Server()
    monkeypatch.setattr(server, "_layer", lambda _lid: layer)
    monkeypatch.setattr(server, "_get_vector_layer", lambda _lid: layer)
    return server, layer, project


@pytest.mark.parametrize("bad_opacity", [True, False, "nan", "inf", "-inf", -0.1, 1.1, "bad"])
def test_set_layer_property_rejects_invalid_opacity(plugin_handlers, layers_env, bad_opacity):
    server, layer, _ = layers_env
    with pytest.raises(plugin_handlers.base.CommandError, match="opacity"):
        server.set_layer_property("lid", "opacity", bad_opacity)
    layer.setOpacity.assert_not_called()


@pytest.mark.parametrize("prop", ["min_scale", "max_scale"])
@pytest.mark.parametrize("bad_scale", [True, False, "nan", "inf", "-inf", -1, -0.01, "bad"])
def test_set_layer_property_rejects_invalid_scales(plugin_handlers, layers_env, prop, bad_scale):
    server, layer, _ = layers_env
    with pytest.raises(plugin_handlers.base.CommandError, match=prop):
        server.set_layer_property("lid", prop, bad_scale)
    layer.setMinimumScale.assert_not_called()
    layer.setMaximumScale.assert_not_called()


def test_set_layer_property_accepts_valid_opacity_and_scales(layers_env):
    server, layer, _ = layers_env
    assert server.set_layer_property("lid", "opacity", 0.5)["value"] == 0.5
    assert server.set_layer_property("lid", "opacity", 0)["value"] == 0.0
    assert server.set_layer_property("lid", "opacity", 1)["value"] == 1.0
    assert server.set_layer_property("lid", "min_scale", 0)["value"] == 0.0
    assert server.set_layer_property("lid", "max_scale", 50000)["value"] == 50000.0
    assert layer.setOpacity.call_count == 3
    layer.setMinimumScale.assert_called_once_with(0.0)
    layer.setMaximumScale.assert_called_once_with(50000.0)


@pytest.mark.parametrize("bad_font", [0, -2, True, False, "nan", "inf", 501, "bad"])
def test_set_layer_labeling_rejects_invalid_font_size(plugin_handlers, layers_env, bad_font):
    server, layer, _ = layers_env
    with pytest.raises(plugin_handlers.base.CommandError, match="font_size"):
        server.set_layer_labeling("lid", enabled=True, field_name="name", font_size=bad_font)
    layer.setLabeling.assert_not_called()


def test_set_layer_labeling_accepts_valid_font_size(layers_env):
    server, layer, _ = layers_env
    res = server.set_layer_labeling("lid", enabled=True, field_name="name", font_size=12.5)
    assert res["ok"] is True
    layer.setLabeling.assert_called_once()


@pytest.mark.parametrize(
    ("kwargs", "expected_field"),
    [
        ({"limit": 0}, "limit"),
        ({"limit": -1}, "limit"),
        ({"limit": 501}, "limit"),
        ({"limit": True}, "limit"),
        ({"limit": 1.5}, "limit"),
        ({"limit": "bad"}, "limit"),
        ({"offset": -1}, "offset"),
        ({"offset": 100_001}, "offset"),
        ({"offset": False}, "offset"),
        ({"offset": 2.5}, "offset"),
        ({"offset": "bad"}, "offset"),
    ],
)
def test_get_layers_rejects_invalid_pagination(plugin_handlers, layers_env, kwargs, expected_field):
    server, _, _ = layers_env
    with pytest.raises(plugin_handlers.base.CommandError, match=expected_field):
        server.get_layers(**kwargs)


# ---------------------------------------------------------------------------
# Project handler: add_bookmark
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "coords",
    [
        ("nan", 0, 1, 1),
        (0, "inf", 1, 1),
        (True, 0, 1, 1),
        (0, 0, False, 1),
        (0, 0, "bad", 1),
        (10, 0, 5, 10),  # inverted xmin > xmax
        (0, 10, 10, 5),  # inverted ymin > ymax
        (5, 0, 5, 10),  # degenerate xmin == xmax
        (0, 5, 10, 5),  # degenerate ymin == ymax
    ],
)
def test_add_bookmark_rejects_invalid_extent(plugin_handlers, monkeypatch, coords):
    project_mod = plugin_handlers.project
    base_mod = plugin_handlers.base

    project = MagicMock()
    monkeypatch.setattr(project_mod, "QgsProject", MagicMock(instance=lambda: project))

    class Server(project_mod.ProjectHandlers, base_mod.HandlerBase):
        pass

    with pytest.raises(base_mod.CommandError, match="bookmark extent"):
        Server().add_bookmark("bm1", *coords)

    project.bookmarkManager.return_value.addBookmark.assert_not_called()


# ---------------------------------------------------------------------------
# Canvas handler: get_3d_screenshot
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "expected_field"),
    [
        ({"view_index": True}, "view_index"),
        ({"view_index": -1}, "view_index"),
        ({"view_index": 1.5}, "view_index"),
        ({"view_index": "bad"}, "view_index"),
        ({"dpi": True}, "dpi"),
        ({"dpi": 9}, "dpi"),
        ({"dpi": 601}, "dpi"),
        ({"dpi": 0}, "dpi"),
        ({"dpi": -50}, "dpi"),
        ({"dpi": 96.5}, "dpi"),
        ({"dpi": "bad"}, "dpi"),
    ],
)
def test_get_3d_screenshot_rejects_invalid_ints(plugin_handlers, kwargs, expected_field):
    canvas_mod = plugin_handlers.canvas
    base_mod = plugin_handlers.base

    class Server(canvas_mod.CanvasHandlers, base_mod.HandlerBase):
        iface = MagicMock()

    with pytest.raises(base_mod.CommandError, match=expected_field):
        Server().get_3d_screenshot(**kwargs)


# ---------------------------------------------------------------------------
# System handler: get_message_log
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_limit", [0, -1, 1001, True, False, 1.5, "bad"])
def test_get_message_log_rejects_invalid_limit(plugin_handlers, bad_limit):
    sys_mod = plugin_handlers.system
    base_mod = plugin_handlers.base

    class Server(sys_mod.SystemHandlers, base_mod.HandlerBase):
        def __init__(self):
            self._message_log = [{"tag": "t", "message": "m", "level": "info", "timestamp": "now"}]

    with pytest.raises(base_mod.CommandError, match="limit"):
        Server().get_message_log(limit=bad_limit)


def test_get_message_log_accepts_valid_limit(plugin_handlers):
    sys_mod = plugin_handlers.system
    base_mod = plugin_handlers.base

    class Server(sys_mod.SystemHandlers, base_mod.HandlerBase):
        def __init__(self):
            self._message_log = [
                {"tag": "t", "message": f"m{i}", "level": "info", "timestamp": "now"}
                for i in range(5)
            ]

    res = Server().get_message_log(limit=2)
    assert res["count"] == 2
    assert res["total"] == 5
    assert res["truncated"] is True


# ---------------------------------------------------------------------------
# Features handler: undo_edits & redo_edits
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["undo_edits", "redo_edits"])
@pytest.mark.parametrize("bad_steps", [0, -1, 1001, True, False, 1.5, "bad"])
def test_undo_redo_reject_invalid_steps(plugin_handlers, method, bad_steps):
    feat_mod = plugin_handlers.features
    base_mod = plugin_handlers.base

    class Server(feat_mod.FeatureHandlers, base_mod.HandlerBase):
        pass

    server = Server()
    with pytest.raises(base_mod.CommandError, match="steps"):
        getattr(server, method)("v1", steps=bad_steps)


def test_undo_edits_accepts_valid_steps(plugin_handlers, monkeypatch):
    feat_mod = plugin_handlers.features
    base_mod = plugin_handlers.base

    stack = MagicMock()
    stack.canUndo.side_effect = [True, True, False]
    stack.canRedo.return_value = True
    layer = MagicMock()
    layer.undoStack.return_value = stack

    class Server(feat_mod.FeatureHandlers, base_mod.HandlerBase):
        pass

    server = Server()
    monkeypatch.setattr(server, "_get_vector_layer", lambda _lid: layer)
    res = server.undo_edits("v1", steps=2)
    assert res["undone"] == 2
    assert res["requested"] == 2


# ---------------------------------------------------------------------------
# Style handler: set_raster_style (classes & bands)
# ---------------------------------------------------------------------------


@pytest.fixture
def raster_style_server(plugin_handlers, monkeypatch):
    style_mod = plugin_handlers.style
    base_mod = plugin_handlers.base

    provider = MagicMock()
    provider.bandCount.return_value = 3
    layer = MagicMock()
    layer.dataProvider.return_value = provider

    class Server(style_mod.StyleHandlers, base_mod.HandlerBase):
        pass

    server = Server()
    monkeypatch.setattr(server, "_get_raster_layer", lambda _lid: layer)
    monkeypatch.setattr(server, "_band_range", lambda *_a, **_kw: (0.0, 100.0))
    monkeypatch.setattr(server, "_color_ramp", lambda _name: MagicMock())
    return server, layer


@pytest.mark.parametrize("bad_classes", [0, -1, 101, True, False, 2.5, "bad"])
def test_set_raster_style_rejects_invalid_classes(
    plugin_handlers, raster_style_server, bad_classes
):
    server, layer = raster_style_server
    with pytest.raises(plugin_handlers.base.CommandError, match="classes"):
        server.set_raster_style("r1", "singleband_pseudocolor", classes=bad_classes)
    layer.setRenderer.assert_not_called()


@pytest.mark.parametrize("bad_band", [True, False, 1.5, "bad", 0, 4])
def test_set_raster_style_rejects_invalid_band(plugin_handlers, raster_style_server, bad_band):
    server, layer = raster_style_server
    with pytest.raises(plugin_handlers.base.CommandError, match="band"):
        server.set_raster_style("r1", "singleband_gray", band=bad_band)
    layer.setRenderer.assert_not_called()


def test_set_raster_style_accepts_valid_pseudocolor(raster_style_server):
    server, layer = raster_style_server
    res = server.set_raster_style("r1", "singleband_pseudocolor", band=1, classes=5)
    assert res["ok"] is True
    assert res["applied"]["classes"] == 5
    layer.setRenderer.assert_called_once()


# ---------------------------------------------------------------------------
# Processing handler: sample_raster_values (band)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_band", [True, False, 1.5, "bad", 0, 4])
def test_sample_raster_values_rejects_invalid_band(plugin_handlers, monkeypatch, bad_band):
    proc_mod = plugin_handlers.processing
    base_mod = plugin_handlers.base

    layer = MagicMock()
    layer.bandCount.return_value = 3

    class Server(proc_mod.ProcessingHandlers, base_mod.HandlerBase):
        pass

    server = Server()
    monkeypatch.setattr(server, "_get_raster_layer", lambda _lid: layer)

    with pytest.raises(base_mod.CommandError, match=r"[Bb]and"):
        server.sample_raster_values("r1", [[0, 0]], band=bad_band)


# ---------------------------------------------------------------------------
# End-to-end _dispatch check: malformed inputs never return internal=True
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cmd_type", "params"),
    [
        ("get_layers", {"limit": "bad"}),
        ("get_layers", {"offset": -5}),
        ("get_message_log", {"limit": True}),
        ("get_message_log", {"limit": 5000}),
        ("undo_edits", {"layer_id": "v1", "steps": 0}),
        ("redo_edits", {"layer_id": "v1", "steps": True}),
        ("get_3d_screenshot", {"dpi": "bad"}),
        ("get_3d_screenshot", {"view_index": -1}),
        ("export_atlas", {"layout_name": "L", "output_path": "/tmp/a.pdf", "timeout": "inf"}),
        (
            "raster_calculator",
            {"expression": '"a@1"', "output_path": "/tmp/a.tif", "timeout": "nan"},
        ),
        ("add_layout_label", {"layout_name": "L", "text": "hi", "font_size": "nan"}),
        ("add_layout_table", {"layout_name": "L", "layer_id": "v1", "max_rows": 0}),
        ("add_bookmark", {"name": "b", "xmin": 10, "ymin": 0, "xmax": 5, "ymax": 10}),
    ],
)
def test_dispatch_returns_clean_client_error_without_internal_flag(
    plugin_handlers, cmd_type, params
):
    import qgis_listener.server as server_mod

    srv = server_mod.QgisMCPServer()
    resp = srv._dispatch({"type": cmd_type, "params": params})
    assert resp["status"] == "error"
    assert not resp.get("internal"), f"Unexpected internal error for {cmd_type}: {resp}"
    assert math.isfinite(1.0)  # keep math imported for explicit sanity checks


# ---------------------------------------------------------------------------
# Local output-path validation on file-writing handlers
# ---------------------------------------------------------------------------

_BAD_OUTPUT_PATHS = [
    None,
    123,
    "",
    "   ",
    r"\\127.0.0.1\share\canary.png",
    "//127.0.0.1/share/canary.png",
    r"\/127.0.0.1/share/canary.png",
    "/vsicurl/http://127.0.0.1/canary.tif",
    "/vsis3/bucket/canary.tif",
    "%2fvsicurl%2fhttp://127.0.0.1/canary.tif",
    "&#47;vsicurl&#47;http://127.0.0.1/canary.tif",
    "%5c%5c127.0.0.1%5cshare%5ccanary.png",
    "&#92;&#92;127.0.0.1&#92;share&#92;canary.png",
    "http://127.0.0.1/canary.tif",
    "https://example.com/canary.png",
    "file:///tmp/canary.png",
    "/tmp/out\x00.png",
    "/tmp/out\n.png",
    "/tmp/out\r.png",
    "/tmp/out%00.png",
]


@pytest.mark.parametrize(
    "good_path",
    [
        "/tmp/map.pdf",
        r"C:\exports\map.pdf",
        "D:/exports/out.tif",
        "relative/out.gpkg",
    ],
)
def test_validate_local_output_path_accepts_valid_local_paths(plugin_handlers, good_path):
    plugin_handlers.base.HandlerBase._validate_local_output_path(good_path)


@pytest.mark.parametrize("bad_path", _BAD_OUTPUT_PATHS)
def test_validate_local_output_path_rejects_unsafe_paths(plugin_handlers, bad_path):
    base_mod = plugin_handlers.base
    with pytest.raises(base_mod.CommandError):
        base_mod.HandlerBase._validate_local_output_path(bad_path)


@pytest.mark.parametrize(
    "bad_path",
    [
        r"\\127.0.0.1\share\canary.png",
        "//127.0.0.1/share/canary.png",
        "/vsicurl/http://127.0.0.1/canary.tif",
        "http://127.0.0.1/canary.tif",
        "/tmp/canary\x00.png",
        "/tmp/canary\n.png",
    ],
)
def test_file_writing_handlers_reject_unsafe_output_paths_before_sinks(
    plugin_handlers, monkeypatch, bad_path
):
    base_mod = plugin_handlers.base
    layout_mod = plugin_handlers.layout
    canvas_mod = plugin_handlers.canvas
    proc_mod = plugin_handlers.processing

    # 1. export_atlas: rejects before _get_layout / os.makedirs / QgsLayoutExporter
    class LayoutServer(layout_mod.LayoutHandlers, base_mod.HandlerBase):
        pass

    layout_srv = LayoutServer()
    get_layout = MagicMock(side_effect=AssertionError("_get_layout must not be called"))
    makedirs = MagicMock(side_effect=AssertionError("os.makedirs must not be called"))
    monkeypatch.setattr(layout_srv, "_get_layout", get_layout)
    monkeypatch.setattr(layout_mod.os, "makedirs", makedirs)
    with pytest.raises(base_mod.CommandError):
        layout_srv.export_atlas("AtlasLayout", bad_path, format="png")
    get_layout.assert_not_called()
    makedirs.assert_not_called()

    # 2. render_map_base64: rejects before _canvas / rendering / img.save
    class CanvasServer(canvas_mod.CanvasHandlers, base_mod.HandlerBase):
        pass

    canvas_srv = CanvasServer()
    canvas_fn = MagicMock(side_effect=AssertionError("_canvas must not be called"))
    monkeypatch.setattr(canvas_srv, "_canvas", canvas_fn)
    with pytest.raises(base_mod.CommandError):
        canvas_srv.render_map_base64(width=64, height=64, path=bad_path)
    canvas_fn.assert_not_called()

    # 3. raster_calculator, zonal_statistics, spatial_join: reject before sinks
    class ProcServer(proc_mod.ProcessingHandlers, base_mod.HandlerBase):
        pass

    proc_srv = ProcServer()
    calc_entries = MagicMock(side_effect=AssertionError("_raster_calc_entries must not be called"))
    get_vec = MagicMock(side_effect=AssertionError("_get_vector_layer must not be called"))
    run_alg = MagicMock(side_effect=AssertionError("_run_alg_with_warnings must not be called"))
    monkeypatch.setattr(proc_srv, "_raster_calc_entries", calc_entries)
    monkeypatch.setattr(proc_srv, "_get_vector_layer", get_vec)
    monkeypatch.setattr(proc_srv, "_run_alg_with_warnings", run_alg)

    with pytest.raises(base_mod.CommandError):
        proc_srv.raster_calculator('"dem@1" * 1', bad_path)
    with pytest.raises(base_mod.CommandError):
        proc_srv.zonal_statistics("poly_1", "rast_1", output_path=bad_path)
    with pytest.raises(base_mod.CommandError):
        proc_srv.spatial_join("t_1", "j_1", output_path=bad_path)

    calc_entries.assert_not_called()
    get_vec.assert_not_called()
    run_alg.assert_not_called()


def test_optional_in_memory_defaults_still_work_in_processing_handlers(
    plugin_handlers, monkeypatch
):
    base_mod = plugin_handlers.base
    proc_mod = plugin_handlers.processing

    class ProcServer(proc_mod.ProcessingHandlers, base_mod.HandlerBase):
        pass

    proc_srv = ProcServer()
    vec = MagicMock()
    vec.featureCount.return_value = 2
    rast = MagicMock()
    captured = []

    def fake_run(alg, params):
        captured.append((alg, dict(params)))
        return {"OUTPUT": params["OUTPUT"], "JOINED_COUNT": 2}, {}

    monkeypatch.setattr(proc_srv, "_get_vector_layer", lambda _lid: vec)
    monkeypatch.setattr(proc_srv, "_get_raster_layer", lambda _lid: rast)
    monkeypatch.setattr(proc_srv, "_run_alg_with_warnings", fake_run)

    zonal_res = proc_srv.zonal_statistics("poly_1", "rast_1")
    join_res = proc_srv.spatial_join("t_1", "j_1")

    assert zonal_res["output"] == "memory:zonal_stats"
    assert join_res["output"] == "memory:joined"
    assert captured[0][1]["OUTPUT"] == "memory:zonal_stats"
    assert captured[1][1]["OUTPUT"] == "memory:joined"
