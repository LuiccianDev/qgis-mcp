"""Input validation models for MCP tools.

Uses Pydantic to validate common parameters before they reach the plugin,
catching invalid inputs early with clear ToolError messages.
"""

import html
import re
from typing import Any
from urllib.parse import unquote, urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from qgis_mcp.helpers import (
    BATCH_BLOCKED_COMMANDS,
    MAX_BATCH_COMMANDS,
    ToolError,
    is_high_risk_processing_command,
)


def validate_params[T: BaseModel](model_cls: type[T], **data: Any) -> T:
    """Validate tool parameters using a Pydantic model, raising ToolError on failure."""
    try:
        return model_cls(**data)
    except ValidationError as exc:
        raise ToolError(str(exc)) from exc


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

    @model_validator(mode="after")
    def bounds_order(self) -> "CoordinateBbox":
        """Reject inverted latitudes/northings while allowing xmin > xmax for antimeridian crossings."""
        if self.ymin > self.ymax:
            raise ValueError("ymin must be less than or equal to ymax")
        return self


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
        stripped = v.strip()
        if not stripped:
            raise ValueError("CRS string must not be empty")
        return stripped

    @field_validator("points")
    @classmethod
    def points_not_empty(cls, v: list[CoordinatePoint] | None) -> list[CoordinatePoint] | None:
        if v is not None and len(v) == 0:
            raise ValueError("points list must not be empty")
        return v


class RenderMapParams(BaseModel):
    """Validation for render_map / render_map_base64 parameters."""

    width: int = Field(default=800, ge=1, le=10000, description="Image width in pixels")
    height: int = Field(default=600, ge=1, le=10000, description="Image height in pixels")
    path: str | None = Field(default=None, description="Optional local output image path")

    @field_validator("path")
    @classmethod
    def path_valid(cls, v: str | None) -> str | None:
        return _validate_local_output_path(v, "Render output path")


class CanvasExtentParams(BaseModel):
    """Validation for set_canvas_extent parameters (bbox)."""

    xmin: float = Field(allow_inf_nan=False, description="Minimum x")
    ymin: float = Field(allow_inf_nan=False, description="Minimum y")
    xmax: float = Field(allow_inf_nan=False, description="Maximum x")
    ymax: float = Field(allow_inf_nan=False, description="Maximum y")

    @model_validator(mode="after")
    def bounds_order(self) -> "CanvasExtentParams":
        """Reject inverted y bounds while allowing xmin > xmax for antimeridian crossings."""
        if self.ymin > self.ymax:
            raise ValueError("ymin must be less than or equal to ymax")
        return self


class CanvasScaleParams(BaseModel):
    """Validation for set_canvas_scale parameters."""

    scale: float | None = Field(
        default=None,
        gt=0,
        le=100000000,
        allow_inf_nan=False,
        description="Map scale denominator",
    )
    rotation: float | None = Field(
        default=None,
        allow_inf_nan=False,
        description="Canvas rotation in degrees",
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
        stripped = v.strip()
        if not stripped:
            raise ValueError("connection name must not be empty")
        return stripped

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
        allowed = {"prefer", "disable", "allow", "require", "verify-ca", "verify-full"}
        if v not in allowed:
            raise ValueError(f"ssl_mode must be one of: {', '.join(sorted(allowed))}")
        return v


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
        stripped = v.strip()
        if not stripped:
            raise ValueError("layer name must not be empty")
        return stripped


class FieldCalculatorParams(BaseModel):
    """Validation for field_calculator parameters."""

    layer_id: str = Field(min_length=1, description="Target layer ID")
    expression: str = Field(min_length=1, description="QGIS expression")
    field_name: str | None = Field(default=None, description="New field name (for new fields)")
    field_type: str = Field(default="double", description="Field type: double, int, string, bool")
    field_length: int = Field(default=0, ge=0, description="Field length for string fields")
    field_precision: int = Field(default=-1, ge=-1, description="Field precision for double fields")

    @field_validator("field_type")
    @classmethod
    def field_type_valid(cls, v: str) -> str:
        allowed = {"double", "int", "string", "bool", "date", "datetime", "time"}
        if v not in allowed:
            raise ValueError(f"field_type must be one of: {', '.join(sorted(allowed))}")
        return v

    @field_validator("expression")
    @classmethod
    def expression_not_empty(cls, v: str) -> str:
        stripped = v.strip()
        if not stripped:
            raise ValueError("expression must not be empty")
        return stripped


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


_URI_SCHEME_RE = re.compile(r"(?:^|[^a-z0-9+.-])([a-z][a-z0-9+.-]*)://", re.IGNORECASE)
_REMOTE_VSI_RE = re.compile(
    r"/vsi(?:curl|s3|gs|az|adls|oss|swift|hdfs|webhdfs)(?:_streaming)?(?:/|$)",
    re.IGNORECASE,
)


def _validate_local_output_path(v: str | None, label: str = "Output path") -> str | None:
    """Validate a local output file/directory path, rejecting UNC, URIs, control chars, and /vsi*.

    Mirrors ``HandlerBase._validate_local_output_path`` in the QGIS plugin so
    both direct MCP tool calls and ``batch_commands`` reject unsafe output
    targets before sending anything over the socket.
    """
    if v is None:
        return None
    if re.search(r"[\x00-\x1f]", v):
        raise ValueError(f"{label} must not contain control characters")
    if not v.strip():
        raise ValueError(f"{label} must not be empty")
    current = v
    for _ in range(6):
        if re.search(r"[\x00-\x1f]", current):
            raise ValueError(f"{label} must not contain control characters")
        stripped = current.strip()
        normalized = stripped.replace("\\", "/")
        if normalized.startswith("//"):
            raise ValueError(f"{label} must be a local file path, not a UNC or network share path")
        if normalized.lower().startswith("/vsi") or _REMOTE_VSI_RE.search(normalized):
            raise ValueError(f"{label} must be a local file path, not a GDAL /vsi* virtual path")
        parsed = urlsplit(normalized)
        # Single-letter schemes are Windows drive prefixes (e.g. C:\exports\map.pdf).
        if (
            len(parsed.scheme) > 1
            or (not parsed.scheme and parsed.netloc)
            or any(len(scheme) > 1 for scheme in _URI_SCHEME_RE.findall(current))
        ):
            raise ValueError(f"{label} must be a local file path, not a remote URL or URI")
        decoded = html.unescape(unquote(current))
        if decoded == current:
            break
        current = decoded
    return v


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
        stripped = v.strip()
        if not stripped:
            raise ValueError("color must not be empty")
        return stripped


class LayoutExportParams(BaseModel):
    """Validation for export_layout parameters."""

    layout_name: str = Field(min_length=1, description="Print layout name")
    path: str = Field(min_length=1, description="Destination file path")
    dpi: int = Field(default=300, ge=10, le=3000, description="Export resolution in DPI")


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
        default=None,
        ge=0.01,
        le=1e8,
        allow_inf_nan=False,
        description="Optional camera distance in metres",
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

    model_config = ConfigDict(extra="forbid")

    type: str = Field(min_length=1, description="QGIS command name")
    params: dict[str, Any] = Field(default_factory=dict, description="Command arguments")

    @model_validator(mode="after")
    def validate_setting_commands(self) -> "BatchCommandItem":
        if self.type in ("get_setting", "set_setting") and "key" in self.params:
            SettingKeyParams(key=self.params["key"])
        return self

    @model_validator(mode="after")
    def validate_local_layer_commands(self) -> "BatchCommandItem":
        if self.type in ("add_vector_layer", "add_raster_layer"):
            model_cls = (
                AddVectorLayerParams if self.type == "add_vector_layer" else AddRasterLayerParams
            )
            default_provider = "ogr" if self.type == "add_vector_layer" else "gdal"
            layer_kwargs: dict[str, Any] = {
                "provider": self.params.get("provider", default_provider),
            }
            if "path" in self.params:
                path_val = self.params["path"]
                if not isinstance(path_val, str):
                    raise ValueError("Layer path must be a non-empty string")
                layer_kwargs["path"] = path_val
            model_cls(**layer_kwargs)
        return self


class LayoutGridParams(BaseModel):
    """Validation for add_layout_grid parameters."""

    layout_name: str = Field(min_length=1, description="Print layout name")
    map_item_id: str | None = Field(default=None, description="Target map item UUID")
    interval_x: float = Field(
        default=1.0,
        ge=1e-6,
        le=1e9,
        allow_inf_nan=False,
        description="X grid interval (1e-6 to 1e9)",
    )
    interval_y: float = Field(
        default=1.0,
        ge=1e-6,
        le=1e9,
        allow_inf_nan=False,
        description="Y grid interval (1e-6 to 1e9)",
    )
    name: str = Field(default="Grid", min_length=1, description="Grid name")
    show_annotations: bool = Field(default=True, description="Show coordinate annotations")
    crs: str | None = Field(default=None, description="Optional grid CRS (e.g. 'EPSG:4326')")


class UpdateLayoutItemParams(BaseModel):
    """Validation for update_layout_item parameters."""

    layout_name: str = Field(min_length=1, description="Print layout name")
    item_id: str = Field(min_length=1, description="Layout item UUID or ID")
    x: float | None = Field(
        default=None,
        ge=-100000.0,
        le=100000.0,
        allow_inf_nan=False,
        description="New X position (mm)",
    )
    y: float | None = Field(
        default=None,
        ge=-100000.0,
        le=100000.0,
        allow_inf_nan=False,
        description="New Y position (mm)",
    )
    width: float | None = Field(
        default=None,
        ge=0.1,
        le=100000.0,
        allow_inf_nan=False,
        description="New width (mm)",
    )
    height: float | None = Field(
        default=None,
        ge=0.1,
        le=100000.0,
        allow_inf_nan=False,
        description="New height (mm)",
    )
    text: str | None = Field(default=None, description="New text (for label items)")
    visible: bool | None = Field(default=None, description="Item visibility")


class RemoveLayoutItemParams(BaseModel):
    """Validation for remove_layout_item parameters."""

    layout_name: str = Field(min_length=1, description="Print layout name")
    item_id: str = Field(min_length=1, description="Layout item UUID or ID")


class ExportAtlasParams(BaseModel):
    """Validation for export_atlas parameters."""

    layout_name: str = Field(min_length=1, description="Print layout name")
    output_path: str = Field(min_length=1, description="Local output file or directory path")
    format: str = Field(default="pdf", min_length=1, description="Export format")
    dpi: int = Field(default=300, ge=10, le=3000, description="Export resolution in DPI")
    timeout: int | None = Field(
        default=None, ge=1, le=600, description="Seconds before cancellation (1-600)"
    )

    @field_validator("output_path")
    @classmethod
    def output_path_valid(cls, v: str) -> str:
        validated = _validate_local_output_path(v, "Atlas output_path")
        if validated is None:
            raise ValueError("Atlas output_path must not be empty")
        return validated


class RasterCalculatorParams(BaseModel):
    """Validation for raster_calculator parameters."""

    expression: str = Field(min_length=1, description="Raster calculator expression")
    output_path: str = Field(min_length=1, description="Local output GeoTIFF path")
    reference_layer: str | None = Field(
        default=None, description="Optional reference raster layer ID or name"
    )
    timeout: int | None = Field(
        default=None, ge=1, le=600, description="Seconds before cancellation (1-600)"
    )

    @field_validator("output_path")
    @classmethod
    def output_path_valid(cls, v: str) -> str:
        validated = _validate_local_output_path(v, "Raster calculator output_path")
        if validated is None:
            raise ValueError("Raster calculator output_path must not be empty")
        return validated


class ZonalStatisticsParams(BaseModel):
    """Validation for zonal_statistics parameters."""

    polygon_layer: str = Field(min_length=1, description="Polygon vector layer ID or name")
    raster_layer: str = Field(min_length=1, description="Raster layer ID or name")
    band: int = Field(default=1, ge=1, description="Raster band number")
    prefix: str = Field(default="_", description="Output column prefix")
    stats: list[int] | None = Field(default=None, description="Statistic codes")
    output_path: str | None = Field(
        default=None, description="Optional local output path (None for in-memory layer)"
    )

    @field_validator("output_path")
    @classmethod
    def output_path_valid(cls, v: str | None) -> str | None:
        return _validate_local_output_path(v, "Zonal statistics output_path")


class SpatialJoinParams(BaseModel):
    """Validation for spatial_join parameters."""

    target_layer: str = Field(min_length=1, description="Target vector layer ID or name")
    join_layer: str = Field(min_length=1, description="Join vector layer ID or name")
    predicates: list[int] | None = Field(default=None, description="Spatial predicate codes")
    join_fields: list[str] | None = Field(
        default=None, description="Fields to copy from join layer"
    )
    method: int = Field(default=1, description="Join method (0, 1, or 2)")
    prefix: str = Field(default="", description="Prefix for joined field names")
    output_path: str | None = Field(
        default=None, description="Optional local output path (None for in-memory layer)"
    )

    @field_validator("output_path")
    @classmethod
    def output_path_valid(cls, v: str | None) -> str | None:
        return _validate_local_output_path(v, "Spatial join output_path")


COMMAND_PARAM_MODELS: dict[str, type[BaseModel]] = {
    "add_layout_grid": LayoutGridParams,
    "add_raster_layer": AddRasterLayerParams,
    "add_vector_layer": AddVectorLayerParams,
    "create_memory_layer": MemoryLayerParams,
    "create_postgresql_connection": PostgreSQLConnectionParams,
    "execute_processing": ProcessingParams,
    "execute_processing_batch": ProcessingParams,
    "export_atlas": ExportAtlasParams,
    "export_layout": LayoutExportParams,
    "field_calculator": FieldCalculatorParams,
    "get_3d_screenshot": Screenshot3DParams,
    "get_layer_features": FeatureQueryParams,
    "get_layers": LayerPaginationParams,
    "get_message_log": MessageLogParams,
    "get_setting": SettingKeyParams,
    "raster_calculator": RasterCalculatorParams,
    "redo_edits": UndoRedoParams,
    "remove_layout_item": RemoveLayoutItemParams,
    "render_map": RenderMapParams,
    "render_map_base64": RenderMapParams,
    "set_canvas_extent": CanvasExtentParams,
    "set_canvas_scale": CanvasScaleParams,
    "set_layer_style": LayerStyleParams,
    "set_setting": SettingKeyParams,
    "spatial_join": SpatialJoinParams,
    "transform_coordinates": TransformCoordinatesParams,
    "undo_edits": UndoRedoParams,
    "update_layout_item": UpdateLayoutItemParams,
    "zonal_statistics": ZonalStatisticsParams,
}


def validate_batch_commands(
    commands: Any,
    *,
    blocked_commands: frozenset[str] | set[str] = BATCH_BLOCKED_COMMANDS,
    max_commands: int = MAX_BATCH_COMMANDS,
) -> list[dict[str, Any]]:
    """Validate a batch command list before sending it to QGIS.

    Enforces list shape, ``MAX_BATCH_COMMANDS``, safe ``str`` checks before
    blocklist membership, ``BatchCommandItem.model_validate`` (avoiding
    ``**cmd`` unpacking collisions on reserved keys), high-risk processing
    checks, and per-command Pydantic parameter validation via
    ``COMMAND_PARAM_MODELS``.
    """
    if not isinstance(commands, list):
        raise ToolError(f"commands must be a list, got {type(commands).__name__}")
    if len(commands) > max_commands:
        raise ToolError(f"Batch exceeds maximum of {max_commands} commands (got {len(commands)})")
    for idx, cmd in enumerate(commands):
        if not isinstance(cmd, dict):
            raise ToolError(f"Each command must be an object, got {type(cmd).__name__}")
        cmd_type = cmd.get("type")
        if isinstance(cmd_type, str) and cmd_type in blocked_commands:
            raise ToolError(
                f"Command {cmd_type!r} is not allowed in batch, "
                "call it individually so confirmation can be requested"
            )
        try:
            item = BatchCommandItem.model_validate(cmd)
        except ValidationError as exc:
            raise ToolError(f"Invalid command at index {idx}: {exc}") from exc
        if is_high_risk_processing_command(item.type, item.params):
            alg = item.params.get("algorithm", "")
            raise ToolError(
                f"High-risk processing algorithm {alg!r} in {item.type!r} is not allowed "
                "in batch, call it individually so confirmation can be requested"
            )
        param_model = COMMAND_PARAM_MODELS.get(item.type)
        if param_model is not None:
            try:
                param_model.model_validate(item.params)
            except ValidationError as exc:
                raise ToolError(
                    f"Invalid parameters for {item.type!r} at index {idx}: {exc}"
                ) from exc
    return commands
