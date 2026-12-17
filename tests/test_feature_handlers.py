"""Feature handlers against a stubbed qgis (no QGIS needed).

Covers the counts and limits the handlers report, which used to be assumed
rather than measured: the layer total standing in for an expression's match
count, a deleted count taken from the request, a set sliced without an order,
and a row cap nothing could see or change.
"""

import json
import os
from unittest.mock import MagicMock

import pytest


class Row:
    """A feature whose every column reads back as one value."""

    def __init__(self, value):
        self.value = value

    def __getitem__(self, key):
        return self.value


class FakeExpression:
    """QgsExpression that parses and prepares unless a test says otherwise."""

    parse_error = ""
    prepare_error = ""

    def __init__(self, text):
        self.text = text

    def hasParserError(self):
        return bool(self.parse_error)

    def parserErrorString(self):
        return self.parse_error

    def prepare(self, context):
        return not self.prepare_error

    def hasEvalError(self):
        return bool(self.prepare_error)

    def evalErrorString(self):
        return self.prepare_error


@pytest.fixture
def features(plugin_handlers, monkeypatch):
    """The feature mixin with the qgis names it touches freshly mocked per test."""
    base, features = plugin_handlers.base, plugin_handlers.features
    monkeypatch.setattr(base, "QgsProject", MagicMock())
    monkeypatch.setattr(base, "QgsExpression", FakeExpression)
    monkeypatch.setattr(FakeExpression, "parse_error", "")
    monkeypatch.setattr(FakeExpression, "prepare_error", "")
    monkeypatch.setattr(features, "QgsFeatureRequest", MagicMock())
    monkeypatch.setattr(features, "QgsVectorLayer", MagicMock())
    return features


@pytest.fixture
def server(plugin_handlers, features):
    class Server(features.FeatureHandlers, plugin_handlers.base.HandlerBase):
        pass

    return Server()


@pytest.fixture
def layer(plugin_handlers, features):
    """A vector layer returned for every layer id."""
    layer = MagicMock()
    layer.type.return_value = plugin_handlers.base.LAYER_VECTOR
    plugin_handlers.base.QgsProject.instance.return_value.mapLayer.return_value = layer
    return layer


def test_get_layer_features_counts_what_the_expression_matches(server, layer):
    layer.fields.return_value = []
    layer.featureCount.return_value = 100
    matches = [MagicMock(), MagicMock(), MagicMock()]
    layer.getFeatures.side_effect = [matches, matches]

    result = server.get_layer_features("lid", expression="population > 1000")

    assert result["feature_count"] == 100  # the layer
    assert result["matched"] == 3  # the expression
    assert len(result["features"]) == 3


def test_get_layer_features_without_an_expression_matches_the_layer(server, layer):
    layer.fields.return_value = []
    layer.featureCount.return_value = 42
    layer.getFeatures.return_value = []

    result = server.get_layer_features("lid")

    assert result["matched"] == result["feature_count"] == 42
    assert layer.getFeatures.call_count == 1  # no second pass to count


def test_distinct_values_are_sorted_before_the_slice(server, layer):
    fields = layer.fields.return_value
    fields.indexOf.return_value = 0
    fields.at.return_value.isNumeric.return_value = False
    values = [f"v{i:03d}" for i in range(60)]
    layer.aggregate.side_effect = [(60, True), (list(reversed(values)), True)]

    stats = server.get_field_statistics("lid", "name")

    assert stats["distinct_count"] == 60
    assert stats["distinct_values"] == values[:50]


def test_delete_features_reports_what_actually_went_away(server, layer):
    layer.isEditable.return_value = False
    layer.dataProvider.return_value.deleteFeatures.return_value = True
    layer.featureCount.side_effect = [10, 8]  # around the delete

    result = server.delete_features("lid", fids=[1, 2, 3])

    assert result == {"requested": 3, "deleted": 2, "buffered": False}


def test_execute_sql_caps_rows_and_says_so(server, features, layer):
    vlayer = features.QgsVectorLayer.return_value
    vlayer.fields.return_value = [MagicMock(**{"name.return_value": "n"})]
    vlayer.getFeatures.return_value = [Row("x") for _ in range(5)]

    capped = server.execute_sql("SELECT 1", layers=["lid"], limit=3)
    assert capped["count"] == 3
    assert capped["truncated"] is True

    uncapped = server.execute_sql("SELECT 1", layers=["lid"], limit=-1)
    assert uncapped["count"] == 5
    assert uncapped["truncated"] is False


def test_identify_features_rejects_an_unknown_layer_id(plugin_handlers, server):
    plugin_handlers.base.QgsProject.instance.return_value.mapLayer.return_value = None

    with pytest.raises(plugin_handlers.base.LayerNotFound):
        server.identify_features([1.0, 2.0], layer_ids=["nope"])


# A filter that fails to parse or names a missing field matches nothing without
# raising in QGIS, so "0 matches" used to come back for a filter that never ran.


@pytest.mark.parametrize(
    ("attr", "message"),
    [
        ("parse_error", "syntax error, unexpected EQ"),
        ("prepare_error", "Field 'nmae' not found"),
    ],
)
@pytest.mark.parametrize(
    "call",
    [
        lambda s: s.get_layer_features("lid", expression="bad"),
        lambda s: s.delete_features("lid", expression="bad"),
        lambda s: s.select_features("lid", expression="bad"),
    ],
    ids=["get_layer_features", "delete_features", "select_features"],
)
def test_a_broken_filter_is_an_error_not_zero_matches(
    plugin_handlers, server, layer, monkeypatch, attr, message, call
):
    monkeypatch.setattr(FakeExpression, attr, message)

    with pytest.raises(plugin_handlers.base.CommandError, match=message):
        call(server)

    layer.getFeatures.assert_not_called()
    layer.selectByExpression.assert_not_called()
    layer.deleteFeatures.assert_not_called()


@pytest.fixture
def exporter(plugin_handlers, features, layer):
    runs = []

    class Server(plugin_handlers.layers.LayerHandlers, plugin_handlers.base.HandlerBase):
        def _run_alg(self, algorithm, parameters, *args, **kwargs):
            runs.append(algorithm)
            self.last_params = parameters
            return {"OUTPUT": "out"}

    return Server(), runs


def test_export_layer_refuses_a_broken_filter_before_writing(
    plugin_handlers, exporter, monkeypatch
):
    server, runs = exporter
    monkeypatch.setattr(FakeExpression, "prepare_error", "Field 'nmae' not found")

    with pytest.raises(plugin_handlers.base.CommandError, match="nmae"):
        server.export_layer("lid", "/tmp/o.gpkg", filter_expression='"nmae" = 1')

    assert runs == []


def test_export_layer_refuses_a_filter_on_a_raster(plugin_handlers, exporter, layer):
    """It used to be ignored, handing back the whole raster as if filtered."""
    server, runs = exporter
    layer.type.return_value = plugin_handlers.base.LAYER_RASTER

    with pytest.raises(plugin_handlers.base.CommandError, match="vector layers only"):
        server.export_layer("lid", "/tmp/o.tif", filter_expression="1 = 1")

    assert runs == []


@pytest.mark.parametrize("has_nodata", [(True, True), (True, False)], ids=["all", "one_missing"])
def test_export_layer_warp_marks_fill_cells_only_without_source_nodata(
    plugin_handlers, exporter, layer, has_nodata
):
    """gdalwarp fills outside the footprint with 0 when the source has no nodata."""
    server, runs = exporter
    layer.type.return_value = plugin_handlers.base.LAYER_RASTER
    layer.bandCount.return_value = 2
    layer.dataProvider.return_value.sourceHasNoDataValue.side_effect = lambda b: has_nodata[b - 1]

    result = server.export_layer("lid", "/tmp/o.tif", target_crs="EPSG:3857")

    assert runs == ["gdal:warpreproject"]
    if all(has_nodata):
        assert "EXTRA" not in server.last_params
        assert "alpha_band_added" not in result
    else:
        assert server.last_params["EXTRA"] == "-dstalpha"
        assert result["alpha_band_added"] is True


def test_export_layer_warp_keeps_a_source_alpha_band(plugin_handlers, exporter, layer, monkeypatch):
    """gdalwarp carries it over: reporting an alpha band as added was false."""
    server, _ = exporter
    monkeypatch.setattr(plugin_handlers.layers, "RASTER_ALPHA_BAND", "alpha")
    layer.type.return_value = plugin_handlers.base.LAYER_RASTER
    layer.bandCount.return_value = 2
    dp = layer.dataProvider.return_value
    dp.sourceHasNoDataValue.return_value = False
    dp.colorInterpretation.side_effect = lambda b: "alpha" if b == 2 else "gray"

    result = server.export_layer("lid", "/tmp/o.tif", target_crs="EPSG:3857")

    assert "EXTRA" not in server.last_params
    assert "alpha_band_added" not in result


class Crs(str):
    """A CRS that compares by authid, like QgsCoordinateReferenceSystem."""

    def authid(self):
        return str(self)

    def isValid(self):
        return True


class FakeTransform:
    def __init__(self, src, dst, project):
        self.src, self.dst = src, dst

    def isValid(self):
        return True

    def transformBoundingBox(self, rect):
        return ("rect", self.src, self.dst)


@pytest.fixture
def identify(plugin_handlers, server, layer, features, monkeypatch):
    """identify_features with a project in EPSG:3857 and one hit feature."""
    project = plugin_handlers.base.QgsProject.instance.return_value
    monkeypatch.setattr(features, "QgsProject", plugin_handlers.base.QgsProject)
    monkeypatch.setattr(features, "QgsCoordinateTransform", FakeTransform)
    monkeypatch.setattr(features, "QgsGeometry", MagicMock())
    project.crs.return_value = Crs("EPSG:3857")
    layer.fields.return_value = []
    feat = MagicMock()
    feat.geometry.return_value.isEmpty.return_value = False
    layer.getFeatures.return_value = [feat]
    return server, layer, features


def test_identify_searches_a_layer_in_its_own_crs(identify):
    """The point is project CRS; comparing it raw to layer coords found nothing."""
    server, layer, features = identify
    layer.crs.return_value = Crs("EPSG:4326")

    result = server.identify_features([250000.0, 6200000.0], layer_ids=["lid"])

    rect = features.QgsFeatureRequest.return_value.setFilterRect.call_args[0][0]
    assert rect == ("rect", "EPSG:3857", "EPSG:4326"), "prefilter must be in layer CRS"
    copy = features.QgsGeometry.return_value
    (to_project,) = copy.transform.call_args[0]
    assert (to_project.src, to_project.dst) == ("EPSG:4326", "EPSG:3857")
    assert result["crs"] == "EPSG:3857"
    assert result["results"][0]["count"] == 1


def test_identify_same_crs_uses_the_point_as_is(identify):
    server, layer, features = identify
    layer.crs.return_value = Crs("EPSG:3857")

    server.identify_features([1.0, 2.0], layer_ids=["lid"])

    features.QgsGeometry.return_value.transform.assert_not_called()


class CsError(Exception):
    pass


def test_identify_skips_a_layer_the_point_cannot_reach(identify, monkeypatch):
    """A QgsCsException on one layer used to abort the whole call."""
    server, layer, features = identify
    monkeypatch.setattr(features, "QgsCsException", CsError)
    layer.crs.return_value = Crs("EPSG:4326")
    layer.id.return_value = "lid"

    def unreachable(self, rect):
        raise CsError("forward transform")

    monkeypatch.setattr(FakeTransform, "transformBoundingBox", unreachable)

    result = server.identify_features([1.0, 2.0], layer_ids=["lid"])

    assert result["results"] == []
    assert result["skipped_layers"] == [{"layer_id": "lid", "reason": "point not transformable"}]


# --- set_layer_property -------------------------------------------------------


@pytest.fixture
def layer_server(plugin_handlers, features, layer):
    class Server(plugin_handlers.layers.LayerHandlers, plugin_handlers.base.HandlerBase):
        iface = MagicMock()

    return Server()


@pytest.mark.parametrize(("sent", "applied"), [("false", False), ("True", True), ("0", False)])
def test_scale_visibility_reads_the_boolean_it_is_sent(layer_server, layer, sent, applied):
    """bool("false") is True, so "false" used to switch scale visibility on."""
    result = layer_server.set_layer_property("lid", "scale_visibility", sent)

    layer.setScaleBasedVisibility.assert_called_once_with(applied)
    assert result["value"] is applied


def test_scale_visibility_refuses_a_non_boolean(plugin_handlers, layer_server, layer):
    with pytest.raises(plugin_handlers.base.CommandError, match="Not a boolean"):
        layer_server.set_layer_property("lid", "scale_visibility", "maybe")

    layer.setScaleBasedVisibility.assert_not_called()


# --- create_new_project -------------------------------------------------------


@pytest.fixture
def project_server(plugin_handlers, monkeypatch):
    project = MagicMock()
    project.write.return_value = True
    project.crs.return_value.authid.return_value = "EPSG:4326"
    project.ellipsoid.return_value = "EPSG:7030"
    qgs_project = MagicMock(**{"instance.return_value": project})
    monkeypatch.setattr(plugin_handlers.project, "QgsProject", qgs_project)

    class Server(plugin_handlers.project.ProjectHandlers, plugin_handlers.base.HandlerBase):
        LOG_TAG = "test"
        iface = MagicMock()

    return Server(), project


def test_create_new_project_runs_file_new(project_server, tmp_path):
    """clear() left no CRS and ellipsoid NONE, and kept an unsaved project's layers."""
    server, project = project_server
    server.iface.newProject.return_value = True
    project_path = str(tmp_path / "p.qgz")

    result = server.create_new_project(project_path)

    server.iface.newProject.assert_called_once_with(False)
    project.clear.assert_not_called()
    project.setFileName.assert_called_once_with(project_path)
    assert (result["crs"], result["ellipsoid"]) == ("EPSG:4326", "EPSG:7030")


def test_create_new_project_reports_when_qgis_refuses(plugin_handlers, project_server, tmp_path):
    server, project = project_server
    server.iface.newProject.return_value = False

    with pytest.raises(plugin_handlers.base.CommandError, match="did not create"):
        server.create_new_project(str(tmp_path / "p.qgz"))

    server.iface.newProject.assert_called_once_with(False)
    project.write.assert_not_called()


# --- geometry output -----------------------------------------------------------


def _feature_with(geom):
    feat = MagicMock()
    feat.hasGeometry.return_value = True
    feat.geometry.return_value = geom
    return feat


@pytest.mark.parametrize(("geographic", "decimals"), [(True, 7), (False, 3)])
def test_point_wkt_precision_follows_the_crs(server, layer, features, geographic, decimals):
    """3 decimals is a millimetre in metres but ~55 m in degrees."""
    layer.fields.return_value = []
    layer.crs.return_value.isGeographic.return_value = geographic
    layer.crs.return_value.authid.return_value = "EPSG:4326" if geographic else "EPSG:2154"
    geom = MagicMock()
    geom.type.return_value = "point"
    layer.getFeatures.return_value = [_feature_with(geom)]

    result = server.get_layer_features("lid", include_geometry=True)

    geom.asWkt.assert_called_once_with(precision=decimals)
    assert result["crs"] == ("EPSG:4326" if geographic else "EPSG:2154")


def test_polygon_summary_counts_the_real_vertices(server, layer, features):
    """simplify(0.001) in layer units made the count differ between CRSs."""
    layer.fields.return_value = []
    geom = MagicMock()
    geom.type.return_value = features.GEOM_POLYGON
    geom.constGet.return_value.nCoordinates.return_value = 9
    layer.getFeatures.return_value = [_feature_with(geom)]

    result = server.get_layer_features("lid", include_geometry=True)

    assert "with 9 points" in result["features"][0]["_geometry"]["wkt_summary"]
    geom.simplify.assert_not_called()


# --- field_calculator ----------------------------------------------------------


class EvalExpression:
    """Evaluates per feature: feature ids in `fail` raise an eval error."""

    fail = ()

    def __init__(self, text):
        self._error = ""

    def prepare(self, context):
        return True

    def evaluate(self, context):
        fid = context.setFeature.call_args[0][0].id()
        self._error = f"cannot convert row {fid}" if fid in self.fail else ""
        return None if self._error else fid * 10

    def hasEvalError(self):
        return bool(self._error)

    def evalErrorString(self):
        return self._error


@pytest.fixture
def calculator(plugin_handlers, server, layer, features, monkeypatch):
    monkeypatch.setattr(features, "QgsExpression", EvalExpression)
    monkeypatch.setattr(features, "QgsExpressionContext", MagicMock)
    monkeypatch.setattr(EvalExpression, "fail", ())
    # The parse tree needs real QGIS; tests/test_qgis_live.py covers the walk.
    monkeypatch.setattr(features, "_measures_geometry", lambda expression: False)
    layer.isEditable.return_value = False
    layer.fields.return_value.indexOf.return_value = 2  # field exists
    rows = []
    for fid in range(3):
        f = MagicMock()
        f.id.return_value = fid
        rows.append(f)
    layer.getFeatures.return_value = rows
    layer.startEditing.return_value = True
    layer.commitChanges.return_value = True
    layer.changeAttributeValue.return_value = True
    return server, layer


def test_field_calculator_counts_and_explains_failed_features(calculator, monkeypatch):
    """A feature the expression failed on was skipped unseen and kept its old value."""
    server, _ = calculator
    monkeypatch.setattr(EvalExpression, "fail", (1,))

    result = server.field_calculator("lid", "v", 'to_int("s")')

    assert (result["updated"], result["failed"]) == (2, 1)
    assert result["first_error"] == "fid 1: cannot convert row 1"


def test_field_calculator_counts_a_refused_write_as_failed(calculator):
    server, layer = calculator
    layer.changeAttributeValue.side_effect = [True, False, True]

    result = server.field_calculator("lid", "v", "1")

    assert (result["updated"], result["failed"]) == (2, 1)
    assert "could not write" in result["first_error"]


def test_field_calculator_checks_the_expression_before_adding_the_field(
    calculator, plugin_handlers, monkeypatch
):
    """A bad expression used to fail after the new field was added, leaving it empty."""
    server, layer = calculator
    layer.fields.return_value.indexOf.return_value = -1
    monkeypatch.setattr(FakeExpression, "prepare_error", "Field 'nmae' not found")

    with pytest.raises(plugin_handlers.base.CommandError, match="nmae"):
        server.field_calculator("lid", "new", '"nmae" * 2')

    layer.dataProvider.return_value.addAttributes.assert_not_called()


def test_field_calculator_refuses_an_open_edit_session_before_touching_the_schema(
    calculator, plugin_handlers
):
    server, layer = calculator
    layer.isEditable.return_value = True
    layer.fields.return_value.indexOf.return_value = -1

    with pytest.raises(plugin_handlers.base.CommandError, match="open edit session"):
        server.field_calculator("lid", "new", "1")

    layer.dataProvider.return_value.addAttributes.assert_not_called()


def test_field_calculator_refuses_an_unknown_field_type(calculator, plugin_handlers):
    """It used to become a double field without a word."""
    server, layer = calculator
    layer.fields.return_value.indexOf.return_value = -1

    with pytest.raises(plugin_handlers.base.CommandError, match="Unknown field_type"):
        server.field_calculator("lid", "new", "1", field_type="integer64")


def test_field_calculator_reports_the_units_of_area(
    calculator, plugin_handlers, features, monkeypatch
):
    """$area follows the project's units: area_m2 got hectares with the project in ha."""
    server, _ = calculator
    project = MagicMock()
    project.ellipsoid.return_value = "EPSG:7030"
    monkeypatch.setattr(features, "QgsProject", MagicMock(**{"instance.return_value": project}))
    monkeypatch.setattr(
        features, "QgsUnitTypes", MagicMock(**{"encodeUnit.side_effect": ["ha", "meters"]})
    )

    result = server.field_calculator("lid", "area", "$area")

    assert result["measurement"] == {
        "ellipsoid": "EPSG:7030",
        "area_units": "ha",
        "distance_units": "meters",
    }


def test_field_calculator_reports_the_crs_units_of_the_area_function(
    calculator, features, monkeypatch
):
    """area() is planimetric in the layer CRS, not the project's ellipsoid."""
    server, layer = calculator
    monkeypatch.setattr(
        features, "QgsUnitTypes", MagicMock(**{"encodeUnit.return_value": "degrees"})
    )
    monkeypatch.setattr(features, "_measures_geometry", lambda expression: True)

    result = server.field_calculator("lid", "area", "area($geometry)")

    assert result["measurement"] == {"planimetric_units": "degrees"}
    features.QgsUnitTypes.encodeUnit.assert_called_once_with(
        layer.crs.return_value.mapUnits.return_value
    )


def test_identify_point_in_an_explicit_crs(identify, plugin_handlers, monkeypatch):
    """With crs given, the point is compared in that CRS, not the project's."""
    server, layer, features = identify
    monkeypatch.setattr(plugin_handlers.base, "QgsCoordinateReferenceSystem", lambda s: Crs(s))
    layer.crs.return_value = Crs("EPSG:2154")

    result = server.identify_features([2.35, 48.85], layer_ids=["lid"], crs="EPSG:4326")

    rect = features.QgsFeatureRequest.return_value.setFilterRect.call_args[0][0]
    assert rect == ("rect", "EPSG:4326", "EPSG:2154")
    assert result["crs"] == "EPSG:4326"


# --- add_features geometry ---------------------------------------------------------


@pytest.fixture
def adder(server, layer, features, monkeypatch):
    geom = MagicMock()
    geom.isNull.return_value = False
    geom.isGeosValid.return_value = True
    geom.type.return_value = "polygon"
    layer.geometryType.return_value = "polygon"
    layer.isEditable.return_value = False
    layer.fields.return_value = []
    layer.dataProvider.return_value.addFeatures.return_value = (True, [MagicMock()])
    monkeypatch.setattr(features, "QgsGeometry", MagicMock(**{"fromWkt.return_value": geom}))
    monkeypatch.setattr(features, "QgsFeature", MagicMock())
    monkeypatch.setattr(
        features,
        "QgsWkbTypes",
        MagicMock(
            **{"geometryDisplayString.side_effect": str, "hasZ.side_effect": lambda t: t == "z"}
        ),
    )
    return server, layer, geom


def test_add_features_refuses_a_geometry_the_layer_cannot_hold(adder, plugin_handlers):
    server, layer, _ = adder
    layer.geometryType.return_value = "point"

    with pytest.raises(plugin_handlers.base.CommandError, match="polygon geometry on a point"):
        server.add_features("lid", [{"geometry_wkt": "POLYGON((0 0,1 0,1 1,0 0))"}])

    layer.dataProvider.return_value.addFeatures.assert_not_called()


def test_add_features_accepts_any_geometry_on_a_generic_layer(adder, features, monkeypatch):
    """A GPKG GEOMETRY column reports Unknown and holds points, lines and polygons."""
    server, layer, _ = adder
    monkeypatch.setattr(features, "GEOM_UNKNOWN", "unknown")
    layer.geometryType.return_value = "unknown"

    assert server.add_features("lid", [{"geometry_wkt": "POINT(1 2)"}])["added"] == 1


def test_add_features_warns_about_invalid_and_2d_geometry(adder):
    """A bowtie (GEOS area 0) or 2D on a Z layer went in without a word."""
    server, layer, geom = adder
    geom.isGeosValid.return_value = False
    layer.wkbType.return_value = "z"
    geom.wkbType.return_value = "2d"

    result = server.add_features("lid", [{"geometry_wkt": "POLYGON((0 0,10 10,10 0,0 10,0 0))"}])

    assert len(result["warnings"]) == 2
    assert "invalid geometry" in result["warnings"][0]
    assert "2D geometry" in result["warnings"][1]


def test_add_features_reprojects_from_an_explicit_crs(
    adder, plugin_handlers, features, monkeypatch
):
    server, layer, geom = adder
    monkeypatch.setattr(plugin_handlers.base, "QgsCoordinateReferenceSystem", lambda s: Crs(s))
    monkeypatch.setattr(features, "QgsCoordinateTransform", FakeTransform)
    layer.crs.return_value = Crs("EPSG:2154")

    server.add_features(
        "lid", [{"geometry_wkt": "POLYGON((2 48,3 48,3 49,2 48))"}], crs="EPSG:4326"
    )

    (xform,) = geom.transform.call_args[0]
    assert (xform.src, xform.dst) == ("EPSG:4326", "EPSG:2154")


def test_add_features_without_crs_stores_the_wkt_as_given(adder):
    server, _, geom = adder

    result = server.add_features("lid", [{"geometry_wkt": "POLYGON((0 0,1 0,1 1,0 0))"}])

    geom.transform.assert_not_called()
    assert "warnings" not in result


# --- review hardening ----------------------------------------------------------


class FakeQDate:
    """A Qt date as PyQGIS hands it back: not JSON-serializable until converted."""

    def toPyDate(self):
        import datetime

        return datetime.date(2026, 1, 2)


def test_field_calculator_rolls_back_when_the_commit_fails(calculator):
    server, layer = calculator
    layer.commitChanges.return_value = False
    layer.commitErrors.return_value = ["disk full"]

    with pytest.raises(Exception, match="Commit failed"):
        server.field_calculator("lid", "v", "1")

    layer.rollBack.assert_called_once()


def test_field_calculator_rolls_back_when_the_loop_raises(calculator):
    server, layer = calculator
    layer.changeAttributeValue.side_effect = RuntimeError("boom")

    with pytest.raises(RuntimeError):
        server.field_calculator("lid", "v", "1")

    layer.rollBack.assert_called_once()


def test_get_unique_values_converts_qt_dates(server, layer):
    layer.fields.return_value.indexOf.return_value = 0
    layer.uniqueValues.return_value = [FakeQDate()]

    result = server.get_unique_values("lid", "d")

    json.dumps(result)
    assert result["values"] == ["2026-01-02"]


def test_evaluate_expression_converts_qt_dates(server, features, monkeypatch):
    class DateExpression(FakeExpression):
        def evaluate(self, context):
            return FakeQDate()

        def hasParserError(self):
            return False

        def hasEvalError(self):
            return False

    monkeypatch.setattr(features, "QgsExpression", DateExpression)
    monkeypatch.setattr(features, "QgsExpressionContext", MagicMock)
    monkeypatch.setattr(features, "QgsExpressionContextUtils", MagicMock())

    result = server.evaluate_expression("now()")

    json.dumps(result)
    assert result["result"] == "2026-01-02"


@pytest.mark.parametrize(
    "method, key", [("add_features", "features"), ("update_features", "updates")]
)
def test_null_attributes_is_a_command_error_not_an_attribute_error(server, layer, method, key):
    from qgis_listener.errors import CommandError

    layer.fields.return_value.indexOf.return_value = 0
    layer.getFeature.return_value.isValid.return_value = True
    item = {"attributes": None, "fid": 1} if key == "updates" else {"attributes": None}

    with pytest.raises(CommandError, match="attributes"):
        getattr(server, method)("lid", [item])


def test_get_layer_features_refuses_a_negative_limit(server, layer):
    from qgis_listener.errors import CommandError

    layer.fields.return_value = []

    with pytest.raises(CommandError, match="limit"):
        server.get_layer_features("lid", limit=-1)


def test_get_layer_features_survives_a_geometry_with_no_abstract_geometry(
    server, layer, plugin_handlers, monkeypatch
):
    layer.fields.return_value = []
    feat = MagicMock()
    feat.id.return_value = 1
    feat.hasGeometry.return_value = True
    feat.geometry.return_value.type.return_value = plugin_handlers.features.GEOM_POLYGON
    feat.geometry.return_value.constGet.return_value = None
    layer.getFeatures.return_value = [feat]

    result = server.get_layer_features("lid", include_geometry=True)

    assert result["features"][0]["_geometry"]["wkt_summary"].endswith("0 points")


# --- layer / system handlers -----------------------------------------------------


@pytest.fixture
def layers_server(plugin_handlers, monkeypatch):
    base, layers = plugin_handlers.base, plugin_handlers.layers
    monkeypatch.setattr(base, "QgsProject", MagicMock())
    monkeypatch.setattr(layers, "QgsProject", MagicMock())

    class Server(layers.LayerHandlers, base.HandlerBase):
        iface = MagicMock()

    return Server(), layers


def test_set_layer_order_inserts_a_repeated_id_once(layers_server):
    server, layers = layers_server
    parent = MagicMock()
    nodes = {}
    for name in "abc":
        node = MagicMock(name=name)
        node.parent.return_value = parent
        node.clone.return_value = f"clone-{name}"
        nodes[name] = node
    parent.children.return_value = [nodes["a"], nodes["b"], nodes["c"]]
    root = layers.QgsProject.instance.return_value.layerTreeRoot.return_value
    root.findLayer.side_effect = nodes.get

    result = server.set_layer_order(["b", "b", "a"])

    inserted = parent.insertChildNodes.call_args[0][1]
    assert sorted(inserted) == ["clone-a", "clone-b", "clone-c"]
    assert result["order"] == ["b", "a"]


def test_set_layer_property_reports_an_uncoercible_value_as_a_command_error(layers_server):
    from qgis_listener.errors import CommandError

    server, _ = layers_server

    with pytest.raises(CommandError, match="opacity"):
        server.set_layer_property("lid", "opacity", "not-a-number")


def test_apply_style_qml_reports_a_missing_file_as_a_command_error(layers_server, tmp_path):
    from qgis_listener.errors import CommandError

    server, _ = layers_server

    with pytest.raises(CommandError, match="style file"):
        server.apply_style_qml("lid", path=str(tmp_path / "missing.qml"))


def test_get_setting_converts_qt_values(plugin_handlers, monkeypatch):
    system, base = plugin_handlers.system, plugin_handlers.base
    settings = MagicMock()
    settings.value.return_value = FakeQDate()
    settings.contains.return_value = True
    monkeypatch.setattr(system, "QgsSettings", lambda: settings)

    class Server(system.SystemHandlers, base.HandlerBase):
        pass

    result = Server().get_setting("k")

    json.dumps(result)
    assert result["value"] == "2026-01-02"


def test_add_features_rejects_non_dict_entry_with_command_error(server, layer, plugin_handlers):
    with pytest.raises(plugin_handlers.base.CommandError, match="Feature 0: expected an object"):
        server.add_features("lid", ["not-a-dict"])


def test_identify_features_rejects_malformed_point_with_command_error(server, plugin_handlers):
    with pytest.raises(plugin_handlers.base.CommandError, match="Invalid point"):
        server.identify_features([1.0])


def test_field_type_map_supports_time_field(features):
    assert "time" in features._FIELD_TYPE_MAP


def test_delete_features_uncounted_provider_falls_back_to_target_count(server, layer):
    layer.isEditable.return_value = False
    layer.featureCount.return_value = -1
    layer.dataProvider.return_value.deleteFeatures.return_value = True

    result = server.delete_features("lid", fids=[1, 2, 3])
    assert result["deleted"] == 3
    layer.triggerRepaint.assert_called_once()


def test_update_features_merges_duplicate_fids_and_repaints(server, layer):
    layer.isEditable.return_value = False
    layer.getFeature.return_value.isValid.return_value = True
    layer.fields.return_value.indexOf.side_effect = lambda name: {"a": 0, "b": 1}[name]
    dp = layer.dataProvider.return_value
    dp.changeAttributeValues.return_value = True

    result = server.update_features(
        "lid",
        [
            {"fid": 7, "attributes": {"a": 10}},
            {"fid": 7, "attributes": {"b": 20}},
        ],
    )
    assert result["updated"] == 1
    dp.changeAttributeValues.assert_called_once_with({7: {0: 10, 1: 20}})
    layer.triggerRepaint.assert_called_once()


def test_add_features_calls_trigger_repaint(server, layer, plugin_handlers, monkeypatch):
    monkeypatch.setattr(plugin_handlers.features, "QgsFeature", lambda *_a: MagicMock())
    layer.isEditable.return_value = True
    layer.addFeatures.return_value = True
    layer.fields.return_value.indexOf.return_value = 0

    result = server.add_features("lid", [{"attributes": {"a": 1}}])
    assert result["added"] == 1
    layer.triggerRepaint.assert_called_once()


# --- handler hardening: project, features, layers, style ---------------------


@pytest.mark.parametrize("bad_path", ["", "   ", None, 123, "bad\x00path.qgz"])
def test_create_new_project_rejects_invalid_path_before_clearing(
    plugin_handlers, project_server, bad_path
):
    server, project = project_server

    with pytest.raises(plugin_handlers.base.CommandError, match="non-empty string"):
        server.create_new_project(bad_path)

    server.iface.newProject.assert_not_called()
    project.write.assert_not_called()


def test_create_new_project_rejects_missing_parent_dir_before_clearing(
    plugin_handlers, project_server, tmp_path
):
    server, project = project_server
    missing = str(tmp_path / "does-not-exist" / "p.qgz")

    with pytest.raises(plugin_handlers.base.CommandError, match="Parent directory does not exist"):
        server.create_new_project(missing)

    server.iface.newProject.assert_not_called()
    project.write.assert_not_called()


def test_create_new_project_rejects_unwritable_parent_dir_before_clearing(
    plugin_handlers, project_server, tmp_path, monkeypatch
):
    server, project = project_server
    readonly_dir = tmp_path / "readonly"
    readonly_dir.mkdir()
    orig_access = os.access
    monkeypatch.setattr(
        plugin_handlers.project.os,
        "access",
        lambda path, mode: (
            False
            if mode == os.W_OK and os.path.abspath(path) == str(readonly_dir)
            else orig_access(path, mode)
        ),
    )

    with pytest.raises(plugin_handlers.base.CommandError, match="Parent directory is not writable"):
        server.create_new_project(str(readonly_dir / "p.qgz"))

    server.iface.newProject.assert_not_called()
    project.write.assert_not_called()


def test_create_new_project_rejects_missing_iface(plugin_handlers, project_server, tmp_path):
    server, project = project_server
    server.iface = None

    with pytest.raises(plugin_handlers.base.CommandError, match="interface is not available"):
        server.create_new_project(str(tmp_path / "p.qgz"))

    project.write.assert_not_called()


def test_load_project_uses_canvas_guard_when_iface_is_none(plugin_handlers, project_server):
    server, _ = project_server
    server.iface = None
    server._read_project = lambda path: (True, [])

    with pytest.raises(plugin_handlers.base.CommandError, match="Map canvas is not available"):
        server.load_project("/tmp/p.qgz")


def test_field_calculator_creates_new_field_inside_edit_session(calculator):
    server, layer = calculator
    layer.fields.return_value.indexOf.side_effect = [-1, 3]
    layer.addAttribute.return_value = True

    result = server.field_calculator("lid", "calc_val", "1", field_type="double")

    assert result["created"] is True
    assert result["updated"] == 3
    layer.startEditing.assert_called_once()
    layer.addAttribute.assert_called_once()
    layer.dataProvider.return_value.addAttributes.assert_not_called()


def test_field_calculator_leaves_no_orphaned_field_when_start_editing_fails(
    calculator, plugin_handlers
):
    server, layer = calculator
    layer.fields.return_value.indexOf.return_value = -1
    layer.startEditing.return_value = False

    with pytest.raises(plugin_handlers.base.CommandError, match="Could not start editing"):
        server.field_calculator("lid", "new_col", "1")

    layer.addAttribute.assert_not_called()
    layer.dataProvider.return_value.addAttributes.assert_not_called()


def test_field_calculator_rolls_back_newly_added_field_on_commit_failure(
    calculator, plugin_handlers
):
    server, layer = calculator
    layer.fields.return_value.indexOf.side_effect = [-1, 3]
    layer.addAttribute.return_value = True
    layer.commitChanges.return_value = False
    layer.commitErrors.return_value = ["disk full"]

    with pytest.raises(plugin_handlers.base.CommandError, match="Commit failed"):
        server.field_calculator("lid", "new_col", "1")

    layer.addAttribute.assert_called_once()
    layer.dataProvider.return_value.addAttributes.assert_not_called()
    layer.rollBack.assert_called_once()


@pytest.mark.parametrize("bad_type", [None, 123, True])
def test_field_calculator_rejects_non_string_field_type(calculator, plugin_handlers, bad_type):
    server, layer = calculator
    layer.fields.return_value.indexOf.return_value = -1

    with pytest.raises(plugin_handlers.base.CommandError, match="Unknown field_type"):
        server.field_calculator("lid", "new_col", "1", field_type=bad_type)

    layer.startEditing.assert_not_called()


def test_update_feature_geometry_rejects_non_string_wkt(adder, plugin_handlers):
    server, layer, _ = adder
    layer.getFeature.return_value.isValid.return_value = True

    with pytest.raises(plugin_handlers.base.CommandError, match="invalid geometry_wkt"):
        server.update_feature_geometry("lid", [{"fid": 1, "geometry_wkt": 123}])


def test_update_feature_geometry_rejects_mismatched_geometry_type(adder, plugin_handlers):
    server, layer, _ = adder
    layer.getFeature.return_value.isValid.return_value = True
    layer.geometryType.return_value = "point"

    with pytest.raises(plugin_handlers.base.CommandError, match="polygon geometry on a point"):
        server.update_feature_geometry(
            "lid", [{"fid": 1, "geometry_wkt": "POLYGON((0 0,1 0,1 1,0 0))"}]
        )

    layer.dataProvider.return_value.changeGeometryValues.assert_not_called()


def test_update_feature_geometry_returns_geometry_warnings(adder):
    server, layer, geom = adder
    layer.getFeature.return_value.isValid.return_value = True
    layer.dataProvider.return_value.changeGeometryValues.return_value = True
    geom.isGeosValid.return_value = False
    layer.wkbType.return_value = "z"
    geom.wkbType.return_value = "2d"

    result = server.update_feature_geometry(
        "lid", [{"fid": 1, "geometry_wkt": "POLYGON((0 0,10 10,10 0,0 10,0 0))"}]
    )

    assert result["updated"] == 1
    assert len(result["warnings"]) == 2
    assert "invalid geometry" in result["warnings"][0]
    assert "2D geometry" in result["warnings"][1]


@pytest.mark.parametrize("bad_ids", [[], None, "layer1", 42, [""], [123]])
def test_set_layer_order_rejects_invalid_or_empty_layer_ids(
    layers_server, plugin_handlers, bad_ids
):
    server, _ = layers_server

    with pytest.raises(plugin_handlers.base.CommandError, match="layer_ids"):
        server.set_layer_order(bad_ids)


@pytest.mark.parametrize("style_type", ["single", "categorized", "graduated"])
def test_set_layer_style_rejects_geometryless_layer(plugin_handlers, monkeypatch, style_type):
    base, style = plugin_handlers.base, plugin_handlers.style
    layer = MagicMock()
    layer.name.return_value = "attr_table"
    layer.type.return_value = base.LAYER_VECTOR
    layer.fields.return_value.indexOf.return_value = 0
    layer.uniqueValues.return_value = ["a", "b"]
    monkeypatch.setattr(
        base,
        "QgsProject",
        MagicMock(**{"instance.return_value.mapLayer.return_value": layer}),
    )
    monkeypatch.setattr(
        style,
        "QgsSymbol",
        MagicMock(**{"defaultSymbol.return_value": None}),
    )

    class Server(style.StyleHandlers, base.HandlerBase):
        iface = MagicMock()

    with pytest.raises(base.CommandError, match="has no geometry"):
        Server().set_layer_style("lid", style_type, field="col")

    layer.setRenderer.assert_not_called()


def test_refresh_layer_symbology_survives_none_iface(plugin_handlers):
    class Server(plugin_handlers.base.HandlerBase):
        iface = None

    layer = MagicMock()
    Server()._refresh_layer_symbology(layer)
    layer.triggerRepaint.assert_called_once()
