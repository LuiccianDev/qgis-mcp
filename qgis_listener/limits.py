"""Authoritative resource caps and input validators for ``qgis_listener``.

Stdlib-only and free of ``qgis`` imports (like :mod:`constants`, :mod:`errors`,
and :mod:`wire`), and strictly Python 3.9-compatible. Enforced inside the plugin
so direct socket clients cannot bypass safety limits even when the MCP server
also validates parameters.
"""

import math

from .errors import CommandError

# Map rendering bounds (render_map_base64)
MIN_RENDER_DIM = 1
MAX_RENDER_WIDTH = 8192
MAX_RENDER_HEIGHT = 8192
MAX_RENDER_PIXELS = 16_777_216  # 4096 x 4096

# Print layout / atlas / grid bounds (export_layout, export_atlas, add_layout_grid, add_layout_*)
MIN_LAYOUT_DPI = 10
MAX_LAYOUT_DPI = 3000
MAX_LAYOUT_EXPORT_PIXELS = 100_000_000  # 10,000 x 10,000
MAX_ATLAS_PAGES = 200
MIN_LAYOUT_COORD = -100_000.0
MAX_LAYOUT_COORD = 100_000.0
MIN_LAYOUT_SIZE = 0.1
MAX_LAYOUT_SIZE = 100_000.0
MIN_LAYOUT_TABLE_ROWS = 1
MAX_LAYOUT_TABLE_ROWS = 1000
MAX_FONT_SIZE = 500.0

# 3D screenshot DPI bounds (get_3d_screenshot)
MIN_3D_DPI = 10
MAX_3D_DPI = 600

# Raster calculator output grid cap (raster_calculator)
MAX_RASTER_CALC_PIXELS = 100_000_000  # 10,000 x 10,000

# Layer pagination, algorithm pagination, message log, and undo stack caps
MIN_LAYER_LIMIT = 1
MAX_LAYER_LIMIT = 500
MAX_LAYER_OFFSET = 100_000
MIN_ALGORITHM_LIMIT = 1
MAX_ALGORITHM_LIMIT = 500
DEFAULT_ALGORITHM_LIMIT = 50
MAX_ALGORITHM_OFFSET = 100_000
MIN_MESSAGE_LOG_LIMIT = 1
MAX_MESSAGE_LOG_LIMIT = 1000
MIN_UNDO_STEPS = 1
MAX_UNDO_STEPS = 1000

# Feature query, mutation, selection, identify, SQL, and unique value caps
MAX_FEATURE_LIMIT = 1000
MAX_FEATURE_OFFSET = 100_000
MAX_FEATURE_BATCH = 10_000
MAX_SELECTION_FIDS = 10_000
MAX_IDENTIFY_LIMIT = 1000
MAX_SQL_ROWS = 10_000
MAX_UNIQUE_VALUES = 10_000

# Symbology caps (_style_categorized, _style_graduated, _raster_pseudocolor)
MAX_CATEGORIZED_SYMBOLS = 500
MIN_STYLE_CLASSES = 1
MAX_STYLE_CLASSES = 100
MIN_RASTER_CLASSES = MIN_STYLE_CLASSES
MAX_RASTER_CLASSES = MAX_STYLE_CLASSES

# Point list batch cap (sample_raster_values, transform_coordinates)
MAX_POINTS_BATCH = 10_000

# Checkpoint memory-layer snapshot caps (create_checkpoint, restore_checkpoint)
MAX_CHECKPOINT_MEMORY_FEATURES = 100_000
MAX_CHECKPOINT_TOTAL_FEATURES = 500_000
CHECKPOINT_FEATURE_CHUNK_SIZE = 1000

# Connection table listing cap (list_connection_tables)
MAX_CONNECTION_TABLES = 500

# Cooperative main-thread loop budgets (seconds)
DEFAULT_LOOP_TIMEOUT = 25.0  # below the 30s default client socket timeout
LONG_LOOP_TIMEOUT = 55.0  # below the 60s TIMEOUT_LONG client socket timeout
MAX_TIMEOUT = 600.0  # upper cap for execution deadlines
EVENT_PUMP_INTERVAL = 0.05  # seconds between QCoreApplication.processEvents() calls

# Reported non-fatal warning caps (Processing feedback and streaming export)
MAX_TRACKED_ERRORS = 10
MAX_ERROR_LENGTH = 500


def validate_finite_float(
    value,
    label="value",
    min_value=None,
    max_value=None,
    strict_min=False,
    strict_max=False,
):
    """Parse *value* as a finite float within optional bounds, or raise CommandError."""
    if isinstance(value, bool):
        raise CommandError(f"{label} must be a finite number, got {value!r}")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise CommandError(f"{label} must be a finite number, got {value!r}") from exc
    if not math.isfinite(parsed):
        raise CommandError(f"{label} must be finite, got {value!r}")
    if min_value is not None:
        if strict_min and parsed <= min_value:
            raise CommandError(f"{label} must be greater than {min_value}, got {value!r}")
        if not strict_min and parsed < min_value:
            raise CommandError(f"{label} must be at least {min_value}, got {value!r}")
    if max_value is not None:
        if strict_max and parsed >= max_value:
            raise CommandError(f"{label} must be less than {max_value}, got {value!r}")
        if not strict_max and parsed > max_value:
            raise CommandError(f"{label} must be at most {max_value}, got {value!r}")
    return parsed


def _coerce_int(value, name):
    """Convert *value* to an int, rejecting booleans and non-integral floats."""
    if isinstance(value, bool):
        raise CommandError(f"{name} must be an integer, got {value!r}")
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise CommandError(f"{name} must be an integer, got {value!r}")
        return int(value)
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise CommandError(f"{name} must be an integer, got {value!r}") from exc


def validate_int_range(value, name, minimum, maximum):
    """Ensure *value* is an integer within ``[minimum, maximum]``."""
    parsed = _coerce_int(value, name)
    if parsed < minimum or parsed > maximum:
        raise CommandError(f"{name} must be between {minimum} and {maximum}, got {value!r}")
    return parsed


def validate_render_size(width, height):
    """Validate render width, height, and total pixel count."""
    w = validate_int_range(width, "width", MIN_RENDER_DIM, MAX_RENDER_WIDTH)
    h = validate_int_range(height, "height", MIN_RENDER_DIM, MAX_RENDER_HEIGHT)
    pixels = w * h
    if pixels > MAX_RENDER_PIXELS:
        raise CommandError(
            f"Render pixel count {w}x{h} ({pixels:,}) exceeds maximum allowed "
            f"({MAX_RENDER_PIXELS:,})"
        )
    return w, h


def validate_dpi(dpi, name="dpi"):
    """Ensure *dpi* is a finite number within ``[MIN_LAYOUT_DPI, MAX_LAYOUT_DPI]``."""
    if isinstance(dpi, bool):
        raise CommandError(
            f"{name} must be a finite number between {MIN_LAYOUT_DPI} and {MAX_LAYOUT_DPI}, "
            f"got {dpi!r}"
        )
    try:
        numeric = float(dpi)
    except (TypeError, ValueError) as exc:
        raise CommandError(
            f"{name} must be a finite number between {MIN_LAYOUT_DPI} and {MAX_LAYOUT_DPI}, "
            f"got {dpi!r}"
        ) from exc
    if not math.isfinite(numeric) or not (MIN_LAYOUT_DPI <= numeric <= MAX_LAYOUT_DPI):
        raise CommandError(
            f"{name} must be a finite number between {MIN_LAYOUT_DPI} and {MAX_LAYOUT_DPI}, "
            f"got {dpi!r}"
        )
    return int(dpi) if isinstance(dpi, int) else numeric


def validate_positive_finite(value, name):
    """Ensure *value* is a strictly positive finite float."""
    if isinstance(value, bool):
        raise CommandError(f"{name} must be a positive finite number, got {value!r}")
    try:
        numeric = float(value)
    except (TypeError, ValueError) as exc:
        raise CommandError(f"{name} must be a positive finite number, got {value!r}") from exc
    if not math.isfinite(numeric) or numeric <= 0.0:
        raise CommandError(f"{name} must be a positive finite number, got {value!r}")
    return numeric


def validate_non_negative_finite(value, name):
    """Ensure *value* is a non-negative finite float."""
    if isinstance(value, bool):
        raise CommandError(f"{name} must be a non-negative finite number, got {value!r}")
    try:
        numeric = float(value)
    except (TypeError, ValueError) as exc:
        raise CommandError(f"{name} must be a non-negative finite number, got {value!r}") from exc
    if not math.isfinite(numeric) or numeric < 0.0:
        raise CommandError(f"{name} must be a non-negative finite number, got {value!r}")
    return numeric


def resolve_row_limit(limit, max_limit, name="limit"):
    """Validate a row/value limit, capping ``-1`` to *max_limit* and rejecting values above it."""
    parsed = _coerce_int(limit, name)
    if parsed == -1:
        return max_limit
    if parsed < 0 or parsed > max_limit:
        raise CommandError(
            f"{name} must be between 0 and {max_limit} (or -1 to cap at {max_limit}), got {limit!r}"
        )
    return parsed


def validate_list_length(items, max_length, name="points"):
    """Ensure *items* does not exceed *max_length* entries."""
    if len(items) > max_length:
        raise CommandError(
            f"{name} contains {len(items):,} items, exceeding maximum allowed ({max_length:,})"
        )


def validate_raster_pixels(width, height):
    """Ensure a raster output grid has positive dimensions within ``MAX_RASTER_CALC_PIXELS``."""
    w = _coerce_int(width, "raster width")
    h = _coerce_int(height, "raster height")
    if w <= 0 or h <= 0:
        raise CommandError(f"Invalid raster dimensions: {w}x{h}")
    pixels = w * h
    if pixels > MAX_RASTER_CALC_PIXELS:
        raise CommandError(
            f"Raster output size {w}x{h} ({pixels:,} pixels) exceeds maximum allowed "
            f"({MAX_RASTER_CALC_PIXELS:,} pixels)"
        )
    return w, h


def validate_layout_export_pixels(
    width_mm,
    height_mm,
    dpi,
    max_pixels=MAX_LAYOUT_EXPORT_PIXELS,
):
    """Ensure a layout raster export's output pixel count stays within *max_pixels*."""
    w_mm = validate_positive_finite(width_mm, "page width")
    h_mm = validate_positive_finite(height_mm, "page height")
    resolved_dpi = validate_positive_finite(dpi, "dpi")
    width_px = math.ceil(w_mm / 25.4 * resolved_dpi)
    height_px = math.ceil(h_mm / 25.4 * resolved_dpi)
    pixels = width_px * height_px
    if pixels > max_pixels:
        raise CommandError(
            f"Layout export size {width_px}x{height_px} ({pixels:,} pixels) exceeds maximum "
            f"allowed ({max_pixels:,} pixels). Lower 'dpi' or reduce page size."
        )
    return width_px, height_px
