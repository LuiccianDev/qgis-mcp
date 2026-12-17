"""Input validation models for MCP tools.

Uses Pydantic to validate common parameters before they reach the plugin,
catching invalid inputs early with clear ToolError messages.
"""

import html
import math
import re
from typing import Any
from urllib.parse import unquote

from pydantic import (
    AliasChoices,
    BaseModel,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from qgis_mcp.helpers import (
    BATCH_BLOCKED_COMMANDS,
    ToolError,
    is_high_risk_processing_command,
)


def validate_params[T: BaseModel](model_cls: type[T], **data: Any) -> T:
    """Validate tool parameters using a Pydantic model, raising ToolError on failure."""
    try:
        return model_cls(**data)
    except ValidationError as exc:
        raise ToolError(str(exc)) from exc


def _require_non_blank(v: str, label: str) -> str:
    stripped = v.strip()
    if not stripped:
        raise ValueError(f"{label} must not be empty")
    return stripped


def _require_finite(v: float, label: str = "value") -> float:
    if not math.isfinite(v):
        raise ValueError(f"{label} must be a finite number")
    return v


def _require_choice(v: str, allowed: frozenset[str], label: str, *, lower: bool = True) -> str:
    candidate = v.strip().lower() if lower else v.strip()
    if candidate not in allowed:
        raise ValueError(f"{label} must be one of: {', '.join(sorted(allowed))}")
    return candidate


class FeatureQueryParams(BaseModel):
    """Validation for get_layer_features parameters."""

    limit: int = Field(default=10, ge=1, le=50, description="Max features to return (1-50)")
    offset: int = Field(default=0, ge=0, description="Number of features to skip")


class ProcessingParams(BaseModel):
    """Validation for execute_processing and start_processing_job parameters."""

    timeout: int | None = Field(
        default=None,
        ge=1,
        le=600,
        description="Seconds before cancellation (1-600)",
    )


class CoordinatePoint(BaseModel):
    """A single coordinate point."""

    x: float = Field(allow_inf_nan=False, description="Longitude or easting")
    y: float = Field(allow_inf_nan=False, description="Latitude or northing")


class CoordinateBbox(BaseModel):
    """A bounding box."""

    xmin: float = Field(allow_inf_nan=False, description="Minimum x (longitude/easting)")
    ymin: float = Field(allow_inf_nan=False, description="Minimum y (latitude/northing)")
    xmax: float = Field(allow_inf_nan=False, description="Maximum x (longitude/easting)")
    ymax: float = Field(allow_inf_nan=False, description="Maximum y (latitude/northing)")

    @field_validator("xmax", "ymax")
    @classmethod
    def bounds_order(cls, v: float, info) -> float:
        """Allow xmin > xmax for antimeridian-crossing bboxes."""
        return v


class TransformCoordinatesParams(BaseModel):
    """Validation for transform_coordinates parameters."""

    source_crs: str = Field(min_length=1, description="Source CRS (e.g. 'EPSG:4326')")
    target_crs: str = Field(min_length=1, description="Target CRS (e.g. 'EPSG:3857')")
    point: CoordinatePoint | None = None
    points: list[CoordinatePoint] | None = None
    bbox: CoordinateBbox | None = None

    @field_validator("source_crs", "target_crs")
    @classmethod
    def crs_not_empty(cls, v: str) -> str:
        return _require_non_blank(v, "CRS string")

    @field_validator("points")
    @classmethod
    def points_not_empty(cls, v: list[CoordinatePoint] | None) -> list[CoordinatePoint] | None:
        if v is not None and len(v) == 0:
            raise ValueError("points list must not be empty")
        return v


class RenderMapParams(BaseModel):
    """Validation for render_map parameters."""

    width: int = Field(default=800, ge=1, le=10000, description="Image width in pixels")
    height: int = Field(default=600, ge=1, le=10000, description="Image height in pixels")


class CanvasExtentParams(BaseModel):
    """Validation for set_canvas_extent parameters (bbox)."""

    xmin: float = Field(allow_inf_nan=False, description="Minimum x")
    ymin: float = Field(allow_inf_nan=False, description="Minimum y")
    xmax: float = Field(allow_inf_nan=False, description="Maximum x")
    ymax: float = Field(allow_inf_nan=False, description="Maximum y")


class CanvasScaleParams(BaseModel):
    """Validation for set_canvas_scale parameters."""

    scale: float | None = Field(
        default=None, gt=0, le=100000000, allow_inf_nan=False, description="Map scale denominator"
    )
    rotation: float | None = Field(
        default=None,
        ge=-360.0,
        le=360.0,
        allow_inf_nan=False,
        description="Canvas rotation degrees",
    )


class PostgreSQLConnectionParams(BaseModel):
    """Validation for create_postgresql_connection parameters."""

    name: str = Field(min_length=1, max_length=255, description="Connection name")
    port: int | None = Field(
        default=None,
        ge=1,
        le=65535,
        description="Database port (1-65535)",
    )
    ssl_mode: str = Field(
        default="prefer",
        description="SSL mode: prefer, disable, allow, require, verify-ca, verify-full",
    )
    host: str | None = Field(default=None, description="Database host")
    database: str | None = Field(default=None, description="Database name")
    service: str | None = Field(default=None, description="pg_service.conf service name")
    auth_config_id: str | None = Field(default=None, description="QGIS Auth Manager config ID")

    @field_validator("name")
    @classmethod
    def name_not_empty(cls, v: str) -> str:
        return _require_non_blank(v, "connection name")

    @field_validator("host", "database", "service", "auth_config_id")
    @classmethod
    def no_uri_metacharacters(cls, v: str | None) -> str | None:
        if v is None:
            return None
        stripped = v.strip()
        if re.search(r"[\s'\"\\=\x00-\x1f]", stripped):
            raise ValueError("must not contain whitespace, quotes, backslashes, or '='")
        return stripped

    @field_validator("ssl_mode")
    @classmethod
    def ssl_mode_valid(cls, v: str) -> str:
        allowed = frozenset({"prefer", "disable", "allow", "require", "verify-ca", "verify-full"})
        return _require_choice(v, allowed, "ssl_mode", lower=False)


class MemoryLayerParams(BaseModel):
    """Validation for create_memory_layer parameters."""

    name: str = Field(min_length=1, description="Layer name")
    geometry_type: str = Field(
        default="POINT",
        description="Geometry type: NONE, POINT, LINESTRING, POLYGON, etc.",
    )

    @field_validator("name")
    @classmethod
    def name_not_empty(cls, v: str) -> str:
        return _require_non_blank(v, "layer name")


_FIELD_TYPES: frozenset[str] = frozenset(
    {"double", "int", "string", "bool", "date", "datetime", "time"}
)


class FieldCalculatorParams(BaseModel):
    """Validation for field_calculator parameters."""

    layer_id: str = Field(min_length=1, description="Target layer ID")
    expression: str = Field(min_length=1, description="QGIS expression")
    field_name: str | None = Field(default=None, description="New field name (for new fields)")
    field_type: str = Field(default="double", description="Field type: double, int, string, bool")
    field_length: int = Field(
        default=0,
        ge=0,
        validation_alias=AliasChoices("field_length", "length"),
        description="Field length for string fields",
    )
    field_precision: int = Field(
        default=-1,
        ge=-1,
        validation_alias=AliasChoices("field_precision", "precision"),
        description="Field precision for double fields",
    )

    @field_validator("field_type")
    @classmethod
    def field_type_valid(cls, v: str) -> str:
        return _require_choice(v, _FIELD_TYPES, "field_type", lower=False)

    @field_validator("expression")
    @classmethod
    def expression_not_empty(cls, v: str) -> str:
        return _require_non_blank(v, "expression")


class LayerPaginationParams(BaseModel):
    """Validation for paginated layer listing parameters."""

    limit: int = Field(default=50, ge=1, le=500, description="Max layers to return (1-500)")
    offset: int = Field(default=0, ge=0, description="Number of layers to skip")
    include_counts: bool = Field(
        default=True,
        description="Include feature_count for vector layers (set False to skip slow provider counts)",
    )


LOCAL_VECTOR_PROVIDERS: frozenset[str] = frozenset(
    {"ogr", "delimitedtext", "memory", "gpx", "spatialite"}
)
LOCAL_RASTER_PROVIDERS: frozenset[str] = frozenset({"gdal"})


def _validate_local_provider(v: str, allowed: frozenset[str], kind: str) -> str:
    normalized = v.strip().lower()
    if normalized not in allowed:
        allowed_list = ", ".join(sorted(allowed))
        raise ValueError(
            f"Provider {v!r} is not allowed for {kind} layers "
            f"(allowed local providers: {allowed_list}). "
            "Use add_web_layer for web services or add_layer_from_connection for databases."
        )
    return normalized


def _validate_local_layer_path(v: str | None) -> str | None:
    """Validate a local layer path, rejecting empty, control-char, inline XML, and UNC values."""
    if v is None:
        return None
    if re.search(r"[\x00-\x1f]", v):
        raise ValueError("Layer path must not contain control characters")
    if not v.strip():
        raise ValueError("Layer path must not be empty")
    current = v
    for _ in range(6):
        cand_stripped = current.strip()
        if cand_stripped.startswith("<"):
            raise ValueError("Inline XML layer definitions are not allowed for local layers")
        if cand_stripped.startswith(("\\\\", "//")):
            raise ValueError("UNC or network share paths are not allowed for local layers")
        decoded = html.unescape(unquote(current))
        if decoded == current:
            break
        current = decoded
    return v


class AddVectorLayerParams(BaseModel):
    """Validation for add_vector_layer parameters."""

    path: str | None = Field(default=None, description="Local vector layer path or URI")
    provider: str = Field(default="ogr", min_length=1, description="Local vector provider")

    @field_validator("path")
    @classmethod
    def path_valid(cls, v: str | None) -> str | None:
        return _validate_local_layer_path(v)

    @field_validator("provider")
    @classmethod
    def provider_allowed(cls, v: str) -> str:
        return _validate_local_provider(v, LOCAL_VECTOR_PROVIDERS, "vector")

    @model_validator(mode="after")
    def check_path_not_none(self) -> "AddVectorLayerParams":
        if "path" in self.model_fields_set and self.path is None:
            raise ValueError("Layer path must be a non-empty string")
        return self


class AddRasterLayerParams(BaseModel):
    """Validation for add_raster_layer parameters."""

    path: str | None = Field(default=None, description="Local raster layer path or URI")
    provider: str = Field(default="gdal", min_length=1, description="Local raster provider")

    @field_validator("path")
    @classmethod
    def path_valid(cls, v: str | None) -> str | None:
        return _validate_local_layer_path(v)

    @field_validator("provider")
    @classmethod
    def provider_allowed(cls, v: str) -> str:
        return _validate_local_provider(v, LOCAL_RASTER_PROVIDERS, "raster")

    @model_validator(mode="after")
    def check_path_not_none(self) -> "AddRasterLayerParams":
        if "path" in self.model_fields_set and self.path is None:
            raise ValueError("Layer path must be a non-empty string")
        return self


class LayerStyleParams(BaseModel):
    """Validation for set_layer_style parameters."""

    opacity: float | None = Field(
        default=None, ge=0.0, le=1.0, allow_inf_nan=False, description="Layer opacity (0-1)"
    )
    classes: int = Field(default=5, ge=1, le=100, description="Graduated class count (1-100)")
    color: str | None = Field(
        default=None,
        min_length=1,
        description="Optional symbol color (hex like '#ff0000' or CSS color name)",
    )
    size: float | None = Field(
        default=None,
        gt=0.0,
        le=500.0,
        allow_inf_nan=False,
        description="Optional marker size or line width (>0)",
    )

    @field_validator("color")
    @classmethod
    def color_not_blank(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return _require_non_blank(v, "color")


_LAYOUT_EXPORT_FORMATS: frozenset[str] = frozenset(
    {"pdf", "svg", "png", "jpg", "jpeg", "tif", "tiff", "bmp"}
)
_ATLAS_EXPORT_FORMATS: frozenset[str] = frozenset({"pdf", "png", "jpg", "jpeg", "tif", "tiff"})
_LAYOUT_ORIENTATIONS: frozenset[str] = frozenset({"landscape", "portrait"})


class LayoutExportParams(BaseModel):
    """Validation for export_layout parameters."""

    layout_name: str = Field(min_length=1, description="Print layout name")
    path: str = Field(min_length=1, description="Destination file path")
    format: str = Field(default="pdf", description="Export format (pdf, svg, png, jpg, tif, bmp)")
    dpi: int = Field(default=300, ge=10, le=3000, description="Export resolution in DPI")

    @field_validator("layout_name", "path")
    @classmethod
    def field_not_blank(cls, v: str) -> str:
        return _require_non_blank(v, "value")

    @field_validator("format")
    @classmethod
    def format_valid(cls, v: str) -> str:
        return _require_choice(v, _LAYOUT_EXPORT_FORMATS, "format")


class AtlasExportParams(BaseModel):
    """Validation for export_atlas parameters."""

    layout_name: str = Field(min_length=1, description="Print layout name")
    output_path: str = Field(min_length=1, description="Destination file or directory path")
    format: str = Field(default="pdf", description="Export format (pdf, png, jpg, jpeg, tif, tiff)")
    dpi: int = Field(default=300, ge=10, le=3000, description="Export resolution in DPI (10-3000)")

    @field_validator("layout_name", "output_path")
    @classmethod
    def field_not_blank(cls, v: str) -> str:
        return _require_non_blank(v, "value")

    @field_validator("format")
    @classmethod
    def format_valid(cls, v: str) -> str:
        return _require_choice(v, _ATLAS_EXPORT_FORMATS, "format")


class CreateLayoutParams(BaseModel):
    """Validation for create_layout parameters."""

    name: str = Field(min_length=1, description="Print layout name")
    page_size: str = Field(default="A4", min_length=1, description="Page size (e.g. 'A4', 'A3')")
    orientation: str = Field(default="landscape", description="Orientation: landscape or portrait")

    @field_validator("name", "page_size")
    @classmethod
    def not_blank(cls, v: str) -> str:
        return _require_non_blank(v, "value")

    @field_validator("orientation")
    @classmethod
    def orientation_valid(cls, v: str) -> str:
        return _require_choice(v, _LAYOUT_ORIENTATIONS, "orientation")


class AddLayoutMapParams(BaseModel):
    """Validation for add_layout_map parameters."""

    layout_name: str = Field(min_length=1, description="Print layout name")
    x: float = Field(allow_inf_nan=False, description="X position (mm)")
    y: float = Field(allow_inf_nan=False, description="Y position (mm)")
    width: float = Field(gt=0.0, le=10000.0, allow_inf_nan=False, description="Width (mm)")
    height: float = Field(gt=0.0, le=10000.0, allow_inf_nan=False, description="Height (mm)")
    extent: list[float] | None = Field(
        default=None, description="Optional [xmin, ymin, xmax, ymax] extent"
    )
    scale: float | None = Field(
        default=None, gt=0.0, le=100000000.0, allow_inf_nan=False, description="Optional map scale"
    )

    @field_validator("extent")
    @classmethod
    def extent_valid(cls, v: list[float] | None) -> list[float] | None:
        if v is None:
            return None
        if len(v) != 4:
            raise ValueError("extent must be [xmin, ymin, xmax, ymax]")
        xmin, ymin, xmax, ymax = (_require_finite(val, "extent") for val in v)
        if xmin >= xmax or ymin >= ymax:
            raise ValueError("extent must satisfy xmin < xmax and ymin < ymax")
        return v


class AddLayoutLabelParams(BaseModel):
    """Validation for add_layout_label parameters."""

    layout_name: str = Field(min_length=1, description="Print layout name")
    text: str = Field(description="Label text")
    x: float = Field(default=10.0, allow_inf_nan=False, description="X position (mm)")
    y: float = Field(default=10.0, allow_inf_nan=False, description="Y position (mm)")
    width: float = Field(
        default=100.0, gt=0.0, le=10000.0, allow_inf_nan=False, description="Width (mm)"
    )
    height: float = Field(
        default=20.0, gt=0.0, le=10000.0, allow_inf_nan=False, description="Height (mm)"
    )
    font_size: int = Field(default=12, ge=1, le=500, description="Font size in points (1-500)")
    color: str = Field(default="#000000", min_length=1, description="Label color")


class AddLayoutLegendParams(BaseModel):
    """Validation for add_layout_legend parameters."""

    layout_name: str = Field(min_length=1, description="Print layout name")
    map_item_id: str | None = Field(default=None, description="Optional map item UUID")
    x: float = Field(default=10.0, allow_inf_nan=False, description="X position (mm)")
    y: float = Field(default=10.0, allow_inf_nan=False, description="Y position (mm)")
    width: float = Field(
        default=80.0, gt=0.0, le=10000.0, allow_inf_nan=False, description="Width (mm)"
    )
    height: float = Field(
        default=100.0, gt=0.0, le=10000.0, allow_inf_nan=False, description="Height (mm)"
    )
    title: str = Field(default="Legend", description="Legend title")
    layer_ids: list[str] | None = Field(default=None, max_length=1000, description="Layer IDs")


class AddLayoutScalebarParams(BaseModel):
    """Validation for add_layout_scalebar parameters."""

    layout_name: str = Field(min_length=1, description="Print layout name")
    map_item_id: str | None = Field(default=None, description="Optional map item UUID")
    x: float = Field(default=10.0, allow_inf_nan=False, description="X position (mm)")
    y: float = Field(default=180.0, allow_inf_nan=False, description="Y position (mm)")
    width: float = Field(
        default=80.0, gt=0.0, le=10000.0, allow_inf_nan=False, description="Width (mm)"
    )
    height: float = Field(
        default=20.0, gt=0.0, le=10000.0, allow_inf_nan=False, description="Height (mm)"
    )
    style: str = Field(default="Single Box", min_length=1, description="Scalebar style")


class AddLayoutPictureParams(BaseModel):
    """Validation for add_layout_picture parameters."""

    layout_name: str = Field(min_length=1, description="Print layout name")
    path: str = Field(min_length=1, description="Image or SVG file path")
    x: float = Field(default=10.0, allow_inf_nan=False, description="X position (mm)")
    y: float = Field(default=10.0, allow_inf_nan=False, description="Y position (mm)")
    width: float = Field(
        default=30.0, gt=0.0, le=10000.0, allow_inf_nan=False, description="Width (mm)"
    )
    height: float = Field(
        default=30.0, gt=0.0, le=10000.0, allow_inf_nan=False, description="Height (mm)"
    )


class AddLayoutTableParams(BaseModel):
    """Validation for add_layout_table parameters."""

    layout_name: str = Field(min_length=1, description="Print layout name")
    layer_id: str = Field(min_length=1, description="Vector layer ID")
    x: float = Field(default=10.0, allow_inf_nan=False, description="X position (mm)")
    y: float = Field(default=10.0, allow_inf_nan=False, description="Y position (mm)")
    width: float = Field(
        default=180.0, gt=0.0, le=10000.0, allow_inf_nan=False, description="Width (mm)"
    )
    height: float = Field(
        default=80.0, gt=0.0, le=10000.0, allow_inf_nan=False, description="Height (mm)"
    )
    max_rows: int = Field(default=20, ge=1, le=10000, description="Maximum rows to display")


class ConfigureAtlasParams(BaseModel):
    """Validation for configure_atlas parameters."""

    layout_name: str = Field(min_length=1, description="Print layout name")
    coverage_layer: str = Field(min_length=1, description="Coverage vector layer ID")
    enabled: bool = Field(default=True, description="Enable or disable atlas")


class Screenshot3DParams(BaseModel):
    """Validation for get_3d_screenshot parameters."""

    view_index: int = Field(default=0, ge=0, description="3D map view index")
    dpi: int = Field(default=96, ge=10, le=600, description="Render resolution in DPI")
    pitch: float | None = Field(
        default=None,
        ge=-90.0,
        le=90.0,
        allow_inf_nan=False,
        description="Optional camera pitch in degrees",
    )
    distance: float | None = Field(
        default=None, gt=0, allow_inf_nan=False, description="Optional camera distance in metres"
    )
    heading: float | None = Field(
        default=None,
        ge=0.0,
        le=360.0,
        allow_inf_nan=False,
        description="Optional camera heading in degrees",
    )


class UndoRedoParams(BaseModel):
    """Validation for undo_edits and redo_edits parameters."""

    layer_id: str = Field(min_length=1, description="Target vector layer ID")
    steps: int = Field(default=1, ge=1, le=1000, description="Number of edit steps (1-1000)")


class MessageLogParams(BaseModel):
    """Validation for get_message_log parameters."""

    limit: int = Field(default=100, ge=1, le=1000, description="Max log entries (1-1000)")


_RASTER_STYLE_TYPES: frozenset[str] = frozenset(
    {"singleband_pseudocolor", "singleband_gray", "multiband_color", "hillshade"}
)
_RASTER_CLASSIFICATIONS: frozenset[str] = frozenset({"continuous", "equal_interval", "quantile"})
_RASTER_INTERPOLATIONS: frozenset[str] = frozenset({"interpolated", "discrete", "exact"})
_RASTER_GRADIENTS: frozenset[str] = frozenset({"black_to_white", "white_to_black"})
_RASTER_CONTRASTS: frozenset[str] = frozenset({"none", "stretch", "clip", "stretch_clip"})


class RasterStyleParams(BaseModel):
    """Validation for set_raster_style parameters."""

    layer_id: str = Field(min_length=1, description="Raster layer ID")
    style_type: str = Field(description="Raster renderer type")
    band: int = Field(default=1, ge=1, le=1000, description="Raster band index (>=1)")
    classes: int = Field(default=5, ge=1, le=256, description="Class count (1-256)")
    min_value: float | None = Field(default=None, allow_inf_nan=False)
    max_value: float | None = Field(default=None, allow_inf_nan=False)
    classification: str = Field(default="continuous")
    interpolation: str = Field(default="interpolated")
    gradient: str = Field(default="black_to_white")
    contrast: str = Field(default="stretch")
    red_band: int = Field(default=1, ge=1, le=1000)
    green_band: int = Field(default=2, ge=1, le=1000)
    blue_band: int = Field(default=3, ge=1, le=1000)
    azimuth: float = Field(default=315.0, ge=0.0, le=360.0, allow_inf_nan=False)
    altitude: float = Field(default=45.0, ge=0.0, le=90.0, allow_inf_nan=False)
    z_factor: float = Field(default=1.0, gt=0.0, le=1000.0, allow_inf_nan=False)
    exact_stats: bool = Field(default=False, description="Use full-resolution raster statistics")

    @field_validator("style_type")
    @classmethod
    def style_type_valid(cls, v: str) -> str:
        return _require_choice(v, _RASTER_STYLE_TYPES, "style_type", lower=False)

    @field_validator("classification")
    @classmethod
    def classification_valid(cls, v: str) -> str:
        return _require_choice(v, _RASTER_CLASSIFICATIONS, "classification", lower=False)

    @field_validator("interpolation")
    @classmethod
    def interpolation_valid(cls, v: str) -> str:
        return _require_choice(v, _RASTER_INTERPOLATIONS, "interpolation", lower=False)

    @field_validator("gradient")
    @classmethod
    def gradient_valid(cls, v: str) -> str:
        return _require_choice(v, _RASTER_GRADIENTS, "gradient", lower=False)

    @field_validator("contrast")
    @classmethod
    def contrast_valid(cls, v: str) -> str:
        return _require_choice(v, _RASTER_CONTRASTS, "contrast", lower=False)


class LayerLabelingParams(BaseModel):
    """Validation for set_layer_labeling parameters."""

    layer_id: str = Field(min_length=1, description="Vector layer ID")
    enabled: bool = Field(default=True, description="Enable or disable labeling")
    field_name: str | None = Field(default=None, description="Attribute field to label with")
    font_size: float | None = Field(
        default=None, gt=0.0, le=500.0, allow_inf_nan=False, description="Font size (>0)"
    )
    color: str | None = Field(default=None, min_length=1, description="Label color")

    @field_validator("color")
    @classmethod
    def color_not_blank(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return _require_non_blank(v, "color")


class AddBookmarkParams(BaseModel):
    """Validation for add_bookmark parameters."""

    name: str = Field(min_length=1, description="Bookmark name")
    xmin: float = Field(allow_inf_nan=False, description="Minimum x")
    ymin: float = Field(allow_inf_nan=False, description="Minimum y")
    xmax: float = Field(allow_inf_nan=False, description="Maximum x")
    ymax: float = Field(allow_inf_nan=False, description="Maximum y")
    crs: str | None = Field(default=None, description="Optional CRS string")
    group: str = Field(default="", description="Optional bookmark group")

    @field_validator("name")
    @classmethod
    def name_not_blank(cls, v: str) -> str:
        return _require_non_blank(v, "bookmark name")


class IdentifyFeaturesParams(BaseModel):
    """Validation for identify_features parameters."""

    point: list[float] = Field(min_length=2, max_length=2, description="Query point [x, y]")
    tolerance: float = Field(
        default=0.0, ge=0.0, allow_inf_nan=False, description="Search tolerance (>=0)"
    )
    layer_ids: list[str] | None = Field(default=None, max_length=1000)
    limit: int = Field(default=10, ge=1, le=1000, description="Max features per layer (1-1000)")
    crs: str | None = Field(default=None)

    @field_validator("point")
    @classmethod
    def point_finite(cls, v: list[float]) -> list[float]:
        for coord in v:
            _require_finite(coord, "point coordinate")
        return v


class ExecuteSqlParams(BaseModel):
    """Validation for execute_sql parameters."""

    query: str = Field(min_length=1, description="SQL query")
    layers: list[str] | None = Field(default=None, max_length=1000)
    as_layer: bool = Field(default=False)
    layer_name: str = Field(default="sql_result", min_length=1)
    limit: int = Field(default=1000, ge=-1, le=100000, description="Row cap (-1 for all)")

    @field_validator("query")
    @classmethod
    def query_not_blank(cls, v: str) -> str:
        return _require_non_blank(v, "query")


class ExecuteConnectionSqlParams(BaseModel):
    """Validation for execute_connection_sql parameters."""

    provider: str = Field(min_length=1, description="Connection provider")
    connection: str = Field(min_length=1, description="Connection name")
    sql: str = Field(min_length=1, description="SQL statement")
    limit: int = Field(default=100, ge=-1, le=100000, description="Row cap (-1 for all)")

    @field_validator("sql")
    @classmethod
    def sql_not_blank(cls, v: str) -> str:
        return _require_non_blank(v, "sql")


class AddFeaturesParams(BaseModel):
    """Validation for add_features parameters."""

    layer_id: str = Field(min_length=1, description="Target vector layer ID")
    features: list[dict[str, Any]] = Field(
        min_length=1, max_length=10000, description="List of feature dicts"
    )
    crs: str | None = Field(default=None)


class UpdateFeaturesParams(BaseModel):
    """Validation for update_features parameters."""

    layer_id: str = Field(min_length=1, description="Target vector layer ID")
    updates: list[dict[str, Any]] = Field(
        min_length=1, max_length=10000, description="List of feature update dicts"
    )


class UpdateFeatureGeometryParams(BaseModel):
    """Validation for update_feature_geometry parameters."""

    layer_id: str = Field(min_length=1, description="Target vector layer ID")
    updates: list[dict[str, Any]] = Field(
        min_length=1, max_length=10000, description="List of geometry update dicts"
    )


class DeleteFeaturesParams(BaseModel):
    """Validation for delete_features parameters."""

    layer_id: str = Field(min_length=1, description="Target vector layer ID")
    fids: list[int] | None = Field(default=None, max_length=10000)
    expression: str | None = Field(default=None)


class SelectFeaturesParams(BaseModel):
    """Validation for select_features parameters."""

    layer_id: str = Field(min_length=1, description="Target vector layer ID")
    fids: list[int] | None = Field(default=None, max_length=10000)
    expression: str | None = Field(default=None)


class AddFieldParams(BaseModel):
    """Validation for add_field parameters."""

    layer_id: str = Field(min_length=1, description="Target vector layer ID")
    field_name: str = Field(min_length=1, description="New field name")
    field_type: str = Field(description="Field type: string, int, double, bool, date, datetime")
    length: int | None = Field(default=None, ge=0, le=100000)
    precision: int | None = Field(default=None, ge=0, le=100)

    @field_validator("field_name")
    @classmethod
    def field_name_not_blank(cls, v: str) -> str:
        return _require_non_blank(v, "field_name")

    @field_validator("field_type")
    @classmethod
    def field_type_valid(cls, v: str) -> str:
        return _require_choice(v, _FIELD_TYPES, "field_type")


class UniqueValuesParams(BaseModel):
    """Validation for get_unique_values parameters."""

    layer_id: str = Field(min_length=1, description="Target vector layer ID")
    field: str = Field(min_length=1, description="Field name")
    limit: int = Field(default=1000, ge=-1, le=100000, description="Result cap (-1 for all)")


class SpatialJoinParams(BaseModel):
    """Validation for spatial_join parameters."""

    target_layer: str = Field(min_length=1, description="Target layer ID")
    join_layer: str = Field(min_length=1, description="Join layer ID")
    predicates: list[int] | None = Field(default=None, max_length=7)
    join_fields: list[str] | None = Field(default=None, max_length=1000)
    method: int = Field(default=1, ge=0, le=2, description="Join method (0, 1, or 2)")

    @field_validator("predicates")
    @classmethod
    def predicates_valid(cls, v: list[int] | None) -> list[int] | None:
        if v is None:
            return None
        for code in v:
            if not 0 <= code <= 6:
                raise ValueError(f"spatial_join predicate code must be 0-6, got {code}")
        return v


class ZonalStatisticsParams(BaseModel):
    """Validation for zonal_statistics parameters."""

    polygon_layer: str = Field(min_length=1, description="Polygon vector layer ID")
    raster_layer: str = Field(min_length=1, description="Raster layer ID")
    band: int = Field(default=1, ge=1, le=1000, description="Raster band (>=1)")
    stats: list[int] | None = Field(default=None, max_length=12)

    @field_validator("stats")
    @classmethod
    def stats_valid(cls, v: list[int] | None) -> list[int] | None:
        if v is None:
            return None
        for code in v:
            if not 0 <= code <= 11:
                raise ValueError(f"zonal_statistics stat code must be 0-11, got {code}")
        return v


class SampleRasterValuesParams(BaseModel):
    """Validation for sample_raster_values parameters."""

    raster_layer: str = Field(min_length=1, description="Raster layer ID")
    points: list[list[float]] = Field(
        min_length=1, max_length=10000, description="List of [x, y] coordinate pairs"
    )
    band: int | None = Field(default=None, ge=1, le=1000, description="Optional raster band (>=1)")
    crs: str | None = Field(default=None)

    @field_validator("points")
    @classmethod
    def points_valid(cls, v: list[list[float]]) -> list[list[float]]:
        for idx, pt in enumerate(v):
            if len(pt) != 2:
                raise ValueError(f"points[{idx}] must be a 2-element [x, y] list")
            _require_finite(pt[0], f"points[{idx}][0]")
            _require_finite(pt[1], f"points[{idx}][1]")
        return v


_WEB_SERVICES: frozenset[str] = frozenset({"xyz", "wms", "wfs"})


class AddWebLayerParams(BaseModel):
    """Validation for add_web_layer parameters."""

    url: str = Field(min_length=1, description="Web service URL")
    service: str = Field(description="Web service type: xyz, wms, or wfs")
    name: str | None = Field(default=None)
    crs: str | None = Field(default=None)

    @field_validator("url")
    @classmethod
    def url_not_blank(cls, v: str) -> str:
        return _require_non_blank(v, "url")

    @field_validator("service")
    @classmethod
    def service_valid(cls, v: str) -> str:
        return _require_choice(v, _WEB_SERVICES, "service")


class LayerOrderParams(BaseModel):
    """Validation for set_layer_order parameters."""

    layer_ids: list[str] = Field(min_length=1, max_length=10000, description="Ordered layer IDs")


class ExecuteCodeParams(BaseModel):
    """Validation for execute_code parameters."""

    code: str = Field(min_length=1, description="PyQGIS code snippet")
    timeout: int | None = Field(
        default=None, ge=1, le=600, description="Timeout in seconds (1-600)"
    )


class ProcessingBatchParams(BaseModel):
    """Validation for execute_processing_batch parameters."""

    algorithm: str = Field(min_length=1, description="Processing algorithm ID")
    parameters_list: list[dict[str, Any]] = Field(
        min_length=1, max_length=1000, description="List of per-run parameter dicts"
    )
    timeout: int | None = Field(default=None, ge=1, le=600, description="Batch timeout (1-600s)")


class CreateProcessingModelParams(BaseModel):
    """Validation for create_processing_model parameters."""

    name: str = Field(min_length=1, description="Model name")
    steps: list[dict[str, Any]] = Field(
        min_length=1, max_length=500, description="Model step definitions"
    )
    inputs: list[dict[str, Any]] | None = Field(default=None, max_length=500)
    outputs: list[dict[str, Any]] | None = Field(default=None, max_length=500)

    @field_validator("name")
    @classmethod
    def name_not_blank(cls, v: str) -> str:
        return _require_non_blank(v, "model name")


_SENSITIVE_SETTING_SUBSTRINGS = (
    "password",
    "passwd",
    "pwd",
    "secret",
    "token",
    "apikey",
    "api_key",
    "api-key",
    "credential",
    "authcfg",
    "passphrase",
    "private_key",
    "privatekey",
    "private-key",
)

_SENSITIVE_SETTING_SEGMENTS = frozenset(
    {
        "auth",
        "proxyuser",
        "proxy_user",
    }
)

_CONNECTION_CREDENTIAL_SEGMENTS = frozenset(
    {
        "username",
        "user",
        "password",
        "authcfg",
    }
)


def _validate_setting_key(key: str) -> str:
    """Validate a QgsSettings key, rejecting empty, malformed, or sensitive credential paths."""
    if re.search(r"[\x00-\x1f]", key):
        raise ValueError("Setting key must not contain control characters")
    normalized = re.sub(r"/+", "/", key.strip().replace("\\", "/")).strip("/")
    segments = [seg.strip().lower() for seg in normalized.split("/") if seg.strip()]
    if not segments:
        raise ValueError("Setting key must be a non-empty string")
    canonical = "/".join(segments)
    if any(sub in canonical for sub in _SENSITIVE_SETTING_SUBSTRINGS) or any(
        seg in _SENSITIVE_SETTING_SEGMENTS for seg in segments
    ):
        raise ValueError(f"Access to sensitive setting key is not allowed: {key!r}")
    for idx, seg in enumerate(segments[:-1]):
        rest = segments[idx + 1 :]
        if (seg == "connections" or seg.startswith("connections-")) and any(
            sub in _CONNECTION_CREDENTIAL_SEGMENTS for sub in rest
        ):
            raise ValueError(f"Access to sensitive setting key is not allowed: {key!r}")
        if seg == "proxy" and any(sub in ("user", "username") for sub in rest):
            raise ValueError(f"Access to sensitive setting key is not allowed: {key!r}")
    return key


class SettingKeyParams(BaseModel):
    """Validation for get_setting and set_setting key parameter."""

    key: str = Field(min_length=1, description="QGIS setting key path")

    @field_validator("key")
    @classmethod
    def key_not_sensitive(cls, v: str) -> str:
        return _validate_setting_key(v)


class BatchCommandItem(BaseModel):
    """Validation for a single command item inside batch_commands."""

    type: str = Field(min_length=1, description="QGIS command name")
    params: dict[str, Any] = Field(default_factory=dict, description="Command arguments")

    @model_validator(mode="after")
    def validate_subcommand_params(self) -> "BatchCommandItem":
        if self.type in BATCH_BLOCKED_COMMANDS or is_high_risk_processing_command(
            self.type, self.params
        ):
            return self
        model_cls = COMMAND_SCHEMAS.get(self.type)
        if model_cls is not None:
            model_cls.model_validate(self.params)
        return self


class LayoutGridParams(BaseModel):
    """Validation for add_layout_grid parameters."""

    layout_name: str = Field(min_length=1, description="Print layout name")
    map_item_id: str | None = Field(default=None, description="Target map item UUID")
    interval_x: float = Field(
        default=1.0, gt=0.0, allow_inf_nan=False, description="X grid interval (>0)"
    )
    interval_y: float = Field(
        default=1.0, gt=0.0, allow_inf_nan=False, description="Y grid interval (>0)"
    )
    name: str = Field(default="Grid", min_length=1, description="Grid name")
    show_annotations: bool = Field(default=True, description="Show coordinate annotations")
    crs: str | None = Field(default=None, description="Optional grid CRS (e.g. 'EPSG:4326')")


class UpdateLayoutItemParams(BaseModel):
    """Validation for update_layout_item parameters."""

    layout_name: str = Field(min_length=1, description="Print layout name")
    item_id: str = Field(min_length=1, description="Layout item UUID or ID")
    x: float | None = Field(default=None, allow_inf_nan=False, description="New X position (mm)")
    y: float | None = Field(default=None, allow_inf_nan=False, description="New Y position (mm)")
    width: float | None = Field(
        default=None, gt=0.0, allow_inf_nan=False, description="New width (mm)"
    )
    height: float | None = Field(
        default=None, gt=0.0, allow_inf_nan=False, description="New height (mm)"
    )
    text: str | None = Field(default=None, description="New text (for label items)")
    visible: bool | None = Field(default=None, description="Item visibility")


class RemoveLayoutItemParams(BaseModel):
    """Validation for remove_layout_item parameters."""

    layout_name: str = Field(min_length=1, description="Print layout name")
    item_id: str = Field(min_length=1, description="Layout item UUID or ID")


# ---------------------------------------------------------------------------
# Shared command-keyed schema registry
# ---------------------------------------------------------------------------

COMMAND_SCHEMAS: dict[str, type[BaseModel]] = {
    # Existing models
    "get_layer_features": FeatureQueryParams,
    "execute_processing": ProcessingParams,
    "transform_coordinates": TransformCoordinatesParams,
    "render_map_base64": RenderMapParams,
    "set_canvas_extent": CanvasExtentParams,
    "set_canvas_scale": CanvasScaleParams,
    "create_postgresql_connection": PostgreSQLConnectionParams,
    "create_memory_layer": MemoryLayerParams,
    "field_calculator": FieldCalculatorParams,
    "get_layers": LayerPaginationParams,
    "add_vector_layer": AddVectorLayerParams,
    "add_raster_layer": AddRasterLayerParams,
    "set_layer_style": LayerStyleParams,
    "export_layout": LayoutExportParams,
    "get_3d_screenshot": Screenshot3DParams,
    "undo_edits": UndoRedoParams,
    "redo_edits": UndoRedoParams,
    "get_message_log": MessageLogParams,
    "get_setting": SettingKeyParams,
    "set_setting": SettingKeyParams,
    "add_layout_grid": LayoutGridParams,
    "update_layout_item": UpdateLayoutItemParams,
    "remove_layout_item": RemoveLayoutItemParams,
    # Newly validated numeric, spatial, layout, and bulk-data commands
    "export_atlas": AtlasExportParams,
    "create_layout": CreateLayoutParams,
    "add_layout_map": AddLayoutMapParams,
    "add_layout_label": AddLayoutLabelParams,
    "add_layout_legend": AddLayoutLegendParams,
    "add_layout_scalebar": AddLayoutScalebarParams,
    "add_layout_picture": AddLayoutPictureParams,
    "add_layout_table": AddLayoutTableParams,
    "configure_atlas": ConfigureAtlasParams,
    "set_raster_style": RasterStyleParams,
    "set_layer_labeling": LayerLabelingParams,
    "add_bookmark": AddBookmarkParams,
    "identify_features": IdentifyFeaturesParams,
    "execute_sql": ExecuteSqlParams,
    "execute_connection_sql": ExecuteConnectionSqlParams,
    "add_features": AddFeaturesParams,
    "update_features": UpdateFeaturesParams,
    "update_feature_geometry": UpdateFeatureGeometryParams,
    "delete_features": DeleteFeaturesParams,
    "select_features": SelectFeaturesParams,
    "add_field": AddFieldParams,
    "get_unique_values": UniqueValuesParams,
    "spatial_join": SpatialJoinParams,
    "zonal_statistics": ZonalStatisticsParams,
    "sample_raster_values": SampleRasterValuesParams,
    "add_web_layer": AddWebLayerParams,
    "set_layer_order": LayerOrderParams,
    "execute_code": ExecuteCodeParams,
    "execute_processing_batch": ProcessingBatchParams,
    "create_processing_model": CreateProcessingModelParams,
}

MAX_BATCH_COMMANDS = 500


def validate_batch_commands(
    commands: Any,
    blocked_commands: frozenset[str] | set[str] | None = None,
) -> list[dict[str, Any]]:
    """Validate a batch command list, enforcing blocklists and per-command schemas."""
    if not isinstance(commands, list):
        raise ToolError(
            f"'commands' must be a list of command objects, got {type(commands).__name__}"
        )
    if len(commands) > MAX_BATCH_COMMANDS:
        raise ToolError(
            f"'commands' exceeds maximum batch size of {MAX_BATCH_COMMANDS} (got {len(commands)})"
        )
    blocked = BATCH_BLOCKED_COMMANDS if blocked_commands is None else blocked_commands
    normalized_commands: list[dict[str, Any]] = []
    for idx, cmd in enumerate(commands):
        if not isinstance(cmd, dict):
            raise ToolError(f"Each command must be an object, got {type(cmd).__name__}")
        cmd_type = cmd.get("type", "")
        if not isinstance(cmd_type, str) or not cmd_type.strip():
            validate_params(BatchCommandItem, **cmd)
        if cmd_type in blocked:
            raise ToolError(
                f"Command {cmd_type!r} is not allowed in batch, "
                "call it individually so confirmation can be requested"
            )
        if is_high_risk_processing_command(cmd_type, cmd.get("params")):
            alg = (cmd.get("params") or {}).get("algorithm", "")
            raise ToolError(
                f"High-risk processing algorithm {alg!r} in {cmd_type!r} is not allowed "
                "in batch, call it individually so confirmation can be requested"
            )
        try:
            validate_params(BatchCommandItem, **cmd)
        except ToolError as exc:
            raise ToolError(f"Invalid batch command #{idx} ({cmd_type!r}): {exc}") from exc
        if "params" in cmd and isinstance(cmd["params"], dict):
            validated_sub = validate_command_params(cmd_type, cmd["params"])
            normalized_commands.append({**cmd, "params": validated_sub})
        else:
            normalized_commands.append(cmd)
    return normalized_commands


def _merge_validated_fields(
    raw: dict[str, Any], model_cls: type[BaseModel], validated: BaseModel
) -> dict[str, Any]:
    """Merge normalized values for keys present in *raw* without injecting omitted defaults."""
    normalized = dict(raw)
    dumped = validated.model_dump(include=validated.model_fields_set)
    for field_name in validated.model_fields_set:
        if field_name in raw:
            normalized[field_name] = dumped[field_name]
            continue
        field_info = model_cls.model_fields.get(field_name)
        alias = field_info.validation_alias if field_info is not None else None
        if isinstance(alias, AliasChoices):
            for choice in alias.choices:
                if isinstance(choice, str) and choice in raw:
                    normalized[choice] = dumped[field_name]
                    break
    return normalized


def validate_command_params(
    command_type: str,
    params: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Validate *params* for *command_type* against ``COMMAND_SCHEMAS``.

    Raises ``ToolError`` on validation failure. Returns a normalized copy of
    *params* (preserving omitted optional fields and extra keys), or ``None``
    when *params* was ``None``.
    """
    if params is not None and not isinstance(params, dict):
        raise ToolError(
            f"Parameters for {command_type!r} must be an object, got {type(params).__name__}"
        )
    if command_type == "batch":
        raw_batch = params or {}
        if "commands" not in raw_batch:
            raise ToolError("batch: missing required parameter 'commands'")
        validated_commands = validate_batch_commands(raw_batch["commands"])
        return {**raw_batch, "commands": validated_commands}
    model_cls = COMMAND_SCHEMAS.get(command_type)
    if model_cls is None:
        return params
    raw = params or {}
    try:
        validated = model_cls.model_validate(raw)
    except ValidationError as exc:
        raise ToolError(f"Invalid parameters for {command_type!r}: {exc}") from exc
    if params is None:
        return None
    return _merge_validated_fields(raw, model_cls, validated)
