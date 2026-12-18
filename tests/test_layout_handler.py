"""Unit tests for LayoutHandlers.export_atlas against a stubbed qgis."""

from unittest.mock import MagicMock

import pytest


@pytest.fixture
def atlas_env(plugin_handlers, monkeypatch):
    """Build a minimal LayoutHandlers instance with a stubbed layout and atlas."""

    class Server(plugin_handlers.layout.LayoutHandlers, plugin_handlers.base.HandlerBase):
        LOG_TAG = "test"

    server = Server()
    atlas = MagicMock()
    atlas.enabled.return_value = True
    atlas.count.return_value = 5

    layout = MagicMock()
    layout.atlas.return_value = atlas
    monkeypatch.setattr(server, "_get_layout", lambda name: layout)

    exporter = plugin_handlers.layout.QgsLayoutExporter
    monkeypatch.setattr(plugin_handlers.layout, "LAYOUT_SUCCESS", 0)
    return server, atlas, exporter


def test_export_atlas_pdf_passes_responsive_feedback_and_returns_payload(
    atlas_env, plugin_handlers, monkeypatch
):
    server, atlas, exporter = atlas_env
    captured = {}

    def fake_export_pdf(it, path, settings, feedback):
        captured["args"] = (it, path, settings, feedback)
        return 0, ""

    monkeypatch.setattr(exporter, "exportToPdf", fake_export_pdf, raising=False)

    res = server.export_atlas("Map1", "/tmp/atlas.pdf", format="pdf", dpi=150)

    assert res == {"ok": True, "output": "/tmp/atlas.pdf", "count": 5}
    assert captured["args"][0] is atlas
    assert captured["args"][1] == "/tmp/atlas.pdf"
    assert captured["args"][2].dpi == 150
    fb = captured["args"][3]
    assert isinstance(fb, plugin_handlers.base.ResponsiveFeedback)
    assert fb.budget == server._ATLAS_TIMEOUT


def test_export_atlas_image_passes_responsive_feedback_and_custom_timeout(
    atlas_env, plugin_handlers, monkeypatch, tmp_path
):
    server, atlas, exporter = atlas_env
    captured = {}

    def fake_export_image(it, base, fmt, settings, feedback):
        captured["args"] = (it, base, fmt, settings, feedback)
        return 0, ""

    monkeypatch.setattr(exporter, "exportToImage", fake_export_image, raising=False)

    out_dir = str(tmp_path / "atlas_png")
    res = server.export_atlas("Map1", out_dir, format="png", dpi=200, timeout=120)

    assert res == {"ok": True, "output": out_dir, "count": 5}
    assert captured["args"][0] is atlas
    assert captured["args"][2] == "png"
    assert captured["args"][3].dpi == 200
    fb = captured["args"][4]
    assert isinstance(fb, plugin_handlers.base.ResponsiveFeedback)
    assert fb.budget == 120.0


def test_export_atlas_pdf_pumps_events_and_cancels_on_timeout(
    atlas_env, plugin_handlers, monkeypatch
):
    server, _, exporter = atlas_env
    process_events = plugin_handlers.base.QCoreApplication.processEvents
    process_events.reset_mock()
    now = [50.0]
    monkeypatch.setattr(plugin_handlers.base.time, "monotonic", lambda: now[0])
    cancelled = []

    def slow_pdf(it, path, settings, feedback):
        monkeypatch.setattr(feedback, "cancel", lambda: cancelled.append(True))
        feedback.setProgress(25)
        now[0] += 0.06
        feedback.setProgress(50)
        now[0] += 1.0
        feedback.setProgress(75)
        return 4, "Canceled"

    monkeypatch.setattr(exporter, "exportToPdf", slow_pdf, raising=False)

    with pytest.raises(plugin_handlers.layout.CommandError, match=r"cancelled after 0\.5s"):
        server.export_atlas("Map1", "/tmp/atlas.pdf", format="pdf", timeout=0.5)

    assert process_events.call_count == 2
    assert cancelled == [True]


def test_export_atlas_image_cancels_on_timeout(atlas_env, plugin_handlers, monkeypatch, tmp_path):
    server, _, exporter = atlas_env
    now = [50.0]
    monkeypatch.setattr(plugin_handlers.base.time, "monotonic", lambda: now[0])

    def slow_image(it, base, fmt, settings, feedback):
        now[0] += 2.0
        feedback.setProgress(50)
        return 4, "Canceled"

    monkeypatch.setattr(exporter, "exportToImage", slow_image, raising=False)

    with pytest.raises(plugin_handlers.layout.CommandError, match="cancelled after 1s"):
        server.export_atlas("Map1", str(tmp_path / "img"), format="png", timeout=1)


@pytest.mark.parametrize(
    "expr_kwarg,bad_value",
    [
        ("page_name_expression", '"bad" = = 1'),
        ("filter_expression", '"bad" = = 1'),
        ("sort_expression", '"bad" = = 1'),
        ("page_name_expression", 123),
        ("filter_expression", ["a"]),
        ("sort_expression", False),
    ],
)
def test_configure_atlas_validates_expressions_before_mutating_atlas(
    atlas_env, plugin_handlers, monkeypatch, expr_kwarg, bad_value
):
    server, atlas, _ = atlas_env
    layer = MagicMock()
    layer.type.return_value = plugin_handlers.base.LAYER_VECTOR
    monkeypatch.setattr(server, "_get_vector_layer", lambda lid: layer)

    bad_expr = MagicMock()
    bad_expr.hasParserError.return_value = True
    bad_expr.parserErrorString.return_value = "syntax error"
    monkeypatch.setattr(plugin_handlers.base, "QgsExpression", lambda _text: bad_expr)

    with pytest.raises(plugin_handlers.layout.CommandError):
        server.configure_atlas("Map1", "cov_layer", **{expr_kwarg: bad_value})

    atlas.setEnabled.assert_not_called()
    atlas.setCoverageLayer.assert_not_called()
    atlas.setPageNameExpression.assert_not_called()
    atlas.setFilterFeatures.assert_not_called()
    atlas.setFilterExpression.assert_not_called()
    atlas.setSortFeatures.assert_not_called()
    atlas.setSortExpression.assert_not_called()
    atlas.updateFeatures.assert_not_called()


def test_configure_atlas_allows_none_expressions(atlas_env, plugin_handlers, monkeypatch):
    server, atlas, _ = atlas_env
    layer = MagicMock()
    layer.name.return_value = "districts"
    monkeypatch.setattr(server, "_get_vector_layer", lambda lid: layer)

    res = server.configure_atlas("Map1", "cov_layer")

    assert res == {"ok": True, "coverage_layer": "districts", "enabled": True, "count": 5}
    atlas.setEnabled.assert_called_once_with(True)
    atlas.setCoverageLayer.assert_called_once_with(layer)


@pytest.mark.parametrize("bad_value", [123, None, ["pdf"], {"fmt": "pdf"}])
def test_layout_handlers_reject_non_string_format_and_orientation(
    atlas_env, plugin_handlers, bad_value
):
    server, _, _ = atlas_env
    CommandError = plugin_handlers.layout.CommandError

    with pytest.raises(CommandError, match="format must be a string"):
        server.export_layout("Map1", "/tmp/out.pdf", format=bad_value)

    with pytest.raises(CommandError, match="orientation must be a string"):
        server.create_layout("NewLayout", orientation=bad_value)

    with pytest.raises(CommandError, match="format must be a string"):
        server.export_atlas("Map1", "/tmp/atlas.pdf", format=bad_value)


@pytest.mark.parametrize(
    "expr_kwarg",
    ["page_name_expression", "filter_expression", "sort_expression"],
)
def test_configure_atlas_rejects_blocked_expression_functions(
    atlas_env, plugin_handlers, monkeypatch, expr_kwarg
):
    server, atlas, _ = atlas_env
    layer = MagicMock()
    monkeypatch.setattr(server, "_get_vector_layer", lambda lid: layer)

    fn_node_cls = plugin_handlers.base.QgsExpressionNodeFunction

    class _EnvNode(fn_node_cls):
        def fnIndex(self):
            return 0

    class _EnvFn:
        def name(self):
            return "env"

    class _EnvExpr:
        def __init__(self, _text):
            pass

        @classmethod
        def Functions(cls):
            return [_EnvFn()]

        def hasParserError(self):
            return False

        def rootNode(self):
            return _EnvNode()

    monkeypatch.setattr(plugin_handlers.base, "QgsExpression", _EnvExpr)

    with pytest.raises(plugin_handlers.layout.CommandError, match="env"):
        server.configure_atlas("Map1", "cov_layer", **{expr_kwarg: "env('QGIS_MCP_TEST_MARKER')"})

    atlas.setEnabled.assert_not_called()
    atlas.setPageNameExpression.assert_not_called()
    atlas.setFilterExpression.assert_not_called()
    atlas.setSortExpression.assert_not_called()
