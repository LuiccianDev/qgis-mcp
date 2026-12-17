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


class TestCommandSchemaRegistry:
    """Tests for the centralized COMMAND_SCHEMAS registry and batch validation."""

    def test_registry_covers_existing_and_new_commands(self):
        from qgis_mcp.validation import COMMAND_SCHEMAS

        expected_commands = {
            # Previously validated commands
            "get_layer_features",
            "execute_processing",
            "transform_coordinates",
            "render_map_base64",
            "set_canvas_extent",
            "set_canvas_scale",
            "create_memory_layer",
            "set_layer_style",
            "export_layout",
            "add_layout_grid",
            "update_layout_item",
            "remove_layout_item",
            "create_postgresql_connection",
            "get_layers",
            "get_message_log",
            "field_calculator",
            "undo_edits",
            "redo_edits",
            "get_3d_screenshot",
            "add_vector_layer",
            "add_raster_layer",
            "get_setting",
            "set_setting",
            # Newly validated numeric, spatial, layout, and bulk-data commands
            "export_atlas",
            "create_layout",
            "add_layout_map",
            "add_layout_label",
            "add_layout_legend",
            "add_layout_scalebar",
            "add_layout_picture",
            "add_layout_table",
            "configure_atlas",
            "set_raster_style",
            "set_layer_labeling",
            "add_bookmark",
            "identify_features",
            "execute_sql",
            "execute_connection_sql",
            "add_features",
            "update_features",
            "update_feature_geometry",
            "delete_features",
            "select_features",
            "add_field",
            "get_unique_values",
            "spatial_join",
            "zonal_statistics",
            "sample_raster_values",
            "add_web_layer",
            "set_layer_order",
            "execute_code",
            "execute_processing_batch",
            "create_processing_model",
        }
        missing = expected_commands - set(COMMAND_SCHEMAS)
        assert not missing, f"Missing commands in COMMAND_SCHEMAS: {sorted(missing)}"

    def test_validate_command_params_preserves_omitted_fields_and_normalizes_provided(self):
        from qgis_mcp.validation import validate_command_params

        # Optional omitted fields should NOT be injected with defaults.
        out = validate_command_params("export_atlas", {"layout_name": "L", "output_path": "/tmp/a"})
        assert out == {"layout_name": "L", "output_path": "/tmp/a"}
        assert "dpi" not in out

        # Provided fields are normalized (e.g., provider lowercased).
        out_vec = validate_command_params(
            "add_vector_layer", {"path": "/tmp/a.gpkg", "provider": "OGR"}
        )
        assert out_vec == {"path": "/tmp/a.gpkg", "provider": "ogr"}

    @pytest.mark.parametrize(
        ("command_type", "bad_params", "expected_fragment"),
        [
            ("export_atlas", {"layout_name": "L", "output_path": "/tmp/a", "dpi": 100000}, "dpi"),
            (
                "export_atlas",
                {"layout_name": "L", "output_path": "/tmp/a", "format": "bmp"},
                "format",
            ),
            ("export_atlas", {"layout_name": "L", "output_path": "   "}, "output_path"),
            ("create_layout", {"name": "L", "page_size": "   "}, "page_size"),
            ("create_layout", {"name": "L", "orientation": "diagonal"}, "orientation"),
            ("add_layout_map", {"layout_name": "L", "scale": -100}, "scale"),
            ("add_layout_label", {"layout_name": "L", "text": "hi", "font_size": 0}, "font_size"),
            ("add_layout_label", {"layout_name": "L", "text": "hi", "width": 0}, "width"),
            ("add_layout_legend", {"layout_name": "L", "width": 0}, "width"),
            ("add_layout_scalebar", {"layout_name": "L", "height": 0}, "height"),
            ("add_layout_picture", {"layout_name": "L", "path": "/a.png", "width": 0}, "width"),
            ("add_layout_table", {"layout_name": "L", "layer_id": "L1", "max_rows": 0}, "max_rows"),
            ("configure_atlas", {"layout_name": "L", "coverage_layer": ""}, "coverage_layer"),
            ("set_raster_style", {"layer_id": "L1", "style_type": "invalid"}, "style_type"),
            (
                "set_raster_style",
                {"layer_id": "L1", "style_type": "singleband_gray", "band": 0},
                "band",
            ),
            ("set_layer_labeling", {"layer_id": "L1", "font_size": 0}, "font_size"),
            ("set_layer_labeling", {"layer_id": "L1", "color": "   "}, "color"),
            ("add_bookmark", {"name": "   ", "xmin": 0, "ymin": 0, "xmax": 10, "ymax": 10}, "name"),
            ("identify_features", {"point": [1.0]}, "point"),
            ("identify_features", {"point": [float("nan"), 0.0]}, "finite"),
            ("execute_sql", {"query": "SELECT 1", "limit": -2}, "limit"),
            (
                "execute_connection_sql",
                {"provider": "postgres", "connection": "c", "sql": "SELECT 1", "limit": 999999},
                "limit",
            ),
            ("add_features", {"layer_id": "L1", "features": []}, "features"),
            ("update_features", {"layer_id": "L1", "updates": []}, "updates"),
            ("update_feature_geometry", {"layer_id": "L1", "updates": []}, "updates"),
            ("delete_features", {"layer_id": ""}, "layer_id"),
            ("select_features", {"layer_id": ""}, "layer_id"),
            (
                "add_field",
                {"layer_id": "L1", "field_name": "f", "field_type": "bigint"},
                "field_type",
            ),
            ("get_unique_values", {"layer_id": "L1", "field": "f", "limit": -2}, "limit"),
            ("spatial_join", {"target_layer": "L1", "join_layer": "L2", "method": 99}, "method"),
            ("zonal_statistics", {"polygon_layer": "L1", "raster_layer": "R1", "band": 0}, "band"),
            ("sample_raster_values", {"raster_layer": "R1", "points": []}, "points"),
            ("add_web_layer", {"url": "https://example.com", "service": "ftp"}, "service"),
            ("set_layer_order", {"layer_ids": []}, "layer_ids"),
            ("execute_code", {"code": "x = 1", "timeout": 0}, "timeout"),
            (
                "execute_processing_batch",
                {"algorithm": "native:buffer", "parameters_list": []},
                "parameters_list",
            ),
            ("create_processing_model", {"name": "m", "steps": []}, "steps"),
        ],
    )
    def test_validate_command_params_rejects_invalid_payloads(
        self, command_type, bad_params, expected_fragment
    ):
        from qgis_mcp.validation import validate_command_params

        with pytest.raises(ToolError) as exc_info:
            validate_command_params(command_type, bad_params)
        err = str(exc_info.value).lower()
        assert command_type in err
        assert expected_fragment.lower() in err

    def test_validate_batch_commands_validates_container_and_subcommands(self):
        from qgis_mcp.validation import validate_batch_commands

        for bad in (123, "ping", {"type": "ping"}, None):
            with pytest.raises(ToolError, match="must be a list"):
                validate_batch_commands(bad)

        with pytest.raises(ToolError, match="export_atlas"):
            validate_batch_commands(
                [
                    {
                        "type": "export_atlas",
                        "params": {"layout_name": "L", "output_path": "/a", "dpi": 100000},
                    }
                ]
            )

        with pytest.raises(ToolError, match="set_layer_style"):
            validate_batch_commands(
                [{"type": "set_layer_style", "params": {"layer_id": "L1", "opacity": 2.0}}]
            )

        valid = validate_batch_commands(
            [
                {"type": "ping"},
                {
                    "type": "export_atlas",
                    "params": {"layout_name": "L", "output_path": "/a", "dpi": 300},
                },
            ]
        )
        assert len(valid) == 2


class TestServerSendValidation:
    """Tests that server._send enforces COMMAND_SCHEMAS before contacting QGIS."""

    @pytest.mark.asyncio
    async def test_export_atlas_invalid_dpi_rejected_before_send_sync(self):
        from unittest.mock import AsyncMock, MagicMock, patch

        import qgis_mcp.server as srv

        ctx = MagicMock(info=AsyncMock(), report_progress=AsyncMock())
        with patch("qgis_mcp.server._send_sync") as mock_send_sync:
            with pytest.raises(ToolError, match=r"(?s)export_atlas.*dpi"):
                await srv.export_atlas(
                    ctx=ctx, layout_name="AtlasLayout", output_path="/tmp/atlas.pdf", dpi=100000
                )
            mock_send_sync.assert_not_called()

    @pytest.mark.asyncio
    async def test_batch_commands_rejects_invalid_subcommand_before_send_sync(self):
        from unittest.mock import AsyncMock, MagicMock, patch

        import qgis_mcp.server as srv

        ctx = MagicMock(info=AsyncMock(), report_progress=AsyncMock())
        with patch("qgis_mcp.server._send_sync") as mock_send_sync:
            with pytest.raises(ToolError, match=r"(?s)export_atlas.*dpi"):
                await srv.batch_commands(
                    ctx=ctx,
                    commands=[
                        {
                            "type": "export_atlas",
                            "params": {
                                "layout_name": "AtlasLayout",
                                "output_path": "/tmp/atlas.pdf",
                                "dpi": 100000,
                            },
                        }
                    ],
                )
            mock_send_sync.assert_not_called()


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
