# Architecture

This document describes the runtime architecture, process boundaries, wire protocol, concurrency model, and resource-safety mechanisms of Luiccian QGIS MCP.

## System Overview

Luiccian QGIS MCP splits execution across two separate processes communicating over a length-prefixed TCP socket (default `localhost:9878`):

- **`src/qgis_mcp/` (MCP Server, `Apache-2.0`):** Standalone Python process launched by an MCP client over `stdio` or `streamable-http`. Exposes 128 granular tools (or 27 grouped tools in `QGIS_MCP_TOOL_MODE=compound`), resources, prompts, and completions via `FastMCP`.
- **`qgis_listener/` (QGIS Plugin, `GPL-2.0-or-later`):** Runs inside QGIS 3.28–4.x on the Qt main thread, accepts up to `MAX_CLIENTS = 10` concurrent TCP connections, enforces authentication and resource limits independently of the server, and dispatches commands into PyQGIS.

```mermaid
flowchart LR
    Client["MCP Client (IDE / Agent)"] -->|"stdio or streamable-http"| Server["src/qgis_mcp/ (FastMCP)"]
    Server --> Validation["validation.py (Pydantic BaseModel)"]
    Validation --> Toolsets["tools/ (<Domain>Toolset + ServerContext)"]
    Toolsets --> WireClient["client.py (QgisMCPClient)"]
    WireClient -->|"TCP: 4-byte uint32 BE + JSON"| SocketServer["qgis_listener/server.py (QSocketNotifier / QTimer)"]
    SocketServer --> AuthGate["Auth Gate (token_store.py)"]
    AuthGate --> Dispatch["@command Dispatch + Handler Mixins"]
    Dispatch --> PyQGIS["PyQGIS API (3.28 - 4.x via compat.py)"]
```

The standalone `QgisMCPClient` (`src/qgis_mcp/client.py`) stays stdlib-only so external scripts and tests can connect to the plugin without installing `mcp`.

## Process, Packaging, and License Boundaries

| Component | Path | License | Runtime | External Constraints |
|-----------|------|---------|---------|----------------------|
| MCP Server | `src/qgis_mcp/` | `Apache-2.0` | Python 3.12 (standalone) | Must never import `qgis`, `PyQt5`, `PyQt6`, `sip`, or `qgis_listener` |
| QGIS Plugin | `qgis_listener/` | `GPL-2.0-or-later` | QGIS embedded Python (3.9+) | Must remain Python 3.9-compatible; `wire.py`, `limits.py`, `token_store.py`, `errors.py`, `constants.py`, `registry.py`, and `credentials.py` stay `qgis`-free |

These invariants are enforced by automated tests:

- `tests/test_packaging.py` ensures the wheel ships only `src/qgis_mcp/` and the sdist excludes `qgis_listener/`, and verifies zero `qgis`/`PyQt*`/`qgis_listener` imports inside `src/qgis_mcp/`.
- `tests/test_py39_compat.py` runs an AST guard against Python 3.10+ syntax across `qgis_listener/`.
- `tests/test_token_parity.py` pins constants and public names between `qgis_listener/token_store.py` and `src/qgis_mcp/token_store.py` (which are installed separately and cannot import each other).
- `tests/test_plugin_structure.py` enforces parity between plugin `@command` methods and server MCP tools, prevents cross-imports between `qgis_listener/handlers/*` mixins, and bounds toolset registration method sizes.

### Version Drift

Because the plugin updates through QGIS Plugin Manager (release ZIP) and the server updates through `uvx`/PyPI, version mismatch between the two halves is normal. The client sends `client_version` in every command envelope; the plugin records seen versions and reports mismatches in `diagnose` without blocking requests. Unknown parameters are rejected by `_dispatch` with the list of accepted parameter names.

## Component Structure

### MCP Server (`src/qgis_mcp/`)

- **`server.py`:** `FastMCP` server bootstrap, per-instance connection pool (`_qgis_connections`), per-instance `asyncio.Lock` and executors, `server_lifespan` teardown, MCP resources (including `qgis://layers`), prompts, and singleflight `layer_id` completion cache.
- **`tools/base.py`:** Shared `ServerContext` and `BaseToolset` base class providing `send()`, `_confirm_destructive()`, `_cache_as_resource()`, and `self.validate()`.
- **`tools/*.py`:** Cohesive domain toolset classes (`LayerToolset`, `FeatureToolset`, `ProcessingToolset`, `ConnectionsToolset`, `ProjectToolset`, `LayoutToolset`, etc.) registered through `tools/__init__.py`.
- **`compound_tools.py`:** Optional grouped mode (`QGIS_MCP_TOOL_MODE=compound`) collapsing granular tools into 27 action-dispatched tools to lower schema overhead.
- **`validation.py`:** Mandatory Pydantic `BaseModel` parameter schemas and `COMMAND_PARAM_MODELS`, enforced both on direct tool calls and inside `validate_batch_commands()`.
- **`protocol.py`:** Wire constants, `BATCH_BLOCKED_COMMANDS`, `SAFE_PROVIDER_PREFIXES`, `RETRYABLE_READ_ONLY_COMMANDS`, and typed transport exceptions (`CommandTimeout`, `PostSendConnectionError`).
- **`client.py`:** Blocking TCP client with pre-send liveness probing (`is_alive()` via zero-timeout `select.select`), zero-copy reads, and cached timeouts.
- **`token_store.py`:** Stat-signature cached reader for the shared per-user token file.

### QGIS Plugin (`qgis_listener/`)

- **`plugin.py`:** QGIS entry point (`classFactory`, toolbar, menu, dock widget).
- **`server.py`:** Non-blocking TCP server (`QgisMCPServer`) using Qt `QSocketNotifier` readiness events with a 25 ms `QTimer` fallback. Owns framing, auth gate, `OutboundBuffer` draining, client version tracking, session journaling, and `@command` dispatch.
- **`handlers/`:** Eleven cohesive domain mixins (`base`, `system`, `project`, `session`, `layers`, `features`, `style`, `canvas`, `processing`, `layout`, `connections`). Domain mixins import package-root helpers with `..` and never import one another.
- **`compat.py`:** Centralized Qt5/Qt6 and QGIS 3.28–4.x enum compatibility layer (e.g., `LAYER_VECTOR`, `WRITER_NO_ERROR`, `LAYOUT_UNIT_MM`, `REQ_NO_GEOMETRY`).
- **`limits.py`:** Authoritative, stdlib-only resource caps and numeric validators enforced independently of the MCP server.
- **`wire.py`:** Length-prefixed framing, `OutboundBuffer`, `BATCH_BLOCKED_COMMANDS`, `SAFE_PROVIDER_PREFIXES`, and recursive Processing parameter checks.
- **`configurator.py`:** MCP client setup dialog and the Security group that generates, rotates, and revokes the shared token file.

## Wire Protocol and Transport Optimizations

Every frame consists of a 4-byte big-endian unsigned integer length prefix (`struct.Struct(">I")`) followed by UTF-8 JSON bytes.

- **Requests:** `{"type": "<command>", "params": {...}, "client_version": "...", "token": "..."}`
- **Responses:** `{"status": "success", "result": ...}` or `{"status": "error", "message": "..."}`

### Framing and Memory Efficiency

- **Plugin outbound queue (`qgis_listener/wire.py`):** `OutboundBuffer` stores a `collections.deque[memoryview]` instead of a single contiguous `bytearray`. `append_frame(payload)` queues the 4-byte header and payload slices without copying bytes and enforces `MAX_OUTBOUND_BYTES = 64 MiB` across the combined header and payload length. Completed chunks are popped immediately on `flush(sock)`.
- **Compact JSON and copy-on-write sanitization (`qgis_listener/server.py`):** Responses serialize with `separators=(",", ":")` and fast-path `allow_nan=False`. When non-finite floats trigger fallback, `_json_safe` uses copy-on-write traversal so clean `dict`/`list`/`tuple` subtrees are reused by identity without cloning.
- **Client reads and writes (`src/qgis_mcp/client.py`):** `_recv_exact` reads directly into a pre-allocated `bytearray` using `recv_into(view[pos:], n - pos)` without capping individual calls at 64 KiB and returns the `bytearray` without copying to `bytes`. On real POSIX sockets with `sendmsg`, `_send_scatter` writes `[header, data]` via scatter-gather I/O without payload concatenation; Windows and mock sockets fall back to `sendall(header + data)`. `_recv_frame` no longer resets `settimeout(None)` after each RPC, avoiding redundant `settimeout` syscalls when consecutive calls share the same timeout.
- **Inbound and outbound size caps:** `MAX_MESSAGE_SIZE = 10 MiB` (inbound request), `MAX_RESPONSE_SIZE = 64 MiB` (outbound/inbound response), `MAX_CLIENTS = 10`.

## Concurrency, Multi-Instance, and Caching

- **Multi-instance isolation (`QGIS_MCP_INSTANCES`):** Connection pools, first-connect retry state, `asyncio.Lock` objects, and thread-pool executors are keyed by instance name so concurrent calls targeting separate QGIS windows never serialize against each other. Compound tool mode exposes no `instance` parameter and refuses to start with more than one configured instance.
- **Fair event-loop tick draining:** `QgisMCPServer.process_server()` drains at most `MAX_FRAMES_PER_TICK = 16` requests or `TICK_TIME_BUDGET = 0.05` seconds per tick in round-robin order so one pipelining client cannot starve other connected clients or freeze the QGIS UI.
- **Timeout and retry safety:** Timeouts raise `CommandTimeout` after closing the socket (preventing stale response desynchronization). Post-send disconnects raise `PostSendConnectionError` and are retried only for commands in `RETRYABLE_READ_ONLY_COMMANDS`; mutations fail fast.
- **Token-file stat caching (`token_store.py`):** Both server and plugin cache the resolved token file contents (and invalid UTF-8 `TokenFileError` messages) keyed by `(st_mtime_ns, st_size, st_ino)`, avoiding steady-state `open()` calls while reflecting rotations and revocations immediately. In `streamable-http` mode, `_send_sync()` resolves the token once per attempt outside the instance lock.
- **Singleflight completions (`src/qgis_mcp/server.py`):** `handle_completion` caches `layer_id` lists for `_COMPLETION_TTL = 10.0s` (including empty projects via a `None` sentinel), serializes concurrent refreshes behind a per-event-loop `asyncio.Lock`, records a cached `ids_only` capability flag for older plugins, uses fail-fast `_COMPLETION_TIMEOUT = 2s` with `retries=1`, and applies a `_COMPLETION_ERROR_TTL = 5.0s` negative cache while QGIS is unreachable or busy.

## Main-Thread Responsiveness and Resource Bounds

Long-running work on the QGIS main thread cooperates with the Qt event loop through two primitives in `qgis_listener/handlers/base.py`:

- **`CooperativeDeadline`:** Monotonic deadline checked inside Python loops, pumping `QCoreApplication.processEvents()` every `EVENT_PUMP_INTERVAL = 0.05s`.
- **`ResponsiveFeedback`:** `QgsFeedback` / `QgsProcessingFeedback` subclass passed into native PyQGIS/Processing APIs (`processing.run`, `QgsRasterCalculator`, `QgsVectorLayerExporter.exportLayer`, `conn.execSql`) that pumps events every 50 ms and requests cancellation past the budget.

For work that may exceed the 60-second `TIMEOUT_LONG` socket budget, `start_processing_job` runs algorithms in `QgsApplication.taskManager()` via `QgsProcessingAlgRunnerTask` and reports state through `get_processing_job` / `cancel_processing_job`.

### Key Resource Caps (`qgis_listener/limits.py`)

| Area | Constant | Default / Cap |
|------|----------|---------------|
| Map rendering (`render_map_base64`) | `MAX_RENDER_PIXELS` | `16,777,216` px (4096 x 4096) |
| Layout / 3D raster exports | `MAX_LAYOUT_EXPORT_PIXELS` | `100,000,000` px (10,000 x 10,000) |
| Raster calculator output | `MAX_RASTER_CALC_PIXELS` | `100,000,000` px (10,000 x 10,000) |
| Layer pagination | `MAX_LAYER_LIMIT` / `MAX_LAYER_OFFSET` | `500` / `100,000` |
| Algorithm & model pagination | `DEFAULT_ALGORITHM_LIMIT` / `MAX_ALGORITHM_LIMIT` | `50` / `500` |
| Feature queries (MCP / plugin) | MCP schema / `MAX_FEATURE_LIMIT` | `50` / `1,000` |
| Batch edits & SQL rows | `MAX_FEATURE_BATCH` / `MAX_SQL_ROWS` | `10,000` / `10,000` |
| Connection table listing | `MAX_CONNECTION_TABLES` | `500` |
| Checkpoints (per-checkpoint / total) | `MAX_CHECKPOINT_MEMORY_FEATURES` / `MAX_CHECKPOINT_TOTAL_FEATURES` | `100,000` / `500,000` features (chunk `1,000`) |
| Cooperative loop budgets | `DEFAULT_LOOP_TIMEOUT` / `LONG_LOOP_TIMEOUT` / `MAX_TIMEOUT` | `25s` / `55s` / `600s` |
| Batch commands | `MAX_BATCH_COMMANDS` / `BATCH_TIME_BUDGET` | `100` commands / `55s` |
| Tracked warnings | `MAX_TRACKED_ERRORS` / `MAX_ERROR_LENGTH` | `10` warnings / `500` chars |

### Data-Path Optimizations

- **Layer listing (`qgis://layers` and `get_layers`):** The `qgis://layers` resource requests `include_counts=False` (skipping `featureCount()` calls, with fallback for older plugins). `get_layers` guards counting loops with `CooperativeDeadline` and sets `counts_truncated: true` if the budget expires rather than aborting.
- **Single-pass filtered queries (`get_layer_features`):** Filtered count and page fetch share one `layer.getFeatures()` scan; rows outside `[offset, offset + limit)` skip attribute and geometry serialization, and `limit == 0` sets `setNoAttributes()` and `REQ_NO_GEOMETRY` when geometry is not required.
- **Attribute/geometry suppression:** `get_unique_values` (`NULL` probe) suppresses attributes and geometry; `execute_sql` (`as_layer=False`) applies `setLimit(limit + 1)` and `REQ_NO_GEOMETRY`.
- **Streaming filtered exports (`export_layer`):** Vector exports with `filter_expression` write directly to disk without intermediate `"memory:"` materialization; combined filter + reprojection streams through `QgsCoordinateTransform` into `QgsVectorFileWriter.create()` with periodic deadline checks.
- **Hoisted batch writes (`add_features`):** `layer.fields()`, geometry type metadata, and field-index lookups are hoisted out of the per-feature loop.
- **Direct provider lookups:** `list_processing_algorithms(provider=...)` and `list_processing_models()` call `registry.providerById()` directly instead of scanning every registered algorithm.
