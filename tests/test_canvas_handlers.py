"""render_map_base64 against a stubbed qgis (no QGIS needed)."""

from unittest.mock import MagicMock

import pytest


class FakeSignal:
    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)

    def emit(self):
        for slot in list(self.slots):
            slot()


class FakeLoop:
    exec_calls = 0

    def __init__(self):
        pass

    def quit(self):
        pass

    def exec(self):
        FakeLoop.exec_calls += 1


class SyncFinishJob:
    """A render job whose `finished` fires inside start(), as for a trivial project."""

    def __init__(self, settings):
        self.finished = FakeSignal()

    def start(self):
        self.finished.emit()

    def renderedImage(self):
        return MagicMock()

    def errors(self):
        return []


@pytest.fixture
def canvas_module(plugin_handlers, monkeypatch):
    import qgis_listener.handlers.canvas as canvas

    FakeLoop.exec_calls = 0
    monkeypatch.setattr(canvas, "QEventLoop", FakeLoop)
    monkeypatch.setattr(canvas, "QTimer", MagicMock())
    monkeypatch.setattr(canvas, "QgsMapSettings", MagicMock())
    monkeypatch.setattr(canvas, "QgsVectorSimplifyMethod", MagicMock())
    monkeypatch.setattr(canvas, "QByteArray", bytearray)
    monkeypatch.setattr(canvas, "QBuffer", MagicMock())
    return canvas


def test_render_does_not_wait_when_finished_fires_inside_start(
    canvas_module, plugin_handlers, monkeypatch
):
    monkeypatch.setattr(canvas_module, "QgsMapRendererParallelJob", SyncFinishJob)

    class Server(canvas_module.CanvasHandlers, plugin_handlers.base.HandlerBase):
        iface = MagicMock()

    result = Server().render_map_base64(width=10, height=10)

    assert result["mime_type"] == "image/png"
    assert FakeLoop.exec_calls == 0, "waiting on an already-finished job blocks until the timeout"


def test_canvas_handlers_raise_command_error_when_iface_is_none(canvas_module, plugin_handlers):
    class Server(canvas_module.CanvasHandlers, plugin_handlers.base.HandlerBase):
        iface = None

    with pytest.raises(plugin_handlers.base.CommandError, match="Map canvas is not available"):
        Server().get_canvas_extent()


def test_transform_coordinates_rejects_malformed_point(canvas_module, plugin_handlers, monkeypatch):
    monkeypatch.setattr(canvas_module, "QgsProject", MagicMock())

    class Server(canvas_module.CanvasHandlers, plugin_handlers.base.HandlerBase):
        pass

    with pytest.raises(plugin_handlers.base.CommandError, match="Invalid point"):
        Server().transform_coordinates("EPSG:4326", "EPSG:3857", point={"x": 0.0})


def test_finish_job_marks_cancelled_without_recording_when_server_stopped(plugin_handlers):
    import qgis_listener.server as server_mod

    srv = server_mod.QgisMCPServer()
    srv.running = True
    srv._record = MagicMock()
    job = {
        "id": "job1",
        "algorithm": "native:buffer",
        "state": "running",
        "started": 0.0,
        "parameters": {},
        "load_results": False,
        "ellipsoid": None,
        "existing": {},
        "task": MagicMock(),
        "feedback": MagicMock(),
    }
    srv._jobs["job1"] = job

    srv.stop()
    srv._finish_job(job, True, {"OUTPUT": "out"})

    assert job["state"] == "cancelled"
    assert job["error"] == "Server stopped"
    srv._record.assert_not_called()


def test_server_stop_cancels_only_running_background_jobs(plugin_handlers):
    import qgis_listener.server as server_mod

    srv = server_mod.QgisMCPServer()
    running_task = MagicMock()
    finished_task = MagicMock()
    srv._jobs = {
        "job1": {"state": "running", "task": running_task},
        "job2": {"state": "succeeded", "task": finished_task},
    }

    srv.stop()

    assert srv.running is False
    running_task.cancel.assert_called_once_with()
    finished_task.cancel.assert_not_called()
    assert "job2" not in srv._jobs
    assert "job1" in srv._jobs


def test_server_stop_and_finish_job_restores_output_mtime_and_releases_lease(
    plugin_handlers, monkeypatch, tmp_path
):
    import os

    import qgis_listener.credentials as creds_mod
    import qgis_listener.server as server_mod

    out_file = tmp_path / "existing.gpkg"
    out_file.write_bytes(b"old-output")
    orig_ns = os.stat(out_file).st_mtime_ns

    srv = server_mod.QgisMCPServer()
    srv.running = True
    monkeypatch.setattr(srv, "_output_paths", lambda alg, params: [str(out_file)])
    existing = srv._output_files_before("native:buffer", {"OUTPUT": str(out_file)})
    # Confirm _output_files_before actually backdated the file by 10 seconds.
    assert os.stat(out_file).st_mtime_ns == orig_ns - 10_000_000_000

    lease = creds_mod.acquire_credential_lease(background=True)
    assert isinstance(creds_mod.QgsCredentials.instance(), creds_mod._QuietCredentials)

    context = MagicMock()
    running_task = MagicMock()
    job = {
        "id": "job1",
        "algorithm": "native:buffer",
        "state": "running",
        "started": 0.0,
        "parameters": {"OUTPUT": str(out_file)},
        "load_results": False,
        "ellipsoid": None,
        "existing": existing,
        "task": running_task,
        "context": context,
        "feedback": MagicMock(),
        "_cred_lease": lease,
    }
    srv._jobs["job1"] = job
    srv._jobs["job_done"] = {"id": "job_done", "state": "succeeded"}

    srv.stop()

    # Finished jobs are pruned and GUI credentials are restored immediately on stop.
    assert "job_done" not in srv._jobs
    running_task.cancel.assert_called_once_with()
    assert lease.released is True
    assert creds_mod.QgsCredentials.instance() == "gui-dialog"

    # When Qt later delivers the executed signal, _finish_job restores mtime and cleans up.
    srv._finish_job(job, False, {})

    assert job["state"] == "cancelled"
    assert job["error"] == "Server stopped"
    assert os.stat(out_file).st_mtime_ns == orig_ns
    for key in ("task", "context", "feedback", "existing", "_cred_lease"):
        assert key not in job
    context.temporaryLayerStore.return_value.removeAllMapLayers.assert_called_once_with()
    assert creds_mod.QgsCredentials.instance() == "gui-dialog"


def test_export_3d_layout_png_deletes_layout_on_early_error(plugin_handlers, monkeypatch):
    import sys
    import types

    canvas_mod = plugin_handlers.canvas
    fake_layout = MagicMock()
    monkeypatch.setattr(canvas_mod, "QgsPrintLayout", lambda _proj: fake_layout)
    monkeypatch.setattr(canvas_mod, "QgsProject", MagicMock())
    monkeypatch.setattr(canvas_mod, "QgsLayoutSize", MagicMock())

    fake_3d = types.ModuleType("qgis._3d")

    def _boom(_layout):
        raise RuntimeError("3d init failed")

    fake_3d.QgsLayoutItem3DMap = _boom
    monkeypatch.setitem(sys.modules, "qgis._3d", fake_3d)

    with pytest.raises(RuntimeError, match="3d init failed"):
        canvas_mod.CanvasHandlers._export_3d_layout_png(MagicMock(), MagicMock(), 100, 100, 96)

    fake_layout.deleteLater.assert_called_once()


def test_create_layout_deletes_layout_when_add_fails(plugin_handlers, monkeypatch):
    layout_mod = plugin_handlers.layout
    base_mod = plugin_handlers.base

    fake_layout = MagicMock()
    fake_project = MagicMock()
    fake_project.layoutManager.return_value.addLayout.return_value = False
    monkeypatch.setattr(layout_mod, "QgsPrintLayout", lambda _proj: fake_layout)
    monkeypatch.setattr(layout_mod, "QgsProject", MagicMock(instance=lambda: fake_project))
    monkeypatch.setattr(layout_mod, "QgsLayoutItemPage", MagicMock())

    class Server(layout_mod.LayoutHandlers, base_mod.HandlerBase):
        pass

    with pytest.raises(base_mod.CommandError, match="Could not add layout"):
        Server().create_layout("Dup")

    fake_layout.deleteLater.assert_called_once()


def test_add_layout_scalebar_applies_width_and_height(plugin_handlers, monkeypatch):
    import sys

    layout_mod = plugin_handlers.layout
    base_mod = plugin_handlers.base

    fake_bar = MagicMock()
    monkeypatch.setattr(
        sys.modules["qgis.core"], "QgsLayoutItemScaleBar", lambda _layout: fake_bar, raising=False
    )
    monkeypatch.setattr(layout_mod, "QgsLayoutPoint", lambda x, y: (x, y))
    monkeypatch.setattr(layout_mod, "QgsLayoutSize", lambda w, h: ("size", w, h))

    class Server(layout_mod.LayoutHandlers, base_mod.HandlerBase):
        def _get_layout(self, _name):
            return MagicMock()

        def _find_layout_map(self, _layout, _id):
            return None

    Server().add_layout_scalebar("Map1", x=10, y=20, width=95, height=25)
    fake_bar.attemptResize.assert_called_once_with(("size", 95, 25))


def test_set_canvas_extent_converts_qgs_cs_exception_to_command_error(
    canvas_module, plugin_handlers, monkeypatch
):
    class FailingTransform:
        def __init__(self, src, dst, project):
            pass

        def transformBoundingBox(self, rect, handle180Crossover=False):
            raise canvas_module.QgsCsException("out of projection domain")

    monkeypatch.setattr(canvas_module, "QgsCoordinateTransform", FailingTransform)
    monkeypatch.setattr(canvas_module, "QgsProject", MagicMock())
    monkeypatch.setattr(
        plugin_handlers.base,
        "QgsCoordinateReferenceSystem",
        lambda s: MagicMock(**{"isValid.return_value": True, "authid.return_value": s}),
    )

    class Server(canvas_module.CanvasHandlers, plugin_handlers.base.HandlerBase):
        iface = MagicMock()

    server = Server()
    server.iface.mapCanvas.return_value.mapSettings.return_value.destinationCrs.return_value = (
        MagicMock(**{"authid.return_value": "EPSG:3857"})
    )

    with pytest.raises(plugin_handlers.base.CommandError, match="Coordinate transformation failed"):
        server.set_canvas_extent(0, 0, 1, 1, crs="EPSG:4326")

    server.iface.mapCanvas.return_value.setExtent.assert_not_called()


@pytest.mark.parametrize("bad_val", [True, "not-a-number", float("nan"), float("inf"), None])
def test_set_canvas_extent_rejects_invalid_numeric_bounds(canvas_module, plugin_handlers, bad_val):
    class Server(canvas_module.CanvasHandlers, plugin_handlers.base.HandlerBase):
        iface = MagicMock()

    with pytest.raises(plugin_handlers.base.CommandError, match="extent xmin"):
        Server().set_canvas_extent(bad_val, 0, 1, 1)


@pytest.mark.parametrize(
    "bad_bbox",
    [
        "not-a-dict",
        [0, 0, 1, 1],
        {},
        {"xmin": 0, "ymin": 0, "xmax": 1},
        {"xmin": 0, "ymin": 0, "xmax": 1, "ymax": 1, "extra": 2},
        {"xmin": True, "ymin": 0, "xmax": 1, "ymax": 1},
        {"xmin": float("nan"), "ymin": 0, "xmax": 1, "ymax": 1},
    ],
)
def test_transform_coordinates_rejects_malformed_bbox(
    canvas_module, plugin_handlers, monkeypatch, bad_bbox
):
    monkeypatch.setattr(canvas_module, "QgsProject", MagicMock())
    monkeypatch.setattr(
        plugin_handlers.base,
        "QgsCoordinateReferenceSystem",
        lambda s: MagicMock(**{"isValid.return_value": True, "authid.return_value": s}),
    )

    class Server(canvas_module.CanvasHandlers, plugin_handlers.base.HandlerBase):
        pass

    with pytest.raises(plugin_handlers.base.CommandError, match="bbox"):
        Server().transform_coordinates("EPSG:4326", "EPSG:3857", bbox=bad_bbox)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"point": [1.0, 2.0]},
        {"points": [[1.0, 2.0]]},
        {"bbox": {"xmin": 0, "ymin": 0, "xmax": 1, "ymax": 1}},
    ],
)
def test_transform_coordinates_converts_qgs_cs_exception_to_command_error(
    canvas_module, plugin_handlers, monkeypatch, kwargs
):
    class FailingTransform:
        def __init__(self, src, dst, project):
            pass

        def transform(self, pt):
            raise canvas_module.QgsCsException("point out of bounds")

        def transformBoundingBox(self, rect, handle180Crossover=False):
            raise canvas_module.QgsCsException("bbox out of bounds")

    monkeypatch.setattr(canvas_module, "QgsCoordinateTransform", FailingTransform)
    monkeypatch.setattr(canvas_module, "QgsProject", MagicMock())
    monkeypatch.setattr(
        plugin_handlers.base,
        "QgsCoordinateReferenceSystem",
        lambda s: MagicMock(**{"isValid.return_value": True, "authid.return_value": s}),
    )

    class Server(canvas_module.CanvasHandlers, plugin_handlers.base.HandlerBase):
        pass

    with pytest.raises(plugin_handlers.base.CommandError, match="Coordinate transformation failed"):
        Server().transform_coordinates("EPSG:4326", "EPSG:3857", **kwargs)


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"scale": 0}, "scale"),
        ({"scale": -100}, "scale"),
        ({"scale": True}, "scale"),
        ({"scale": float("inf")}, "scale"),
        ({"rotation": float("nan")}, "rotation"),
        ({"rotation": "north"}, "rotation"),
    ],
)
def test_set_canvas_scale_rejects_invalid_numeric_inputs(
    canvas_module, plugin_handlers, kwargs, match
):
    class Server(canvas_module.CanvasHandlers, plugin_handlers.base.HandlerBase):
        iface = MagicMock()

    with pytest.raises(plugin_handlers.base.CommandError, match=match):
        Server().set_canvas_scale(**kwargs)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), "nan", "inf", "-inf"])
def test_canvas_handlers_reject_non_finite_floats_and_strings(
    canvas_module, plugin_handlers, monkeypatch, bad
):
    monkeypatch.setattr(canvas_module, "QgsProject", MagicMock())
    command_error = plugin_handlers.base.CommandError

    class Server(canvas_module.CanvasHandlers, plugin_handlers.base.HandlerBase):
        iface = MagicMock()

    srv = Server()

    with pytest.raises(command_error, match="extent"):
        srv.set_canvas_extent(bad, 0, 10, 10)
    with pytest.raises(command_error, match="scale"):
        srv.set_canvas_scale(scale=bad)
    with pytest.raises(command_error, match="rotation"):
        srv.set_canvas_scale(rotation=bad)
    with pytest.raises(command_error, match="pitch"):
        srv.get_3d_screenshot(pitch=bad)
    with pytest.raises(command_error, match="heading"):
        srv.get_3d_screenshot(heading=bad)
    with pytest.raises(command_error, match="distance"):
        srv.get_3d_screenshot(distance=bad)
    with pytest.raises(command_error, match="bbox"):
        srv.transform_coordinates(
            "EPSG:4326",
            "EPSG:3857",
            bbox={"xmin": bad, "ymin": 0, "xmax": 10, "ymax": 10},
        )


def test_canvas_extent_and_transform_allow_antimeridian_and_reject_inverted_y(
    canvas_module, plugin_handlers, monkeypatch
):
    monkeypatch.setattr(canvas_module, "QgsProject", MagicMock())
    monkeypatch.setattr(canvas_module, "QgsRectangle", lambda *a: MagicMock())
    command_error = plugin_handlers.base.CommandError

    class Server(canvas_module.CanvasHandlers, plugin_handlers.base.HandlerBase):
        iface = MagicMock()

    srv = Server()

    with pytest.raises(command_error, match="ymin <= ymax"):
        srv.set_canvas_extent(0, 10, 10, 5)
    with pytest.raises(command_error, match="ymin <= ymax"):
        srv.transform_coordinates(
            "EPSG:4326",
            "EPSG:3857",
            bbox={"xmin": 0, "ymin": 10, "xmax": 10, "ymax": 5},
        )

    # Antimeridian crossing (xmin > xmax) and large projected coordinates remain accepted.
    res = srv.set_canvas_extent(170, -10, -170, 10)
    assert "extent" in res
    res_proj = srv.set_canvas_extent(-20037508.34, -20037508.34, 20037508.34, 20037508.34)
    assert "extent" in res_proj
