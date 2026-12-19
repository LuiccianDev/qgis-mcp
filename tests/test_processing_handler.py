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


def test_export_vector_merges_filter_and_save_warnings(plugin_handlers, monkeypatch):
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

    calls = iter(
        [
            ({"OUTPUT": "mem"}, {"warnings": ["filter warn"], "warning_count": 1}),
            ({}, {"warnings": ["save warn"], "warning_count": 2}),
        ]
    )
    monkeypatch.setattr(server, "_run_alg_with_warnings", lambda *_a, **_kw: next(calls))

    result = server._export_vector_layer(object(), "/tmp/out.gpkg", None, "id > 0")
    assert result["warnings"] == ["filter warn", "save warn"]
    assert result["warning_count"] == 3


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
    processing, plugin_handlers, monkeypatch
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

    evil_model = _FakeModel({"step1": _FakeChild("native:filedownloader")})
    monkeypatch.setattr(
        plugin_handlers.processing, "QgsProcessingModelAlgorithm", lambda: evil_model
    )

    with pytest.raises(CommandError, match="native:filedownloader"):
        server.run_model("/tmp/evil.model3", {})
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
    assert res == {"algorithms": [], "count": 0, "total_count": 0, "offset": 0, "limit": 50}


class _CountingAlg:
    """Stub algorithm counting PyQGIS getter calls."""

    def __init__(self, alg_id, display_name, provider_id, group="general"):
        self._id = alg_id
        self._name = display_name
        self._provider = MagicMock()
        self._provider.id.return_value = provider_id
        self._group = group
        self.id_calls = 0
        self.name_calls = 0
        self.provider_calls = 0

    def id(self):
        self.id_calls += 1
        return self._id

    def displayName(self):
        self.name_calls += 1
        return self._name

    def provider(self):
        self.provider_calls += 1
        return self._provider

    def group(self):
        return self._group


def test_list_processing_algorithms_default_pagination_and_slicing(processing, plugin_handlers):
    server, _ = processing
    algs = [_CountingAlg(f"native:alg{i}", f"Alg {i}", "native") for i in range(120)]
    registry = plugin_handlers.processing.QgsApplication.processingRegistry.return_value

    with patch.object(registry, "algorithms", return_value=algs):
        page1 = server.list_processing_algorithms()
        assert page1["count"] == 50
        assert page1["total_count"] == 120
        assert page1["offset"] == 0
        assert page1["limit"] == 50
        assert page1["algorithms"][0] == {
            "id": "native:alg0",
            "name": "Alg 0",
            "provider": "native",
        }
        assert page1["algorithms"][-1]["id"] == "native:alg49"

        page2 = server.list_processing_algorithms(limit=30, offset=100)
        assert page2["count"] == 20
        assert page2["total_count"] == 120
        assert page2["offset"] == 100
        assert page2["limit"] == 30
        assert page2["algorithms"][0]["id"] == "native:alg100"
        assert page2["algorithms"][-1]["id"] == "native:alg119"

        past_end = server.list_processing_algorithms(limit=10, offset=200)
        assert past_end == {
            "algorithms": [],
            "count": 0,
            "total_count": 120,
            "offset": 200,
            "limit": 10,
        }


def test_list_processing_algorithms_uses_provider_by_id_without_full_scan(
    processing, plugin_handlers
):
    server, _ = processing
    model_algs = [_CountingAlg(f"model:m{i}", f"Model {i}", "model") for i in range(5)]
    prov = MagicMock()
    prov.algorithms.return_value = model_algs
    registry = plugin_handlers.processing.QgsApplication.processingRegistry.return_value

    with (
        patch.object(registry, "providerById", return_value=prov) as by_id,
        patch.object(registry, "algorithms", side_effect=AssertionError("full scan forbidden")),
    ):
        res = server.list_processing_algorithms(provider="model", limit=3, offset=1)

    by_id.assert_called_once_with("model")
    assert res["count"] == 3
    assert res["total_count"] == 5
    assert res["offset"] == 1
    assert res["limit"] == 3
    assert [a["id"] for a in res["algorithms"]] == ["model:m1", "model:m2", "model:m3"]
    assert all(a["provider"] == "model" for a in res["algorithms"])
    # provider() getter is never needed when provider was resolved via providerById
    assert all(a.provider_calls == 0 for a in model_algs)


def test_list_processing_algorithms_unknown_provider_returns_empty_page(
    processing, plugin_handlers
):
    server, _ = processing
    registry = plugin_handlers.processing.QgsApplication.processingRegistry.return_value

    with (
        patch.object(registry, "providerById", return_value=None) as by_id,
        patch.object(registry, "algorithms", side_effect=AssertionError("full scan forbidden")),
    ):
        res = server.list_processing_algorithms(provider="does_not_exist", limit=25, offset=5)

    by_id.assert_called_once_with("does_not_exist")
    assert res == {
        "algorithms": [],
        "count": 0,
        "total_count": 0,
        "offset": 5,
        "limit": 25,
    }


def test_list_processing_algorithms_search_short_circuits_and_reads_getters_once(
    processing, plugin_handlers
):
    server, _ = processing
    algs = [
        _CountingAlg("native:buffer", "Buffer", "native"),
        _CountingAlg("native:clip", "Clip Buffer Zone", "native"),
        _CountingAlg("native:buffer2", "Second Buffer", "native"),
        _CountingAlg("native:dissolve", "Dissolve", "native"),
    ]
    registry = plugin_handlers.processing.QgsApplication.processingRegistry.return_value

    with patch.object(registry, "algorithms", return_value=algs):
        res = server.list_processing_algorithms(search="buffer", limit=1, offset=1)

    assert res["total_count"] == 3
    assert res["count"] == 1
    assert res["offset"] == 1
    assert res["limit"] == 1
    assert res["algorithms"] == [
        {"id": "native:clip", "name": "Clip Buffer Zone", "provider": "native"}
    ]
    # Matched by id outside the returned page: displayName() was short-circuited and never called
    assert algs[0].id_calls == 1
    assert algs[0].name_calls == 0
    assert algs[2].id_calls == 1
    assert algs[2].name_calls == 0
    # Matched by displayName inside the returned page: each getter called at most once
    assert algs[1].id_calls == 1
    assert algs[1].name_calls == 1
    assert algs[1].provider_calls == 1


def test_list_processing_models_uses_provider_by_id_and_paginates(processing, plugin_handlers):
    server, _ = processing
    model_algs = [
        _CountingAlg(f"model:m{i}", f"Model {i}", "model", group=f"grp{i}") for i in range(6)
    ]
    prov = MagicMock()
    prov.algorithms.return_value = model_algs
    registry = plugin_handlers.processing.QgsApplication.processingRegistry.return_value

    with (
        patch.object(registry, "providerById", return_value=prov) as by_id,
        patch.object(registry, "algorithms", side_effect=AssertionError("full scan forbidden")),
    ):
        res = server.list_processing_models(limit=2, offset=2)

    by_id.assert_called_once_with("model")
    assert res == {
        "models": [
            {"id": "model:m2", "name": "Model 2", "group": "grp2"},
            {"id": "model:m3", "name": "Model 3", "group": "grp3"},
        ],
        "count": 2,
        "total_count": 6,
        "offset": 2,
        "limit": 2,
    }


def test_list_processing_models_missing_provider_returns_empty_page(processing, plugin_handlers):
    server, _ = processing
    registry = plugin_handlers.processing.QgsApplication.processingRegistry.return_value

    with (
        patch.object(registry, "providerById", return_value=None),
        patch.object(registry, "algorithms", side_effect=AssertionError("full scan forbidden")),
    ):
        res = server.list_processing_models(limit=10, offset=0)

    assert res == {"models": [], "count": 0, "total_count": 0, "offset": 0, "limit": 10}


@pytest.mark.parametrize(
    "kwargs",
    [
        {"limit": 0},
        {"limit": -1},
        {"limit": 501},
        {"limit": True},
        {"offset": -1},
        {"offset": 100_001},
    ],
)
def test_list_processing_pagination_rejects_invalid_bounds(processing, plugin_handlers, kwargs):
    server, _ = processing
    CommandError = plugin_handlers.processing.CommandError

    with pytest.raises(CommandError):
        server.list_processing_algorithms(**kwargs)

    with pytest.raises(CommandError):
        server.list_processing_models(**kwargs)


def test_list_processing_algorithms_and_models_check_cooperative_deadline(
    processing, plugin_handlers
):
    server, _ = processing
    CommandError = plugin_handlers.processing.CommandError
    algs = [_CountingAlg("model:m0", "Model 0", "model")]
    prov = MagicMock()
    prov.algorithms.return_value = algs
    registry = plugin_handlers.processing.QgsApplication.processingRegistry.return_value

    expired = MagicMock()
    expired.check.side_effect = CommandError("list_processing_algorithms timed out after 25s")
    with (
        patch.object(registry, "algorithms", return_value=algs),
        patch.object(server, "_make_deadline", return_value=expired) as make_deadline,
        pytest.raises(CommandError, match="timed out"),
    ):
        server.list_processing_algorithms()
    make_deadline.assert_called_once_with("list_processing_algorithms")
    expired.check.assert_called_once()

    expired_models = MagicMock()
    expired_models.check.side_effect = CommandError("list_processing_models timed out after 25s")
    with (
        patch.object(registry, "providerById", return_value=prov),
        patch.object(server, "_make_deadline", return_value=expired_models) as make_deadline_m,
        pytest.raises(CommandError, match="timed out"),
    ):
        server.list_processing_models()
    make_deadline_m.assert_called_once_with("list_processing_models")
    expired_models.check.assert_called_once()
