"""Feature handlers against a stubbed qgis (no QGIS needed).

Covers the counts and limits the handlers report, which used to be assumed
rather than measured: the layer total standing in for an expression's match
count, a deleted count taken from the request, a set sliced without an order,
and a row cap nothing could see or change.
"""

import json
import math
import os
from unittest.mock import MagicMock

import pytest


class Row:
    """A feature whose every column reads back as one value."""

    def __init__(self, value):
        self.value = value

    def __getitem__(self, key):
        return self.value

    def attribute(self, key):
        return self.value


class FakeExpression:
    """QgsExpression that parses and prepares unless a test says otherwise."""

    parse_error = ""
    prepare_error = ""
    needs_geometry = False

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

    def needsGeometry(self):
        return self.needs_geometry

    def rootNode(self):
        return None if self.parse_error else object()


@pytest.fixture
def features(plugin_handlers, monkeypatch):
    """The feature mixin with the qgis names it touches freshly mocked per test."""
    base, features = plugin_handlers.base, plugin_handlers.features
    monkeypatch.setattr(base, "QgsProject", MagicMock())
    monkeypatch.setattr(base, "QgsExpression", FakeExpression)
    monkeypatch.setattr(FakeExpression, "parse_error", "")
    monkeypatch.setattr(FakeExpression, "prepare_error", "")
    monkeypatch.setattr(FakeExpression, "needs_geometry", False)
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
    layer.getFeatures.return_value = matches

    result = server.get_layer_features("lid", expression="population > 1000")

    assert result["feature_count"] == 100  # the layer
    assert result["matched"] == 3  # the expression
    assert len(result["features"]) == 3
    assert layer.getFeatures.call_count == 1  # single pass counts and fetches


def test_get_layer_features_without_an_expression_matches_the_layer(server, features, layer):
    req = _make_feature_request(features)
    layer.fields.return_value = []
    layer.featureCount.return_value = 42
    layer.getFeatures.return_value = []

    result = server.get_layer_features("lid", limit=5, offset=3)

    assert result["matched"] == result["feature_count"] == 42
    assert layer.getFeatures.call_count == 1  # no second pass to count
    req.setLimit.assert_called_once_with(8)
    req.setNoAttributes.assert_not_called()


def _qvariant(base_cls, value=None, *, is_null=False):
    class _Variant(base_cls):
        def isNull(self):
            return is_null

        def value(self):
            return value

    return _Variant()


def _make_feature_request(features):
    """Configure QgsFeatureRequest() to return a single tracked mock."""
    req = MagicMock(name="feature_request")
    features.QgsFeatureRequest.side_effect = [req]
    return req


def test_get_layer_features_sets_no_geometry_single_pass_and_caches_fields(server, features, layer):
    req = _make_feature_request(features)
    name_field = MagicMock(**{"name.return_value": "name"})
    layer.fields.return_value = [name_field]
    layer.featureCount.return_value = 100
    rows = [
        MagicMock(**{"id.return_value": i, "attribute.return_value": f"r{i}"}) for i in range(4)
    ]
    layer.getFeatures.return_value = rows

    result = server.get_layer_features(
        "lid", limit=2, offset=1, expression="name != ''", include_geometry=False
    )

    assert features.QgsFeatureRequest.call_count == 1
    assert layer.getFeatures.call_count == 1
    req.setFilterExpression.assert_called_once_with("name != ''")
    req.setFlags.assert_called_once_with(features.FEATURE_REQ_NO_GEOMETRY)
    req.setLimit.assert_not_called()
    req.setNoAttributes.assert_not_called()
    assert layer.fields.call_count == 1
    assert [f["_fid"] for f in result["features"]] == [1, 2]
    assert result["matched"] == 4
    # Rows outside [offset, offset + limit) must not have attributes serialized.
    rows[0].attribute.assert_not_called()
    rows[3].attribute.assert_not_called()


def test_get_layer_features_keeps_geometry_when_expression_needs_it(
    server, features, layer, monkeypatch
):
    req = _make_feature_request(features)
    monkeypatch.setattr(FakeExpression, "needs_geometry", True)
    layer.fields.return_value = []
    layer.featureCount.return_value = 10
    layer.getFeatures.return_value = []

    server.get_layer_features("lid", limit=5, offset=2, expression="$area > 100")

    assert features.QgsFeatureRequest.call_count == 1
    assert layer.getFeatures.call_count == 1
    req.setFlags.assert_not_called()
    req.setLimit.assert_not_called()


def test_get_layer_features_keeps_geometry_when_include_geometry_is_true(server, features, layer):
    req = _make_feature_request(features)
    layer.fields.return_value = []
    layer.featureCount.return_value = 10
    geom = MagicMock()
    geom.type.return_value = 0
    geom.asWkt.return_value = "POINT (1 2)"
    rows = [
        MagicMock(
            **{
                "id.return_value": i,
                "hasGeometry.return_value": True,
                "geometry.return_value": geom,
            }
        )
        for i in range(3)
    ]
    layer.getFeatures.return_value = rows

    result = server.get_layer_features(
        "lid", limit=1, offset=1, expression="population > 10", include_geometry=True
    )

    assert features.QgsFeatureRequest.call_count == 1
    assert layer.getFeatures.call_count == 1
    req.setFlags.assert_not_called()
    req.setLimit.assert_not_called()
    assert result["matched"] == 3
    assert [f["_fid"] for f in result["features"]] == [1]
    assert "_geometry" in result["features"][0]
    rows[0].geometry.assert_not_called()
    rows[2].geometry.assert_not_called()


def test_get_layer_features_limit_zero_counts_matches_and_skips_attributes(server, features, layer):
    req = _make_feature_request(features)
    name_field = MagicMock(**{"name.return_value": "name"})
    layer.fields.return_value = [name_field]
    layer.featureCount.return_value = 10
    rows = [MagicMock() for _ in range(3)]
    layer.getFeatures.return_value = rows

    result = server.get_layer_features(
        "lid", limit=0, offset=1, expression="population > 10", include_geometry=True
    )

    assert features.QgsFeatureRequest.call_count == 1
    assert layer.getFeatures.call_count == 1
    req.setNoAttributes.assert_called_once_with()
    req.setFlags.assert_called_once_with(features.FEATURE_REQ_NO_GEOMETRY)
    req.setLimit.assert_not_called()
    assert result["matched"] == 3
    assert result["features"] == []
    for row in rows:
        row.attribute.assert_not_called()
        row.geometry.assert_not_called()


def test_get_layer_features_offset_past_matched_counts_all_and_returns_empty(
    server, features, layer
):
    req = _make_feature_request(features)
    layer.fields.return_value = []
    layer.featureCount.return_value = 10
    rows = [MagicMock() for _ in range(2)]
    layer.getFeatures.return_value = rows

    result = server.get_layer_features("lid", limit=5, offset=10, expression="population > 10")

    assert features.QgsFeatureRequest.call_count == 1
    assert layer.getFeatures.call_count == 1
    req.setLimit.assert_not_called()
    assert result["matched"] == 2
    assert result["features"] == []


def test_get_layer_features_skips_set_flags_when_no_geometry_flag_is_none(
    server, features, layer, monkeypatch
):
    req = _make_feature_request(features)
    monkeypatch.setattr(features, "FEATURE_REQ_NO_GEOMETRY", None)
    layer.fields.return_value = []
    layer.featureCount.return_value = 10
    layer.getFeatures.return_value = []

    server.get_layer_features("lid", limit=0, offset=3, expression="population > 10")

    assert features.QgsFeatureRequest.call_count == 1
    assert layer.getFeatures.call_count == 1
    req.setFlags.assert_not_called()
    req.setLimit.assert_not_called()
    req.setNoAttributes.assert_called_once_with()


def test_distinct_values_are_sorted_before_the_slice(server, layer, features):
    fields = layer.fields.return_value
    fields.indexOf.return_value = 2
    fields.at.return_value.isNumeric.return_value = False
    values = [f"v{i:03d}" for i in range(60)]
    layer.getFeatures.return_value = [Row(v) for v in reversed(values)]

    stats = server.get_field_statistics("lid", "name")

    assert stats["is_numeric"] is False
    assert stats["count"] == 60
    assert stats["distinct_count"] == 60
    assert stats["distinct_values"] == values[:50]
    assert layer.getFeatures.call_count == 1
    layer.aggregate.assert_not_called()
    req = features.QgsFeatureRequest.return_value
    req.setFlags.assert_called_once_with(features.FEATURE_REQ_NO_GEOMETRY)
    req.setSubsetOfAttributes.assert_called_once_with([2])


def test_field_statistics_numeric_computes_all_stats_in_one_scan(server, layer, features):
    fields = layer.fields.return_value
    fields.indexOf.return_value = 3
    fields.at.return_value.isNumeric.return_value = True
    layer.getFeatures.return_value = [Row(10), Row(20), Row(30), Row(40)]

    stats = server.get_field_statistics("lid", "value")

    assert stats["is_numeric"] is True
    assert stats["count"] == 4
    assert stats["sum"] == 100
    assert stats["mean"] == pytest.approx(25.0)
    assert stats["min"] == 10
    assert stats["max"] == 40
    assert stats["stdev"] == pytest.approx(math.sqrt(125.0))
    assert layer.getFeatures.call_count == 1
    layer.aggregate.assert_not_called()
    req = features.QgsFeatureRequest.return_value
    req.setFlags.assert_called_once_with(features.FEATURE_REQ_NO_GEOMETRY)
    req.setSubsetOfAttributes.assert_called_once_with([3])


def test_field_statistics_skips_nulls_qvariants_booleans_and_nan(plugin_handlers, server, layer):
    qvar = plugin_handlers.base.QVariant
    fields = layer.fields.return_value
    fields.indexOf.return_value = 0

    fields.at.return_value.isNumeric.return_value = True
    layer.getFeatures.return_value = [
        Row(10),
        Row(None),
        Row(_qvariant(qvar, is_null=True)),
        Row(_qvariant(qvar, 30)),
        Row(True),
        Row(False),
        Row(float("nan")),
        Row(20),
    ]
    num_stats = server.get_field_statistics("lid", "num")
    assert num_stats["count"] == 3
    assert num_stats["sum"] == 60
    assert num_stats["mean"] == pytest.approx(20.0)
    assert num_stats["min"] == 10
    assert num_stats["max"] == 30
    assert num_stats["stdev"] == pytest.approx(math.sqrt(200.0 / 3.0))

    fields.at.return_value.isNumeric.return_value = False
    layer.getFeatures.return_value = [
        Row("b"),
        Row(None),
        Row(_qvariant(qvar, is_null=True)),
        Row(_qvariant(qvar, "a")),
        Row("b"),
    ]
    cat_stats = server.get_field_statistics("lid", "cat")
    assert cat_stats == {
        "is_numeric": False,
        "count": 3,
        "distinct_count": 2,
        "distinct_values": ["a", "b"],
    }


def test_field_statistics_empty_and_all_null_columns(plugin_handlers, server, layer):
    qvar = plugin_handlers.base.QVariant
    fields = layer.fields.return_value
    fields.indexOf.return_value = 0

    fields.at.return_value.isNumeric.return_value = True
    layer.getFeatures.return_value = []
    assert server.get_field_statistics("lid", "num") == {"is_numeric": True, "count": 0}

    layer.getFeatures.return_value = [
        Row(None),
        Row(_qvariant(qvar, is_null=True)),
        Row(float("nan")),
        Row(True),
    ]
    assert server.get_field_statistics("lid", "num") == {"is_numeric": True, "count": 0}

    fields.at.return_value.isNumeric.return_value = False
    layer.getFeatures.return_value = []
    assert server.get_field_statistics("lid", "cat") == {
        "is_numeric": False,
        "count": 0,
        "distinct_count": 0,
        "distinct_values": [],
    }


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


@pytest.mark.parametrize(
    ("limit", "expected_req_limit", "expected_count", "expected_truncated"),
    [
        (3, 4, 3, True),
        (0, 1, 0, True),
        (-1, None, 5, False),
    ],
    ids=["positive", "zero", "unlimited"],
)
def test_execute_sql_sets_limit_and_no_geometry_flag(
    server, features, layer, limit, expected_req_limit, expected_count, expected_truncated
):
    from qgis_listener.limits import MAX_SQL_ROWS

    if expected_req_limit is None:
        expected_req_limit = MAX_SQL_ROWS + 1

    req = MagicMock(name="sql_request")
    features.QgsFeatureRequest.return_value = req
    vlayer = features.QgsVectorLayer.return_value
    vlayer.fields.return_value = [MagicMock(**{"name.return_value": "n"})]
    vlayer.getFeatures.return_value = [Row("x") for _ in range(5)]

    result = server.execute_sql("SELECT 1", layers=["lid"], geometry_field="geom", limit=limit)

    assert result["count"] == expected_count
    assert result["truncated"] is expected_truncated
    req.setLimit.assert_called_once_with(expected_req_limit)
    req.setFlags.assert_called_once_with(features.FEATURE_REQ_NO_GEOMETRY)
    vlayer.getFeatures.assert_called_once_with(req)


def test_execute_sql_skips_set_flags_when_no_geometry_flag_is_none(
    server, features, layer, monkeypatch
):
    req = MagicMock(name="sql_request")
    features.QgsFeatureRequest.return_value = req
    monkeypatch.setattr(features, "FEATURE_REQ_NO_GEOMETRY", None)
    vlayer = features.QgsVectorLayer.return_value
    vlayer.fields.return_value = [MagicMock(**{"name.return_value": "n"})]
    vlayer.getFeatures.return_value = [Row("x")]

    result = server.execute_sql("SELECT 1", layers=["lid"], limit=5)

    assert result["count"] == 1
    assert result["truncated"] is False
    req.setLimit.assert_called_once_with(6)
    req.setFlags.assert_not_called()
    vlayer.getFeatures.assert_called_once_with(req)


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
    monkeypatch.setattr(features, "QgsFeatureRequest", MagicMock())
    monkeypatch.setattr(features, "QgsGeometry", MagicMock())
    project.crs.return_value = Crs("EPSG:3857")
    layer.fields.return_value = []
    feat = MagicMock()
    feat.geometry.return_value.isEmpty.return_value = False
    layer.getFeatures.return_value = [feat]
    return server, layer, features


def test_identify_searches_a_layer_in_its_own_crs(identify):
    """With tolerance == 0, transform the query point once and enable ExactIntersect."""
    server, layer, features = identify
    layer.crs.return_value = Crs("EPSG:4326")
    hit1, hit2 = MagicMock(), MagicMock()
    for h in (hit1, hit2):
        h.geometry.return_value.isEmpty.return_value = False
        h.geometry.return_value.intersects.return_value = True
    layer.getFeatures.return_value = [hit1, hit2]

    result = server.identify_features([250000.0, 6200000.0], layer_ids=["lid"])

    request = features.QgsFeatureRequest.return_value
    rect = request.setFilterRect.call_args[0][0]
    assert rect == ("rect", "EPSG:3857", "EPSG:4326"), "prefilter must be in layer CRS"
    request.setFlags.assert_called_once_with(features.REQ_EXACT_INTERSECT)
    # Only the single query point is cloned and transformed into layer CRS — never candidates.
    features.QgsGeometry.assert_called_once_with(features.QgsGeometry.fromPointXY.return_value)
    point_copy = features.QgsGeometry.return_value
    point_copy.transform.assert_called_once()
    (to_layer,) = point_copy.transform.call_args[0]
    assert (to_layer.src, to_layer.dst) == ("EPSG:3857", "EPSG:4326")
    hit1.geometry.return_value.intersects.assert_called_once_with(point_copy)
    hit2.geometry.return_value.intersects.assert_called_once_with(point_copy)
    assert result["crs"] == "EPSG:3857"
    assert result["results"][0]["count"] == 2


def test_identify_tolerance_reprojects_candidates_in_ref_crs(identify):
    """With tolerance > 0, candidate geometries reproject to ref_crs for distance checks."""
    server, layer, features = identify
    layer.crs.return_value = Crs("EPSG:4326")
    feat = layer.getFeatures.return_value[0]
    features.QgsGeometry.return_value.distance.return_value = 5.0

    result = server.identify_features([250000.0, 6200000.0], tolerance=10.0, layer_ids=["lid"])

    request = features.QgsFeatureRequest.return_value
    assert request.setFilterRect.call_args[0][0] == ("rect", "EPSG:3857", "EPSG:4326")
    request.setFlags.assert_not_called()
    features.QgsGeometry.assert_called_once_with(feat.geometry.return_value)
    copy = features.QgsGeometry.return_value
    (to_project,) = copy.transform.call_args[0]
    assert (to_project.src, to_project.dst) == ("EPSG:4326", "EPSG:3857")
    copy.distance.assert_called_once_with(features.QgsGeometry.fromPointXY.return_value)
    assert result["results"][0]["count"] == 1


def test_identify_hoists_fields_and_reads_indexed_attributes(identify):
    """layer.fields() is fetched once per layer and attributes are read by position."""
    server, layer, _features = identify
    layer.crs.return_value = Crs("EPSG:3857")
    f_name, f_pop = MagicMock(), MagicMock()
    f_name.name.return_value = "name"
    f_pop.name.return_value = "pop"
    layer.fields.return_value = [f_name, f_pop]
    layer.fields.reset_mock()

    hit1, hit2 = MagicMock(), MagicMock()
    for feat, fid, vals in ((hit1, 1, ["Paris", 2161000]), (hit2, 2, ["Lyon", 516000])):
        feat.geometry.return_value.isEmpty.return_value = False
        feat.geometry.return_value.intersects.return_value = True
        feat.id.return_value = fid
        feat.attributes.return_value = vals
    layer.getFeatures.return_value = [hit1, hit2]

    result = server.identify_features([1.0, 2.0], layer_ids=["lid"])

    layer.fields.assert_called_once()
    hit1.__getitem__.assert_not_called()
    hit2.__getitem__.assert_not_called()
    assert result["results"][0]["features"] == [
        {"name": "Paris", "pop": 2161000, "_fid": 1},
        {"name": "Lyon", "pop": 516000, "_fid": 2},
    ]


def test_identify_same_crs_uses_the_point_as_is(identify):
    server, layer, features = identify
    layer.crs.return_value = Crs("EPSG:3857")

    server.identify_features([1.0, 2.0], layer_ids=["lid"])

    features.QgsGeometry.return_value.transform.assert_not_called()
    features.QgsFeatureRequest.return_value.setFlags.assert_called_once_with(
        features.REQ_EXACT_INTERSECT
    )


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


def test_identify_skips_layer_when_point_transform_raises(identify, monkeypatch):
    """A QgsCsException when transforming the query point skips the layer cleanly."""
    server, layer, features = identify
    monkeypatch.setattr(features, "QgsCsException", CsError)
    layer.crs.return_value = Crs("EPSG:4326")
    layer.id.return_value = "lid"
    features.QgsGeometry.return_value.transform.side_effect = CsError("point transform")

    result = server.identify_features([1.0, 2.0], layer_ids=["lid"])

    assert result["results"] == []
    assert result["skipped_layers"] == [{"layer_id": "lid", "reason": "point not transformable"}]


def test_req_exact_intersect_resolves_across_qgis_versions(plugin_handlers):
    """REQ_EXACT_INTERSECT resolves QGIS 4, 3.30+, and 3.28 enum spellings newest-first."""
    import qgis_listener.compat as compat

    assert compat.REQ_EXACT_INTERSECT is not None

    class Qgis4:
        class FeatureRequestFlag:
            ExactIntersect = "qgis4-exact"

    class ReqScoped:
        class Flag:
            ExactIntersect = "req-scoped-exact"

    class ReqUnscoped:
        ExactIntersect = "req-unscoped-exact"

    class Empty:
        pass

    assert (
        compat._enum(
            (Qgis4, "FeatureRequestFlag.ExactIntersect"),
            (ReqScoped, "Flag.ExactIntersect"),
            (ReqUnscoped, "ExactIntersect"),
        )
        == "qgis4-exact"
    )
    assert (
        compat._enum(
            (Empty, "FeatureRequestFlag.ExactIntersect"),
            (ReqScoped, "Flag.ExactIntersect"),
            (ReqUnscoped, "ExactIntersect"),
        )
        == "req-scoped-exact"
    )
    assert (
        compat._enum(
            (Empty, "FeatureRequestFlag.ExactIntersect"),
            (Empty, "Flag.ExactIntersect"),
            (ReqUnscoped, "ExactIntersect"),
        )
        == "req-unscoped-exact"
    )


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

    AllAttributes = "*"
    fail = ()
    needs_geometry = False
    referenced_columns = ()

    def __init__(self, text):
        self._error = ""

    def prepare(self, context):
        return True

    def needsGeometry(self):
        return self.needs_geometry

    def referencedColumns(self):
        return set(self.referenced_columns)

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
    monkeypatch.setattr(EvalExpression, "needs_geometry", False)
    monkeypatch.setattr(EvalExpression, "referenced_columns", ())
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
    dp = layer.dataProvider.return_value
    dp.changeAttributeValues.return_value = True
    dp.hasErrors.return_value = False
    return server, layer


def test_field_calculator_counts_and_explains_failed_features(calculator, monkeypatch):
    """A feature the expression failed on was skipped unseen and kept its old value."""
    server, layer = calculator
    monkeypatch.setattr(EvalExpression, "fail", (1,))

    result = server.field_calculator("lid", "v", 'to_int("s")')

    assert (result["updated"], result["failed"]) == (2, 1)
    assert result["first_error"] == "fid 1: cannot convert row 1"
    layer.dataProvider.return_value.changeAttributeValues.assert_called_once_with(
        {0: {2: 0}, 2: {2: 20}}
    )


def test_field_calculator_raises_when_provider_write_fails(calculator, plugin_handlers):
    server, layer = calculator
    dp = layer.dataProvider.return_value
    dp.changeAttributeValues.return_value = False
    dp.hasErrors.return_value = True
    dp.errors.return_value = ["read-only"]

    with pytest.raises(
        plugin_handlers.base.CommandError, match=r"Failed to update field 'v'.*read-only"
    ):
        server.field_calculator("lid", "v", "1")

    layer.triggerRepaint.assert_not_called()
    layer.startEditing.assert_not_called()


def test_field_calculator_trims_geometry_and_attributes_when_unused(calculator, features):
    server, layer = calculator

    server.field_calculator("lid", "v", "1")

    request = features.QgsFeatureRequest.return_value
    request.setFlags.assert_called_once_with(features.FEAT_REQ_NO_GEOMETRY)
    request.setNoAttributes.assert_called_once_with()
    request.setSubsetOfAttributes.assert_not_called()
    layer.getFeatures.assert_called_once_with(request)


def test_field_calculator_subsets_referenced_attributes_and_keeps_geometry_when_needed(
    calculator, features, monkeypatch
):
    server, layer = calculator
    monkeypatch.setattr(EvalExpression, "needs_geometry", True)
    monkeypatch.setattr(EvalExpression, "referenced_columns", ("pop", "area"))

    server.field_calculator("lid", "v", '$area / "pop"')

    request = features.QgsFeatureRequest.return_value
    request.setFlags.assert_not_called()
    request.setNoAttributes.assert_not_called()
    request.setSubsetOfAttributes.assert_called_once_with(
        ["area", "pop"], layer.fields.return_value
    )
    layer.getFeatures.assert_called_once_with(request)


def test_field_calculator_keeps_all_attributes_on_wildcard_reference(
    calculator, features, monkeypatch
):
    server, _ = calculator
    monkeypatch.setattr(
        EvalExpression, "referenced_columns", (EvalExpression.AllAttributes, "name")
    )

    server.field_calculator("lid", "v", "attribute($currentfeature, 'name')")

    request = features.QgsFeatureRequest.return_value
    request.setFlags.assert_called_once_with(features.FEAT_REQ_NO_GEOMETRY)
    request.setNoAttributes.assert_not_called()
    request.setSubsetOfAttributes.assert_not_called()


def test_field_calculator_handles_real_pyqgis_all_attributes_marker_without_expr_attr(
    calculator, features, monkeypatch
):
    """PyQGIS exposes QgsFeatureRequest.ALL_ATTRIBUTES ('#!allattributes!#'), not QgsExpression.AllAttributes."""
    server, _ = calculator
    monkeypatch.delattr(EvalExpression, "AllAttributes", raising=False)
    monkeypatch.setattr(
        features.QgsFeatureRequest, "ALL_ATTRIBUTES", "#!allattributes!#", raising=False
    )
    monkeypatch.setattr(EvalExpression, "referenced_columns", ("#!allattributes!#", "name"))

    server.field_calculator("lid", "v", "attribute($currentfeature, 'name')")

    request = features.QgsFeatureRequest.return_value
    request.setNoAttributes.assert_not_called()
    request.setSubsetOfAttributes.assert_not_called()


def test_field_calculator_batches_writes_in_one_provider_call_without_edit_session(calculator):
    server, layer = calculator
    dp = layer.dataProvider.return_value

    result = server.field_calculator("lid", "v", '"a" * 10')

    assert (result["updated"], result["failed"]) == (3, 0)
    dp.clearErrors.assert_called_once_with()
    dp.changeAttributeValues.assert_called_once_with({0: {2: 0}, 1: {2: 10}, 2: {2: 20}})
    layer.triggerRepaint.assert_called_once_with()
    layer.startEditing.assert_not_called()
    layer.changeAttributeValue.assert_not_called()
    layer.commitChanges.assert_not_called()


def test_field_calculator_skips_provider_write_when_layer_is_empty(calculator):
    server, layer = calculator
    layer.getFeatures.return_value = []

    result = server.field_calculator("lid", "v", "1")

    assert (result["updated"], result["failed"]) == (0, 0)
    layer.dataProvider.return_value.changeAttributeValues.assert_not_called()
    layer.triggerRepaint.assert_not_called()


def test_field_calculator_skips_provider_write_when_all_features_fail(calculator, monkeypatch):
    server, layer = calculator
    monkeypatch.setattr(EvalExpression, "fail", (0, 1, 2))

    result = server.field_calculator("lid", "v", 'to_int("s")')

    assert (result["updated"], result["failed"]) == (0, 3)
    assert result["first_error"] == "fid 0: cannot convert row 0"
    layer.dataProvider.return_value.changeAttributeValues.assert_not_called()
    layer.triggerRepaint.assert_not_called()


def test_compat_resolves_feat_req_no_geometry_across_qgis_versions(plugin_handlers):
    import qgis_listener.compat as compat

    assert compat.FEAT_REQ_NO_GEOMETRY is not None

    class Qgis4:
        class FeatureRequestFlag:
            NoGeometry = "qgis4-no-geom"

    class Req334:
        class Flag:
            NoGeometry = "qgis334-no-geom"

    class Req328:
        NoGeometry = "qgis328-no-geom"

    class Empty:
        pass

    assert (
        compat._enum(
            (Qgis4, "FeatureRequestFlag.NoGeometry"),
            (Empty, "Flag.NoGeometry"),
            (Empty, "NoGeometry"),
        )
        == "qgis4-no-geom"
    )
    assert (
        compat._enum(
            (Empty, "FeatureRequestFlag.NoGeometry"),
            (Req334, "Flag.NoGeometry"),
            (Empty, "NoGeometry"),
        )
        == "qgis334-no-geom"
    )
    assert (
        compat._enum(
            (Empty, "FeatureRequestFlag.NoGeometry"),
            (Empty, "Flag.NoGeometry"),
            (Req328, "NoGeometry"),
        )
        == "qgis328-no-geom"
    )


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


def test_add_features_hoists_schema_and_caches_field_indices_and_geometry_metadata(adder, features):
    server, layer, _ = adder
    fields = MagicMock()
    fields.indexOf.side_effect = lambda name: {"name": 0, "score": 1}[name]
    layer.fields.return_value = fields
    created = [MagicMock(), MagicMock(), MagicMock()]
    features.QgsFeature.side_effect = created
    layer.dataProvider.return_value.addFeatures.side_effect = lambda feats: (True, feats)

    result = server.add_features(
        "lid",
        [
            {
                "attributes": {"name": "a", "score": 1},
                "geometry_wkt": "POLYGON((0 0,1 0,1 1,0 0))",
            },
            {
                "attributes": {"name": "b", "score": 2},
                "geometry_wkt": "POLYGON((1 1,2 1,2 2,1 1))",
            },
            {
                "attributes": {"name": "c"},
                "geometry_wkt": "POLYGON((2 2,3 2,3 3,2 2))",
            },
        ],
    )

    assert result == {"added": 3, "buffered": False}
    layer.fields.assert_called_once()
    assert fields.indexOf.call_count == 2
    assert layer.geometryType.call_count <= 1
    assert layer.wkbType.call_count <= 1
    assert features.QgsFeature.call_count == 3
    for call in features.QgsFeature.call_args_list:
        assert call.args == (fields,)
    created[0].setAttribute.assert_any_call(0, "a")
    created[0].setAttribute.assert_any_call(1, 1)
    created[1].setAttribute.assert_any_call(0, "b")
    created[1].setAttribute.assert_any_call(1, 2)
    created[2].setAttribute.assert_called_once_with(0, "c")


def test_add_features_unknown_field_raises_command_error_with_feature_index(adder, plugin_handlers):
    server, layer, _ = adder
    known = MagicMock()
    known.name.return_value = "name"
    fields = MagicMock()
    fields.indexOf.side_effect = lambda name: 0 if name == "name" else -1
    fields.__iter__.return_value = iter([known])
    layer.fields.return_value = fields

    with pytest.raises(
        plugin_handlers.base.CommandError,
        match=r"Feature 1: no field 'missing' in layer \(fields: \['name'\]\)",
    ):
        server.add_features(
            "lid",
            [
                {"attributes": {"name": "ok"}},
                {"attributes": {"name": "ok2", "missing": 42}},
            ],
        )

    layer.fields.assert_called_once()
    layer.dataProvider.return_value.addFeatures.assert_not_called()


def test_add_features_handles_empty_and_attribute_only_batches(adder):
    server, layer, _ = adder
    fields = MagicMock()
    fields.indexOf.side_effect = lambda name: {"name": 0}[name]
    layer.fields.return_value = fields
    layer.dataProvider.return_value.addFeatures.side_effect = lambda feats: (True, feats)

    empty_result = server.add_features("lid", [])
    assert empty_result == {"added": 0, "buffered": False}

    layer.fields.reset_mock()
    layer.geometryType.reset_mock()
    layer.wkbType.reset_mock()

    attr_only = server.add_features(
        "lid",
        [{"attributes": {"name": "a"}}, {"attributes": {"name": "b"}}],
    )
    assert attr_only == {"added": 2, "buffered": False}
    layer.fields.assert_called_once()
    assert fields.indexOf.call_count == 1
    assert layer.geometryType.call_count <= 1
    assert layer.wkbType.call_count <= 1


# --- review hardening ----------------------------------------------------------


class FakeQDate:
    """A Qt date as PyQGIS hands it back: not JSON-serializable until converted."""

    def toPyDate(self):
        import datetime

        return datetime.date(2026, 1, 2)


def test_field_calculator_propagates_provider_error_without_edit_session(
    calculator, plugin_handlers
):
    server, layer = calculator
    dp = layer.dataProvider.return_value
    dp.changeAttributeValues.return_value = False
    dp.hasErrors.return_value = True
    dp.errors.return_value = ["disk full"]

    with pytest.raises(plugin_handlers.base.CommandError, match="disk full"):
        server.field_calculator("lid", "v", "1")

    layer.startEditing.assert_not_called()
    layer.rollBack.assert_not_called()
    layer.triggerRepaint.assert_not_called()


def test_field_calculator_does_not_mutate_provider_when_eval_raises(calculator, monkeypatch):
    server, layer = calculator

    def boom(self, context):
        raise RuntimeError("boom")

    monkeypatch.setattr(EvalExpression, "evaluate", boom)

    with pytest.raises(RuntimeError, match="boom"):
        server.field_calculator("lid", "v", "1")

    layer.dataProvider.return_value.changeAttributeValues.assert_not_called()
    layer.startEditing.assert_not_called()
    layer.rollBack.assert_not_called()


def test_get_unique_values_converts_qt_dates(server, layer):
    layer.fields.return_value.indexOf.return_value = 0
    layer.uniqueValues.return_value = [FakeQDate()]

    result = server.get_unique_values("lid", "d")

    json.dumps(result)
    assert result["values"] == ["2026-01-02"]


def test_get_unique_values_null_probe_suppresses_attributes_and_geometry(server, features, layer):
    req = MagicMock(name="null_probe_request")
    req.setFilterExpression.return_value = req
    features.QgsFeatureRequest.return_value = req
    layer.fields.return_value.indexOf.return_value = 0
    layer.uniqueValues.return_value = {"a", "b", "c", "d"}
    layer.getFeatures.return_value = iter([MagicMock()])

    result = server.get_unique_values("lid", "f", limit=2)

    assert result["truncated"] is True
    assert result["has_null"] is True
    req.setNoAttributes.assert_called_once_with()
    req.setFlags.assert_called_once_with(features.FEATURE_REQ_NO_GEOMETRY)
    req.setLimit.assert_called_once_with(1)
    layer.getFeatures.assert_called_once_with(req)


def test_get_unique_values_null_probe_skips_set_flags_when_no_geometry_flag_is_none(
    server, features, layer, monkeypatch
):
    req = MagicMock(name="null_probe_request")
    req.setFilterExpression.return_value = req
    features.QgsFeatureRequest.return_value = req
    monkeypatch.setattr(features, "FEATURE_REQ_NO_GEOMETRY", None)
    layer.fields.return_value.indexOf.return_value = 0
    layer.uniqueValues.return_value = {"a", "b", "c", "d"}
    layer.getFeatures.return_value = iter([])

    result = server.get_unique_values("lid", "f", limit=2)

    assert result["truncated"] is True
    assert result["has_null"] is False
    req.setNoAttributes.assert_called_once_with()
    req.setFlags.assert_not_called()
    req.setLimit.assert_called_once_with(1)
    layer.getFeatures.assert_called_once_with(req)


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
    feat = MagicMock()
    feat.id.return_value = 1
    layer.getFeatures.return_value = [feat]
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
        node.layerId.return_value = name
        node.parent.return_value = parent
        node.clone.return_value = f"clone-{name}"
        nodes[name] = node
    parent.children.return_value = [nodes["a"], nodes["b"], nodes["c"]]
    root = layers.QgsProject.instance.return_value.layerTreeRoot.return_value
    root.findLayers.return_value = list(nodes.values())

    result = server.set_layer_order(["b", "b", "a"])

    inserted = parent.insertChildNodes.call_args[0][1]
    assert sorted(inserted) == ["clone-a", "clone-b", "clone-c"]
    assert result["order"] == ["b", "a"]
    root.findLayers.assert_called_once_with()
    root.findLayer.assert_not_called()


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


def _mock_features(*fids):
    feats = []
    for fid in fids:
        feat = MagicMock()
        feat.id.return_value = fid
        feats.append(feat)
    return feats


def test_update_features_merges_duplicate_fids_and_repaints(server, layer, features):
    layer.isEditable.return_value = False
    layer.getFeatures.return_value = _mock_features(7)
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
    layer.getFeatures.assert_called_once()
    layer.getFeature.assert_not_called()
    request = features.QgsFeatureRequest.return_value
    request.setFilterFids.assert_called_once_with([7])
    request.setNoAttributes.assert_called_once_with()
    request.setFlags.assert_called_once_with(features.REQ_NO_GEOMETRY)


def test_update_features_batches_fid_validation_and_caches_field_indices(server, layer, features):
    layer.isEditable.return_value = False
    layer.getFeatures.return_value = _mock_features(1, 2, 3)
    fields = MagicMock()
    fields.indexOf.side_effect = lambda name: {"name": 0, "score": 1}[name]
    layer.fields.return_value = fields
    dp = layer.dataProvider.return_value
    dp.changeAttributeValues.return_value = True

    result = server.update_features(
        "lid",
        [
            {"fid": 1, "attributes": {"name": "a", "score": 1}},
            {"fid": 2, "attributes": {"name": "b", "score": 2}},
            {"fid": 3, "attributes": {"name": "c"}},
        ],
    )

    assert result == {"updated": 3, "buffered": False}
    layer.getFeatures.assert_called_once()
    layer.getFeature.assert_not_called()
    layer.fields.assert_called_once()
    assert fields.indexOf.call_count == 2
    request = features.QgsFeatureRequest.return_value
    request.setFilterFids.assert_called_once_with([1, 2, 3])
    request.setNoAttributes.assert_called_once_with()
    request.setFlags.assert_called_once_with(features.REQ_NO_GEOMETRY)
    dp.changeAttributeValues.assert_called_once_with(
        {1: {0: "a", 1: 1}, 2: {0: "b", 1: 2}, 3: {0: "c"}}
    )


def test_update_features_missing_fid_raises_command_error(server, layer):
    from qgis_listener.errors import CommandError

    layer.getFeatures.return_value = _mock_features(1)
    layer.fields.return_value.indexOf.return_value = 0

    with pytest.raises(CommandError, match="Update 1: no feature with fid 99 in layer"):
        server.update_features(
            "lid",
            [
                {"fid": 1, "attributes": {"a": 1}},
                {"fid": 99, "attributes": {"a": 2}},
            ],
        )

    layer.getFeatures.assert_called_once()
    layer.getFeature.assert_not_called()


def test_update_features_preserves_earlier_attribute_error_before_later_missing_fid(server, layer):
    from qgis_listener.errors import CommandError

    layer.getFeatures.return_value = _mock_features(1)
    layer.fields.return_value.indexOf.return_value = -1
    layer.fields.return_value.__iter__.return_value = iter([])

    with pytest.raises(CommandError, match="Update 0: no field 'missing' in layer"):
        server.update_features(
            "lid",
            [
                {"fid": 1, "attributes": {"missing": 1}},
                {"fid": 99, "attributes": {"missing": 2}},
            ],
        )


def test_update_features_empty_updates_skips_provider_query(server, layer):
    layer.isEditable.return_value = False

    result = server.update_features("lid", [])

    assert result == {"updated": 0, "buffered": False}
    layer.getFeatures.assert_not_called()
    layer.getFeature.assert_not_called()
    layer.triggerRepaint.assert_not_called()


def test_update_feature_geometry_batches_fid_validation_and_deduplicates_fids(
    server, layer, features, monkeypatch
):
    geom_cls = MagicMock()
    geom_cls.fromWkt.side_effect = lambda wkt: MagicMock(
        isNull=lambda: False,
        type=lambda: layer.geometryType.return_value,
        wkt=wkt,
    )
    monkeypatch.setattr(features, "QgsGeometry", geom_cls)
    layer.isEditable.return_value = False
    layer.getFeatures.return_value = _mock_features(1, 2)
    dp = layer.dataProvider.return_value
    dp.changeGeometryValues.return_value = True

    result = server.update_feature_geometry(
        "lid",
        [
            {"fid": 1, "geometry_wkt": "POINT(0 0)"},
            {"fid": 2, "geometry_wkt": "POINT(1 1)"},
            {"fid": 1, "geometry_wkt": "POINT(2 2)"},
        ],
    )

    assert result == {"updated": 2, "buffered": False}
    layer.getFeatures.assert_called_once()
    layer.getFeature.assert_not_called()
    request = features.QgsFeatureRequest.return_value
    request.setFilterFids.assert_called_once_with([1, 2])
    request.setNoAttributes.assert_called_once_with()
    request.setFlags.assert_called_once_with(features.REQ_NO_GEOMETRY)
    geom_map = dp.changeGeometryValues.call_args[0][0]
    assert set(geom_map) == {1, 2}
    assert geom_map[1].wkt == "POINT(2 2)"
    layer.updateExtents.assert_called_once()
    layer.triggerRepaint.assert_called_once()


def test_update_feature_geometry_missing_fid_raises_command_error(
    server, layer, features, monkeypatch
):
    from qgis_listener.errors import CommandError

    geom_cls = MagicMock()
    geom_cls.fromWkt.return_value.isNull.return_value = False
    geom_cls.fromWkt.return_value.type.return_value = layer.geometryType.return_value
    monkeypatch.setattr(features, "QgsGeometry", geom_cls)
    layer.getFeatures.return_value = _mock_features(1)

    with pytest.raises(CommandError, match="Update 1: no feature with fid 42 in layer"):
        server.update_feature_geometry(
            "lid",
            [
                {"fid": 1, "geometry_wkt": "POINT(0 0)"},
                {"fid": 42, "geometry_wkt": "POINT(1 1)"},
            ],
        )

    layer.getFeatures.assert_called_once()
    layer.getFeature.assert_not_called()


def test_update_feature_geometry_preserves_earlier_wkt_error_before_later_missing_fid(
    server, layer, features, monkeypatch
):
    from qgis_listener.errors import CommandError

    geom_cls = MagicMock()
    geom_cls.fromWkt.return_value.isNull.return_value = True
    monkeypatch.setattr(features, "QgsGeometry", geom_cls)
    layer.getFeatures.return_value = _mock_features(1)

    with pytest.raises(CommandError, match="Update 0: invalid geometry_wkt"):
        server.update_feature_geometry(
            "lid",
            [
                {"fid": 1, "geometry_wkt": "NOT_A_WKT"},
                {"fid": 42, "geometry_wkt": "POINT(1 1)"},
            ],
        )


def test_update_feature_geometry_empty_updates_skips_provider_query(server, layer):
    layer.isEditable.return_value = False

    result = server.update_feature_geometry("lid", [])

    assert result == {"updated": 0, "buffered": False}
    layer.getFeatures.assert_not_called()
    layer.getFeature.assert_not_called()
    layer.updateExtents.assert_not_called()
    layer.triggerRepaint.assert_not_called()


def test_fetch_existing_fids_skips_set_flags_when_req_no_geometry_unresolved(
    server, layer, features, monkeypatch
):
    monkeypatch.setattr(features, "REQ_NO_GEOMETRY", None)
    layer.getFeatures.return_value = _mock_features(5)

    existing = server._fetch_existing_fids(layer, [5, 5])

    assert existing == {5}
    request = features.QgsFeatureRequest.return_value
    request.setFilterFids.assert_called_once_with([5])
    request.setNoAttributes.assert_called_once_with()
    request.setFlags.assert_not_called()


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

    with pytest.raises(
        plugin_handlers.base.CommandError,
        match=r"Invalid project path|control characters",
    ):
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


def test_field_calculator_creates_new_field_and_batches_writes(calculator):
    server, layer = calculator
    layer.fields.return_value.indexOf.side_effect = [-1, 3]
    dp = layer.dataProvider.return_value

    result = server.field_calculator("lid", "calc_val", "1", field_type="double")

    assert result["created"] is True
    assert result["updated"] == 3
    dp.addAttributes.assert_called_once()
    layer.updateFields.assert_called_once()
    dp.changeAttributeValues.assert_called_once_with({0: {3: 0}, 1: {3: 10}, 2: {3: 20}})
    layer.startEditing.assert_not_called()


def test_field_calculator_leaves_no_orphaned_field_when_eval_raises(calculator, monkeypatch):
    server, layer = calculator
    layer.fields.return_value.indexOf.return_value = -1

    def boom(self, context):
        raise RuntimeError("boom")

    monkeypatch.setattr(EvalExpression, "evaluate", boom)

    with pytest.raises(RuntimeError, match="boom"):
        server.field_calculator("lid", "new_col", "1")

    layer.dataProvider.return_value.addAttributes.assert_not_called()
    layer.dataProvider.return_value.changeAttributeValues.assert_not_called()


def test_field_calculator_cleans_up_newly_added_field_on_write_failure(calculator, plugin_handlers):
    server, layer = calculator
    layer.fields.return_value.indexOf.side_effect = [-1, 3]
    dp = layer.dataProvider.return_value
    dp.addAttributes.return_value = True
    dp.changeAttributeValues.return_value = False
    dp.hasErrors.return_value = True
    dp.errors.return_value = ["disk full"]

    with pytest.raises(plugin_handlers.base.CommandError, match="disk full"):
        server.field_calculator("lid", "new_col", "1")

    dp.addAttributes.assert_called_once()
    dp.deleteAttributes.assert_called_once_with([3])
    assert layer.updateFields.call_count == 2


@pytest.mark.parametrize("bad_type", [None, 123, True])
def test_field_calculator_rejects_non_string_field_type(calculator, plugin_handlers, bad_type):
    server, layer = calculator
    layer.fields.return_value.indexOf.return_value = -1

    with pytest.raises(plugin_handlers.base.CommandError, match="Unknown field_type"):
        server.field_calculator("lid", "new_col", "1", field_type=bad_type)

    layer.dataProvider.return_value.addAttributes.assert_not_called()


def test_update_feature_geometry_rejects_non_string_wkt(adder, plugin_handlers):
    server, layer, _ = adder
    layer.getFeatures.return_value = _mock_features(1)

    with pytest.raises(plugin_handlers.base.CommandError, match="invalid geometry_wkt"):
        server.update_feature_geometry("lid", [{"fid": 1, "geometry_wkt": 123}])


def test_update_feature_geometry_rejects_mismatched_geometry_type(adder, plugin_handlers):
    server, layer, _ = adder
    layer.getFeatures.return_value = _mock_features(1)
    layer.geometryType.return_value = "point"

    with pytest.raises(plugin_handlers.base.CommandError, match="polygon geometry on a point"):
        server.update_feature_geometry(
            "lid", [{"fid": 1, "geometry_wkt": "POLYGON((0 0,1 0,1 1,0 0))"}]
        )

    layer.dataProvider.return_value.changeGeometryValues.assert_not_called()


def test_update_feature_geometry_returns_geometry_warnings(adder):
    server, layer, geom = adder
    layer.getFeatures.return_value = _mock_features(1)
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


def _make_mock_layer(
    layer_id, name, layer_type, *, geometry_type=0, feature_count=5, width=100, height=200
):
    layer = MagicMock(name=f"layer-{layer_id}")
    layer.id.return_value = layer_id
    layer.name.return_value = name
    layer.type.return_value = layer_type
    layer.isValid.return_value = True
    layer.geometryType.return_value = geometry_type
    layer.featureCount.return_value = feature_count
    layer.width.return_value = width
    layer.height.return_value = height
    return layer


def _make_tree_node(layer_id, visible=True, parent=None):
    node = MagicMock(name=f"node-{layer_id}")
    node.layerId.return_value = layer_id
    node.isVisible.return_value = visible
    if parent is not None:
        node.parent.return_value = parent
    return node


def test_get_layers_indexes_tree_once_and_preserves_default_schema(layers_server):
    server, layers = layers_server
    project = layers.QgsProject.instance.return_value
    root = project.layerTreeRoot.return_value

    vec1 = _make_mock_layer("v1", "Roads", layers.LAYER_VECTOR, geometry_type=1, feature_count=42)
    vec2 = _make_mock_layer(
        "v2", "AttrTable", layers.LAYER_VECTOR, geometry_type=4, feature_count=7
    )
    ras1 = _make_mock_layer("r1", "DEM", layers.LAYER_RASTER, width=512, height=256)
    project.mapLayers.return_value = {"v1": vec1, "v2": vec2, "r1": ras1}
    # v2 is a non-spatial table absent from the layer tree
    root.findLayers.return_value = [
        _make_tree_node("v1", visible=True),
        _make_tree_node("r1", visible=False),
    ]

    result = server.get_layers(limit=50, offset=0)

    assert result == {
        "layers": [
            {
                "id": "v1",
                "name": "Roads",
                "type": "vector_1",
                "visible": True,
                "geometry_type": 1,
                "feature_count": 42,
            },
            {
                "id": "v2",
                "name": "AttrTable",
                "type": "vector_4",
                "visible": False,
                "geometry_type": 4,
                "feature_count": 7,
            },
            {
                "id": "r1",
                "name": "DEM",
                "type": "raster",
                "visible": False,
                "width": 512,
                "height": 256,
            },
        ],
        "total_count": 3,
        "offset": 0,
        "limit": 50,
    }
    root.findLayers.assert_called_once_with()
    root.findLayer.assert_not_called()
    vec1.featureCount.assert_called_once_with()
    vec2.featureCount.assert_called_once_with()


def test_get_layers_ids_only_skips_tree_and_feature_counts(layers_server):
    server, layers = layers_server
    project = layers.QgsProject.instance.return_value
    root = project.layerTreeRoot.return_value

    vec_layers = {
        f"v{i}": _make_mock_layer(f"v{i}", f"Layer {i}", layers.LAYER_VECTOR, feature_count=i)
        for i in range(15)
    }
    project.mapLayers.return_value = vec_layers

    result = server.get_layers(limit=5, offset=2, ids_only=True)

    assert result == {
        "layers": [{"id": f"v{i}"} for i in range(2, 7)],
        "total_count": 15,
        "offset": 2,
        "limit": 5,
    }
    root.findLayers.assert_not_called()
    root.findLayer.assert_not_called()
    for layer in vec_layers.values():
        layer.featureCount.assert_not_called()


def test_get_layers_include_counts_false_skips_vector_feature_counts(layers_server):
    server, layers = layers_server
    project = layers.QgsProject.instance.return_value
    root = project.layerTreeRoot.return_value

    vec = _make_mock_layer("v1", "Parcels", layers.LAYER_VECTOR, geometry_type=2, feature_count=99)
    ras = _make_mock_layer("r1", "Ortho", layers.LAYER_RASTER, width=1024, height=768)
    project.mapLayers.return_value = {"v1": vec, "r1": ras}
    root.findLayers.return_value = [
        _make_tree_node("v1", visible=True),
        _make_tree_node("r1", visible=True),
    ]

    result = server.get_layers(include_counts=False)

    assert result["layers"] == [
        {
            "id": "v1",
            "name": "Parcels",
            "type": "vector_2",
            "visible": True,
            "geometry_type": 2,
        },
        {
            "id": "r1",
            "name": "Ortho",
            "type": "raster",
            "visible": True,
            "width": 1024,
            "height": 768,
        },
    ]
    vec.featureCount.assert_not_called()
    root.findLayers.assert_called_once_with()
    root.findLayer.assert_not_called()


def test_get_layers_pumps_events_and_truncates_counts_at_deadline(
    layers_server, plugin_handlers, monkeypatch
):
    server, layers = layers_server
    base = plugin_handlers.base
    project = layers.QgsProject.instance.return_value
    root = project.layerTreeRoot.return_value

    clock = [0.0]
    monkeypatch.setattr(base.time, "monotonic", lambda: clock[0])
    fake_qapp = MagicMock()
    monkeypatch.setattr(base, "QCoreApplication", fake_qapp)

    deadlines_created = []
    real_make_deadline = server._make_deadline

    def spy_make_deadline(operation, timeout=None):
        dl = (
            real_make_deadline(operation)
            if timeout is None
            else real_make_deadline(operation, timeout)
        )
        deadlines_created.append((operation, dl))
        return dl

    monkeypatch.setattr(server, "_make_deadline", spy_make_deadline)

    def make_slow_vector(layer_id, name, count, cost):
        vec = _make_mock_layer(layer_id, name, layers.LAYER_VECTOR, geometry_type=1)

        def slow_count():
            clock[0] += cost
            return count

        vec.featureCount.side_effect = slow_count
        return vec

    # Default deadline is 25.0s, pump interval is 0.05s:
    # v1 runs at t=0.0 -> advances to t=10.0
    # v2 check() at t=10.0 pumps events -> runs -> advances to t=26.0 (past 25.0s deadline)
    # v3 check() at t=26.0 hits deadline -> skips featureCount(), sets counts_truncated
    # r1 raster still includes width/height
    # v4 skips featureCount() as well
    v1 = make_slow_vector("v1", "Roads", 10, 10.0)
    v2 = make_slow_vector("v2", "Parcels", 20, 16.0)
    v3 = make_slow_vector("v3", "Buildings", 30, 10.0)
    r1 = _make_mock_layer("r1", "DEM", layers.LAYER_RASTER, width=512, height=256)
    v4 = make_slow_vector("v4", "Rivers", 40, 10.0)
    project.mapLayers.return_value = {"v1": v1, "v2": v2, "v3": v3, "r1": r1, "v4": v4}
    root.findLayers.return_value = [
        _make_tree_node("v1", visible=True),
        _make_tree_node("v2", visible=True),
        _make_tree_node("v3", visible=False),
        _make_tree_node("r1", visible=True),
        _make_tree_node("v4", visible=True),
    ]

    result = server.get_layers(limit=50, offset=0, include_counts=True)

    assert len(deadlines_created) == 1
    assert deadlines_created[0][0] == "get_layers"
    assert fake_qapp.processEvents.call_count >= 1
    assert result["counts_truncated"] is True
    assert result["total_count"] == 5
    assert result["layers"] == [
        {
            "id": "v1",
            "name": "Roads",
            "type": "vector_1",
            "visible": True,
            "geometry_type": 1,
            "feature_count": 10,
        },
        {
            "id": "v2",
            "name": "Parcels",
            "type": "vector_1",
            "visible": True,
            "geometry_type": 1,
            "feature_count": 20,
        },
        {
            "id": "v3",
            "name": "Buildings",
            "type": "vector_1",
            "visible": False,
            "geometry_type": 1,
        },
        {
            "id": "r1",
            "name": "DEM",
            "type": "raster",
            "visible": True,
            "width": 512,
            "height": 256,
        },
        {
            "id": "v4",
            "name": "Rivers",
            "type": "vector_1",
            "visible": True,
            "geometry_type": 1,
        },
    ]
    v1.featureCount.assert_called_once_with()
    v2.featureCount.assert_called_once_with()
    v3.featureCount.assert_not_called()
    v4.featureCount.assert_not_called()


def test_get_layers_within_budget_omits_counts_truncated_and_ids_only_skips_deadline(
    layers_server, monkeypatch
):
    server, layers = layers_server
    project = layers.QgsProject.instance.return_value
    root = project.layerTreeRoot.return_value

    vec = _make_mock_layer("v1", "Roads", layers.LAYER_VECTOR, geometry_type=1, feature_count=42)
    project.mapLayers.return_value = {"v1": vec}
    root.findLayers.return_value = [_make_tree_node("v1", visible=True)]

    deadlines = []
    real_make_deadline = server._make_deadline
    monkeypatch.setattr(
        server,
        "_make_deadline",
        lambda op, *a, **kw: (deadlines.append(op), real_make_deadline(op, *a, **kw))[1],
    )

    ids_result = server.get_layers(ids_only=True)
    assert ids_result == {"layers": [{"id": "v1"}], "total_count": 1, "offset": 0, "limit": 50}
    assert deadlines == []

    full_result = server.get_layers(include_counts=True)
    assert deadlines == ["get_layers"]
    assert "counts_truncated" not in full_result
    assert full_result["layers"][0]["feature_count"] == 42


def test_get_layers_include_counts_false_raises_when_deadline_expires(
    layers_server, plugin_handlers, monkeypatch
):
    server, layers = layers_server
    base = plugin_handlers.base
    project = layers.QgsProject.instance.return_value
    root = project.layerTreeRoot.return_value

    clock = [0.0]
    monkeypatch.setattr(base.time, "monotonic", lambda: clock[0])

    def slow_name():
        clock[0] += 30.0
        return "SlowLayer"

    v1 = _make_mock_layer("v1", "L1", layers.LAYER_VECTOR, geometry_type=1)
    v1.name.side_effect = slow_name
    v2 = _make_mock_layer("v2", "L2", layers.LAYER_VECTOR, geometry_type=1)
    project.mapLayers.return_value = {"v1": v1, "v2": v2}
    root.findLayers.return_value = [
        _make_tree_node("v1", visible=True),
        _make_tree_node("v2", visible=True),
    ]

    with pytest.raises(base.CommandError, match="get_layers timed out"):
        server.get_layers(include_counts=False)


@pytest.mark.asyncio
async def test_layers_resource_avoids_feature_counts_against_plugin_handler(
    layers_server, monkeypatch
):
    import json

    import qgis_mcp.server as srv

    server, layers = layers_server
    project = layers.QgsProject.instance.return_value
    root = project.layerTreeRoot.return_value

    vec_layers = {
        f"v{i}": _make_mock_layer(f"v{i}", f"Layer {i}", layers.LAYER_VECTOR, feature_count=i)
        for i in range(20)
    }
    project.mapLayers.return_value = vec_layers
    root.findLayers.return_value = [_make_tree_node(f"v{i}", visible=True) for i in range(20)]

    async def fake_send(command, params=None, **_kwargs):
        assert command == "get_layers"
        return server.get_layers(**(params or {}))

    monkeypatch.setattr(srv, "_send", fake_send)

    payload = json.loads(await srv.layers_resource())

    assert len(payload["layers"]) == 20
    assert "counts_truncated" not in payload
    for entry in payload["layers"]:
        assert "feature_count" not in entry
    for layer in vec_layers.values():
        layer.featureCount.assert_not_called()


def test_get_project_info_indexes_layer_tree_once(plugin_handlers, monkeypatch):
    base, project_mod = plugin_handlers.base, plugin_handlers.project
    monkeypatch.setattr(base, "QgsProject", MagicMock())
    monkeypatch.setattr(project_mod, "QgsProject", MagicMock())

    class Server(project_mod.ProjectHandlers, base.HandlerBase):
        iface = MagicMock()

    project = project_mod.QgsProject.instance.return_value
    project.fileName.return_value = "/tmp/test.qgz"
    project.title.return_value = "Big Project"
    project.crs.return_value.authid.return_value = "EPSG:4326"
    root = project.layerTreeRoot.return_value

    map_layers = {
        f"l{i}": _make_mock_layer(f"l{i}", f"Layer {i}", base.LAYER_VECTOR, geometry_type=0)
        for i in range(12)
    }
    project.mapLayers.return_value = map_layers
    root.findLayers.return_value = [
        _make_tree_node(f"l{i}", visible=(i % 2 == 0)) for i in range(12)
    ]

    info = Server().get_project_info()

    assert info["layer_count"] == 12
    assert len(info["layers"]) == 10
    assert info["layers_truncated"] is True
    assert info["layers"][0]["visible"] is True
    assert info["layers"][1]["visible"] is False
    root.findLayers.assert_called_once_with()
    root.findLayer.assert_not_called()


def test_set_layer_order_reports_missing_and_cross_group_layers(layers_server):
    from qgis_listener.errors import CommandError

    server, layers = layers_server
    root = layers.QgsProject.instance.return_value.layerTreeRoot.return_value
    g1, g2 = MagicMock(name="g1"), MagicMock(name="g2")
    n1 = _make_tree_node("a", parent=g1)
    n2 = _make_tree_node("b", parent=g2)
    root.findLayers.return_value = [n1, n2]

    with pytest.raises(CommandError, match="Layer not found in layer tree: missing"):
        server.set_layer_order(["a", "missing"])
    root.findLayer.assert_not_called()

    root.findLayers.reset_mock()
    with pytest.raises(CommandError, match="same group"):
        server.set_layer_order(["a", "b"])
    root.findLayers.assert_called_once_with()
    root.findLayer.assert_not_called()


def test_add_features_catches_qgs_cs_exception_without_mutating_layer(
    server, features, layer, plugin_handlers, monkeypatch
):
    layer.isEditable.return_value = False
    layer.fields.return_value = []
    layer.geometryType.return_value = features.GEOM_UNKNOWN
    layer.crs.return_value.authid.return_value = "EPSG:3857"

    src_crs = MagicMock()
    src_crs.isValid.return_value = True
    monkeypatch.setattr(plugin_handlers.base, "QgsCoordinateReferenceSystem", lambda _c: src_crs)
    monkeypatch.setattr(features, "QgsCoordinateTransform", MagicMock())

    geom = MagicMock()
    geom.isNull.return_value = False
    geom.isGeosValid.return_value = True
    geom.transform.side_effect = features.QgsCsException("out of bounds")
    monkeypatch.setattr(features, "QgsGeometry", MagicMock(**{"fromWkt.return_value": geom}))
    monkeypatch.setattr(features, "QgsWkbTypes", MagicMock(**{"hasZ.return_value": False}))

    with pytest.raises(features.CommandError, match="failed to transform geometry"):
        server.add_features("lid", [{"geometry_wkt": "POINT(0 90)"}], crs="EPSG:4326")

    layer.addFeatures.assert_not_called()
    layer.dataProvider.return_value.addFeatures.assert_not_called()


@pytest.mark.parametrize("bad_fid", [True, False, "1", 1.5, None, {"id": 1}, [1]])
def test_feature_fid_validation_rejects_non_int_and_bool(server, features, layer, bad_fid):
    CommandError = features.CommandError

    with pytest.raises(CommandError, match="fids must contain only integers"):
        server.update_features("lid", [{"fid": bad_fid, "attributes": {"a": 1}}])

    with pytest.raises(CommandError, match="fids must contain only integers"):
        server.update_feature_geometry("lid", [{"fid": bad_fid, "geometry_wkt": "POINT(0 0)"}])

    with pytest.raises(CommandError, match="fids must contain only integers"):
        server.delete_features("lid", fids=[bad_fid])

    with pytest.raises(CommandError, match="fids must contain only integers"):
        server.select_features("lid", fids=[bad_fid])

    layer.deleteFeatures.assert_not_called()
    layer.dataProvider.return_value.deleteFeatures.assert_not_called()
    layer.selectByIds.assert_not_called()


@pytest.mark.parametrize("bad_fids", ["123", 123, {"fid": 1}, True])
def test_delete_and_select_features_reject_non_list_fids(server, features, layer, bad_fids):
    CommandError = features.CommandError

    with pytest.raises(CommandError, match="fids must be a list of integers"):
        server.delete_features("lid", fids=bad_fids)

    with pytest.raises(CommandError, match="fids must be a list of integers"):
        server.select_features("lid", fids=bad_fids)

    layer.deleteFeatures.assert_not_called()
    layer.selectByIds.assert_not_called()


@pytest.mark.parametrize("bad_str", [123, None, ["text"], {"a": 1}, True])
def test_feature_handlers_reject_non_string_field_and_expression_inputs(
    server, features, layer, bad_str
):
    CommandError = features.CommandError

    with pytest.raises(CommandError, match="field_type must be a string"):
        server.add_field("lid", "col", bad_str)

    with pytest.raises(CommandError, match="field_name must be a string"):
        server.add_field("lid", bad_str, "string")

    with pytest.raises(CommandError, match="expression must be a string"):
        server.validate_expression(bad_str)

    with pytest.raises(CommandError, match="expression must be a string"):
        server.evaluate_expression(bad_str)


@pytest.mark.parametrize("bad_layers", ["lid", 123, {"a": 1}, False])
def test_virtual_layer_definition_rejects_non_list_layers(server, features, bad_layers):
    project = MagicMock()
    with pytest.raises(features.CommandError, match="layers must be a list"):
        server._virtual_layer_definition(project, "SELECT 1", bad_layers, None, None)


def test_virtual_layer_definition_allows_none_layers(server, layer, plugin_handlers):
    project = plugin_handlers.base.QgsProject.instance.return_value
    layer.name.return_value = "cities"
    project.mapLayers.return_value = {"lid": layer}
    _defn, sources = server._virtual_layer_definition(project, "SELECT 1", None, None, None)
    assert sources == ["cities"]


# --- expression AST function denylist ------------------------------------------


class _FakeFnDef:
    def __init__(self, name):
        self._name = name

    def name(self):
        return self._name


class _FakeNodeList:
    def __init__(self, items):
        self._items = list(items)

    def list(self):
        return self._items


class _FakeWhenThen:
    def __init__(self, when_node, then_node):
        self._when = when_node
        self._then = then_node

    def whenExp(self):
        return self._when

    def thenExp(self):
        return self._then


class _FakeConditionNode:
    def __init__(self, conditions, else_node=None):
        self._conditions = conditions
        self._else = else_node

    def conditions(self):
        return self._conditions

    def elseExp(self):
        return self._else


class _FakeBinaryNode:
    def __init__(self, left, right):
        self._left = left
        self._right = right

    def opLeft(self):
        return self._left

    def opRight(self):
        return self._right


class _FakeLiteralNode:
    def __init__(self, value):
        self.value = value


def _make_ast_expression_cls(fn_node_cls, fn_names, root_builder):
    """Build a QgsExpression stand-in backed by a real function table and AST."""
    fn_table = [_FakeFnDef(n) for n in fn_names]
    fn_index_map = {n.lower(): idx for idx, n in enumerate(fn_names)}

    class _FnNode(fn_node_cls):
        def __init__(self, name, args=()):
            self._idx = fn_index_map[name.lower()]
            self._args = _FakeNodeList(args)

        def fnIndex(self):
            return self._idx

        def args(self):
            return self._args

    class _AstExpr:
        evaluated = False

        def __init__(self, text):
            self.text = text
            self._root = root_builder(text, _FnNode)

        @classmethod
        def Functions(cls):
            return fn_table

        def hasParserError(self):
            return False

        def parserErrorString(self):
            return ""

        def hasEvalError(self):
            return False

        def evalErrorString(self):
            return ""

        def prepare(self, context):
            return True

        def rootNode(self):
            return self._root

        def needsGeometry(self):
            return False

        def referencedColumns(self):
            return set()

        def evaluate(self, context):
            type(self).evaluated = True
            return "LEAKED"

    return _AstExpr, _FnNode


_BLOCKED_FN_CASES = [
    ("env('QGIS_MCP_TEST_MARKER')", "env"),
    ("ENV('QGIS_MCP_TEST_MARKER')", "env"),
    ("eval(\"env('QGIS_MCP_TEST_MARKER')\")", "eval"),
    ("eval_template(\"[% env('QGIS_MCP_TEST_MARKER') %]\")", "eval_template"),
    ("file_exists('/etc/passwd')", "file_exists"),
    ("file_size('/etc/passwd')", "file_size"),
    ("is_file('/etc/passwd')", "is_file"),
    ("is_directory('/etc')", "is_directory"),
    ("file_is_readable('/etc/passwd')", "file_is_readable"),
    ("file_is_writable('/tmp')", "file_is_writable"),
]


@pytest.mark.parametrize("expr_text, fn_name", _BLOCKED_FN_CASES)
def test_check_safe_expression_blocks_dangerous_functions(
    server, plugin_handlers, expr_text, fn_name
):
    fn_node_cls = plugin_handlers.base.QgsExpressionNodeFunction
    ast_cls, _ = _make_ast_expression_cls(
        fn_node_cls,
        [fn_name],
        lambda _t, fn_node: fn_node(fn_name, [_FakeLiteralNode("arg")]),
    )

    with pytest.raises(plugin_handlers.base.CommandError, match=fn_name):
        server._check_safe_expression(ast_cls(expr_text))


def test_check_safe_expression_blocks_nested_case_and_binary_calls(server, plugin_handlers):
    fn_node_cls = plugin_handlers.base.QgsExpressionNodeFunction
    fn_names = ["concat", "ENV", "file_size"]

    # Nested function call: concat('x', ENV('VAR'))
    nested_cls, _ = _make_ast_expression_cls(
        fn_node_cls,
        fn_names,
        lambda _t, fn_node: fn_node(
            "concat", [_FakeLiteralNode("x"), fn_node("ENV", [_FakeLiteralNode("VAR")])]
        ),
    )
    with pytest.raises(plugin_handlers.base.CommandError, match="ENV"):
        server._check_safe_expression(nested_cls("concat('x', ENV('VAR'))"))

    # CASE WHEN ... THEN ENV('VAR') ELSE 'ok' END
    case_cls, _ = _make_ast_expression_cls(
        fn_node_cls,
        fn_names,
        lambda _t, fn_node: _FakeConditionNode(
            [_FakeWhenThen(_FakeLiteralNode(True), fn_node("ENV", [_FakeLiteralNode("VAR")]))],
            _FakeLiteralNode("ok"),
        ),
    )
    with pytest.raises(plugin_handlers.base.CommandError, match="ENV"):
        server._check_safe_expression(case_cls("CASE WHEN 1 THEN ENV('VAR') ELSE 'ok' END"))

    # Binary expression: 1 + file_size('/etc/passwd')
    bin_cls, _ = _make_ast_expression_cls(
        fn_node_cls,
        fn_names,
        lambda _t, fn_node: _FakeBinaryNode(
            _FakeLiteralNode(1), fn_node("file_size", [_FakeLiteralNode("/etc/passwd")])
        ),
    )
    with pytest.raises(plugin_handlers.base.CommandError, match="file_size"):
        server._check_safe_expression(bin_cls("1 + file_size('/etc/passwd')"))


@pytest.mark.parametrize(
    "fn_name",
    [
        "aggregate",
        "now",
        "area",
        "length",
        "file_name",
        "file_base_name",
        "file_suffix",
        "file_path",
    ],
)
def test_check_safe_expression_allows_benign_gis_and_path_string_functions(
    server, plugin_handlers, fn_name
):
    fn_node_cls = plugin_handlers.base.QgsExpressionNodeFunction
    ast_cls, _ = _make_ast_expression_cls(
        fn_node_cls,
        [fn_name],
        lambda _t, fn_node: fn_node(fn_name, [_FakeLiteralNode("/tmp/a.gpkg")]),
    )
    server._check_safe_expression(ast_cls(f"{fn_name}('/tmp/a.gpkg')"))


def test_check_safe_expression_rejects_unparseable_ast_and_bad_fn_index(server, plugin_handlers):
    CommandError = plugin_handlers.base.CommandError
    fn_node_cls = plugin_handlers.base.QgsExpressionNodeFunction

    # rootNode() is None -> fail closed
    null_root_cls, _ = _make_ast_expression_cls(fn_node_cls, [], lambda _t, _fn: None)
    with pytest.raises(CommandError, match="AST could not be parsed safely"):
        server._check_safe_expression(null_root_cls(""))

    # Out-of-bounds fnIndex -> fail closed
    class _BadIdxNode(fn_node_cls):
        def fnIndex(self):
            return 999

    bad_idx_cls, _ = _make_ast_expression_cls(fn_node_cls, ["now"], lambda _t, _fn: _BadIdxNode())
    with pytest.raises(CommandError, match="AST could not be validated safely"):
        server._check_safe_expression(bad_idx_cls("unknown()"))


@pytest.mark.parametrize(
    "expr_text, fn_name",
    [
        ("env('QGIS_MCP_TEST_MARKER')", "env"),
        ("eval(\"env('QGIS_MCP_TEST_MARKER')\")", "eval"),
        ("eval_template(\"[% env('QGIS_MCP_TEST_MARKER') %]\")", "eval_template"),
        ("file_exists('/etc/passwd')", "file_exists"),
    ],
)
def test_all_feature_expression_handlers_reject_blocked_functions(
    server, features, layer, plugin_handlers, monkeypatch, expr_text, fn_name
):
    CommandError = plugin_handlers.base.CommandError
    fn_node_cls = plugin_handlers.base.QgsExpressionNodeFunction
    ast_cls, _ = _make_ast_expression_cls(
        fn_node_cls,
        [fn_name],
        lambda _t, fn_node: fn_node(fn_name, [_FakeLiteralNode("x")]),
    )
    monkeypatch.setattr(plugin_handlers.base, "QgsExpression", ast_cls)
    monkeypatch.setattr(features, "QgsExpression", ast_cls)
    layer.isEditable.return_value = False

    with pytest.raises(CommandError, match=fn_name):
        server.evaluate_expression(expr_text)
    assert ast_cls.evaluated is False

    with pytest.raises(CommandError, match=fn_name):
        server.validate_expression(expr_text)

    with pytest.raises(CommandError, match=fn_name):
        server.field_calculator("lid", "out", expr_text)

    with pytest.raises(CommandError, match=fn_name):
        server.get_layer_features("lid", expression=expr_text)

    with pytest.raises(CommandError, match=fn_name):
        server.select_features("lid", expression=expr_text)

    with pytest.raises(CommandError, match=fn_name):
        server.delete_features("lid", expression=expr_text)
