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

    monkeypatch.setattr(
        sys.modules["qgis.analysis"], "QgsRasterCalculator", TimedOutCalc, raising=False
    )
    monkeypatch.setattr(
        sys.modules["qgis.analysis"], "QgsRasterCalculatorEntry", MagicMock, raising=False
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

    # Timeout during expression counting
    fake_expr = MagicMock(**{"needsGeometry.return_value": False})
    monkeypatch.setattr(srv, "_check_filter_expression", lambda _l, _e: fake_expr)
    layer.getFeatures.return_value = [MagicMock(), MagicMock()]
    ticks = iter([0.0, 0.0, 100.0])
    monkeypatch.setattr(base_mod.time, "monotonic", lambda: next(ticks))
    with pytest.raises(base_mod.CommandError, match="get_layer_features timed out"):
        srv.get_layer_features("lid", expression="1 = 1")

    # Timeout during feature iteration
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
