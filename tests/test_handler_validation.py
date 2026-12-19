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
# Base helper: _require_dict
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_value", [None, 123, "abc", [], True, False])
def test_require_dict_rejects_non_dicts(plugin_handlers, bad_value):
    base = plugin_handlers.base
    with pytest.raises(base.CommandError, match="parameters must be a dict"):
        base.HandlerBase._require_dict(bad_value, "parameters")


def test_require_dict_accepts_dicts(plugin_handlers):
    base = plugin_handlers.base
    assert base.HandlerBase._require_dict({}, "parameters") == {}
    assert base.HandlerBase._require_dict({"a": 1}, "parameters") == {"a": 1}


# ---------------------------------------------------------------------------
# Processing handler: start_processing_job, _prepare_job_parameters,
# _make_input_definition, run_model
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_algorithm", [None, 123, [], {}, True])
def test_start_processing_job_rejects_non_string_algorithm(plugin_handlers, bad_algorithm):
    proc_mod = plugin_handlers.processing
    base_mod = plugin_handlers.base

    class Server(proc_mod.ProcessingHandlers, base_mod.HandlerBase):
        pass

    with pytest.raises(base_mod.CommandError, match="algorithm must be a string"):
        Server().start_processing_job(bad_algorithm, {})


@pytest.mark.parametrize("bad_params", [None, 123, "bad", [], True, False])
def test_start_processing_job_rejects_non_dict_parameters(plugin_handlers, bad_params):
    proc_mod = plugin_handlers.processing
    base_mod = plugin_handlers.base

    class Server(proc_mod.ProcessingHandlers, base_mod.HandlerBase):
        pass

    with pytest.raises(base_mod.CommandError, match="parameters must be a dict"):
        Server().start_processing_job("native:buffer", bad_params)


@pytest.mark.parametrize("bad_params", [None, 123, "bad", [], True])
def test_prepare_job_parameters_rejects_non_dict(plugin_handlers, bad_params):
    proc_mod = plugin_handlers.processing
    base_mod = plugin_handlers.base

    with pytest.raises(base_mod.CommandError, match="parameters must be a dict"):
        proc_mod.ProcessingHandlers._prepare_job_parameters(
            MagicMock(), bad_params, False, MagicMock()
        )


@pytest.mark.parametrize("bad_type", [123, [], {}, True, False, 0])
def test_make_input_definition_rejects_non_string_type(plugin_handlers, bad_type):
    proc_mod = plugin_handlers.processing
    base_mod = plugin_handlers.base

    class Server(proc_mod.ProcessingHandlers, base_mod.HandlerBase):
        pass

    with pytest.raises(base_mod.CommandError, match="input 'type' must be a string"):
        Server()._make_input_definition({"name": "inp", "type": bad_type})


@pytest.mark.parametrize("bad_model", [None, 123, [], {}, True])
def test_run_model_rejects_non_string_model(plugin_handlers, bad_model):
    proc_mod = plugin_handlers.processing
    base_mod = plugin_handlers.base

    class Server(proc_mod.ProcessingHandlers, base_mod.HandlerBase):
        pass

    with pytest.raises(base_mod.CommandError, match="model must be a string"):
        Server().run_model(bad_model)


@pytest.mark.parametrize("bad_params", [[], "", 0, False, 123, "bad"])
def test_run_model_rejects_non_dict_parameters(plugin_handlers, bad_params):
    proc_mod = plugin_handlers.processing
    base_mod = plugin_handlers.base

    class Server(proc_mod.ProcessingHandlers, base_mod.HandlerBase):
        pass

    with pytest.raises(base_mod.CommandError, match="parameters must be a dict"):
        Server().run_model("model:test", parameters=bad_params)


# ---------------------------------------------------------------------------
# Connections handler: _connection & execute_connection_sql
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_provider", [None, 123, [], {}, True])
def test_connection_rejects_non_string_provider(plugin_handlers, bad_provider):
    conn_mod = plugin_handlers.connections
    base_mod = plugin_handlers.base

    class Server(conn_mod.ConnectionHandlers, base_mod.HandlerBase):
        pass

    with pytest.raises(base_mod.CommandError, match="provider must be a string"):
        Server()._connection(bad_provider, "main")


@pytest.mark.parametrize("bad_connection", [None, 123, [], {}, True])
def test_connection_rejects_non_string_connection(plugin_handlers, bad_connection):
    conn_mod = plugin_handlers.connections
    base_mod = plugin_handlers.base

    class Server(conn_mod.ConnectionHandlers, base_mod.HandlerBase):
        pass

    with pytest.raises(base_mod.CommandError, match="connection must be a string"):
        Server()._connection("postgres", bad_connection)


@pytest.mark.parametrize("bad_sql", [None, 123, [], {}, True])
def test_execute_connection_sql_rejects_non_string_sql(plugin_handlers, monkeypatch, bad_sql):
    conn_mod = plugin_handlers.connections
    base_mod = plugin_handlers.base

    class Server(conn_mod.ConnectionHandlers, base_mod.HandlerBase):
        pass

    server = Server()
    conn_mock = MagicMock()
    monkeypatch.setattr(server, "_connection", MagicMock(return_value=conn_mock))

    with pytest.raises(base_mod.CommandError, match="sql must be a string"):
        server.execute_connection_sql("postgres", "main", bad_sql)

    conn_mock.execSql.assert_not_called()


# ---------------------------------------------------------------------------
# Session handler: restore_checkpoint & export_session
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_id", [None, 123, [], {}, True])
def test_restore_checkpoint_rejects_non_string_id(plugin_handlers, bad_id):
    sess_mod = plugin_handlers.session
    base_mod = plugin_handlers.base

    class Server(sess_mod.SessionHandlers, base_mod.HandlerBase):
        def __init__(self):
            self._checkpoints = {}
            self._journal = []
            self._journal_bytes = 0

    with pytest.raises(base_mod.CommandError, match="checkpoint_id must be a string"):
        Server().restore_checkpoint(bad_id)


def test_restore_checkpoint_guards_null_canvas_before_reloading(plugin_handlers, monkeypatch):
    sess_mod = plugin_handlers.session
    base_mod = plugin_handlers.base

    iface = MagicMock()
    iface.mapCanvas.return_value = None

    class Server(sess_mod.SessionHandlers, base_mod.HandlerBase):
        def __init__(self):
            self.iface = iface
            self._checkpoints = {
                "cp1": {
                    "id": "cp1",
                    "name": "before",
                    "created": "2026-01-01",
                    "layer_count": 0,
                    "path": "/tmp/cp1.qgz",
                    "memory": {},
                    "seq": 1,
                }
            }
            self._journal = [{"seq": 2, "cmd": "add_layer", "bytes": 10}]
            self._journal_bytes = 10

    server = Server()
    read_project = MagicMock(side_effect=AssertionError("_read_project must not be called"))
    monkeypatch.setattr(server, "_read_project", read_project)

    with pytest.raises(base_mod.CommandError, match="Map canvas is not available"):
        server.restore_checkpoint("cp1")

    read_project.assert_not_called()
    assert len(server._journal) == 1


@pytest.mark.parametrize("bad_path", [{}, [], 0, False, 123, ["a"]])
def test_export_session_rejects_non_string_path(plugin_handlers, bad_path):
    sess_mod = plugin_handlers.session
    base_mod = plugin_handlers.base

    class Server(sess_mod.SessionHandlers, base_mod.HandlerBase):
        def __init__(self):
            self._journal = []
            self._journal_bytes = 0
            self._journal_truncated = False

    with pytest.raises(base_mod.CommandError, match="path must be a string"):
        Server().export_session(path=bad_path)


def test_export_session_wraps_oserror_without_clearing_journal(
    plugin_handlers, monkeypatch, tmp_path
):
    sess_mod = plugin_handlers.session
    base_mod = plugin_handlers.base

    class Server(sess_mod.SessionHandlers, base_mod.HandlerBase):
        def __init__(self):
            self._journal = [
                {"seq": 1, "command": "ping", "params": {}, "creates": [], "bytes": 10}
            ]
            self._journal_bytes = 10
            self._journal_truncated = False

    server = Server()
    missing_path = str(tmp_path / "no_such_dir" / "session.py")

    with pytest.raises(base_mod.CommandError, match="Failed to write session script"):
        server.export_session(path=missing_path, clear=True)

    assert len(server._journal) == 1


# ---------------------------------------------------------------------------
# Layout handler: add_layout_map, add_layout_legend, export_atlas
# ---------------------------------------------------------------------------


def test_add_layout_map_guards_null_canvas(plugin_handlers, layout_server):
    server, layout = layout_server
    iface = MagicMock()
    iface.mapCanvas.return_value = None
    server.iface = iface

    with pytest.raises(plugin_handlers.base.CommandError, match="Map canvas is not available"):
        server.add_layout_map("L1", 10, 10, 100, 100)

    layout.addLayoutItem.assert_not_called()


@pytest.mark.parametrize("bad_layer_ids", ["layer1", 123, {}, True, False, ("l1",)])
def test_add_layout_legend_rejects_non_list_layer_ids(
    plugin_handlers, layout_server, bad_layer_ids
):
    server, layout = layout_server

    with pytest.raises(plugin_handlers.base.CommandError, match="layer_ids must be a list"):
        server.add_layout_legend("L1", layer_ids=bad_layer_ids)

    layout.addLayoutItem.assert_not_called()


@pytest.mark.parametrize("bad_path", [None, 123, [], {}, True])
def test_export_atlas_rejects_non_string_output_path(plugin_handlers, monkeypatch, bad_path):
    layout_mod = plugin_handlers.layout
    base_mod = plugin_handlers.base

    class Server(layout_mod.LayoutHandlers, base_mod.HandlerBase):
        pass

    server = Server()
    get_layout = MagicMock(side_effect=AssertionError("_get_layout must not be called"))
    monkeypatch.setattr(server, "_get_layout", get_layout)

    with pytest.raises(base_mod.CommandError, match="output_path must be a string"):
        server.export_atlas("Map1", bad_path)

    get_layout.assert_not_called()


def test_export_atlas_wraps_makedirs_oserror(plugin_handlers, monkeypatch):
    layout_mod = plugin_handlers.layout
    base_mod = plugin_handlers.base

    atlas = MagicMock()
    atlas.enabled.return_value = True
    atlas.count.return_value = 1
    layout = MagicMock()
    layout.atlas.return_value = atlas

    class Server(layout_mod.LayoutHandlers, base_mod.HandlerBase):
        pass

    server = Server()
    monkeypatch.setattr(server, "_get_layout", MagicMock(return_value=layout))
    monkeypatch.setattr(
        layout_mod.os, "makedirs", MagicMock(side_effect=PermissionError("read-only"))
    )

    with pytest.raises(base_mod.CommandError, match="Failed to create atlas output directory"):
        server.export_atlas("Map1", "/readonly/atlas", format="png")


# ---------------------------------------------------------------------------
# Project & Layers handlers: pre-mutation null canvas guards
# ---------------------------------------------------------------------------


def test_apply_map_theme_guards_null_canvas_before_applying(plugin_handlers, monkeypatch):
    proj_mod = plugin_handlers.project
    base_mod = plugin_handlers.base

    collection = MagicMock()
    collection.hasMapTheme.return_value = True
    project = MagicMock()
    project.mapThemeCollection.return_value = collection
    qgs_project_cls = MagicMock()
    qgs_project_cls.instance.return_value = project
    monkeypatch.setattr(proj_mod, "QgsProject", qgs_project_cls)

    iface = MagicMock()
    iface.mapCanvas.return_value = None

    class Server(proj_mod.ProjectHandlers, base_mod.HandlerBase):
        def __init__(self):
            self.iface = iface

    with pytest.raises(base_mod.CommandError, match="Map canvas is not available"):
        Server().apply_map_theme("night")

    collection.applyTheme.assert_not_called()


def test_set_layer_property_guards_null_canvas_before_mutating(plugin_handlers, monkeypatch):
    layers_mod = plugin_handlers.layers
    base_mod = plugin_handlers.base

    layer = MagicMock()
    iface = MagicMock()
    iface.mapCanvas.return_value = None

    class Server(layers_mod.LayerHandlers, base_mod.HandlerBase):
        def __init__(self):
            self.iface = iface

    server = Server()
    monkeypatch.setattr(server, "_layer", lambda _lid: layer)

    with pytest.raises(base_mod.CommandError, match="Map canvas is not available"):
        server.set_layer_property("v1", "opacity", 0.5)

    layer.setOpacity.assert_not_called()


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
        ("export_atlas", {"layout_name": "L", "output_path": 123}),
        (
            "raster_calculator",
            {"expression": '"a@1"', "output_path": "/tmp/a.tif", "timeout": "nan"},
        ),
        ("add_layout_label", {"layout_name": "L", "text": "hi", "font_size": "nan"}),
        ("add_layout_legend", {"layout_name": "L", "layer_ids": "v1"}),
        ("add_layout_legend", {"layout_name": "L", "layer_ids": 123}),
        ("add_layout_table", {"layout_name": "L", "layer_id": "v1", "max_rows": 0}),
        ("add_bookmark", {"name": "b", "xmin": 10, "ymin": 0, "xmax": 5, "ymax": 10}),
        ("start_processing_job", {"algorithm": 123, "parameters": {}}),
        ("start_processing_job", {"algorithm": "native:buffer", "parameters": []}),
        ("run_model", {"model": 123}),
        ("run_model", {"model": "model:demo", "parameters": []}),
        ("list_connection_tables", {"provider": [], "connection": "db"}),
        ("list_connection_tables", {"provider": "postgres", "connection": []}),
        (
            "execute_connection_sql",
            {"provider": "postgres", "connection": "db", "sql": 123},
        ),
        ("restore_checkpoint", {"checkpoint_id": []}),
        ("export_session", {"path": {}}),
        ("export_session", {"path": 0}),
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


def test_dispatch_null_canvas_and_oserror_return_clean_client_errors(
    plugin_handlers, monkeypatch, tmp_path
):
    import qgis_listener.server as server_mod

    srv = server_mod.QgisMCPServer()
    iface = MagicMock()
    iface.mapCanvas.return_value = None
    srv.iface = iface

    # restore_checkpoint with missing canvas
    srv._checkpoints["cp1"] = {
        "id": "cp1",
        "name": "before",
        "created": "2026-01-01",
        "layer_count": 0,
        "path": "/tmp/cp1.qgz",
        "memory": {},
        "seq": 1,
    }
    resp = srv._dispatch({"type": "restore_checkpoint", "params": {"checkpoint_id": "cp1"}})
    assert resp["status"] == "error"
    assert not resp.get("internal")

    # apply_map_theme with missing canvas
    collection = MagicMock()
    collection.hasMapTheme.return_value = True
    project = MagicMock()
    project.mapThemeCollection.return_value = collection
    qgs_project_cls = MagicMock()
    qgs_project_cls.instance.return_value = project
    monkeypatch.setattr(plugin_handlers.project, "QgsProject", qgs_project_cls)
    resp = srv._dispatch({"type": "apply_map_theme", "params": {"name": "night"}})
    assert resp["status"] == "error"
    assert not resp.get("internal")
    collection.applyTheme.assert_not_called()

    # set_layer_property with missing canvas
    layer = MagicMock()
    monkeypatch.setattr(srv, "_layer", lambda _lid: layer)
    resp = srv._dispatch(
        {
            "type": "set_layer_property",
            "params": {"layer_id": "v1", "property": "opacity", "value": 0.5},
        }
    )
    assert resp["status"] == "error"
    assert not resp.get("internal")
    layer.setOpacity.assert_not_called()

    # add_layout_map with missing canvas
    layout = MagicMock()
    monkeypatch.setattr(srv, "_get_layout", MagicMock(return_value=layout))
    resp = srv._dispatch(
        {
            "type": "add_layout_map",
            "params": {"layout_name": "L1", "x": 10, "y": 10, "width": 100, "height": 100},
        }
    )
    assert resp["status"] == "error"
    assert not resp.get("internal")
    layout.addLayoutItem.assert_not_called()

    # export_session with OSError
    missing_path = str(tmp_path / "missing_dir" / "session.py")
    resp = srv._dispatch({"type": "export_session", "params": {"path": missing_path}})
    assert resp["status"] == "error"
    assert not resp.get("internal")

    # export_atlas with OSError
    atlas = MagicMock()
    atlas.enabled.return_value = True
    atlas.count.return_value = 1
    layout.atlas.return_value = atlas
    monkeypatch.setattr(
        plugin_handlers.layout.os,
        "makedirs",
        MagicMock(side_effect=PermissionError("read-only")),
    )
    resp = srv._dispatch(
        {
            "type": "export_atlas",
            "params": {"layout_name": "L1", "output_path": "/readonly/atlas", "format": "png"},
        }
    )
    assert resp["status"] == "error"
    assert not resp.get("internal")
