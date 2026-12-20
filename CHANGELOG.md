# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Pagination (`limit` default 50, max 500, `offset`, `total_count`) and direct `registry.providerById()` lookup in `list_processing_algorithms` and `list_processing_models` across plugin handlers, Pydantic validation (`AlgorithmPaginationParams`), and granular/compound MCP tools.
- Optional `timeout` budgets (powered by `ResponsiveFeedback` with 50 ms Qt event pumping) on `import_layer_to_connection`, `execute_connection_sql`, `export_layout`, and `get_3d_screenshot`; upgraded `export_layout` and `get_3d_screenshot` default socket timeout to `TIMEOUT_LONG` (60 s).
- `MAX_LAYOUT_EXPORT_PIXELS` (100,000,000 px) and `validate_layout_export_pixels()` guarding raster `export_layout` and 3D layout exports before invoking `QgsLayoutExporter`.
- Plugin-side resource caps and cooperative deadlines on `create_checkpoint`/`restore_checkpoint` (chunked memory-layer snapshots with `MAX_CHECKPOINT_MEMORY_FEATURES`, `MAX_CHECKPOINT_TOTAL_FEATURES`, and oldest-checkpoint eviction) and `list_connection_tables` (`limit`, `MAX_CONNECTION_TABLES`, `total_count`, `truncated`).
- Singleflight per-event-loop cache with cached `ids_only` capability flag and short error backoff for `layer_id` completions in `src/qgis_mcp/server.py`.

### Performance
- Replaced `OutboundBuffer`'s single `bytearray` with a zero-copy `collections.deque[memoryview]` chunk queue (`append_frame`), switched plugin JSON responses to compact `(",", ":")` separators, and made `_json_safe` copy-on-write.
- Switched `QgisMCPClient._recv_exact` to zero-copy `bytearray` reads without 64 KiB chunk caps, added scatter-gather `sendmsg` writes on POSIX (falling back to `sendall` on Windows), and stopped resetting `settimeout(None)` after every RPC.
- Cached token-file reads by `(st_mtime_ns, st_size, st_ino)` in both `token_store.py` modules (with immediate invalidation on `write_token`/`revoke_token`) and deduplicated `streamable-http` token checks per attempt.
- Skipped `featureCount()` calls in the `qgis://layers` resource (with legacy-plugin fallback) and added `CooperativeDeadline` graceful `counts_truncated` degradation in `get_layers`.
- Suppressed geometry/attribute loading and pushed `setLimit` in `get_unique_values` (`NULL` probe) and `execute_sql` (`as_layer=False`).
- Merged filtered count and page fetch into a single `layer.getFeatures()` scan in `get_layer_features`.
- Streamed filtered vector exports directly to disk without intermediate `"memory:"` materialization (adding `WRITER_NO_ERROR` in `compat.py` and sharing `MAX_TRACKED_ERRORS`/`MAX_ERROR_LENGTH` via `limits.py`).
- Hoisted `layer.fields()`, geometry metadata, and field-index caching out of the feature loop in `add_features`.

### Security
- Broadened `HandlerBase._redact_uri` for prefixed secret keys, percent-encoded `%3d` separators, and sensitive HTTP headers (`cookie`, `set-cookie`, `x-api-key`, `proxy-authorization`, etc.), and applied redaction in `SystemHandlers._capture_message` and `get_message_log`.
- Decoded and validated all raw and percent/HTML-encoded `type=xyz` and `url=` parameters in WMS/WFS `add_web_layer` requests.
- Blocked `authorization`, `cookie`, `http-header`, and `http-headers` setting keys in both server and plugin `get_setting`/`set_setting` filters.
- Hardened local layer source validators against query-string/chained `/vsi*` paths, remote `file://` authorities, mixed-slash UNC paths, and additional remote GDAL/OGR driver prefixes.
- Unified local filesystem path validation in `HandlerBase._validate_local_file_path`/`_validate_local_output_path` and `src/qgis_mcp/validation.py` across style, layout, atlas, `export_layer`, `load_project`, `create_new_project`, `save_project`, `run_model` (`.model3`), `render_map_base64`, `raster_calculator`, `zonal_statistics`, and `spatial_join`.
- Added SSRF host validation (`HandlerBase._validate_host`), `destructiveHint=True` confirmation, and `BATCH_BLOCKED_COMMANDS` entry for `create_postgresql_connection`; added `destructiveHint=True` confirmation and `BATCH_BLOCKED_COMMANDS` entries for `save_project` and `export_layer`.
- Replaced `HIGH_RISK_PROVIDER_PREFIXES` with the `SAFE_PROVIDER_PREFIXES` allowlist (`native:`, `qgis:`, `3d:`), added recursive Processing parameter inspection, and guarded `_output_paths`/`_output_files_before`/`_unchanged_outputs` against symlinks and remote/UNC paths.
- Blocked 9 unsafe built-in QGIS expression functions (`env`, `eval`, `eval_template`, `file_exists`, `file_size`, `is_file`, `is_directory`, `file_is_readable`, `file_is_writable`) via a shared plugin-side AST validator (`HandlerBase._check_safe_expression`) and fail-fast Pydantic checks.

### Fixed
- Validated remaining handler input paths across `processing`, `connections`, `session`, `layout`, `project`, and `layers`, wrapped filesystem `OSError` failures in `CommandError`, and resolved `self._canvas()` before mutating state.

## [0.2.0] - 2026-12-17

### Added
- Shared `ResponsiveFeedback` and configurable `timeout` parameter on `raster_calculator` and `export_atlas` (granular and compound tools).
- `QGIS_MCP_ALLOW_LOCAL_URLS` environment variable to opt in to loopback/private hosts in `add_web_layer` while keeping link-local metadata and reserved IP ranges blocked.
- Authoritative resource caps (`qgis_listener/limits.py`), cooperative main-thread `CooperativeDeadline` budgets, and bounded `batch` execution (`MAX_BATCH_COMMANDS = 100`, `BATCH_TIME_BUDGET`, and fair round-robin tick draining with `MAX_FRAMES_PER_TICK = 16`).
- Shared `validate_batch_commands` enforcement across granular and compound `batch` commands (including `set_canvas_scale` rotation checks).

### Performance
- Replaced fixed 25 ms `QTimer` polling in `qgis_listener` with event-driven `QSocketNotifier` readiness I/O (retaining automatic `QTimer` fallback).
- Added fast-path finite JSON response encoding (`allow_nan=False`), deferred JSON serialization for cached MCP resources, and byte-bounded session journaling without per-dispatch deep copies.
- Optimized vector, raster, and instance discovery paths: single-scan field statistics, `no_geometry` feature filtering, bounded off-thread DNS checks, exact-stats forwarding, and expression-filtered raster calculator entries.

### Security
- Blocked internal/metadata URLs in `add_web_layer` and `add_layout_picture` (SSRF hardening), allowlisted local layer providers while rejecting encoded `authcfg` parameters, blocked sensitive credential keys in `get_setting`/`set_setting`, and redacted URIs/secrets in the session journal.
- Gated high-risk Processing algorithms (SQL execution, DB import/export, file downloader) behind explicit confirmation and `BATCH_BLOCKED_COMMANDS`.
- Hardened `token_store` writes with exclusive temporary files and strict permissions, and filtered `client_root` paths in `QgisMCPServer._fix_command`.

### Fixed
- Eliminated thread-pool/lock stalls and shutdown hangs via per-instance `asyncio.Lock` serialization, singleflight reconnect coalescing, per-instance executors, bounded parallel `server_lifespan` teardown with `SHUT_RDWR` force-close fallback, and pre-send socket liveness probing (`is_alive`).
- Aligned 10 MB inbound / 64 MB outbound wire caps, typed non-retryable `ProtocolError`/`SerializationError` handling, and enforced strict JSON finite-float validation across client, Pydantic schemas, wire parser, and plugin handlers.
- Added reference-counted background credential suppression (`acquire_credential_lease`) and complete cleanup of temporary layers, leases, and untouched output file timestamps in background Processing jobs and server shutdown.
- Hardened validate-before-mutate ordering and input validation across `qgis_listener/handlers/` (`QgsCsException` handling, geometryless layer guards, atomic rollback in `field_calculator`, layout/style/layer bounds, and `execute_code` exit handling).
- Updated GitHub Actions workflows to pin all third-party actions by full 40-character commit SHA with strict SemVer input validation.

## [0.1.1] - 2026-11-15

### Added
- pytest-cov to CI for test coverage measurement (Codecov integration)
- Pre-commit hooks for automatic formatting and linting (ruff + flake8)

### Fixed
- Corregido `TypeError` al cargar herramientas: las firmas de `register_tools()` en los módulos de `tools/` ahora coinciden con las llamadas en `tools/__init__.py`.
- Agregados imports faltantes: `ImageContent` y `Annotations` en `canvas.py`, `ProcessingParams` en `processing.py`, `TIMEOUT_LONG` en `vector_analysis.py`, `raster_compute.py`, `export.py` y `rendering.py`, `TransformCoordinatesParams` en `crs.py`, `FeatureQueryParams` en `features.py`.
- Alineadas las firmas de `connectivity`, `connections`, `processing`, `code`, `layers`, `highvalue` y `settings` para recibir los parámetros correctos.

### Changed
- Paquete fuente estructurado bajo `src/qgis_mcp/` (`qgis_mcp`) manteniendo el nombre de distribución y ejecutable `luiccian-qgis-mcp` (`uvx luiccian-qgis-mcp`).
- Linting, formateo y reglas de seguridad (`S`, `C4`, `PIE`) unificados en `pyproject.toml` usando exclusivamente `uv` + `ruff` + `pytest`.
- Umbral de cobertura de tests subido de 60% a 75% en `pyproject.toml`.
- Código formateado con `ruff format` (33 archivos actualizados).
- Aplicados 17 fixes automáticos de `ruff check --fix`.

### Removed
- Eliminados archivos de configuración externos `.flake8` y `.pre-commit-config.yaml` junto con las dependencias/pasos externos de `flake8` y `bandit`.
- Eliminados scripts de debug abandonados: `scripts/debug_extract.py` y `scripts/debug_extract2.py`.

## [0.1.0] - 2026-11-10

First release of Luiccian QGIS MCP.

### Changed
- Distribution named `qgis-mcp` (import package `luiccian_qgis_mcp`), activated via CLI script `luiccian-qgis-mcp`.
- QGIS plugin renamed to `qgis_listener`, shown as **Luiccian QGIS Listener**.
- Default socket port is now `9878`, settings prefix `qgis_mcp`, log file
  `~/.local/share/qgis-mcp/server.log`.
- `QGIS_MCP_*` environment variables are unchanged.

### Added
- Shared token file (`%APPDATA%\qgis-mcp\token` on Windows,
  `$XDG_CONFIG_HOME/qgis-mcp/token` elsewhere) read by both halves, with a
  Security group in the Configurator to generate, copy, rotate and revoke it.
- 125 MCP tools covering:
  - **Project management**: load, create, save, CRS settings
  - **Layer management**: vector/raster/web layers, memory layers, visibility, extent, properties
  - **Feature editing**: add, update, delete, select, geometry updates
  - **Field operations**: add, delete, rename, calculator
  - **Edit sessions**: start, commit, rollback, undo, redo
  - **Styling**: single/categorized/graduated, raster styles, QML import/export, labeling
  - **Database connections**: PostgreSQL, GeoPackage, SpatiaLite, MS SQL via Browser panel
  - **Rendering**: map rendering, canvas screenshots, 3D screenshots
  - **Bookmarks & themes**: add, get, remove, apply
  - **Processing**: algorithms, batches, models, background jobs
  - **Session management**: checkpoints, session export
  - **Analysis**: raster calculator, zonal statistics, spatial join
  - **Layouts & Atlas**: create, export, add maps/labels/legends/scalebars
  - **Query**: SQL, expressions, feature identification
  - **Layer tree**: groups, ordering, duplication
  - **Plugin management**: list, info, reload
  - **System**: ping, diagnose, code execution, batch commands, coordinate transform
- Multi-instance support via `QGIS_MCP_INSTANCES` for addressing multiple QGIS windows
- Compound tool mode (`QGIS_MCP_TOOL_MODE=compound`) reducing 125 tools to 27 grouped tools
- Background processing jobs via `QgsProcessingAlgRunnerTask`
- Session journal and export as reproducible scripts
- Checkpoints with memory layer preservation
- Coordinate transformation with `QgsCoordinateTransform`
- MCP protocol features: logging, elicitation, completions, annotations
- Support for multiple MCP clients: Claude Code, Codex CLI, Gemini CLI, Qwen Code, Kimi Code CLI, GitHub Copilot CLI, opencode, LM Studio, Claude Desktop, Cursor, VS Code, Windsurf, Zed, Hermes

### Notes
- Compatible with QGIS 3.28–4.x
- Plugin must stay Python 3.9-compatible (QGIS ships 3.9)

## Version History

### Key Features by Category

#### Architecture
- Non-blocking TCP socket server driven by QTimer inside QGIS event loop
- Length-prefixed framing protocol over TCP
- Up to 10 concurrent client connections
- Optional shared-secret authentication with constant-time comparison
- Token read on every command (no restart needed for rotation)

#### Security
- Optional token-based authentication
- Non-loopback binding requires token
- MAX_AUTH_FAILURES disconnect after consecutive failures
- Password-redacted connection URIs

#### Performance
- All tools async with human-readable titles
- ToolAnnotations for readOnly/destructive/idempotent hints
- Configurable timeouts (30s default, 60s for long-running)
- Background jobs for long processing tasks
- Connection pooling per instance

#### Error Handling
- Structured error responses with CommandError
- LayerNotFound, WrongLayerType for validation
- Timeout handling without retries (prevents desync)
- Destructive tool confirmation via MCP client gate
