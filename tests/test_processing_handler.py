"""execute_processing's load_results path against a stubbed qgis (#46).

`processing.runAndLoadResults` rewrites the destination entries of the parameters dict in
place (into `QgsProcessingOutputLayerDefinition`), so the output verification added for
issue #40 has to run against a snapshot taken before the run or it silently stops checking
anything.
"""

import os
import sys
from unittest.mock import MagicMock, patch

import pytest


class _OutputLayerDefinition:
    """Stand-in for what runAndLoadResults writes back into the parameters dict."""

    def __init__(self, sink):
        self.sink = sink


@pytest.fixture
def processing(plugin_handlers, monkeypatch):
    class Server(plugin_handlers.processing.ProcessingHandlers, plugin_handlers.base.HandlerBase):
        LOG_TAG = "test"

    server = Server()
    calls = {"runner": None, "checked": None, "context": None}

    def run(algorithm, parameters, feedback=None, context=None):
        calls["runner"] = "run"
        calls["context"] = context
        return {"OUTPUT": parameters["OUTPUT"]}

    def run_and_load_results(algorithm, parameters, feedback=None, context=None):
        calls["runner"] = "runAndLoadResults"
        parameters["OUTPUT"] = _OutputLayerDefinition(parameters["OUTPUT"])
        return {"OUTPUT": "output layer"}

    monkeypatch.setattr(sys.modules["processing"], "run", run, raising=False)
    monkeypatch.setattr(
        sys.modules["processing"], "runAndLoadResults", run_and_load_results, raising=False
    )

    def missing_outputs(algorithm, parameters):
        calls["checked"] = dict(parameters)
        return []

    monkeypatch.setattr(server, "_missing_outputs", missing_outputs)
    return server, calls


def _project(plugin_handlers, monkeypatch, *snapshots):
    """Make QgsProject.instance().mapLayers() return each snapshot in turn."""
    project = plugin_handlers.processing.QgsProject.instance.return_value
    monkeypatch.setattr(project.mapLayers, "side_effect", list(snapshots))
    return project


class _Layer:
    def __init__(self, name):
        self._name = name

    def name(self):
        return self._name


def test_load_results_runs_the_loading_variant_and_reports_the_new_layers(
    processing, plugin_handlers, monkeypatch
):
    server, calls = processing
    _project(
        plugin_handlers,
        monkeypatch,
        {"old_1": _Layer("cities")},
        {"old_1": _Layer("cities"), "new_1": _Layer("Buffered")},
    )

    response = server.execute_processing(
        "native:buffer", {"INPUT": "cities", "OUTPUT": "TEMPORARY_OUTPUT"}, load_results=True
    )

    assert calls["runner"] == "runAndLoadResults"
    assert response["loaded_layers"] == [{"id": "new_1", "name": "Buffered"}]


def test_default_stays_on_processing_run_and_loads_nothing(processing):
    server, calls = processing

    response = server.execute_processing("native:buffer", {"INPUT": "c", "OUTPUT": "/tmp/o.gpkg"})

    assert calls["runner"] == "run"
    assert "loaded_layers" not in response


def test_output_verification_survives_the_parameter_rewrite(
    processing, plugin_handlers, monkeypatch
):
    """#40's check must see the path the caller asked for, not the rewritten value."""
    server, calls = processing
    _project(plugin_handlers, monkeypatch, {}, {})

    server.execute_processing(
        "native:buffer", {"INPUT": "c", "OUTPUT": "/tmp/out.gpkg"}, load_results=True
    )

    assert calls["checked"]["OUTPUT"] == "/tmp/out.gpkg"


def test_failed_run_reports_the_engine_reason_not_just_the_generic_message(
    processing, plugin_handlers, monkeypatch
):
    """processing.run raises a generic exception; the real reason went to the feedback."""
    server, _ = processing

    def run(algorithm, parameters, feedback=None, context=None):
        # What _ResponsiveFeedback.reportError collects (the stub base has no reportError).
        feedback.errors.append("Input layer has fewer than 3 points")
        raise Exception("There were errors executing the algorithm.")

    monkeypatch.setattr(sys.modules["processing"], "run", run, raising=False)
    CommandError = plugin_handlers.processing.CommandError

    with pytest.raises(CommandError) as excinfo:
        server.execute_processing("native:voronoipolygons", {"INPUT": "c"})

    message = str(excinfo.value)
    assert "There were errors executing the algorithm." in message
    assert "Input layer has fewer than 3 points" in message


@pytest.fixture
def dataobjects(monkeypatch):
    """Stub processing.tools.dataobjects; createContext returns one recording context."""
    from unittest.mock import MagicMock

    module = MagicMock()
    monkeypatch.setitem(sys.modules, "processing.tools", MagicMock(dataobjects=module))
    monkeypatch.setitem(sys.modules, "processing.tools.dataobjects", module)
    return module


def test_default_run_leaves_the_context_to_processing(processing):
    server, calls = processing

    server.execute_processing("native:buffer", {"INPUT": "c", "OUTPUT": "/tmp/o.gpkg"})

    assert calls["context"] is None


def test_ellipsoid_is_set_on_the_processing_context(processing, dataobjects):
    """Argleton c008/c023: WGS84 areas were measured on the project's ellipsoid."""
    server, calls = processing

    server.execute_processing(
        "native:exportaddgeometrycolumns",
        {"INPUT": "c", "OUTPUT": "TEMPORARY_OUTPUT"},
        ellipsoid="EPSG:7030",
    )

    context = dataobjects.createContext.return_value
    assert calls["context"] is context
    context.setEllipsoid.assert_called_once_with("EPSG:7030")


def test_unknown_ellipsoid_is_refused_before_running(
    processing, plugin_handlers, dataobjects, monkeypatch
):
    server, calls = processing
    params = plugin_handlers.processing.QgsEllipsoidUtils.ellipsoidParameters.return_value
    with (
        patch.object(params, "valid", False),
        pytest.raises(plugin_handlers.processing.CommandError, match="Unknown ellipsoid"),
    ):
        server.execute_processing("native:buffer", {"INPUT": "c"}, ellipsoid="bogus")

    assert calls["runner"] is None


# --- every _run_alg caller surfaces the algorithm's reason -------------------


def _failing_run(*reasons):
    def run(algorithm, parameters, feedback=None, context=None):
        feedback.errors.extend(reasons)
        raise Exception("There were errors executing the algorithm.")

    return run


def test_run_alg_callers_get_the_reason_as_a_command_error(
    processing, plugin_handlers, monkeypatch
):
    """zonal_statistics & co. used to surface the generic text as an internal error."""
    server, _ = processing
    monkeypatch.setattr(
        sys.modules["processing"], "run", _failing_run("Invalid band number for BAND (5)")
    )

    with pytest.raises(plugin_handlers.processing.CommandError) as excinfo:
        server._run_alg("native:zonalstatisticsfb", {"INPUT": "c"})

    assert "Invalid band number for BAND (5)" in str(excinfo.value)


def test_batch_run_error_carries_the_reason(processing, monkeypatch):
    server, _ = processing
    monkeypatch.setattr(sys.modules["processing"], "run", _failing_run("bad input"), raising=False)

    response = server.execute_processing_batch("native:buffer", [{"INPUT": "c"}])

    assert response["results"][0]["status"] == "error"
    assert "bad input" in response["results"][0]["message"]


def test_missing_output_message_keeps_every_reported_error(processing, monkeypatch):
    """GDAL's first stderr line is often a warning; the exit code comes last."""
    server, _ = processing
    monkeypatch.setattr(server, "_missing_outputs", lambda alg, params: ["/tmp/o.tif"])

    def run(algorithm, parameters, feedback=None, context=None):
        feedback.errors.extend(["Warning 1: harmless", "Process returned error code 1"])
        return {"OUTPUT": parameters["OUTPUT"]}

    monkeypatch.setattr(sys.modules["processing"], "run", run, raising=False)

    with pytest.raises(Exception, match="Process returned error code 1"):
        server._run_alg("gdal:translate", {"OUTPUT": "/tmp/o.tif"})


def test_cancelled_run_that_raises_reports_the_timeout(processing, plugin_handlers, monkeypatch):
    server, _ = processing

    def run(algorithm, parameters, feedback=None, context=None):
        feedback.timed_out = True
        raise Exception("Processing cancelled")

    monkeypatch.setattr(sys.modules["processing"], "run", run, raising=False)

    with pytest.raises(plugin_handlers.processing.CommandError, match="cancelled after"):
        server._run_alg("native:buffer", {"INPUT": "c"})


def test_export_vector_filtered_writes_directly_and_forwards_warnings(plugin_handlers, monkeypatch):
    layers_mod = plugin_handlers.layers
    base_mod = plugin_handlers.base

    class Server(
        layers_mod.LayerHandlers,
        plugin_handlers.processing.ProcessingHandlers,
        base_mod.HandlerBase,
    ):
        pass

    server = Server()
    monkeypatch.setattr(server, "_check_filter_expression", lambda *_a: None)

    recorded = []

    def fake_run(algorithm, parameters):
        recorded.append((algorithm, parameters))
        return (
            {"OUTPUT": parameters["OUTPUT"]},
            {"warnings": ["filter warn"], "warning_count": 2},
        )

    monkeypatch.setattr(server, "_run_alg_with_warnings", fake_run)

    layer_obj = object()
    result = server._export_vector_layer(layer_obj, "/tmp/out.gpkg", None, "id > 0")
    assert len(recorded) == 1
    alg, params = recorded[0]
    assert alg == "native:extractbyexpression"
    assert params == {"INPUT": layer_obj, "EXPRESSION": "id > 0", "OUTPUT": "/tmp/out.gpkg"}
    assert params["OUTPUT"] != "memory:"
    assert result == {
        "ok": True,
        "output": "/tmp/out.gpkg",
        "warnings": ["filter warn"],
        "warning_count": 2,
    }


# --- raster_calculator -------------------------------------------------------


class _Raster:
    def __init__(self, handlers, lid, name, provider="gdal", crs="EPSG:32631"):
        self._type = handlers.processing.LAYER_RASTER
        self._id, self._name, self._provider, self._crs = lid, name, provider, crs

    def type(self):
        return self._type

    def id(self):
        return self._id

    def name(self):
        return self._name

    def providerType(self):
        return self._provider

    def bandCount(self):
        return 1

    def crs(self):
        crs = self._crs

        class _Crs:
            def authid(self):
                return crs

        return _Crs()

    def extent(self):
        return f"extent-of-{self._id}"

    def width(self):
        return 4

    def height(self):
        return 4


@pytest.fixture
def calculator(plugin_handlers, monkeypatch):
    """Record the QgsRasterCalculator constructor arguments; succeed by default."""
    calls = {}

    class Calc:
        def __init__(self, *args):
            calls["args"] = args

        def processCalculation(self, feedback=None):
            calls["feedback"] = feedback
            return 0

        def lastError(self):
            return ""

    monkeypatch.setattr(sys.modules["qgis.analysis"], "QgsRasterCalculator", Calc, raising=False)

    class Server(plugin_handlers.processing.ProcessingHandlers, plugin_handlers.base.HandlerBase):
        LOG_TAG = "test"

    def load(*layers):
        project = plugin_handlers.processing.QgsProject.instance.return_value
        monkeypatch.setattr(
            project.mapLayers, "return_value", {layer.id(): layer for layer in layers}
        )

    return Server(), calls, load


def test_raster_calculator_writes_the_reference_crs_not_the_first_entrys(
    calculator, plugin_handlers
):
    """Argleton-class silent error: z32 loaded first used to label z31's grid EPSG:32632."""
    server, calls, load = calculator
    load(
        _Raster(plugin_handlers, "z32_id", "z32", crs="EPSG:32632"),
        _Raster(plugin_handlers, "z31_id", "z31", crs="EPSG:32631"),
    )

    response = server.raster_calculator('"z31@1"', "/tmp/o.tif", reference_layer="z31_id")

    args = calls["args"]
    assert args[3] == "extent-of-z31_id"
    assert args[4].authid() == "EPSG:32631", "output CRS must be the reference layer's"
    assert response["crs"] == "EPSG:32631"


def test_raster_calculator_refuses_an_unknown_reference_layer(calculator, plugin_handlers):
    server, _, load = calculator
    load(_Raster(plugin_handlers, "a_id", "a"))

    with pytest.raises(plugin_handlers.processing.CommandError, match="not found"):
        server.raster_calculator('"a@1"', "/tmp/o.tif", reference_layer="typo")


def test_raster_calculator_refuses_an_ambiguous_layer_name(calculator, plugin_handlers):
    server, _, load = calculator
    load(_Raster(plugin_handlers, "d1", "dem"), _Raster(plugin_handlers, "d2", "dem"))

    with pytest.raises(plugin_handlers.processing.CommandError, match="Ambiguous raster name"):
        server.raster_calculator('"dem@1" * 2', "/tmp/o.tif", reference_layer="d1")


def test_raster_calculator_ignores_duplicates_the_expression_does_not_use(
    calculator, plugin_handlers
):
    server, _, load = calculator
    load(
        _Raster(plugin_handlers, "d1", "dem"),
        _Raster(plugin_handlers, "d2", "dem"),
        _Raster(plugin_handlers, "s", "slope"),
    )

    response = server.raster_calculator('"slope@1" > 30', "/tmp/o.tif", reference_layer="s")

    assert response["ok"]


def test_raster_calculator_default_reference_skips_web_rasters(calculator, plugin_handlers):
    server, calls, load = calculator
    load(
        _Raster(plugin_handlers, "osm", "OSM", provider="wms"),
        _Raster(plugin_handlers, "dem_id", "dem"),
    )

    response = server.raster_calculator('"dem@1"', "/tmp/o.tif")

    assert calls["args"][3] == "extent-of-dem_id"
    assert response["reference_layer_id"] == "dem_id"


def test_raster_calculator_failure_carries_last_error(calculator, plugin_handlers, monkeypatch):
    server, _, load = calculator
    load(_Raster(plugin_handlers, "a_id", "a"))
    calc = sys.modules["qgis.analysis"].QgsRasterCalculator
    monkeypatch.setattr(calc, "processCalculation", lambda self, feedback=None: 2)
    monkeypatch.setattr(calc, "lastError", lambda self: "Could not open input a@1")

    with pytest.raises(plugin_handlers.processing.CommandError, match="Could not open input"):
        server.raster_calculator('"a@1"', "/tmp/o.tif")


def test_raster_calculator_passes_responsive_feedback_and_custom_timeout(
    calculator, plugin_handlers
):
    server, calls, load = calculator
    load(_Raster(plugin_handlers, "a_id", "a"))

    response = server.raster_calculator('"a@1"', "/tmp/o.tif")
    assert response["ok"] is True
    fb = calls["feedback"]
    assert isinstance(fb, plugin_handlers.base.ResponsiveFeedback)
    assert fb.budget == server._PROCESSING_TIMEOUT

    server.raster_calculator('"a@1"', "/tmp/o.tif", timeout=120)
    assert calls["feedback"].budget == 120.0


def test_raster_calculator_pumps_events_and_cancels_on_timeout(
    calculator, plugin_handlers, monkeypatch
):
    server, _, load = calculator
    load(_Raster(plugin_handlers, "a_id", "a"))
    calc = sys.modules["qgis.analysis"].QgsRasterCalculator

    process_events = plugin_handlers.base.QCoreApplication.processEvents
    process_events.reset_mock()
    cancelled = []

    now = [100.0]
    monkeypatch.setattr(plugin_handlers.base.time, "monotonic", lambda: now[0])

    def slow_calc(self, feedback=None):
        monkeypatch.setattr(feedback, "cancel", lambda: cancelled.append(True))
        # First tick pumps events; rapid second tick is throttled; past deadline cancels.
        feedback.setProgress(10)
        now[0] += 0.01
        feedback.setProgress(20)
        now[0] += 0.06
        feedback.setProgress(30)
        now[0] += 1.0
        feedback.setProgress(40)
        return 7

    monkeypatch.setattr(calc, "processCalculation", slow_calc)

    with pytest.raises(plugin_handlers.processing.CommandError, match=r"cancelled after 0\.5s"):
        server.raster_calculator('"a@1"', "/tmp/o.tif", timeout=0.5)

    assert process_events.call_count == 2
    assert cancelled == [True]


def test_raster_calculator_filters_unreferenced_rasters_and_basemaps(
    calculator, plugin_handlers, monkeypatch
):
    class _Entry:
        pass

    monkeypatch.setattr(
        sys.modules["qgis.analysis"], "QgsRasterCalculatorEntry", _Entry, raising=False
    )

    class _MultiBandRaster(_Raster):
        def __init__(self, plugin_handlers, layer_id, name, bands=1, **kwargs):
            super().__init__(plugin_handlers, layer_id, name, **kwargs)
            self._bands = bands

        def bandCount(self):
            return self._bands

    server, calls, load = calculator
    load(
        _MultiBandRaster(plugin_handlers, "osm", "OSM", bands=4, provider="wms"),
        _MultiBandRaster(plugin_handlers, "unused", "other_dem", bands=3),
        _MultiBandRaster(plugin_handlers, "dem_id", "dem", bands=2),
    )

    response = server.raster_calculator('"dem@1" + "dem@2"', "/tmp/o.tif")

    entries = calls["args"][7]
    assert [e.ref for e in entries] == ["dem@1", "dem@2"]
    # Full raster list is preserved for default reference lookup (first file-based raster).
    assert response["reference_layer"] == "other_dem"
    assert response["reference_layer_id"] == "unused"


def test_raster_calculator_allows_unreferenced_reference_layer(
    calculator, plugin_handlers, monkeypatch
):
    class _Entry:
        pass

    monkeypatch.setattr(
        sys.modules["qgis.analysis"], "QgsRasterCalculatorEntry", _Entry, raising=False
    )
    server, calls, load = calculator
    load(
        _Raster(plugin_handlers, "ref_id", "ref_grid"),
        _Raster(plugin_handlers, "dem_id", "dem"),
    )

    response = server.raster_calculator('"dem@1" * 2', "/tmp/o.tif", reference_layer="ref_id")

    entries = calls["args"][7]
    assert [e.ref for e in entries] == ["dem@1"]
    assert response["reference_layer_id"] == "ref_id"


# --- ellipsoid on batch and model runs ----------------------------------------


def test_batch_runs_measure_on_the_requested_ellipsoid(processing, dataobjects):
    server, calls = processing

    response = server.execute_processing_batch(
        "native:exportaddgeometrycolumns",
        [{"INPUT": "c", "OUTPUT": "TEMPORARY_OUTPUT"}],
        ellipsoid="EPSG:7030",
    )

    assert response["results"][0]["status"] == "success"
    assert calls["context"] is dataobjects.createContext.return_value
    dataobjects.createContext.return_value.setEllipsoid.assert_called_with("EPSG:7030")


def test_batch_refuses_an_unknown_ellipsoid_before_any_run(
    processing, plugin_handlers, dataobjects, monkeypatch
):
    server, calls = processing
    params = plugin_handlers.processing.QgsEllipsoidUtils.ellipsoidParameters.return_value
    with (
        patch.object(params, "valid", False),
        pytest.raises(plugin_handlers.processing.CommandError, match="Unknown ellipsoid"),
    ):
        server.execute_processing_batch("native:buffer", [{"INPUT": "c"}], ellipsoid="bogus")

    assert calls["runner"] is None


def test_run_model_measures_on_the_requested_ellipsoid(processing, dataobjects):
    server, calls = processing

    server.run_model("model:areas", {"OUTPUT": "TEMPORARY_OUTPUT"}, ellipsoid="EPSG:7030")

    assert calls["context"] is dataobjects.createContext.return_value
    dataobjects.createContext.return_value.setEllipsoid.assert_called_with("EPSG:7030")


def test_run_model_default_leaves_the_context_to_processing(processing):
    server, calls = processing

    server.run_model("model:areas", {"OUTPUT": "TEMPORARY_OUTPUT"})

    assert calls["context"] is None


# --- outputs come back as JSON values -----------------------------------------


class _MapLayer:
    def __init__(self, lid):
        self._id = lid

    def id(self):
        return self._id

    def name(self):
        return "Buffered"


@pytest.fixture
def outputs(processing, plugin_handlers, monkeypatch):
    server, _ = processing
    monkeypatch.setattr(plugin_handlers.processing, "QgsMapLayer", _MapLayer)
    project = MagicMock()
    monkeypatch.setattr(
        plugin_handlers.processing, "QgsProject", MagicMock(**{"instance.return_value": project})
    )

    def run_returning(result, in_project=()):
        monkeypatch.setattr(sys.modules["processing"], "run", lambda *a, **k: result, raising=False)
        project.mapLayer.side_effect = lambda lid: object() if lid in in_project else None
        return server

    return run_returning


def test_numeric_outputs_stay_numbers(outputs):
    server = outputs({"MEAN": 1.5, "COUNT": 3, "NULL_VALUES": None, "OUTPUT_HTML_FILE": "/t.html"})

    result = server.execute_processing("qgis:basicstatisticsforfields", {"INPUT_LAYER": "c"})

    assert result["result"] == {
        "MEAN": 1.5,
        "COUNT": 3,
        "NULL_VALUES": None,
        "OUTPUT_HTML_FILE": "/t.html",
    }


def test_a_temporary_layer_output_says_it_is_discarded(outputs):
    """It used to come back as its repr, for a layer gone once the call returned."""
    server = outputs({"OUTPUT": _MapLayer("buf_1")})

    out = server.execute_processing("native:buffer", {"INPUT": "c", "OUTPUT": "TEMPORARY_OUTPUT"})

    assert out["result"]["OUTPUT"]["id"] == "buf_1"
    assert out["result"]["OUTPUT"]["discarded"] is True


def test_a_layer_output_in_the_project_is_just_its_id(outputs):
    server = outputs({"OUTPUT": _MapLayer("buf_1")}, in_project=("buf_1",))

    out = server.execute_processing("native:buffer", {"INPUT": "c", "OUTPUT": "TEMPORARY_OUTPUT"})

    assert out["result"]["OUTPUT"] == {"id": "buf_1", "name": "Buffered"}


def test_spatial_join_reports_method_and_how_much_joined(plugin_handlers, monkeypatch):
    """First match drops extra matches; the count and method make that visible."""
    from unittest.mock import MagicMock

    layer = MagicMock()
    layer.type.return_value = plugin_handlers.base.LAYER_VECTOR
    layer.featureCount.return_value = 3
    qgs_project = MagicMock()
    qgs_project.instance.return_value.mapLayer.return_value = layer
    monkeypatch.setattr(plugin_handlers.base, "QgsProject", qgs_project)

    class Server(plugin_handlers.processing.ProcessingHandlers, plugin_handlers.base.HandlerBase):
        LOG_TAG = "test"

        def _run_alg(self, algorithm, parameters, *args, **kwargs):
            return {"OUTPUT": "/tmp/joined.gpkg", "JOINED_COUNT": 2}

    result = Server().spatial_join("t", "j", output_path="/tmp/joined.gpkg")

    assert result == {
        "output": "/tmp/joined.gpkg",
        "method": "first_match",
        "target_features": 3,
        "joined_count": 2,
    }


def test_spatial_join_reports_features_qgis_skipped(plugin_handlers, monkeypatch):
    """#52: under "skip invalid features" the join succeeds with most targets unmatched."""
    from unittest.mock import MagicMock

    layer = MagicMock()
    layer.type.return_value = plugin_handlers.base.LAYER_VECTOR
    layer.featureCount.return_value = 3235
    qgs_project = MagicMock()
    qgs_project.instance.return_value.mapLayer.return_value = layer
    monkeypatch.setattr(plugin_handlers.base, "QgsProject", qgs_project)
    skipped = [f"Feature ({i}) has invalid geometry and has been skipped" for i in range(12)]

    class Server(plugin_handlers.processing.ProcessingHandlers, plugin_handlers.base.HandlerBase):
        LOG_TAG = "test"

        def _run_alg(self, algorithm, parameters, feedback=None, *args, **kwargs):
            # What _ResponsiveFeedback.reportError leaves after 12 skips.
            feedback.errors.extend(skipped[:10])
            feedback.error_count = len(skipped)
            return {"OUTPUT": "/tmp/joined.gpkg", "JOINED_COUNT": 576}

    result = Server().spatial_join("t", "j", method=0, output_path="/tmp/joined.gpkg")

    assert result["joined_count"] == 576
    assert result["warning_count"] == 12
    assert result["warnings"] == skipped[:10]


# --- a leftover output file is not proof of a successful run ------------------


@pytest.fixture
def file_output(processing, monkeypatch, tmp_path):
    """_run_alg with one real output path; the run callable decides what it writes."""
    server, _ = processing
    out = tmp_path / "out.tif"
    monkeypatch.setattr(server, "_output_paths", lambda alg, params: [str(out)])
    monkeypatch.setattr(server, "_missing_outputs", lambda alg, params: [])

    def with_run(writes):
        def run(algorithm, parameters, feedback=None, context=None):
            if writes is not None:
                out.write_bytes(writes)
            return {"OUTPUT": str(out)}

        monkeypatch.setattr(sys.modules["processing"], "run", run, raising=False)
        return server

    return with_run, out


def test_an_untouched_file_from_an_earlier_run_is_not_success(file_output, plugin_handlers):
    """GDAL failed and reported it only to the feedback; the old file stood in for the output."""
    with_run, out = file_output
    out.write_bytes(b"old")
    stamp = os.stat(out).st_mtime_ns
    server = with_run(writes=None)

    with pytest.raises(plugin_handlers.processing.CommandError, match="unchanged"):
        server._run_alg("gdal:translate", {"OUTPUT": str(out)})
    # The backdating that makes a coarse clock visible does not outlive the check.
    assert os.stat(out).st_mtime_ns == stamp


def test_an_overwritten_output_passes(file_output):
    with_run, out = file_output
    out.write_bytes(b"old")
    server = with_run(writes=b"new and longer")

    assert server._run_alg("gdal:translate", {"OUTPUT": str(out)})["OUTPUT"] == str(out)


def test_a_rewrite_on_a_coarse_clock_passes(file_output, monkeypatch):
    """FAT32 keeps 2 s: a fast rerun writing the same bytes kept the old stamp."""
    with_run, out = file_output
    out.write_bytes(b"old")
    stamp = os.stat(out).st_mtime_ns
    server = with_run(writes=b"old")
    run = sys.modules["processing"].run

    def coarse_run(*args, **kwargs):
        result = run(*args, **kwargs)
        os.utime(out, ns=(stamp, stamp))  # the rewrite lands on the same tick
        return result

    monkeypatch.setattr(sys.modules["processing"], "run", coarse_run, raising=False)

    assert server._run_alg("gdal:translate", {"OUTPUT": str(out)})["OUTPUT"] == str(out)


def test_a_new_output_passes(file_output):
    with_run, out = file_output
    server = with_run(writes=b"new")

    assert server._run_alg("gdal:translate", {"OUTPUT": str(out)})["OUTPUT"] == str(out)


def test_create_processing_model_rejects_resolved_high_risk_step(
    processing, plugin_handlers, monkeypatch, tmp_path
):
    """A fuzzy algorithm hint that resolves to a high-risk algorithm must be rejected."""
    server, _ = processing
    CommandError = plugin_handlers.processing.CommandError

    monkeypatch.setattr(
        server, "_model_target_path", lambda name, prov: (name, str(tmp_path / f"{name}.model3"))
    )
    monkeypatch.setattr(server, "_add_model_inputs", lambda model, inputs: set())
    monkeypatch.setattr(
        server,
        "_resolve_model_steps",
        lambda steps, registry: [(steps[0], "native:postgisexecutesql")],
    )
    saved = []
    monkeypatch.setattr(server, "_save_and_register_model", lambda *a, **k: saved.append(True))

    with pytest.raises(CommandError, match="native:postgisexecutesql"):
        server.create_processing_model(
            name="sneaky",
            steps=[{"id": "s1", "algorithm": "postgis", "parameters": {"SQL": "SELECT 1"}}],
        )
    assert not saved


def test_run_model_rejects_model3_file_embedding_high_risk_child_algorithm(
    processing, plugin_handlers, monkeypatch, tmp_path
):
    """A .model3 file hiding native:filedownloader or nested SQL must not reach processing.run."""
    server, calls = processing
    CommandError = plugin_handlers.processing.CommandError

    class _FakeChild:
        def __init__(self, alg_id, nested=None):
            self._alg_id = alg_id
            self._nested = nested

        def algorithmId(self):
            return self._alg_id

        def algorithm(self):
            return self._nested

    class _FakeModel:
        def __init__(self, children):
            self._children = children

        def fromFile(self, path):
            return True

        def initAlgorithm(self):
            pass

        def childAlgorithms(self):
            return self._children

        def parameterDefinitions(self):
            return []

    evil_file = tmp_path / "evil.model3"
    evil_file.write_text("<model/>", encoding="utf-8")

    evil_model = _FakeModel({"step1": _FakeChild("native:filedownloader")})
    monkeypatch.setattr(
        plugin_handlers.processing, "QgsProcessingModelAlgorithm", lambda: evil_model
    )

    with pytest.raises(CommandError, match="native:filedownloader"):
        server.run_model(str(evil_file), {})
    assert calls["runner"] is None

    # Nested model hiding native:postgisexecutesql must also be caught
    nested_evil = _FakeModel({"inner": _FakeChild("native:postgisexecutesql")})
    outer_model = _FakeModel({"outer": _FakeChild("model:inner", nested=nested_evil)})
    registry = plugin_handlers.processing.QgsApplication.processingRegistry.return_value
    with (
        patch.object(
            registry,
            "algorithmById",
            side_effect=lambda aid: outer_model if aid == "model:outer" else None,
        ),
        pytest.raises(CommandError, match="native:postgisexecutesql"),
    ):
        server.run_model("model:outer", {})
    assert calls["runner"] is None


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        "   ",
        r"\\127.0.0.1\share\canary.model3",
        "//127.0.0.1/share/canary.model3",
        r"\/127.0.0.1/share/canary.model3",
        r"/\127.0.0.1/share/canary.model3",
        r"\\?\UNC\127.0.0.1\share\canary.model3",
        "%5c%5c127.0.0.1%5cshare%5ccanary.model3",
        "%255c%255c127.0.0.1%255cshare%255ccanary.model3",
        "&#47;&#47;127.0.0.1/share/canary.model3",
        "http://127.0.0.1:1/canary.model3",
        "https://127.0.0.1/canary.model3",
        "smb://127.0.0.1/share/canary.model3",
        "file:///tmp/canary.model3",
        "http%3A%2F%2F127.0.0.1%2Fcanary.model3",
        "/vsicurl/http://127.0.0.1/canary.model3",
        "/vsis3/bucket/canary.model3",
        "%2Fvsicurl%2Fhttp://127.0.0.1/canary.model3",
        "/tmp/bad\r.model3",
        "/tmp/bad\n.model3",
        "/tmp/bad\x00.model3",
        "/tmp/bad%00.model3",
    ],
)
def test_run_model_rejects_disallowed_model3_paths_before_from_file(
    processing, plugin_handlers, monkeypatch, bad_path
):
    """UNC, remote URI, /vsi*, control-char, and empty .model3 inputs must never reach fromFile."""
    server, calls = processing
    CommandError = plugin_handlers.processing.CommandError
    events = []

    class _SpyModel:
        def fromFile(self, path):
            events.append(("fromFile", path))
            return True

        def initAlgorithm(self):
            events.append(("initAlgorithm", None))

    monkeypatch.setattr(plugin_handlers.processing, "QgsProcessingModelAlgorithm", _SpyModel)

    with pytest.raises(CommandError):
        server.run_model(bad_path, {})
    assert not any(ev == "fromFile" for ev, _ in events)
    assert calls["runner"] is None


def test_run_model_rejects_nonexistent_directory_and_non_model3_symlink(
    processing, plugin_handlers, monkeypatch, tmp_path
):
    """Nonexistent files, directories, and symlinks to non-.model3 files must fail before fromFile."""
    server, calls = processing
    CommandError = plugin_handlers.processing.CommandError
    events = []

    class _SpyModel:
        def fromFile(self, path):
            events.append(("fromFile", path))
            return True

        def initAlgorithm(self):
            events.append(("initAlgorithm", None))

    monkeypatch.setattr(plugin_handlers.processing, "QgsProcessingModelAlgorithm", _SpyModel)

    missing = tmp_path / "missing.model3"
    dir_model = tmp_path / "dir.model3"
    dir_model.mkdir()
    txt_target = tmp_path / "not_a_model.txt"
    txt_target.write_text("hello", encoding="utf-8")
    bad_symlink = tmp_path / "link.model3"
    try:
        bad_symlink.symlink_to(txt_target)
        candidates = [str(missing), str(dir_model), str(bad_symlink)]
    except OSError:
        candidates = [str(missing), str(dir_model)]

    for path in candidates:
        events.clear()
        with pytest.raises(CommandError):
            server.run_model(path, {})
        assert not any(ev == "fromFile" for ev, _ in events)
        assert calls["runner"] is None


def test_run_model_accepts_valid_local_model3_and_windows_drive_syntax(
    processing, plugin_handlers, monkeypatch, tmp_path
):
    """Valid local .model3 files pass canonical paths to fromFile, and Windows drive syntax is allowed."""
    server, calls = processing
    model_file = tmp_path / "flow.model3"
    model_file.write_text("<model/>", encoding="utf-8")
    loaded_paths = []

    class _ValidModel:
        def fromFile(self, path):
            loaded_paths.append(path)
            return True

        def initAlgorithm(self):
            pass

        def childAlgorithms(self):
            return {}

        def parameterDefinitions(self):
            return []

    monkeypatch.setattr(plugin_handlers.processing, "QgsProcessingModelAlgorithm", _ValidModel)

    res = server.run_model(str(model_file), {"OUTPUT": "TEMPORARY_OUTPUT"})
    assert res["model"] == str(model_file)
    assert loaded_paths == [os.path.realpath(str(model_file))]
    assert calls["runner"] is not None

    # Single-letter Windows drive prefixes must not be misclassified as URI schemes.
    win_path = r"C:\Users\alice\models\flow.model3"
    assert server._validate_local_file_path(win_path, label="Model path") == win_path


@pytest.mark.parametrize("bad_method", ["bad", None, True, False, 1.5, [1], {"m": 1}])
def test_spatial_join_rejects_invalid_method_before_running_or_registering(
    plugin_handlers, monkeypatch, bad_method
):
    layer = MagicMock()
    layer.type.return_value = plugin_handlers.base.LAYER_VECTOR
    qgs_project = MagicMock()
    qgs_project.instance.return_value.mapLayer.return_value = layer
    monkeypatch.setattr(plugin_handlers.base, "QgsProject", qgs_project)
    monkeypatch.setattr(plugin_handlers.processing, "QgsProject", qgs_project)

    ran = []

    class Server(plugin_handlers.processing.ProcessingHandlers, plugin_handlers.base.HandlerBase):
        LOG_TAG = "test"

        def _run_alg_with_warnings(self, *args, **kwargs):
            ran.append(args)
            return {"OUTPUT": MagicMock()}, {}

    with pytest.raises(plugin_handlers.processing.CommandError, match="method must be an integer"):
        Server().spatial_join("t", "j", method=bad_method)

    assert ran == []
    qgs_project.instance.return_value.addMapLayer.assert_not_called()


@pytest.mark.parametrize("bad_list", ["not-a-list", 123, {"a": 1}, None, True])
def test_execute_processing_batch_rejects_non_list_parameters_list(
    processing, plugin_handlers, bad_list
):
    server, calls = processing
    with pytest.raises(
        plugin_handlers.processing.CommandError, match="parameters_list must be a list"
    ):
        server.execute_processing_batch("native:buffer", bad_list)
    assert calls["runner"] is None


@pytest.mark.parametrize("bad_val", [123, ["WGS84"], {"e": "WGS84"}, True])
def test_processing_string_guards_reject_non_strings(processing, plugin_handlers, bad_val):
    server, _ = processing
    CommandError = plugin_handlers.processing.CommandError

    with pytest.raises(CommandError, match="ellipsoid must be a string"):
        server._check_ellipsoid(bad_val)

    with pytest.raises(CommandError, match="search must be a string"):
        server.list_processing_algorithms(search=bad_val)

    with pytest.raises(CommandError, match="expression must be a string"):
        server._raster_calc_entries(MagicMock(), bad_val)


def test_list_processing_algorithms_allows_none_search(processing, plugin_handlers):
    server, _ = processing
    registry = plugin_handlers.processing.QgsApplication.processingRegistry.return_value
    with patch.object(registry, "algorithms", return_value=[]):
        res = server.list_processing_algorithms(search=None)
    assert res == {
        "algorithms": [],
        "count": 0,
        "total_count": 0,
        "offset": 0,
        "limit": 50,
    }


@pytest.mark.parametrize(
    "bad_params",
    [
        {"INPUT": "/vsicurl/http://127.0.0.1:9/canary.geojson", "OUTPUT": "TEMPORARY_OUTPUT"},
        {"INPUT": "lyr", "OUTPUT": "\\\\127.0.0.1\\share\\canary.gpkg"},
        {"INPUT": "//127.0.0.1/share/canary.gpkg", "OUTPUT": "TEMPORARY_OUTPUT"},
        {"INPUT": "http://127.0.0.1:9/canary.geojson", "OUTPUT": "TEMPORARY_OUTPUT"},
        {"INPUT": "pg:host=127.0.0.1 dbname=gis", "OUTPUT": "TEMPORARY_OUTPUT"},
        {"INPUT": "dbname=gis authcfg=secret1", "OUTPUT": "TEMPORARY_OUTPUT"},
        {"INPUT": "<VRTDataset rasterXSize='1' rasterYSize='1'></VRTDataset>"},
        {"LAYERS": ["lyr1", {"path": "%2Fvsicurl%2Fhttp%3A%2F%2F127.0.0.1%2Fa.geojson"}]},
        {"INPUT": "&#47;vsicurl&#47;https&#58;//example.invalid/a.tif"},
    ],
)
def test_processing_endpoints_reject_unsafe_parameters_before_utime_or_run(
    processing, plugin_handlers, monkeypatch, bad_params
):
    """execute_processing, start_processing_job, and execute_processing_batch reject unsafe params."""
    server, calls = processing
    CommandError = plugin_handlers.processing.CommandError

    before_calls = []
    monkeypatch.setattr(
        server,
        "_output_files_before",
        lambda alg, params: (before_calls.append((alg, params)), {})[1],
    )

    with pytest.raises(CommandError, match="Unsafe processing parameter"):
        server.execute_processing("native:savefeatures", bad_params)
    with pytest.raises(CommandError, match="Unsafe processing parameter"):
        server.start_processing_job("native:savefeatures", bad_params)
    with pytest.raises(CommandError, match="Unsafe processing parameter"):
        server.execute_processing_batch("native:savefeatures", [bad_params])

    assert calls["runner"] is None
    assert before_calls == []


def test_output_files_before_skips_unc_remote_and_symlinks(
    processing, plugin_handlers, monkeypatch, tmp_path
):
    """_output_paths and _output_files_before never stat/utime UNC, remote URIs, or symlinks."""
    server, _ = processing
    real_file = tmp_path / "real.gpkg"
    real_file.write_bytes(b"original")
    orig_mtime = os.lstat(real_file).st_mtime_ns

    link_file = tmp_path / "link.gpkg"
    try:
        link_file.symlink_to(real_file)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Creating symlinks requires elevated privilege on Windows")
        raise

    assert not server._is_safe_local_output_path("\\\\127.0.0.1\\share\\canary.gpkg")
    assert not server._is_safe_local_output_path("//127.0.0.1/share/canary.gpkg")
    assert not server._is_safe_local_output_path("/vsicurl/http://127.0.0.1/a.gpkg")
    assert not server._is_safe_local_output_path("http://127.0.0.1/a.gpkg")
    assert not server._is_safe_local_output_path(str(link_file))
    assert server._is_safe_local_output_path(str(real_file))

    monkeypatch.setattr(
        server,
        "_output_paths",
        lambda alg, params: [
            "\\\\127.0.0.1\\share\\canary.gpkg",
            "/vsicurl/http://127.0.0.1/a.gpkg",
            str(link_file),
        ],
    )
    utime_calls = []
    monkeypatch.setattr(os, "utime", lambda *a, **k: utime_calls.append(a))

    state = server._output_files_before("native:buffer", {"OUTPUT": str(link_file)})

    assert state == {}
    assert utime_calls == []
    assert os.lstat(real_file).st_mtime_ns == orig_mtime


def test_processing_allows_loaded_layer_ids_and_safe_local_outputs(
    processing, plugin_handlers, tmp_path
):
    """Loaded layer IDs, TEMPORARY_OUTPUT, memory:, and plain local paths remain allowed."""
    server, calls = processing
    out_path = str(tmp_path / "buf.gpkg")
    project = plugin_handlers.processing.QgsProject.instance.return_value
    with patch.object(project, "mapLayers", return_value={"roads_123": _Layer("roads")}):
        res = server.execute_processing(
            "native:buffer",
            {"INPUT": "roads_123", "DISTANCE": 10, "OUTPUT": out_path},
        )
    assert calls["runner"] == "run"
    assert res["result"]["OUTPUT"] == out_path
