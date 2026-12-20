"""Unit tests for plugin-side resource caps, non-blocking render cancel, and deadlines."""

import math
import sys
from unittest.mock import MagicMock

import pytest

# ---------------------------------------------------------------------------
# limits.py direct validation tests
# ---------------------------------------------------------------------------


def test_limits_validate_render_size_accepts_valid_and_rejects_bad(plugin_handlers):
    from qgis_listener.errors import CommandError
    from qgis_listener.limits import (
        MAX_RENDER_HEIGHT,
        MAX_RENDER_WIDTH,
        validate_render_size,
    )

    assert validate_render_size(800, 600) == (800, 600)

    for w, h in [
        (0, 600),
        (800, 0),
        (-10, 600),
        (800, -1),
        (True, 600),
        (800, False),
        (MAX_RENDER_WIDTH + 1, 100),
        (100, MAX_RENDER_HEIGHT + 1),
        (MAX_RENDER_WIDTH, MAX_RENDER_HEIGHT),  # exceeds MAX_RENDER_PIXELS
        (10.5, 10),
        ("abc", 10),
    ]:
        with pytest.raises(CommandError):
            validate_render_size(w, h)


def test_limits_validate_dpi_and_positive_finite(plugin_handlers):
    from qgis_listener.errors import CommandError
    from qgis_listener.limits import (
        MAX_LAYOUT_DPI,
        MIN_LAYOUT_DPI,
        validate_dpi,
        validate_positive_finite,
    )

    assert validate_dpi(300) == 300
    assert validate_dpi(150.5) == 150.5
    for bad in [0, -100, MIN_LAYOUT_DPI - 1, MAX_LAYOUT_DPI + 1, math.nan, math.inf, True, "bad"]:
        with pytest.raises(CommandError):
            validate_dpi(bad)

    assert validate_positive_finite(1.5, "interval_x") == 1.5
    for bad in [0, 0.0, -1.0, math.nan, math.inf, -math.inf, False, "bad"]:
        with pytest.raises(CommandError):
            validate_positive_finite(bad, "interval_x")


def test_limits_resolve_row_limit_and_raster_pixels(plugin_handlers):
    from qgis_listener.errors import CommandError
    from qgis_listener.limits import (
        MAX_RASTER_CALC_PIXELS,
        resolve_row_limit,
        validate_raster_pixels,
    )

    assert resolve_row_limit(50, 1000) == 50
    assert resolve_row_limit(0, 1000) == 0
    assert resolve_row_limit(-1, 1000) == 1000
    for bad in [-2, 1001, True, 1.5, "nope"]:
        with pytest.raises(CommandError):
            resolve_row_limit(bad, 1000)

    assert validate_raster_pixels(100, 100) == (100, 100)
    with pytest.raises(CommandError):
        validate_raster_pixels(0, 100)
    side = math.isqrt(MAX_RASTER_CALC_PIXELS) + 1
    with pytest.raises(CommandError, match="exceeds maximum"):
        validate_raster_pixels(side, side)


# ---------------------------------------------------------------------------
# CooperativeDeadline tests
# ---------------------------------------------------------------------------


def test_cooperative_deadline_pumps_events_at_interval_and_times_out(plugin_handlers, monkeypatch):
    base = plugin_handlers.base
    # init=0.0, check1=0.01 (no pump), check2=0.06 (pump), check3=0.08 (no pump), check4=0.12 (pump), check5=1.0 (timeout)
    ticks = iter([0.0, 0.01, 0.06, 0.08, 0.12, 1.0])
    monkeypatch.setattr(base.time, "monotonic", lambda: next(ticks))
    fake_qcore = MagicMock()
    monkeypatch.setattr(base, "QCoreApplication", fake_qcore)

    deadline = base.CooperativeDeadline("test_op", timeout=0.5, pump_interval=0.05)
    deadline.check()
    assert fake_qcore.processEvents.call_count == 0
    deadline.check()
    assert fake_qcore.processEvents.call_count == 1
    deadline.check()
    assert fake_qcore.processEvents.call_count == 1
    deadline.check()
    assert fake_qcore.processEvents.call_count == 2
    with pytest.raises(base.CommandError, match="test_op timed out"):
        deadline.check()


# ---------------------------------------------------------------------------
# Canvas: render_map_base64 & transform_coordinates
# ---------------------------------------------------------------------------


class _FakeSignal:
    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)

    def emit(self):
        for slot in list(self.slots):
            slot()


def test_render_map_base64_rejects_bad_dimensions_before_canvas_access(plugin_handlers):
    canvas_mod = plugin_handlers.canvas
    base_mod = plugin_handlers.base

    class Server(canvas_mod.CanvasHandlers, base_mod.HandlerBase):
        iface = None  # would fail with "Map canvas is not available" if reached

    for w, h in [(0, 100), (-5, 100), (99999, 100), (5000, 5000)]:
        with pytest.raises(base_mod.CommandError):
            Server().render_map_base64(width=w, height=h)


def test_render_map_base64_timeout_cancels_without_blocking_and_cleans_up(
    plugin_handlers, monkeypatch
):
    canvas_mod = plugin_handlers.canvas
    base_mod = plugin_handlers.base

    created_jobs = []

    class SlowJob:
        def __init__(self, settings):
            self.finished = _FakeSignal()
            self.cancel_called = 0
            self.wait_called = 0
            created_jobs.append(self)

        def start(self):
            pass

        def cancelWithoutBlocking(self):
            self.cancel_called += 1

        def waitForFinished(self):
            self.wait_called += 1

    class TriggerTimeoutTimer:
        def __init__(self):
            self.timeout = _FakeSignal()

        def setSingleShot(self, _):
            pass

        def start(self, _ms):
            self._started = True

        def stop(self):
            pass

    timers = []

    def make_timer():
        t = TriggerTimeoutTimer()
        timers.append(t)
        return t

    class TimeoutLoop:
        def quit(self):
            pass

        def exec(self):
            timers[-1].timeout.emit()

    monkeypatch.setattr(canvas_mod, "QgsMapRendererParallelJob", SlowJob)
    monkeypatch.setattr(canvas_mod, "QTimer", make_timer)
    monkeypatch.setattr(canvas_mod, "QEventLoop", TimeoutLoop)
    monkeypatch.setattr(canvas_mod, "QgsMapSettings", MagicMock())
    monkeypatch.setattr(canvas_mod, "QgsVectorSimplifyMethod", MagicMock())

    class Server(canvas_mod.CanvasHandlers, base_mod.HandlerBase):
        iface = MagicMock()

        def __init__(self):
            self._cancelled_renders = set()

    srv = Server()
    with pytest.raises(base_mod.CommandError, match="Render timed out"):
        srv.render_map_base64(width=100, height=100)

    assert len(created_jobs) == 1
    job = created_jobs[0]
    assert job.cancel_called == 1
    assert job.wait_called == 0, "must not block main thread with waitForFinished()"
    assert job in srv._cancelled_renders

    # Once Qt emits finished, the job reference is released from the cleanup set.
    job.finished.emit()
    assert job not in srv._cancelled_renders


def test_transform_coordinates_rejects_oversized_points_and_enforces_deadline(
    plugin_handlers, monkeypatch
):
    from qgis_listener.limits import MAX_POINTS_BATCH

    canvas_mod = plugin_handlers.canvas
    base_mod = plugin_handlers.base
    monkeypatch.setattr(canvas_mod, "QgsProject", MagicMock())
    monkeypatch.setattr(canvas_mod, "QgsCoordinateTransform", MagicMock())

    class Server(canvas_mod.CanvasHandlers, base_mod.HandlerBase):
        pass

    srv = Server()
    with pytest.raises(base_mod.CommandError, match="exceeding maximum"):
        srv.transform_coordinates(
            "EPSG:4326", "EPSG:3857", points=[[0, 0]] * (MAX_POINTS_BATCH + 1)
        )

    ticks = iter([0.0, 0.0, 100.0])
    monkeypatch.setattr(base_mod.time, "monotonic", lambda: next(ticks))
    with pytest.raises(base_mod.CommandError, match="transform_coordinates timed out"):
        srv.transform_coordinates("EPSG:4326", "EPSG:3857", points=[[0, 0], [1, 1]])


# ---------------------------------------------------------------------------
# Layout: export_layout, export_atlas, add_layout_grid
# ---------------------------------------------------------------------------


def test_export_layout_rejects_invalid_dpi(plugin_handlers):
    layout_mod = plugin_handlers.layout
    base_mod = plugin_handlers.base

    class Server(layout_mod.LayoutHandlers, base_mod.HandlerBase):
        def _get_layout(self, _name):
            raise AssertionError("should validate dpi before fetching layout")

    for bad_dpi in [0, -10, 5, 5000, math.nan, math.inf]:
        with pytest.raises(base_mod.CommandError, match="dpi"):
            Server().export_layout("L", "/tmp/out.pdf", dpi=bad_dpi)


def test_export_atlas_rejects_invalid_dpi_and_excessive_pages(plugin_handlers):
    from qgis_listener.limits import MAX_ATLAS_PAGES

    layout_mod = plugin_handlers.layout
    base_mod = plugin_handlers.base

    atlas = MagicMock()
    atlas.enabled.return_value = True
    atlas.count.return_value = MAX_ATLAS_PAGES + 1
    layout = MagicMock()
    layout.atlas.return_value = atlas

    class Server(layout_mod.LayoutHandlers, base_mod.HandlerBase):
        def _get_layout(self, _name):
            return layout

    with pytest.raises(base_mod.CommandError, match="dpi"):
        Server().export_atlas("L", "/tmp/out.pdf", dpi=9999)

    with pytest.raises(base_mod.CommandError, match="exceeding maximum"):
        Server().export_atlas("L", "/tmp/out.pdf", dpi=150)


def test_add_layout_grid_rejects_non_positive_or_non_finite_intervals(plugin_handlers):
    layout_mod = plugin_handlers.layout
    base_mod = plugin_handlers.base

    class Server(layout_mod.LayoutHandlers, base_mod.HandlerBase):
        def _get_layout(self, _name):
            raise AssertionError("should validate intervals before fetching layout")

    for ix, iy in [
        (0, 1),
        (-1, 1),
        (1, 0),
        (1, -2.5),
        (math.nan, 1),
        (1, math.inf),
        (False, 1),
    ]:
        with pytest.raises(base_mod.CommandError, match="interval"):
            Server().add_layout_grid("L", interval_x=ix, interval_y=iy)


# ---------------------------------------------------------------------------
# Processing: raster_calculator & sample_raster_values
# ---------------------------------------------------------------------------


def test_raster_calculator_rejects_oversized_grid_and_passes_feedback_timeout(
    plugin_handlers, monkeypatch
):
    from qgis_listener.limits import MAX_RASTER_CALC_PIXELS

    proc_mod = plugin_handlers.processing

    class _FakeRaster:
        def __init__(self, w, h):
            self._w, self._h = w, h

        def type(self):
            return proc_mod.LAYER_RASTER

        def id(self):
            return "r1"

        def name(self):
            return "dem"

        def providerType(self):
            return "gdal"

        def bandCount(self):
            return 1

        def crs(self):
            m = MagicMock()
            m.authid.return_value = "EPSG:4326"
            return m

        def extent(self):
            return MagicMock()

        def width(self):
            return self._w

        def height(self):
            return self._h

    class Server(proc_mod.ProcessingHandlers, plugin_handlers.base.HandlerBase):
        LOG_TAG = "test"

    project = proc_mod.QgsProject.instance.return_value
    seen_feedback = []

    class TimedOutCalc:
        def __init__(self, *args):
            pass

        def processCalculation(self, feedback=None):
            seen_feedback.append(feedback)
            feedback.timed_out = True
            return 1

        def lastError(self):
            return "cancelled"

    monkeypatch.setitem(
        sys.modules,
        "qgis.analysis",
        MagicMock(QgsRasterCalculator=TimedOutCalc, QgsRasterCalculatorEntry=MagicMock),
    )

    # 1. Oversized pixel count rejected upfront (before constructing calculator)
    side = math.isqrt(MAX_RASTER_CALC_PIXELS) + 1
    monkeypatch.setattr(project.mapLayers, "return_value", {"r1": _FakeRaster(side, side)})
    with pytest.raises(proc_mod.CommandError, match="exceeds maximum"):
        Server().raster_calculator('"dem@1" * 2', "/tmp/out.tif")
    assert seen_feedback == []

    # 2. _ResponsiveFeedback passed to processCalculation and timeout raises CommandError
    monkeypatch.setattr(project.mapLayers, "return_value", {"r1": _FakeRaster(10, 10)})

    with pytest.raises(proc_mod.CommandError, match="Raster calculation cancelled"):
        Server().raster_calculator('"dem@1" * 2', "/tmp/out.tif")

    assert len(seen_feedback) == 1
    assert isinstance(seen_feedback[0], plugin_handlers.base.ResponsiveFeedback)


def test_sample_raster_values_rejects_oversized_points_and_times_out(plugin_handlers, monkeypatch):
    from qgis_listener.limits import MAX_POINTS_BATCH

    proc_mod = plugin_handlers.processing
    base_mod = plugin_handlers.base

    layer = MagicMock()
    layer.type.return_value = base_mod.LAYER_RASTER
    layer.bandCount.return_value = 1
    layer.dataProvider.return_value.sample.return_value = (1.0, True)
    monkeypatch.setattr(
        base_mod.QgsProject.instance.return_value, "mapLayer", lambda _id: layer, raising=False
    )

    class Server(proc_mod.ProcessingHandlers, base_mod.HandlerBase):
        LOG_TAG = "test"

    srv = Server()
    with pytest.raises(base_mod.CommandError, match="exceeding maximum"):
        srv.sample_raster_values("r1", [[0, 0]] * (MAX_POINTS_BATCH + 1), band=1)

    ticks = iter([0.0, 0.0, 100.0])
    monkeypatch.setattr(base_mod.time, "monotonic", lambda: next(ticks))
    with pytest.raises(base_mod.CommandError, match="sample_raster_values timed out"):
        srv.sample_raster_values("r1", [[0, 0], [1, 1]], band=1)


# ---------------------------------------------------------------------------
# Features: get_layer_features, field_calculator, get_unique_values, execute_sql
# ---------------------------------------------------------------------------


def test_get_layer_features_caps_and_deadlines(plugin_handlers, monkeypatch):
    from qgis_listener.limits import MAX_FEATURE_LIMIT, MAX_FEATURE_OFFSET

    feat_mod = plugin_handlers.features
    base_mod = plugin_handlers.base

    layer = MagicMock()
    layer.type.return_value = base_mod.LAYER_VECTOR
    layer.fields.return_value = []
    layer.featureCount.return_value = 5
    monkeypatch.setattr(
        base_mod.QgsProject.instance.return_value, "mapLayer", lambda _id: layer, raising=False
    )

    class Server(feat_mod.FeatureHandlers, base_mod.HandlerBase):
        pass

    srv = Server()

    with pytest.raises(base_mod.CommandError, match="limit"):
        srv.get_layer_features("lid", limit=MAX_FEATURE_LIMIT + 1)

    with pytest.raises(base_mod.CommandError, match="offset"):
        srv.get_layer_features("lid", offset=MAX_FEATURE_OFFSET + 1)

    # Timeout during single-pass filtered iteration (normal, limit=0, and offset >= matched)
    fake_expr = MagicMock(**{"needsGeometry.return_value": False})
    monkeypatch.setattr(srv, "_check_filter_expression", lambda _l, _e: fake_expr)
    layer.getFeatures.return_value = [MagicMock(), MagicMock()]
    for extra in ({}, {"limit": 0}, {"offset": 10}):
        layer.getFeatures.reset_mock()
        ticks = iter([0.0, 0.0, 100.0])
        monkeypatch.setattr(base_mod.time, "monotonic", ticks.__next__)
        with pytest.raises(base_mod.CommandError, match="get_layer_features timed out"):
            srv.get_layer_features("lid", expression="1 = 1", **extra)
        assert layer.getFeatures.call_count == 1

    # Timeout during unfiltered feature iteration
    ticks = iter([0.0, 0.0, 100.0])
    monkeypatch.setattr(base_mod.time, "monotonic", lambda: next(ticks))
    with pytest.raises(base_mod.CommandError, match="get_layer_features timed out"):
        srv.get_layer_features("lid")


def test_field_calculator_timeout_aborts_before_provider_write(plugin_handlers, monkeypatch):
    feat_mod = plugin_handlers.features
    base_mod = plugin_handlers.base

    layer = MagicMock()
    layer.type.return_value = base_mod.LAYER_VECTOR
    layer.isEditable.return_value = False
    layer.fields.return_value.indexOf.return_value = 0
    layer.getFeatures.return_value = [MagicMock(), MagicMock()]
    monkeypatch.setattr(
        base_mod.QgsProject.instance.return_value, "mapLayer", lambda _id: layer, raising=False
    )

    class _OkExpr:
        def __init__(self, _text):
            pass

        def hasParserError(self):
            return False

        def prepare(self, _ctx):
            return True

        def hasEvalError(self):
            return False

        def evaluate(self, _ctx):
            return 42

        def needsGeometry(self):
            return False

        def referencedColumns(self):
            return set()

        def rootNode(self):
            return object()

    monkeypatch.setattr(base_mod, "QgsExpression", _OkExpr)
    monkeypatch.setattr(feat_mod, "QgsExpression", _OkExpr)

    class Server(feat_mod.FeatureHandlers, base_mod.HandlerBase):
        pass

    ticks = iter([0.0, 0.0, 100.0])
    monkeypatch.setattr(base_mod.time, "monotonic", lambda: next(ticks))

    with pytest.raises(base_mod.CommandError, match="field_calculator timed out"):
        Server().field_calculator("lid", "calc_col", "1 + 1")

    layer.dataProvider.return_value.changeAttributeValues.assert_not_called()
    layer.startEditing.assert_not_called()
    layer.triggerRepaint.assert_not_called()


def test_get_unique_values_caps_and_timeout(plugin_handlers, monkeypatch):
    from qgis_listener.limits import MAX_UNIQUE_VALUES

    feat_mod = plugin_handlers.features
    base_mod = plugin_handlers.base

    layer = MagicMock()
    layer.type.return_value = base_mod.LAYER_VECTOR
    layer.fields.return_value.indexOf.return_value = 0
    layer.uniqueValues.return_value = ["a", "b"]
    monkeypatch.setattr(
        base_mod.QgsProject.instance.return_value, "mapLayer", lambda _id: layer, raising=False
    )

    class Server(feat_mod.FeatureHandlers, base_mod.HandlerBase):
        pass

    srv = Server()
    with pytest.raises(base_mod.CommandError, match="limit"):
        srv.get_unique_values("lid", "f", limit=MAX_UNIQUE_VALUES + 1)

    with pytest.raises(base_mod.CommandError, match="limit"):
        srv.get_unique_values("lid", "f", limit=-2)

    ticks = iter([0.0, 0.0, 100.0])
    monkeypatch.setattr(base_mod.time, "monotonic", lambda: next(ticks))
    with pytest.raises(base_mod.CommandError, match="get_unique_values timed out"):
        srv.get_unique_values("lid", "f", limit=10)


def test_execute_sql_caps_and_timeout(plugin_handlers, monkeypatch):
    from qgis_listener.limits import MAX_SQL_ROWS

    feat_mod = plugin_handlers.features
    base_mod = plugin_handlers.base

    layer = MagicMock()
    layer.type.return_value = base_mod.LAYER_VECTOR
    layer.name.return_value = "tbl"
    monkeypatch.setattr(
        base_mod.QgsProject.instance.return_value, "mapLayer", lambda _id: layer, raising=False
    )

    vlayer = MagicMock()
    vlayer.isValid.return_value = True
    vlayer.fields.return_value = [MagicMock(**{"name.return_value": "x"})]
    vlayer.getFeatures.return_value = [{"x": 1}, {"x": 2}]
    monkeypatch.setattr(feat_mod, "QgsVectorLayer", lambda *a, **kw: vlayer)

    class Server(feat_mod.FeatureHandlers, base_mod.HandlerBase):
        pass

    srv = Server()
    with pytest.raises(base_mod.CommandError, match="limit"):
        srv.execute_sql("SELECT 1", layers=["lid"], limit=MAX_SQL_ROWS + 1)

    ticks = iter([0.0, 0.0, 100.0])
    monkeypatch.setattr(base_mod.time, "monotonic", lambda: next(ticks))
    with pytest.raises(base_mod.CommandError, match="execute_sql timed out"):
        srv.execute_sql("SELECT 1", layers=["lid"], limit=10)


# ---------------------------------------------------------------------------
# Connections: execute_connection_sql
# ---------------------------------------------------------------------------


def test_execute_connection_sql_caps_and_timeout(plugin_handlers, monkeypatch):
    from qgis_listener.limits import MAX_SQL_ROWS

    conn_mod = plugin_handlers.connections
    base_mod = plugin_handlers.base

    conn = MagicMock()
    conn.capabilities.return_value = conn_mod.CONN_CAP_EXECUTE_SQL
    result = MagicMock()
    result.columns.return_value = ["a"]
    row_calls = iter([True, True, False])
    result.hasNextRow.side_effect = lambda: next(row_calls)
    result.nextRow.return_value = [1]
    conn.execSql.return_value = result

    class Server(conn_mod.ConnectionHandlers, base_mod.HandlerBase):
        def _connection(self, _provider, _connection):
            return conn

    srv = Server()
    with pytest.raises(base_mod.CommandError, match="limit"):
        srv.execute_connection_sql("postgres", "db", "SELECT 1", limit=MAX_SQL_ROWS + 1)
    conn.execSql.assert_not_called()

    ticks = iter([0.0, 0.0, 100.0])
    monkeypatch.setattr(base_mod.time, "monotonic", lambda: next(ticks))
    with pytest.raises(base_mod.CommandError, match="execute_connection_sql timed out"):
        srv.execute_connection_sql("postgres", "db", "SELECT 1", limit=-1)


# ---------------------------------------------------------------------------
# Style: _style_categorized
# ---------------------------------------------------------------------------


def test_style_categorized_passes_cap_and_rejects_too_many_values(plugin_handlers):
    from qgis_listener.limits import MAX_CATEGORIZED_SYMBOLS

    style_mod = plugin_handlers.style
    base_mod = plugin_handlers.base

    class Server(style_mod.StyleHandlers, base_mod.HandlerBase):
        pass

    layer = MagicMock()
    layer.fields.return_value.indexOf.return_value = 0
    layer.uniqueValues.return_value = set(range(MAX_CATEGORIZED_SYMBOLS + 1))

    with pytest.raises(base_mod.CommandError, match=str(MAX_CATEGORIZED_SYMBOLS)):
        Server._style_categorized(layer, "cat", 5, "Spectral")

    layer.uniqueValues.assert_called_once_with(0, MAX_CATEGORIZED_SYMBOLS + 1)


def test_limits_validate_non_negative_finite_and_new_constants(plugin_handlers):
    from qgis_listener.errors import CommandError
    from qgis_listener.limits import (
        MAX_FEATURE_BATCH,
        MAX_IDENTIFY_LIMIT,
        MAX_SELECTION_FIDS,
        MAX_STYLE_CLASSES,
        MIN_STYLE_CLASSES,
        validate_non_negative_finite,
    )

    assert MAX_FEATURE_BATCH > 0
    assert MAX_SELECTION_FIDS > 0
    assert MAX_IDENTIFY_LIMIT > 0
    assert MIN_STYLE_CLASSES == 1
    assert MAX_STYLE_CLASSES >= MIN_STYLE_CLASSES

    assert validate_non_negative_finite(0, "tolerance") == 0.0
    assert validate_non_negative_finite(0.0, "tolerance") == 0.0
    assert validate_non_negative_finite(12.5, "tolerance") == 12.5
    assert validate_non_negative_finite("3.25", "tolerance") == 3.25
    for bad in [-0.001, -5, math.nan, math.inf, -math.inf, True, False, "bad", None]:
        with pytest.raises(CommandError, match="tolerance"):
            validate_non_negative_finite(bad, "tolerance")


# ---------------------------------------------------------------------------
# Features: get_field_statistics caps & deadlines
# ---------------------------------------------------------------------------


def test_get_field_statistics_deadlines_numeric_and_categorical(plugin_handlers, monkeypatch):
    feat_mod = plugin_handlers.features
    base_mod = plugin_handlers.base

    layer = MagicMock()
    layer.type.return_value = base_mod.LAYER_VECTOR
    layer.fields.return_value.indexOf.return_value = 0
    monkeypatch.setattr(
        base_mod.QgsProject.instance.return_value, "mapLayer", lambda _id: layer, raising=False
    )

    class _Row:
        def __init__(self, v):
            self._v = v

        def attribute(self, _idx):
            return self._v

    class Server(feat_mod.FeatureHandlers, base_mod.HandlerBase):
        pass

    srv = Server()

    # Numeric timeout
    layer.fields.return_value.at.return_value.isNumeric.return_value = True
    layer.getFeatures.return_value = [_Row(1), _Row(2)]
    ticks = iter([0.0, 0.0, 100.0])
    monkeypatch.setattr(base_mod.time, "monotonic", lambda: next(ticks))
    with pytest.raises(base_mod.CommandError, match="get_field_statistics timed out"):
        srv.get_field_statistics("lid", "num")

    # Categorical timeout
    layer.fields.return_value.at.return_value.isNumeric.return_value = False
    layer.getFeatures.return_value = [_Row("a"), _Row("b")]
    ticks = iter([0.0, 0.0, 100.0])
    monkeypatch.setattr(base_mod.time, "monotonic", lambda: next(ticks))
    with pytest.raises(base_mod.CommandError, match="get_field_statistics timed out"):
        srv.get_field_statistics("lid", "cat")


def test_categorical_field_stats_caps_unique_values_and_sets_truncated(
    plugin_handlers, monkeypatch
):
    feat_mod = plugin_handlers.features
    base_mod = plugin_handlers.base
    monkeypatch.setattr(feat_mod, "MAX_UNIQUE_VALUES", 5)

    class _Row:
        def __init__(self, v):
            self._v = v

        def attribute(self, _idx):
            return self._v

    class Server(feat_mod.FeatureHandlers, base_mod.HandlerBase):
        pass

    srv = Server()

    # Exactly at cap: not truncated, no extra key
    at_cap = srv._categorical_field_stats([_Row(f"v{i}") for i in range(5)], 0)
    assert at_cap["count"] == 5
    assert at_cap["distinct_count"] == 5
    assert "distinct_truncated" not in at_cap

    # Above cap: seen stops growing at MAX_UNIQUE_VALUES and sets distinct_truncated
    rows = [_Row(f"v{i}") for i in range(8)] + [_Row("v0"), _Row(None)]
    over_cap = srv._categorical_field_stats(rows, 0)
    assert over_cap["count"] == 9
    assert over_cap["distinct_count"] == 5
    assert len(over_cap["distinct_values"]) == 5
    assert over_cap["distinct_truncated"] is True


# ---------------------------------------------------------------------------
# Features: identify_features validation & shared deadline
# ---------------------------------------------------------------------------


def test_identify_features_validates_tolerance_and_limit(plugin_handlers):
    from qgis_listener.limits import MAX_IDENTIFY_LIMIT

    feat_mod = plugin_handlers.features
    base_mod = plugin_handlers.base

    class Server(feat_mod.FeatureHandlers, base_mod.HandlerBase):
        pass

    srv = Server()
    for bad_tol in [-1.0, -0.01, math.nan, math.inf, -math.inf, True, "bad"]:
        with pytest.raises(base_mod.CommandError, match="tolerance"):
            srv.identify_features([0.0, 0.0], tolerance=bad_tol)

    for bad_limit in [0, -1, MAX_IDENTIFY_LIMIT + 1, True, 1.5, "bad"]:
        with pytest.raises(base_mod.CommandError, match="limit"):
            srv.identify_features([0.0, 0.0], limit=bad_limit)


def test_identify_features_shares_single_deadline_across_layers(plugin_handlers, monkeypatch):
    feat_mod = plugin_handlers.features
    base_mod = plugin_handlers.base

    crs = MagicMock()
    crs.authid.return_value = "EPSG:3857"
    project = base_mod.QgsProject.instance.return_value
    project.crs.return_value = crs
    monkeypatch.setattr(feat_mod, "QgsProject", base_mod.QgsProject)
    monkeypatch.setattr(feat_mod, "QgsGeometry", MagicMock())
    monkeypatch.setattr(feat_mod, "QgsFeatureRequest", MagicMock())

    def _make_layer(lid, n_feats):
        lyr = MagicMock()
        lyr.id.return_value = lid
        lyr.name.return_value = lid
        lyr.type.return_value = base_mod.LAYER_VECTOR
        lyr.crs.return_value = crs
        lyr.fields.return_value = []
        feats = []
        for i in range(n_feats):
            f = MagicMock()
            f.id.return_value = i
            f.geometry.return_value.isEmpty.return_value = False
            f.geometry.return_value.intersects.return_value = False
            feats.append(f)
        lyr.getFeatures.return_value = feats
        return lyr

    layers = {"l1": _make_layer("l1", 1), "l2": _make_layer("l2", 2)}
    monkeypatch.setattr(project, "mapLayer", lambda lid: layers.get(lid), raising=False)

    class Server(feat_mod.FeatureHandlers, base_mod.HandlerBase):
        pass

    # init=0.0, l1 outer=0.0, l1 feat0=1.0, l2 outer=2.0, l2 feat0=100.0 (timeout)
    ticks = iter([0.0, 0.0, 1.0, 2.0, 100.0])
    monkeypatch.setattr(base_mod.time, "monotonic", lambda: next(ticks))

    with pytest.raises(base_mod.CommandError, match="identify_features timed out"):
        Server().identify_features([1.0, 2.0], layer_ids=["l1", "l2"])


# ---------------------------------------------------------------------------
# Features: add_features, update_features, update_feature_geometry caps & deadlines
# ---------------------------------------------------------------------------


def test_feature_mutation_batch_caps(plugin_handlers):
    from qgis_listener.limits import MAX_FEATURE_BATCH

    feat_mod = plugin_handlers.features
    base_mod = plugin_handlers.base

    class Server(feat_mod.FeatureHandlers, base_mod.HandlerBase):
        pass

    srv = Server()
    too_many = [{}] * (MAX_FEATURE_BATCH + 1)

    with pytest.raises(base_mod.CommandError, match="exceeding maximum"):
        srv.add_features("lid", too_many)

    with pytest.raises(base_mod.CommandError, match="exceeding maximum"):
        srv.update_features("lid", too_many)

    with pytest.raises(base_mod.CommandError, match="exceeding maximum"):
        srv.update_feature_geometry("lid", too_many)


def test_add_features_deadline_timeout(plugin_handlers, monkeypatch):
    feat_mod = plugin_handlers.features
    base_mod = plugin_handlers.base

    layer = MagicMock()
    layer.type.return_value = base_mod.LAYER_VECTOR
    layer.fields.return_value = []
    monkeypatch.setattr(
        base_mod.QgsProject.instance.return_value, "mapLayer", lambda _id: layer, raising=False
    )

    class Server(feat_mod.FeatureHandlers, base_mod.HandlerBase):
        pass

    ticks = iter([0.0, 0.0, 100.0])
    monkeypatch.setattr(base_mod.time, "monotonic", lambda: next(ticks))
    with pytest.raises(base_mod.CommandError, match="add_features timed out"):
        Server().add_features("lid", [{"attributes": {}}, {"attributes": {}}])


def test_update_features_deadline_in_fetch_and_edit_buffer(plugin_handlers, monkeypatch):
    feat_mod = plugin_handlers.features
    base_mod = plugin_handlers.base

    layer = MagicMock()
    layer.type.return_value = base_mod.LAYER_VECTOR
    layer.isEditable.return_value = True
    layer.fields.return_value.indexOf.return_value = 0
    layer.changeAttributeValue.return_value = True
    f1, f2 = MagicMock(**{"id.return_value": 1}), MagicMock(**{"id.return_value": 2})
    layer.getFeatures.return_value = [f1, f2]
    monkeypatch.setattr(
        base_mod.QgsProject.instance.return_value, "mapLayer", lambda _id: layer, raising=False
    )

    class Server(feat_mod.FeatureHandlers, base_mod.HandlerBase):
        pass

    srv = Server()
    updates = [{"fid": 1, "attributes": {"a": 10}}, {"fid": 2, "attributes": {"a": 20}}]

    # Timeout inside _fetch_existing_fids: init, key0, key1, fetch0, fetch1(timeout)
    ticks = iter([0.0, 0.0, 0.0, 0.0, 100.0])
    monkeypatch.setattr(base_mod.time, "monotonic", lambda: next(ticks))
    with pytest.raises(base_mod.CommandError, match="update_features timed out"):
        srv.update_features("lid", updates)
    layer.changeAttributeValue.assert_not_called()

    # Timeout inside edit-buffer loop:
    # init, key0, key1, fetch0, fetch1, map0, map1, edit_outer0, edit_inner0, edit_outer1(timeout)
    ticks = iter([0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 100.0])
    monkeypatch.setattr(base_mod.time, "monotonic", lambda: next(ticks))
    with pytest.raises(base_mod.CommandError, match="update_features timed out"):
        srv.update_features("lid", updates)
    assert layer.changeAttributeValue.call_count == 1


def test_update_feature_geometry_deadline_in_fetch_and_edit_buffer(plugin_handlers, monkeypatch):
    feat_mod = plugin_handlers.features
    base_mod = plugin_handlers.base

    layer = MagicMock()
    layer.type.return_value = base_mod.LAYER_VECTOR
    layer.isEditable.return_value = True
    layer.geometryType.return_value = feat_mod.GEOM_UNKNOWN
    layer.changeGeometry.return_value = True
    f1, f2 = MagicMock(**{"id.return_value": 1}), MagicMock(**{"id.return_value": 2})
    layer.getFeatures.return_value = [f1, f2]
    monkeypatch.setattr(
        base_mod.QgsProject.instance.return_value, "mapLayer", lambda _id: layer, raising=False
    )
    geom = MagicMock()
    geom.isNull.return_value = False
    geom.isGeosValid.return_value = True
    monkeypatch.setattr(feat_mod, "QgsGeometry", MagicMock(**{"fromWkt.return_value": geom}))
    monkeypatch.setattr(feat_mod, "QgsWkbTypes", MagicMock(**{"hasZ.return_value": False}))

    class Server(feat_mod.FeatureHandlers, base_mod.HandlerBase):
        pass

    srv = Server()
    updates = [
        {"fid": 1, "geometry_wkt": "POINT(0 0)"},
        {"fid": 2, "geometry_wkt": "POINT(1 1)"},
    ]

    # Timeout inside _fetch_existing_fids
    ticks = iter([0.0, 0.0, 0.0, 0.0, 100.0])
    monkeypatch.setattr(base_mod.time, "monotonic", lambda: next(ticks))
    with pytest.raises(base_mod.CommandError, match="update_feature_geometry timed out"):
        srv.update_feature_geometry("lid", updates)
    layer.changeGeometry.assert_not_called()

    # Timeout inside edit-buffer loop:
    # init, key0, key1, fetch0, fetch1, geom0, geom1, edit0, edit1(timeout)
    ticks = iter([0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 100.0])
    monkeypatch.setattr(base_mod.time, "monotonic", lambda: next(ticks))
    with pytest.raises(base_mod.CommandError, match="update_feature_geometry timed out"):
        srv.update_feature_geometry("lid", updates)
    assert layer.changeGeometry.call_count == 1


# ---------------------------------------------------------------------------
# Features: delete_features caps, NO_GEOMETRY, and deadline
# ---------------------------------------------------------------------------


def test_delete_features_caps_no_geometry_and_deadline(plugin_handlers, monkeypatch):
    from qgis_listener.limits import MAX_FEATURE_BATCH

    feat_mod = plugin_handlers.features
    base_mod = plugin_handlers.base

    layer = MagicMock()
    layer.type.return_value = base_mod.LAYER_VECTOR
    layer.isEditable.return_value = False
    layer.featureCount.side_effect = [5, 3]
    layer.dataProvider.return_value.deleteFeatures.return_value = True
    monkeypatch.setattr(
        base_mod.QgsProject.instance.return_value, "mapLayer", lambda _id: layer, raising=False
    )
    req_mock = MagicMock()
    req_mock.setFilterExpression.return_value = req_mock
    monkeypatch.setattr(feat_mod, "QgsFeatureRequest", lambda: req_mock)

    class Server(feat_mod.FeatureHandlers, base_mod.HandlerBase):
        pass

    srv = Server()

    # 1. Oversized fids rejected
    with pytest.raises(base_mod.CommandError, match="exceeding maximum"):
        srv.delete_features("lid", fids=list(range(MAX_FEATURE_BATCH + 1)))

    # 2. Attribute-only expression sets FEATURE_REQ_NO_GEOMETRY
    attr_expr = MagicMock(**{"needsGeometry.return_value": False})
    monkeypatch.setattr(srv, "_check_filter_expression", lambda _l, _e: attr_expr)
    layer.getFeatures.return_value = [
        MagicMock(**{"id.return_value": 1}),
        MagicMock(**{"id.return_value": 2}),
    ]
    res = srv.delete_features("lid", expression="status = 'old'")
    assert res["requested"] == 2
    req_mock.setFlags.assert_called_once_with(feat_mod.FEATURE_REQ_NO_GEOMETRY)

    # 3. Geometry expression does not set FEATURE_REQ_NO_GEOMETRY
    req_mock.reset_mock()
    geom_expr = MagicMock(**{"needsGeometry.return_value": True})
    monkeypatch.setattr(srv, "_check_filter_expression", lambda _l, _e: geom_expr)
    layer.featureCount.side_effect = [5, 4]
    layer.getFeatures.return_value = [MagicMock(**{"id.return_value": 1})]
    srv.delete_features("lid", expression="$area > 10")
    req_mock.setFlags.assert_not_called()

    # 4. Expression matching more than MAX_FEATURE_BATCH raises CommandError before delete
    monkeypatch.setattr(feat_mod, "MAX_FEATURE_BATCH", 2)
    layer.dataProvider.return_value.deleteFeatures.reset_mock()
    layer.getFeatures.return_value = [MagicMock(**{"id.return_value": i}) for i in range(3)]
    with pytest.raises(base_mod.CommandError, match="matched more than 2"):
        srv.delete_features("lid", expression="1 = 1")
    layer.dataProvider.return_value.deleteFeatures.assert_not_called()

    # 5. Slow iterator triggers CooperativeDeadline
    ticks = iter([0.0, 0.0, 100.0])
    monkeypatch.setattr(base_mod.time, "monotonic", lambda: next(ticks))
    layer.getFeatures.return_value = [MagicMock(**{"id.return_value": i}) for i in range(2)]
    with pytest.raises(base_mod.CommandError, match="delete_features timed out"):
        srv.delete_features("lid", expression="1 = 1")


# ---------------------------------------------------------------------------
# Features: get_selection cap & truncation
# ---------------------------------------------------------------------------


def test_get_selection_caps_fids_and_reports_total_and_truncation(plugin_handlers, monkeypatch):
    from qgis_listener.limits import MAX_SELECTION_FIDS

    feat_mod = plugin_handlers.features
    base_mod = plugin_handlers.base

    layer = MagicMock()
    layer.type.return_value = base_mod.LAYER_VECTOR
    monkeypatch.setattr(
        base_mod.QgsProject.instance.return_value, "mapLayer", lambda _id: layer, raising=False
    )

    class Server(feat_mod.FeatureHandlers, base_mod.HandlerBase):
        pass

    srv = Server()

    # Reject invalid limit values
    for bad_limit in [-1, MAX_SELECTION_FIDS + 1, True, "bad"]:
        with pytest.raises(base_mod.CommandError, match="limit"):
            srv.get_selection("lid", limit=bad_limit)

    # More than MAX_SELECTION_FIDS selected: capped with accurate total count & truncated=True
    total = MAX_SELECTION_FIDS + 5
    layer.selectedFeatureCount.return_value = total
    layer.selectedFeatureIds.return_value = range(total)
    capped = srv.get_selection("lid")
    assert len(capped["fids"]) == MAX_SELECTION_FIDS
    assert capped["count"] == total
    assert capped["truncated"] is True

    # Custom bounded limit
    layer.selectedFeatureCount.return_value = 5
    layer.selectedFeatureIds.return_value = [10, 20, 30, 40, 50]
    partial = srv.get_selection("lid", limit=3)
    assert partial == {"fids": [10, 20, 30], "count": 5, "truncated": True}

    full = srv.get_selection("lid", limit=5)
    assert full == {"fids": [10, 20, 30, 40, 50], "count": 5, "truncated": False}


# ---------------------------------------------------------------------------
# Style: _style_graduated and _raster_pseudocolor classes cap
# ---------------------------------------------------------------------------


def test_set_layer_style_graduated_rejects_out_of_range_classes(plugin_handlers, monkeypatch):
    from qgis_listener.limits import MAX_STYLE_CLASSES

    style_mod = plugin_handlers.style
    base_mod = plugin_handlers.base

    layer = MagicMock()
    layer.type.return_value = base_mod.LAYER_VECTOR
    layer.fields.return_value.indexOf.return_value = 0
    monkeypatch.setattr(
        base_mod.QgsProject.instance.return_value, "mapLayer", lambda _id: layer, raising=False
    )
    renderer_cls = MagicMock()
    monkeypatch.setattr(style_mod, "QgsGraduatedSymbolRenderer", renderer_cls)

    class Server(style_mod.StyleHandlers, base_mod.HandlerBase):
        pass

    srv = Server()
    for bad_classes in [0, -3, MAX_STYLE_CLASSES + 1, True, 2.5, "abc"]:
        with pytest.raises(base_mod.CommandError, match="classes"):
            srv.set_layer_style("lid", "graduated", field="val", classes=bad_classes)

    renderer_cls.assert_not_called()


def test_set_raster_style_pseudocolor_rejects_out_of_range_classes(plugin_handlers, monkeypatch):
    from qgis_listener.limits import MAX_STYLE_CLASSES

    style_mod = plugin_handlers.style
    base_mod = plugin_handlers.base

    layer = MagicMock()
    layer.type.return_value = base_mod.LAYER_RASTER
    layer.dataProvider.return_value.bandCount.return_value = 1
    monkeypatch.setattr(
        base_mod.QgsProject.instance.return_value, "mapLayer", lambda _id: layer, raising=False
    )
    shader_cls = MagicMock()
    monkeypatch.setattr(style_mod, "QgsColorRampShader", shader_cls)

    class Server(style_mod.StyleHandlers, base_mod.HandlerBase):
        pass

    srv = Server()
    for bad_classes in [0, -1, MAX_STYLE_CLASSES + 1, False, 3.5, "many"]:
        with pytest.raises(base_mod.CommandError, match="classes"):
            srv.set_raster_style(
                "lid",
                "singleband_pseudocolor",
                classes=bad_classes,
                min_value=0.0,
                max_value=10.0,
            )

    shader_cls.assert_not_called()


# ---------------------------------------------------------------------------
# Session: checkpoint feature caps, chunking, eviction, and deadlines
# ---------------------------------------------------------------------------


def _make_memory_layer(layer_id, name, features, *, reported_count=None):
    lyr = MagicMock()
    lyr.id.return_value = layer_id
    lyr.name.return_value = name
    lyr.providerType.return_value = "memory"
    lyr.wkbType.return_value = 1
    lyr.crs.return_value.isValid.return_value = True
    lyr.crs.return_value.authid.return_value = "EPSG:4326"
    lyr.fields.return_value.toList.return_value = []
    lyr.featureCount.return_value = len(features) if reported_count is None else reported_count
    lyr.getFeatures.side_effect = lambda *_a, **_kw: iter(features)
    return lyr


def test_checkpoint_and_table_limit_constants_are_defined(plugin_handlers):
    from qgis_listener import limits

    assert isinstance(limits.MAX_CHECKPOINT_MEMORY_FEATURES, int)
    assert isinstance(limits.MAX_CHECKPOINT_TOTAL_FEATURES, int)
    assert isinstance(limits.CHECKPOINT_FEATURE_CHUNK_SIZE, int)
    assert isinstance(limits.MAX_CONNECTION_TABLES, int)
    assert 0 < limits.CHECKPOINT_FEATURE_CHUNK_SIZE <= limits.MAX_CHECKPOINT_MEMORY_FEATURES
    assert limits.MAX_CHECKPOINT_MEMORY_FEATURES <= limits.MAX_CHECKPOINT_TOTAL_FEATURES
    assert limits.MAX_CONNECTION_TABLES > 0


def test_create_checkpoint_chunks_pumps_and_enforces_deadline(plugin_handlers, monkeypatch):
    import itertools

    session_mod = plugin_handlers.session
    base_mod = plugin_handlers.base

    monkeypatch.setattr(session_mod, "CHECKPOINT_FEATURE_CHUNK_SIZE", 2)
    monkeypatch.setattr(session_mod, "MAX_CHECKPOINT_MEMORY_FEATURES", 10)
    monkeypatch.setattr(
        session_mod, "QgsWkbTypes", MagicMock(**{"displayString.return_value": "Point"})
    )

    added_batches = []
    snapshot_layer = MagicMock()
    snapshot_layer.dataProvider.return_value.addFeatures.side_effect = lambda b: (
        added_batches.append(list(b))
    )
    monkeypatch.setattr(session_mod, "QgsVectorLayer", MagicMock(return_value=snapshot_layer))

    mem_layer = _make_memory_layer("m1", "points", ["f1", "f2", "f3", "f4", "f5"])
    mem_layer.type.return_value = session_mod.LAYER_VECTOR

    project = MagicMock()
    project.mapLayers.return_value = {"m1": mem_layer}
    project.fileName.return_value = ""
    project.isDirty.return_value = False
    project.write.return_value = True
    monkeypatch.setattr(session_mod, "QgsProject", MagicMock(**{"instance.return_value": project}))

    fake_qcore = MagicMock()
    monkeypatch.setattr(base_mod, "QCoreApplication", fake_qcore)
    # Advance clock by 0.06s per call so CooperativeDeadline pumps Qt events.
    clock = iter([i * 0.06 for i in range(50)])
    monkeypatch.setattr(base_mod.time, "monotonic", lambda: next(clock))

    class Server(session_mod.SessionHandlers, base_mod.HandlerBase):
        LOG_TAG = "test"

        def __init__(self):
            self._checkpoints = {}
            self._checkpoint_ids = itertools.count(1)
            self._checkpoint_dir = None
            self._journal = []

    srv = Server()
    res = srv.create_checkpoint(name="chunked")
    assert res["name"] == "chunked"
    assert [len(b) for b in added_batches] == [2, 2, 1]
    assert fake_qcore.processEvents.call_count > 0
    assert srv._checkpoints[res["id"]]["memory_feature_count"] == 5

    # Expired deadline raises CommandError before writing project
    project.write.reset_mock()
    timeout_ticks = iter([0.0, 0.0, 100.0])
    monkeypatch.setattr(base_mod.time, "monotonic", lambda: next(timeout_ticks))
    with pytest.raises(base_mod.CommandError, match="create_checkpoint timed out"):
        srv.create_checkpoint(name="too_slow")
    project.write.assert_not_called()


def test_create_checkpoint_skips_oversized_memory_layer_and_evicts_by_aggregate_budget(
    plugin_handlers, monkeypatch, tmp_path
):
    import itertools

    session_mod = plugin_handlers.session
    base_mod = plugin_handlers.base

    monkeypatch.setattr(session_mod, "MAX_CHECKPOINT_MEMORY_FEATURES", 3)
    monkeypatch.setattr(session_mod, "MAX_CHECKPOINT_TOTAL_FEATURES", 5)
    monkeypatch.setattr(session_mod, "CHECKPOINT_FEATURE_CHUNK_SIZE", 2)
    monkeypatch.setattr(
        session_mod, "QgsWkbTypes", MagicMock(**{"displayString.return_value": "Point"})
    )
    monkeypatch.setattr(
        session_mod, "QgsVectorLayer", MagicMock(side_effect=lambda *a: MagicMock())
    )

    small = _make_memory_layer("m_small", "small_mem", ["a", "b", "c"])
    small.type.return_value = session_mod.LAYER_VECTOR
    huge = _make_memory_layer("m_huge", "huge_mem", ["x", "y", "z", "w"])
    huge.type.return_value = session_mod.LAYER_VECTOR

    project = MagicMock()
    project.mapLayers.return_value = {"m_small": small, "m_huge": huge}
    project.fileName.return_value = ""
    project.isDirty.return_value = False

    def fake_write(path):
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("qgz")
        return True

    project.write.side_effect = fake_write
    monkeypatch.setattr(session_mod, "QgsProject", MagicMock(**{"instance.return_value": project}))

    class Server(session_mod.SessionHandlers, base_mod.HandlerBase):
        LOG_TAG = "test"

        def __init__(self):
            self._checkpoints = {}
            self._checkpoint_ids = itertools.count(1)
            self._checkpoint_dir = str(tmp_path)
            self._journal = []

    srv = Server()
    cp1 = srv.create_checkpoint(name="first")
    assert cp1["skipped_memory_layers"] == ["huge_mem"]
    assert "huge_mem" in cp1["note"]
    assert list(srv._checkpoints[cp1["id"]]["memory"]) == ["m_small"]
    assert srv._checkpoints[cp1["id"]]["memory_feature_count"] == 3
    cp1_path = srv._checkpoints[cp1["id"]]["path"]

    # Second checkpoint adds 3 more features (total 6 > MAX_CHECKPOINT_TOTAL_FEATURES=5),
    # evicting cp1 and deleting its .qgz file.
    cp2 = srv.create_checkpoint(name="second")
    assert list(srv._checkpoints) == [cp2["id"]]
    assert not (tmp_path / "cp1.qgz").exists()
    assert cp1_path == str(tmp_path / "cp1.qgz")
    assert (tmp_path / "cp2.qgz").exists()


def test_restore_checkpoint_chunks_and_enforces_deadline(plugin_handlers, monkeypatch):
    session_mod = plugin_handlers.session
    base_mod = plugin_handlers.base

    monkeypatch.setattr(session_mod, "CHECKPOINT_FEATURE_CHUNK_SIZE", 2)

    restored_batches = []
    target_provider = MagicMock()
    target_provider.addFeatures.side_effect = lambda b: restored_batches.append(list(b))
    target_layer = MagicMock()
    target_layer.dataProvider.return_value = target_provider

    project = MagicMock()
    project.fileName.return_value = "/work/p.qgz"
    project.mapLayer.return_value = target_layer
    monkeypatch.setattr(session_mod, "QgsProject", MagicMock(**{"instance.return_value": project}))

    snapshot = MagicMock()
    snapshot.getFeatures.side_effect = lambda: iter(["f1", "f2", "f3", "f4", "f5"])

    class Server(session_mod.SessionHandlers, base_mod.HandlerBase):
        LOG_TAG = "test"
        iface = MagicMock()

        def __init__(self):
            self._checkpoints = {
                "cp1": {
                    "id": "cp1",
                    "name": "cp1",
                    "created": "2026-01-01T00:00:00",
                    "layer_count": 1,
                    "path": "/tmp/cp1.qgz",
                    "memory": {"m1": snapshot},
                    "memory_feature_count": 5,
                    "seq": 0,
                }
            }
            self._journal = []
            self._journal_bytes = 0

        @staticmethod
        def _read_project(_path):
            return True, []

    srv = Server()
    res = srv.restore_checkpoint("cp1")
    assert res["restored"] == "cp1"
    assert [len(b) for b in restored_batches] == [2, 2, 1]
    target_provider.truncate.assert_called_once()
    target_layer.updateExtents.assert_called_once()

    # Deadline expiry raises CommandError
    ticks = iter([0.0, 0.0, 100.0])
    monkeypatch.setattr(base_mod.time, "monotonic", lambda: next(ticks))
    with pytest.raises(base_mod.CommandError, match="restore_checkpoint timed out"):
        srv.restore_checkpoint("cp1")


# ---------------------------------------------------------------------------
# Connections: list_connection_tables limit cap, truncation, and deadline
# ---------------------------------------------------------------------------


def test_list_connection_tables_validates_limit_caps_and_enforces_deadline(
    plugin_handlers, monkeypatch
):
    from qgis_listener.limits import MAX_CONNECTION_TABLES

    conn_mod = plugin_handlers.connections
    base_mod = plugin_handlers.base

    def make_table(idx):
        t = MagicMock()
        t.tableName.return_value = f"tbl_{idx}"
        t.schema.return_value = "public"
        t.geometryColumn.return_value = "geom"
        t.primaryKeyColumns.return_value = ["id"]
        t.comment.return_value = ""
        t.crsList.return_value = []
        t.flags.return_value = 0
        return t

    conn = MagicMock()
    conn.capabilities.return_value = 0
    conn.tables.return_value = [make_table(i) for i in range(5)]

    class Server(conn_mod.ConnectionHandlers, base_mod.HandlerBase):
        def _connection(self, provider, connection):
            return conn

    srv = Server()

    # Invalid limits rejected via resolve_row_limit
    for bad_limit in [-2, MAX_CONNECTION_TABLES + 1, True, 1.5, "many"]:
        with pytest.raises(base_mod.CommandError, match="limit"):
            srv.list_connection_tables("postgres", "pg", schema="public", limit=bad_limit)

    # Capped limit returns truncated=True and total_count
    capped = srv.list_connection_tables("postgres", "pg", schema="public", limit=2)
    assert capped["count"] == 2
    assert capped["total_count"] == 5
    assert capped["truncated"] is True
    assert [t["name"] for t in capped["tables"]] == ["tbl_0", "tbl_1"]

    # -1 resolves to MAX_CONNECTION_TABLES (not truncated here since 5 <= MAX_CONNECTION_TABLES)
    full = srv.list_connection_tables("postgres", "pg", schema="public", limit=-1)
    assert full["count"] == 5
    assert full["total_count"] == 5
    assert full["truncated"] is False

    # Deadline expiry raises CommandError
    ticks = iter([0.0, 0.0, 100.0])
    monkeypatch.setattr(base_mod.time, "monotonic", lambda: next(ticks))
    with pytest.raises(base_mod.CommandError, match="list_connection_tables timed out"):
        srv.list_connection_tables("postgres", "pg", schema="public")
