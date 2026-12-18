"""Tests for input validation models in validation.py.

Verifies that invalid inputs are rejected with clear error messages
before they reach the plugin.
"""

import pytest
from pydantic import ValidationError

from qgis_mcp.helpers import ToolError
from qgis_mcp.validation import (
    BatchCommandItem,
    CanvasScaleParams,
    CoordinateBbox,
    CoordinatePoint,
    FeatureQueryParams,
    FieldCalculatorParams,
    LayerPaginationParams,
    LayerStyleParams,
    LayoutExportParams,
    MemoryLayerParams,
    MessageLogParams,
    PostgreSQLConnectionParams,
    ProcessingParams,
    RenderMapParams,
    Screenshot3DParams,
    SettingKeyParams,
    TransformCoordinatesParams,
    UndoRedoParams,
    validate_params,
)


class TestFeatureQueryParams:
    """Tests for get_layer_features parameter validation."""

    def test_default_values(self):
        """Default limit=10, offset=0 should be valid."""
        params = FeatureQueryParams()
        assert params.limit == 10
        assert params.offset == 0

    def test_valid_range(self):
        """Values within range should be accepted."""
        params = FeatureQueryParams(limit=50, offset=100)
        assert params.limit == 50
        assert params.offset == 100

    def test_limit_zero_rejected(self):
        """limit=0 should be rejected."""
        with pytest.raises(ValidationError) as exc_info:
            FeatureQueryParams(limit=0)
        assert (
            "greater than or equal to 1" in str(exc_info.value).lower()
            or "ge=1" in str(exc_info.value).lower()
            or "greater than" in str(exc_info.value).lower()
        )

    def test_limit_negative_rejected(self):
        """Negative limit should be rejected."""
        with pytest.raises(ValidationError):
            FeatureQueryParams(limit=-1)

    def test_limit_too_high_rejected(self):
        """limit > 50 should be rejected."""
        with pytest.raises(ValidationError) as exc_info:
            FeatureQueryParams(limit=51)
        assert "50" in str(exc_info.value)

    def test_limit_way_too_high_rejected(self):
        """limit=200 should be rejected with clear message."""
        with pytest.raises(ValidationError) as exc_info:
            FeatureQueryParams(limit=200)
        error_str = str(exc_info.value)
        assert "50" in error_str

    def test_offset_negative_rejected(self):
        """Negative offset should be rejected."""
        with pytest.raises(ValidationError):
            FeatureQueryParams(offset=-1)


class TestProcessingParams:
    """Tests for execute_processing parameter validation."""

    def test_no_timeout_is_valid(self):
        """None timeout should be accepted."""
        params = ProcessingParams()
        assert params.timeout is None

    def test_valid_timeout(self):
        """Timeout within range should be accepted."""
        params = ProcessingParams(timeout=55)
        assert params.timeout == 55

    def test_timeout_zero_rejected(self):
        """timeout=0 should be rejected."""
        with pytest.raises(ValidationError):
            ProcessingParams(timeout=0)

    def test_timeout_negative_rejected(self):
        """Negative timeout should be rejected."""
        with pytest.raises(ValidationError):
            ProcessingParams(timeout=-10)

    def test_timeout_too_high_rejected(self):
        """timeout > 600 should be rejected."""
        with pytest.raises(ValidationError) as exc_info:
            ProcessingParams(timeout=601)
        assert "600" in str(exc_info.value)

    def test_timeout_way_too_high_rejected(self):
        """timeout=3600 should be rejected."""
        with pytest.raises(ValidationError):
            ProcessingParams(timeout=3600)


class TestCoordinatePoint:
    """Tests for coordinate point validation."""

    def test_valid_point(self):
        """Valid coordinates should be accepted."""
        point = CoordinatePoint(x=10.5, y=48.2)
        assert point.x == 10.5
        assert point.y == 48.2

    def test_negative_coordinates(self):
        """Negative coordinates (south/west) should be accepted."""
        point = CoordinatePoint(x=-74.0, y=-33.5)
        assert point.x == -74.0
        assert point.y == -33.5

    def test_missing_x_rejected(self):
        """Missing x should be rejected."""
        with pytest.raises(ValidationError):
            CoordinatePoint(y=48.2)

    def test_missing_y_rejected(self):
        """Missing y should be rejected."""
        with pytest.raises(ValidationError):
            CoordinatePoint(x=10.5)


class TestCoordinateBbox:
    """Tests for bounding box validation."""

    def test_valid_bbox(self):
        """Valid bbox should be accepted."""
        bbox = CoordinateBbox(xmin=0, ymin=0, xmax=10, ymax=10)
        assert bbox.xmin == 0
        assert bbox.xmax == 10

    def test_antimeridian_bbox(self):
        """xmin > xmax (antimeridian crossing) should be allowed."""
        bbox = CoordinateBbox(xmin=170, ymin=-10, xmax=-170, ymax=10)
        assert bbox.xmin == 170
        assert bbox.xmax == -170


class TestTransformCoordinatesParams:
    """Tests for transform_coordinates parameter validation."""

    def test_valid_point_transform(self):
        """Valid point transform should be accepted."""
        params = TransformCoordinatesParams(
            source_crs="EPSG:4326",
            target_crs="EPSG:3857",
            point={"x": 10.5, "y": 48.2},
        )
        assert params.source_crs == "EPSG:4326"

    def test_valid_points_transform(self):
        """Valid points list should be accepted."""
        params = TransformCoordinatesParams(
            source_crs="EPSG:4326",
            target_crs="EPSG:3857",
            points=[{"x": 10.5, "y": 48.2}, {"x": 11.0, "y": 49.0}],
        )
        assert len(params.points) == 2

    def test_valid_bbox_transform(self):
        """Valid bbox should be accepted."""
        params = TransformCoordinatesParams(
            source_crs="EPSG:4326",
            target_crs="EPSG:3857",
            bbox={"xmin": 0, "ymin": 0, "xmax": 10, "ymax": 10},
        )
        assert params.bbox.xmin == 0

    def test_empty_source_crs_rejected(self):
        """Empty source_crs should be rejected."""
        with pytest.raises(ValidationError):
            TransformCoordinatesParams(
                source_crs="", target_crs="EPSG:3857", point={"x": 0, "y": 0}
            )

    def test_empty_target_crs_rejected(self):
        """Empty target_crs should be rejected."""
        with pytest.raises(ValidationError):
            TransformCoordinatesParams(
                source_crs="EPSG:4326", target_crs="", point={"x": 0, "y": 0}
            )

    def test_whitespace_only_crs_rejected(self):
        """Whitespace-only CRS should be rejected."""
        with pytest.raises(ValidationError):
            TransformCoordinatesParams(
                source_crs="   ", target_crs="EPSG:3857", point={"x": 0, "y": 0}
            )

    def test_empty_points_list_rejected(self):
        """Empty points list should be rejected."""
        with pytest.raises(ValidationError) as exc_info:
            TransformCoordinatesParams(source_crs="EPSG:4326", target_crs="EPSG:3857", points=[])
        assert "empty" in str(exc_info.value).lower()

    def test_crs_stripped(self):
        """CRS with whitespace should be stripped."""
        params = TransformCoordinatesParams(
            source_crs="  EPSG:4326  ",
            target_crs="EPSG:3857",
            point={"x": 0, "y": 0},
        )
        assert params.source_crs == "EPSG:4326"


class TestRenderMapParams:
    """Tests for render_map parameter validation."""

    def test_default_dimensions(self):
        """Default width=800, height=600 should be valid."""
        params = RenderMapParams()
        assert params.width == 800
        assert params.height == 600

    def test_valid_dimensions(self):
        """Valid dimensions should be accepted."""
        params = RenderMapParams(width=1920, height=1080)
        assert params.width == 1920

    def test_zero_width_rejected(self):
        """width=0 should be rejected."""
        with pytest.raises(ValidationError):
            RenderMapParams(width=0)

    def test_too_large_dimension_rejected(self):
        """Dimensions > 10000 should be rejected."""
        with pytest.raises(ValidationError):
            RenderMapParams(width=10001)


class TestCanvasScaleParams:
    """Tests for set_canvas_scale parameter validation."""

    def test_valid_scale(self):
        """Valid scale should be accepted."""
        params = CanvasScaleParams(scale=10000)
        assert params.scale == 10000

    def test_zero_scale_rejected(self):
        """scale=0 should be rejected."""
        with pytest.raises(ValidationError):
            CanvasScaleParams(scale=0)

    def test_negative_scale_rejected(self):
        """Negative scale should be rejected."""
        with pytest.raises(ValidationError):
            CanvasScaleParams(scale=-100)

    def test_too_large_scale_rejected(self):
        """Scale > 100,000,000 should be rejected."""
        with pytest.raises(ValidationError):
            CanvasScaleParams(scale=100000001)


class TestPostgreSQLConnectionParams:
    """Tests for create_postgresql_connection parameter validation."""

    def test_valid_connection(self):
        """Valid connection params should be accepted."""
        params = PostgreSQLConnectionParams(name="mydb")
        assert params.name == "mydb"

    def test_valid_port(self):
        """Valid port should be accepted."""
        params = PostgreSQLConnectionParams(name="mydb", port=5432)
        assert params.port == 5432

    def test_port_zero_rejected(self):
        """port=0 should be rejected."""
        with pytest.raises(ValidationError):
            PostgreSQLConnectionParams(name="mydb", port=0)

    def test_port_too_high_rejected(self):
        """port > 65535 should be rejected."""
        with pytest.raises(ValidationError):
            PostgreSQLConnectionParams(name="mydb", port=65536)

    def test_invalid_ssl_mode_rejected(self):
        """Invalid ssl_mode should be rejected."""
        with pytest.raises(ValidationError) as exc_info:
            PostgreSQLConnectionParams(name="mydb", ssl_mode="invalid")
        assert "ssl_mode" in str(exc_info.value).lower()

    def test_valid_ssl_modes(self):
        """All valid ssl_modes should be accepted."""
        for mode in ("prefer", "disable", "allow", "require", "verify-ca", "verify-full"):
            params = PostgreSQLConnectionParams(name="mydb", ssl_mode=mode)
            assert params.ssl_mode == mode

    def test_empty_name_rejected(self):
        """Empty name should be rejected."""
        with pytest.raises(ValidationError):
            PostgreSQLConnectionParams(name="")

    def test_whitespace_name_stripped(self):
        """Whitespace-only name should be rejected after strip."""
        with pytest.raises(ValidationError):
            PostgreSQLConnectionParams(name="   ")


class TestMemoryLayerParams:
    """Tests for create_memory_layer parameter validation."""

    def test_valid_layer(self):
        """Valid layer params should be accepted."""
        params = MemoryLayerParams(name="test_layer")
        assert params.name == "test_layer"
        assert params.geometry_type == "POINT"

    def test_empty_name_rejected(self):
        """Empty name should be rejected."""
        with pytest.raises(ValidationError):
            MemoryLayerParams(name="")

    def test_name_stripped(self):
        """Name with whitespace should be stripped."""
        params = MemoryLayerParams(name="  my_layer  ")
        assert params.name == "my_layer"


class TestFieldCalculatorParams:
    """Tests for field_calculator parameter validation."""

    def test_valid_params(self):
        """Valid params should be accepted."""
        params = FieldCalculatorParams(layer_id="layer_1", expression='"field" * 2')
        assert params.layer_id == "layer_1"
        assert params.field_type == "double"

    def test_invalid_field_type_rejected(self):
        """Invalid field_type should be rejected."""
        with pytest.raises(ValidationError) as exc_info:
            FieldCalculatorParams(layer_id="layer_1", expression="1", field_type="invalid")
        assert "field_type" in str(exc_info.value).lower()

    def test_valid_field_types(self):
        """All valid field_types should be accepted."""
        for ftype in ("double", "int", "string", "date", "datetime", "time"):
            params = FieldCalculatorParams(layer_id="layer_1", expression="1", field_type=ftype)
            assert params.field_type == ftype

    def test_empty_expression_rejected(self):
        """Empty expression should be rejected."""
        with pytest.raises(ValidationError):
            FieldCalculatorParams(layer_id="layer_1", expression="")

    def test_whitespace_expression_rejected(self):
        """Whitespace-only expression should be rejected."""
        with pytest.raises(ValidationError):
            FieldCalculatorParams(layer_id="layer_1", expression="   ")

    def test_expression_stripped(self):
        """Expression with whitespace should be stripped."""
        params = FieldCalculatorParams(layer_id="layer_1", expression='  "field" * 2  ')
        assert params.expression == '"field" * 2'

    def test_empty_layer_id_rejected(self):
        """Empty layer_id should be rejected."""
        with pytest.raises(ValidationError):
            FieldCalculatorParams(layer_id="", expression="1")


class TestExtendedValidationModels:
    """Tests for validate_params helper and extended domain models."""

    def test_validate_params_converts_validation_error_to_tool_error(self):
        validated = validate_params(FeatureQueryParams, limit=25, offset=5)
        assert validated.limit == 25
        with pytest.raises(ToolError, match="less than or equal to 50"):
            validate_params(FeatureQueryParams, limit=99)

    def test_layer_pagination_params(self):
        assert LayerPaginationParams().limit == 50
        with pytest.raises(ValidationError):
            LayerPaginationParams(limit=0)
        with pytest.raises(ValidationError):
            LayerPaginationParams(offset=-1)

    def test_layer_style_params(self):
        params = LayerStyleParams(opacity=0.5, classes=7, color="#ff0000", size=4.5)
        assert params.opacity == 0.5
        assert params.classes == 7
        assert params.color == "#ff0000"
        assert params.size == 4.5
        with pytest.raises(ValidationError):
            LayerStyleParams(opacity=1.5)
        with pytest.raises(ValidationError):
            LayerStyleParams(classes=0)
        with pytest.raises(ValidationError):
            LayerStyleParams(color="   ")
        with pytest.raises(ValidationError):
            LayerStyleParams(size=0)

    def test_layout_export_params(self):
        params = LayoutExportParams(layout_name="Map1", path="/tmp/out.pdf", dpi=300)
        assert params.dpi == 300
        with pytest.raises(ValidationError):
            LayoutExportParams(layout_name="", path="/tmp/out.pdf")
        with pytest.raises(ValidationError):
            LayoutExportParams(layout_name="Map1", path="/tmp/out.pdf", dpi=5)

    def test_screenshot_3d_params(self):
        params = Screenshot3DParams(view_index=0, dpi=150)
        assert params.dpi == 150
        with pytest.raises(ValidationError):
            Screenshot3DParams(view_index=-1)
        with pytest.raises(ValidationError):
            Screenshot3DParams(dpi=900)

    def test_undo_redo_params(self):
        assert UndoRedoParams(layer_id="lyr").steps == 1
        with pytest.raises(ValidationError):
            UndoRedoParams(layer_id="lyr", steps=0)

    def test_message_log_params(self):
        assert MessageLogParams().limit == 100
        with pytest.raises(ValidationError):
            MessageLogParams(limit=0)

    def test_batch_command_item(self):
        item = BatchCommandItem(type="ping", params={})
        assert item.type == "ping"
        with pytest.raises(ValidationError):
            BatchCommandItem(type="")

    def test_layout_grid_and_item_params(self):
        from qgis_mcp.validation import (
            LayoutGridParams,
            RemoveLayoutItemParams,
            UpdateLayoutItemParams,
        )

        grid = LayoutGridParams(layout_name="Map1", interval_x=2.0, interval_y=2.0)
        assert grid.interval_x == 2.0
        with pytest.raises(ValidationError):
            LayoutGridParams(layout_name="Map1", interval_x=0)

        upd = UpdateLayoutItemParams(layout_name="Map1", item_id="abc", x=10, width=50)
        assert upd.width == 50
        with pytest.raises(ValidationError):
            UpdateLayoutItemParams(layout_name="Map1", item_id="abc", width=-5)

        rem = RemoveLayoutItemParams(layout_name="Map1", item_id="abc")
        assert rem.item_id == "abc"
        with pytest.raises(ValidationError):
            RemoveLayoutItemParams(layout_name="Map1", item_id="")

    def test_screenshot_3d_camera_params(self):
        p = Screenshot3DParams(view_index=0, dpi=150, pitch=45.0, distance=500.0, heading=180.0)
        assert p.pitch == 45.0
        assert p.distance == 500.0
        assert p.heading == 180.0
        with pytest.raises(ValidationError):
            Screenshot3DParams(distance=-1)
        with pytest.raises(ValidationError):
            Screenshot3DParams(pitch=95.0)
        with pytest.raises(ValidationError):
            Screenshot3DParams(heading=400.0)

    def test_local_layer_provider_params(self):
        from qgis_mcp.validation import AddRasterLayerParams, AddVectorLayerParams

        assert AddVectorLayerParams().provider == "ogr"
        assert AddVectorLayerParams(provider="OGR").provider == "ogr"
        assert AddVectorLayerParams(provider="DelimitedText").provider == "delimitedtext"
        assert AddVectorLayerParams(provider="spatialite").provider == "spatialite"
        assert AddRasterLayerParams().provider == "gdal"
        assert AddRasterLayerParams(provider="GDAL").provider == "gdal"

        for bad in ("WFS", "wfs", "postgres", "wms", "arcgismapserver", "vectortile", ""):
            with pytest.raises(ValidationError):
                AddVectorLayerParams(provider=bad)
        for bad in ("wms", "WMS", "wcs", "ogr", "arcgismapserver", "vectortile", ""):
            with pytest.raises(ValidationError):
                AddRasterLayerParams(provider=bad)

        with pytest.raises(ToolError, match="add_web_layer"):
            validate_params(AddRasterLayerParams, provider="wms")
        with pytest.raises(ToolError, match="add_layer_from_connection"):
            validate_params(AddVectorLayerParams, provider="postgres")


class TestSettingKeyParams:
    """Tests for sensitive QgsSettings key validation."""

    @pytest.mark.parametrize(
        "key",
        [
            "qgis/sketching/sketching_enabled",
            "locale/userLocale",
            "layout/author_name",
            "qgis/digitizing/default_snap_mode",
        ],
    )
    def test_benign_keys_accepted(self, key):
        params = SettingKeyParams(key=key)
        assert params.key == key

    @pytest.mark.parametrize(
        "key",
        [
            "PostgreSQL/connections/example_conn/password",
            "PostgreSQL/connections/example_conn/username",
            "PostgreSQL//connections/demo/Password",
            r"PostgreSQL\connections\demo\password",
            "qgis/connections-wms/demo/password",
            "qgis/connections-wms/demo/username",
            "proxy/proxyPassword",
            "/proxy/proxyPassword",
            "proxy/proxyUser",
            "proxy/user",
            "auth/masterpassword",
            "qgis/auth/db",
            "my_plugin/authcfg",
            "my_plugin/api_key",
            "my_plugin/apiKey",
            "my_plugin/token",
            "my_plugin/secret",
            "my_plugin/pwd",
            "my_plugin/passwd",
            "my_plugin/credential",
            "",
            "   ",
            "///",
            "qgis/bad\x00key",
        ],
    )
    def test_sensitive_or_empty_keys_rejected(self, key):
        with pytest.raises(ValidationError):
            SettingKeyParams(key=key)
        with pytest.raises(ToolError):
            validate_params(SettingKeyParams, key=key)

    def test_batch_command_item_rejects_sensitive_setting_key(self):
        with pytest.raises(ValidationError):
            BatchCommandItem(
                type="get_setting",
                params={"key": "proxy/proxyPassword"},
            )
        ok = BatchCommandItem(
            type="get_setting",
            params={"key": "qgis/sketching/sketching_enabled"},
        )
        assert ok.type == "get_setting"


class TestFiniteFloatAndRangeValidation:
    """Tests for finite float rejection, bbox ordering, and practical bounds."""

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), "nan", "inf"])
    def test_all_float_models_reject_non_finite_values(self, bad):
        from qgis_mcp.validation import (
            CanvasExtentParams,
            LayoutGridParams,
            UpdateLayoutItemParams,
        )

        with pytest.raises(ValidationError):
            CoordinatePoint(x=bad, y=0.0)
        with pytest.raises(ValidationError):
            CoordinatePoint(x=0.0, y=bad)
        with pytest.raises(ValidationError):
            CoordinateBbox(xmin=bad, ymin=0.0, xmax=1.0, ymax=1.0)
        with pytest.raises(ValidationError):
            CanvasExtentParams(xmin=0.0, ymin=bad, xmax=1.0, ymax=1.0)
        with pytest.raises(ValidationError):
            CanvasScaleParams(scale=bad)
        with pytest.raises(ValidationError):
            CanvasScaleParams(rotation=bad)
        with pytest.raises(ValidationError):
            LayerStyleParams(opacity=bad)
        with pytest.raises(ValidationError):
            LayerStyleParams(size=bad)
        with pytest.raises(ValidationError):
            Screenshot3DParams(pitch=bad)
        with pytest.raises(ValidationError):
            Screenshot3DParams(distance=bad)
        with pytest.raises(ValidationError):
            Screenshot3DParams(heading=bad)
        with pytest.raises(ValidationError):
            LayoutGridParams(layout_name="Map1", interval_x=bad)
        with pytest.raises(ValidationError):
            LayoutGridParams(layout_name="Map1", interval_y=bad)
        with pytest.raises(ValidationError):
            UpdateLayoutItemParams(layout_name="Map1", item_id="i1", x=bad)
        with pytest.raises(ValidationError):
            UpdateLayoutItemParams(layout_name="Map1", item_id="i1", y=bad)
        with pytest.raises(ValidationError):
            UpdateLayoutItemParams(layout_name="Map1", item_id="i1", width=bad)
        with pytest.raises(ValidationError):
            UpdateLayoutItemParams(layout_name="Map1", item_id="i1", height=bad)

    def test_bbox_and_canvas_extent_reject_inverted_y_but_allow_antimeridian_and_large_coords(self):
        from qgis_mcp.validation import CanvasExtentParams

        with pytest.raises(ValidationError, match="ymin"):
            CoordinateBbox(xmin=0, ymin=10, xmax=10, ymax=5)
        with pytest.raises(ValidationError, match="ymin"):
            CanvasExtentParams(xmin=0, ymin=10, xmax=10, ymax=5)

        antimeridian = CoordinateBbox(xmin=170, ymin=-10, xmax=-170, ymax=10)
        assert antimeridian.xmin > antimeridian.xmax

        canvas_antimeridian = CanvasExtentParams(xmin=170, ymin=-10, xmax=-170, ymax=10)
        assert canvas_antimeridian.xmin > canvas_antimeridian.xmax

        projected = CoordinateBbox(
            xmin=-20037508.34, ymin=-20037508.34, xmax=20037508.34, ymax=20037508.34
        )
        assert projected.xmax == pytest.approx(20037508.34)

    def test_layout_grid_rejects_near_zero_and_extreme_intervals(self):
        from qgis_mcp.validation import LayoutGridParams

        assert (
            LayoutGridParams(layout_name="Map1", interval_x=1e-6, interval_y=1e6).interval_x == 1e-6
        )
        for bad in (1e-12, 1e-9, 0.0, -1.0, 1e12):
            with pytest.raises(ValidationError):
                LayoutGridParams(layout_name="Map1", interval_x=bad)
            with pytest.raises(ValidationError):
                LayoutGridParams(layout_name="Map1", interval_y=bad)

    def test_3d_distance_and_layout_item_dimensions_enforce_practical_bounds(self):
        from qgis_mcp.validation import UpdateLayoutItemParams

        assert Screenshot3DParams(distance=0.01).distance == 0.01
        assert Screenshot3DParams(distance=1e8).distance == 1e8
        for bad_dist in (0.0, 1e-6, 1e9):
            with pytest.raises(ValidationError):
                Screenshot3DParams(distance=bad_dist)

        for bad_pos in (-200000.0, 200000.0):
            with pytest.raises(ValidationError):
                UpdateLayoutItemParams(layout_name="Map1", item_id="i1", x=bad_pos)
            with pytest.raises(ValidationError):
                UpdateLayoutItemParams(layout_name="Map1", item_id="i1", y=bad_pos)
        for bad_dim in (0.0, 0.01, 200000.0):
            with pytest.raises(ValidationError):
                UpdateLayoutItemParams(layout_name="Map1", item_id="i1", width=bad_dim)
            with pytest.raises(ValidationError):
                UpdateLayoutItemParams(layout_name="Map1", item_id="i1", height=bad_dim)


class TestValidateBatchCommands:
    """Tests for shared validate_batch_commands helper and COMMAND_PARAM_MODELS."""

    def test_rejects_non_list(self):
        from qgis_mcp.validation import validate_batch_commands

        for bad in ("ping", {"type": "ping"}, 123, None):
            with pytest.raises(ToolError, match="must be a list"):
                validate_batch_commands(bad)

    def test_rejects_oversized_batch(self):
        from qgis_mcp.protocol import MAX_BATCH_COMMANDS
        from qgis_mcp.validation import validate_batch_commands

        oversized = [{"type": "ping"} for _ in range(MAX_BATCH_COMMANDS + 1)]
        with pytest.raises(ToolError, match=f"maximum of {MAX_BATCH_COMMANDS}"):
            validate_batch_commands(oversized)

        exact = [{"type": "ping"} for _ in range(MAX_BATCH_COMMANDS)]
        assert len(validate_batch_commands(exact)) == MAX_BATCH_COMMANDS

    def test_rejects_unhashable_type_and_reserved_keys_without_type_error(self):
        from qgis_mcp.validation import validate_batch_commands

        for bad_cmd in (
            {"type": ["ping"], "params": {}},
            {"type": {"nested": "dict"}, "params": {}},
            {"type": 123, "params": {}},
            {"type": "ping", "model_cls": "override"},
            {"type": "ping", "self": "override"},
        ):
            with pytest.raises(ToolError):
                validate_batch_commands([bad_cmd])

    def test_validates_per_tool_pydantic_models(self):
        from qgis_mcp.validation import COMMAND_PARAM_MODELS, validate_batch_commands

        assert {
            "render_map",
            "export_layout",
            "get_layer_features",
            "execute_processing",
        } <= set(COMMAND_PARAM_MODELS)

        # Out-of-range render_map width
        with pytest.raises(ToolError, match="render_map"):
            validate_batch_commands([{"type": "render_map", "params": {"width": 99999}}])

        # Out-of-range export_layout dpi
        with pytest.raises(ToolError, match="export_layout"):
            validate_batch_commands(
                [
                    {
                        "type": "export_layout",
                        "params": {"layout_name": "Map1", "path": "/tmp/a.pdf", "dpi": 5},
                    }
                ]
            )

        # Out-of-range get_layer_features limit
        with pytest.raises(ToolError, match="get_layer_features"):
            validate_batch_commands(
                [{"type": "get_layer_features", "params": {"layer_id": "L1", "limit": 200}}]
            )

        # Out-of-range execute_processing timeout
        with pytest.raises(ToolError, match="execute_processing"):
            validate_batch_commands(
                [
                    {
                        "type": "execute_processing",
                        "params": {"algorithm": "native:buffer", "parameters": {}, "timeout": 0},
                    }
                ]
            )

        # set_canvas_scale rejects scale=0 but allows rotation-only
        with pytest.raises(ToolError, match="set_canvas_scale"):
            validate_batch_commands([{"type": "set_canvas_scale", "params": {"scale": 0}}])
        assert validate_batch_commands([{"type": "set_canvas_scale", "params": {"rotation": 45}}])

        # Valid batched calls pass
        valid = [
            {"type": "render_map", "params": {"width": 800, "height": 600, "path": "/tmp/m.png"}},
            {
                "type": "export_layout",
                "params": {"layout_name": "Map1", "path": "/tmp/m.pdf", "dpi": 150},
            },
            {"type": "get_layer_features", "params": {"layer_id": "L1", "limit": 25}},
        ]
        assert validate_batch_commands(valid) == valid

    @pytest.mark.parametrize(
        "params",
        [
            {"rotation": float("nan")},
            {"rotation": float("inf")},
            {"rotation": float("-inf")},
            {"rotation": "nan"},
            {"rotation": "inf"},
            {"rotation": "not-a-float"},
            {"scale": None, "rotation": float("nan")},
            {"scale": None, "rotation": float("inf")},
            {"scale": None, "rotation": "not-a-float"},
        ],
    )
    def test_set_canvas_scale_batch_rejects_invalid_rotation_without_scale(self, params):
        from qgis_mcp.validation import validate_batch_commands

        with pytest.raises(ToolError, match="set_canvas_scale"):
            validate_batch_commands([{"type": "set_canvas_scale", "params": params}])

    @pytest.mark.parametrize(
        "params",
        [
            {"rotation": 45.0},
            {"scale": None, "rotation": 45.0},
            {"scale": None},
            {},
        ],
    )
    def test_set_canvas_scale_batch_accepts_valid_rotation_null_scale_and_empty_params(
        self, params
    ):
        from qgis_mcp.validation import validate_batch_commands

        batch = [{"type": "set_canvas_scale", "params": params}]
        assert validate_batch_commands(batch) == batch


class TestLocalLayerPathValidation:
    """Tests for local layer path validation in AddVectorLayerParams, AddRasterLayerParams, and batch."""

    @pytest.mark.parametrize(
        "good_path",
        [
            "/tmp/roads.gpkg",
            "/data/roads.gpkg|layername=streets",
            r"C:\data\roads.gpkg",
            "/data/mosaic.vrt",
            "file:///tmp/points.csv?delimiter=,&xField=x&yField=y",
            "Point?crs=epsg:4326&field=id:integer",
        ],
    )
    def test_valid_local_paths_accepted(self, good_path):
        from qgis_mcp.validation import AddRasterLayerParams, AddVectorLayerParams

        assert AddVectorLayerParams(path=good_path).path == good_path
        assert AddRasterLayerParams(path=good_path).path == good_path
        assert BatchCommandItem(type="add_vector_layer", params={"path": good_path}).type == (
            "add_vector_layer"
        )
        assert BatchCommandItem(type="add_raster_layer", params={"path": good_path}).type == (
            "add_raster_layer"
        )

    @pytest.mark.parametrize(
        "bad_path",
        [
            "",
            "   ",
            "/tmp/bad\x00.gpkg",
            "/tmp/bad\n.gpkg",
            "/tmp/bad\r.gpkg",
            "<GDAL_WMS><Service name='WMS'><ServerUrl>http&#58;//192.0.2.1/probe</ServerUrl></Service></GDAL_WMS>",
            "  <VRTDataset rasterXSize='1' rasterYSize='1'></VRTDataset>",
            "<OGRVRTDataSource><OGRVRTLayer name='p'><SrcDataSource>&#47;vsicurl&#47;http&#58;//192.0.2.1/probe.geojson</SrcDataSource></OGRVRTLayer></OGRVRTDataSource>",
            "&lt;GDAL_WMS&gt;&lt;/GDAL_WMS&gt;",
            "%3CGDAL_WMS%3E%3C/GDAL_WMS%3E",
            r"\\192.0.2.1\share\probe.gpkg",
            "//192.0.2.1/share/probe.gpkg",
            "&#47;&#47;192.0.2.1/share/probe.gpkg",
        ],
    )
    def test_inline_xml_unc_and_invalid_paths_rejected(self, bad_path):
        from qgis_mcp.validation import AddRasterLayerParams, AddVectorLayerParams

        with pytest.raises(ValidationError):
            AddVectorLayerParams(path=bad_path)
        with pytest.raises(ValidationError):
            AddRasterLayerParams(path=bad_path)
        with pytest.raises(ToolError):
            validate_params(AddVectorLayerParams, path=bad_path)
        with pytest.raises(ToolError):
            validate_params(AddRasterLayerParams, path=bad_path)
        with pytest.raises(ValidationError):
            BatchCommandItem(type="add_vector_layer", params={"path": bad_path})
        with pytest.raises(ValidationError):
            BatchCommandItem(type="add_raster_layer", params={"path": bad_path})

    def test_batch_command_item_validates_layer_provider_and_non_string_path(self):
        with pytest.raises(ValidationError):
            BatchCommandItem(
                type="add_vector_layer",
                params={"path": "/tmp/a.gpkg", "provider": "WFS"},
            )
        with pytest.raises(ValidationError):
            BatchCommandItem(
                type="add_raster_layer",
                params={"path": "/tmp/a.tif", "provider": "wms"},
            )
        with pytest.raises(ValidationError):
            BatchCommandItem(
                type="add_vector_layer",
                params={"path": None},
            )


class TestLocalOutputPathValidation:
    """Tests for local output-path validation across models, batch, granular, and compound tools."""

    _BAD_OUTPUT_PATHS = (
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
    )

    @pytest.mark.parametrize(
        "good_path",
        [
            "/tmp/map.pdf",
            r"C:\exports\map.pdf",
            "D:/exports/out.tif",
            "relative/out.gpkg",
        ],
    )
    def test_valid_local_output_paths_accepted(self, good_path):
        from qgis_mcp.validation import (
            ExportAtlasParams,
            RasterCalculatorParams,
            SpatialJoinParams,
            ZonalStatisticsParams,
            validate_batch_commands,
        )

        assert ExportAtlasParams(layout_name="Atlas", output_path=good_path).output_path == (
            good_path
        )
        assert RenderMapParams(width=64, height=64, path=good_path).path == good_path
        assert (
            RasterCalculatorParams(expression='"dem@1" * 1', output_path=good_path).output_path
            == good_path
        )
        assert (
            ZonalStatisticsParams(
                polygon_layer="poly_1", raster_layer="rast_1", output_path=good_path
            ).output_path
            == good_path
        )
        assert (
            SpatialJoinParams(
                target_layer="t_1", join_layer="j_1", output_path=good_path
            ).output_path
            == good_path
        )
        batch = [
            {"type": "export_atlas", "params": {"layout_name": "Atlas", "output_path": good_path}},
            {"type": "render_map_base64", "params": {"width": 64, "height": 64, "path": good_path}},
            {
                "type": "raster_calculator",
                "params": {"expression": '"dem@1" * 1', "output_path": good_path},
            },
            {
                "type": "zonal_statistics",
                "params": {
                    "polygon_layer": "poly_1",
                    "raster_layer": "rast_1",
                    "output_path": good_path,
                },
            },
            {
                "type": "spatial_join",
                "params": {"target_layer": "t_1", "join_layer": "j_1", "output_path": good_path},
            },
        ]
        assert validate_batch_commands(batch) == batch

    def test_optional_none_output_paths_preserved(self):
        from qgis_mcp.validation import (
            SpatialJoinParams,
            ZonalStatisticsParams,
            validate_batch_commands,
        )

        assert RenderMapParams(width=64, height=64).path is None
        assert ZonalStatisticsParams(polygon_layer="p", raster_layer="r").output_path is None
        assert SpatialJoinParams(target_layer="t", join_layer="j").output_path is None
        batch = [
            {"type": "render_map_base64", "params": {"width": 64, "height": 64}},
            {"type": "zonal_statistics", "params": {"polygon_layer": "p", "raster_layer": "r"}},
            {"type": "spatial_join", "params": {"target_layer": "t", "join_layer": "j"}},
        ]
        assert validate_batch_commands(batch) == batch

    @pytest.mark.parametrize("bad_path", _BAD_OUTPUT_PATHS)
    def test_invalid_output_paths_rejected_in_models_and_batch(self, bad_path):
        from qgis_mcp.validation import (
            ExportAtlasParams,
            RasterCalculatorParams,
            SpatialJoinParams,
            ZonalStatisticsParams,
            validate_batch_commands,
        )

        with pytest.raises(ValidationError):
            ExportAtlasParams(layout_name="Atlas", output_path=bad_path)
        with pytest.raises(ValidationError):
            RenderMapParams(width=64, height=64, path=bad_path)
        with pytest.raises(ValidationError):
            RasterCalculatorParams(expression='"dem@1" * 1', output_path=bad_path)
        with pytest.raises(ValidationError):
            ZonalStatisticsParams(polygon_layer="p", raster_layer="r", output_path=bad_path)
        with pytest.raises(ValidationError):
            SpatialJoinParams(target_layer="t", join_layer="j", output_path=bad_path)

        for cmd in (
            {"type": "export_atlas", "params": {"layout_name": "Atlas", "output_path": bad_path}},
            {"type": "render_map_base64", "params": {"width": 64, "height": 64, "path": bad_path}},
            {
                "type": "raster_calculator",
                "params": {"expression": '"dem@1" * 1', "output_path": bad_path},
            },
            {
                "type": "zonal_statistics",
                "params": {"polygon_layer": "p", "raster_layer": "r", "output_path": bad_path},
            },
            {
                "type": "spatial_join",
                "params": {"target_layer": "t", "join_layer": "j", "output_path": bad_path},
            },
        ):
            with pytest.raises(ToolError):
                validate_batch_commands([cmd])

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "bad_path",
        [
            r"\\127.0.0.1\share\canary.png",
            "//127.0.0.1/share/canary.png",
            "/vsicurl/http://127.0.0.1/canary.tif",
            "http://127.0.0.1/canary.tif",
            "/tmp/canary\x00.png",
        ],
    )
    async def test_granular_and_compound_wrappers_reject_bad_output_paths(self, bad_path):
        from unittest.mock import AsyncMock, MagicMock, patch

        import qgis_mcp.server as srv
        from qgis_mcp.compound_tools import register_compound_tools
        from qgis_mcp.tools.base import FastMCP

        ctx = MagicMock(info=AsyncMock(), report_progress=AsyncMock())

        with patch("qgis_mcp.server._send_sync") as mock_send_sync:
            with pytest.raises(ToolError):
                await srv.export_atlas(ctx, layout_name="Atlas", output_path=bad_path)
            with pytest.raises(ToolError):
                await srv.render_map(ctx, width=64, height=64, path=bad_path)
            with pytest.raises(ToolError):
                await srv.raster_calculator(ctx, expression='"dem@1" * 1', output_path=bad_path)
            with pytest.raises(ToolError):
                await srv.zonal_statistics(
                    ctx, polygon_layer="p", raster_layer="r", output_path=bad_path
                )
            with pytest.raises(ToolError):
                await srv.spatial_join(ctx, target_layer="t", join_layer="j", output_path=bad_path)
            mock_send_sync.assert_not_called()

        send = AsyncMock(return_value={"ok": True})
        mcp = FastMCP("output-path-compound-test")
        register_compound_tools(mcp, _send=send, _confirm_destructive=AsyncMock(return_value=True))
        render_fn = mcp._tool_manager.get_tool("render").fn
        analysis_fn = mcp._tool_manager.get_tool("analysis").fn

        with pytest.raises(ToolError):
            await render_fn(
                ctx=ctx,
                action="export_atlas",
                params={"layout_name": "Atlas", "output_path": bad_path},
            )
        with pytest.raises(ToolError):
            await render_fn(
                ctx=ctx, action="map", params={"width": 64, "height": 64, "path": bad_path}
            )
        with pytest.raises(ToolError):
            await analysis_fn(
                ctx=ctx,
                action="raster_calculator",
                params={"expression": '"dem@1" * 1', "output_path": bad_path},
            )
        with pytest.raises(ToolError):
            await analysis_fn(
                ctx=ctx,
                action="zonal_statistics",
                params={"polygon_layer": "p", "raster_layer": "r", "output_path": bad_path},
            )
        with pytest.raises(ToolError):
            await analysis_fn(
                ctx=ctx,
                action="spatial_join",
                params={"target_layer": "t", "join_layer": "j", "output_path": bad_path},
            )
        send.assert_not_called()
