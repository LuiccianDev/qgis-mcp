# Security Model

This document describes the trust boundaries, threat model, and defense-in-depth controls implemented across both `src/qgis_mcp/` (MCP Server) and `qgis_listener/` (QGIS Plugin).

## Trust Boundaries

Luiccian QGIS MCP treats **all inputs arriving at MCP tools and raw TCP sockets as untrusted**, even on loopback. Because the plugin can also be accessed directly by local processes without going through the MCP server, security boundaries are enforced independently in `qgis_listener/` as the authoritative gate, with matching fail-fast checks in `src/qgis_mcp/validation.py` and `src/qgis_mcp/protocol.py`.

```mermaid
flowchart TD
    Agent["Agent / LLM Input (Untrusted)"] --> ServerGate["MCP Server Gate: Pydantic validation.py + destructiveHint + BATCH_BLOCKED_COMMANDS"]
    ServerGate -->|"Optional streamable-http check"| Transport["TCP Socket (4-byte length prefix, 10 MiB inbound cap)"]
    DirectClient["Direct Local TCP Client"] --> Transport
    Transport --> AuthGate["Plugin Auth Gate: constant-time compare + MAX_AUTH_FAILURES=5"]
    AuthGate --> PluginGate["Plugin Authoritative Gate: local path validator, SSRF host checks, AST expression denylist, provider allowlist, setting blocklists, URI/log redaction"]
    PluginGate --> Resources["OS Filesystem / Network / Database / PyQGIS"]
```

## Defense-in-Depth Controls

| Threat Class | Primary Controls | Server Enforcement | Plugin Enforcement (Authoritative) |
|---|---|---|---|
| Unauthorized socket access | Shared secret token (`QGIS_MCP_TOKEN` or per-user file), constant-time comparison, disconnect after `MAX_AUTH_FAILURES = 5` | `src/qgis_mcp/token_store.py`, `src/qgis_mcp/server.py` | `qgis_listener/token_store.py`, `qgis_listener/server.py` |
| Unauthenticated HTTP proxying | Refuses `streamable-http` commands when a token is active without `QGIS_MCP_ALLOW_UNAUTHENTICATED_HTTP=1` | `_ensure_http_transport_safe()` | N/A |
| SSRF (web layers & PostgreSQL) | Multi-pass unquoting of WMS/WFS `url=` and `type=xyz`, IP classification (blocks link-local metadata, multicast, reserved, unspecified), bounded DNS resolution, opt-in `QGIS_MCP_ALLOW_LOCAL_URLS` | `AddWebLayerParams` / host parameter checks | `_extract_web_url_targets`, `_validate_http_url`, `_validate_host` |
| UNC / SMB leaks, `/vsi*`, remote URIs, `authcfg=` injection | Unified multi-pass unquoting path validator across file-reading and file-writing commands; symlink checks on output stat/utime | `_validate_local_file_path`, `_validate_local_output_path`, `_validate_local_layer_path` | `HandlerBase._validate_local_file_path`, `HandlerBase._validate_local_output_path`, `LayerHandlers._validate_local_source` |
| Secret exposure in settings, URIs, and logs | Substring/segment setting blocklists, broadened URI secret and header redaction, message log redaction | `SettingKeyParams` (parity-tested) | `system.py` blocklists, `HandlerBase._redact_uri`, `_capture_message`, `get_message_log` |
| Unsafe expression evaluation | Case-insensitive denylist of 9 built-in functions exposing env secrets, dynamic eval, or filesystem probes | `_validate_expression_safety` (fail-fast regex) | `HandlerBase._check_safe_expression` (authoritative AST walk) |
| Arbitrary Processing side effects | Safe-provider allowlist (`native:`, `qgis:`, `3d:`), recursive nested parameter inspection, output symlink checks | `src/qgis_mcp/protocol.py` (`is_high_risk_algorithm`) | `qgis_listener/wire.py` (`find_unsafe_processing_parameter`), `ProcessingHandlers._validate_processing_parameters` |
| Confirmation bypass via `batch` | Shared `BATCH_BLOCKED_COMMANDS` including `batch`, `execute_code`, `save_project`, `export_layer`, `create_postgresql_connection`, `run_model` | `validate_batch_commands()` | `QgisMCPServer` batch dispatch (`wire.BATCH_BLOCKED_COMMANDS`) |
| Resource exhaustion / UI freeze | Strict pixel, batch, feature, checkpoint, table, and pagination caps; monotonic deadlines and `ResponsiveFeedback` | Pydantic bounds and `TIMEOUT_LONG` + 5 s grace | `qgis_listener/limits.py`, `CooperativeDeadline`, `ResponsiveFeedback` |

## Authentication and Token Storage

- **Default mode:** By default the plugin binds to `localhost:9878` with no authentication. Any local process able to reach that port can invoke commands including `execute_code`.
- **Non-loopback binding:** Binding the plugin to any non-loopback interface **requires** a token from either `QGIS_MCP_TOKEN` or the shared token file; the server refuses to start otherwise.
- **Resolution order:** `QGIS_MCP_TOKEN` environment variable overrides the per-user token file (`%APPDATA%\qgis-mcp\token` on Windows, `$XDG_CONFIG_HOME/qgis-mcp/token` or `~/.config/qgis-mcp/token` elsewhere).
- **Safe caching and rotation:** Both `token_store.py` modules cache file contents (and invalid UTF-8 `TokenFileError` states) keyed by `(st_mtime_ns, st_size, st_ino)`. Rotating or revoking the token inside the plugin's Configurator takes effect on the next command without restarting either process.
- **Token file creation:** `write_token()` creates exclusive temporary files with restricted permissions before atomically replacing the target via `os.replace()`.
- **Brute-force protection:** Tokens are compared in constant time; a client exceeding `MAX_AUTH_FAILURES = 5` consecutive invalid tokens is disconnected.

## SSRF Protection

### Web Layers (`add_web_layer`)

`LayerHandlers._validate_web_source` decodes raw, percent-encoded, and HTML-entity-encoded forms (up to `_MAX_UNQUOTE_PASSES = 5`):

- Rejects `type=xyz` (raw or encoded) when `service == "wms"`.
- Extracts every unique `url=` target via both regex and `urllib.parse.parse_qsl(..., keep_blank_values=True)` for WMS, and quoted/unquoted `url=` values for WFS.
- Resolves hostnames off-thread with bounded DNS timeout and distinct-host caps, then checks every IP literal and resolved IP (including IPv4-mapped IPv6 forms).

### PostgreSQL Connections (`create_postgresql_connection`)

- **No passwords accepted:** `create_postgresql_connection` accepts only `connection_mode` values `endpoint_using_auth_manager`, `service_using_auth_manager`, or `service_only` (credentials come from QGIS Authentication Manager and/or `pg_service.conf`).
- **Endpoint validation:** In `endpoint_using_auth_manager` mode, `HandlerBase._validate_host` validates single hosts, bracketed/zone-scoped IPv6 literals, and comma-separated libpq multi-host lists before creating `QgsDataSourceUri` or probing the database.
- **Confirmation and batch block:** Marked `destructiveHint=True`, gated with `_confirm_destructive`, and listed in `BATCH_BLOCKED_COMMANDS`.

### Local and Private Address Policy (`QGIS_MCP_ALLOW_LOCAL_URLS`)

| Address Range | Default (`unset` / off) | With `QGIS_MCP_ALLOW_LOCAL_URLS=1` |
|---|---|---|
| Loopback (`127.0.0.0/8`, `::1`) | Blocked | Allowed |
| RFC 1918 private (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`) | Blocked | Allowed |
| Link-local metadata (`169.254.0.0/16`, `fe80::/10`) | Blocked | Blocked |
| Multicast, reserved (non-loopback), unspecified (`0.0.0.0`, `::`) | Blocked | Blocked |

## Local Path Validation

To prevent Windows UNC SMB/NTLM leaks, GDAL remote virtual-filesystem access (`/vsi*`), credential injection (`authcfg=`), inline XML definitions, remote driver prefixes, and control-character injection, both sides use unified validators:

- **Plugin:** `HandlerBase._validate_local_file_path` and `HandlerBase._validate_local_output_path` (strict preset enabling `check_vsi`, `check_authcfg`, `check_inline_xml`, and `check_remote_drivers`).
- **Server:** `_validate_local_file_path` and `_validate_local_output_path` in `src/qgis_mcp/validation.py`.
- **Covered handlers:** `apply_style_qml`, `save_style_qml`, `export_layout`, `export_atlas`, `export_layer`, `load_project`, `create_new_project`, `save_project`, `run_model` (canonicalized regular `.model3` check), `render_map_base64`, `raster_calculator`, `zonal_statistics`, `spatial_join`, and `add_layout_picture`.
- **Local layer sources (`add_vector_layer`, `add_raster_layer`):** `_validate_local_source` and `_validate_local_layer_path` additionally block query-string/chained `/vsi*` paths (e.g., `/vsis3?...`, `/vsizip//vsis3?...`), non-`localhost` `file://` authorities, mixed-slash UNC paths (`\/`, `/\`), and remote GDAL/OGR driver prefixes while preserving Windows drive letters (`C:\...`), `memory:` URIs, and local subdatasets (`GPKG:...`, `NETCDF:...`).

## Expression AST Denylist

Built-in QGIS expressions can leak environment secrets or probe the filesystem. `HandlerBase._check_safe_expression` walks the parsed `QgsExpression` AST (keeping the `QgsExpression` alive during traversal for QGIS 4 safety) and fails closed on parse errors, null root nodes, or invalid function indices.

Blocked functions (case-insensitive):

- `env`
- `eval`
- `eval_template`
- `file_exists`
- `file_size`
- `is_file`
- `is_directory`
- `file_is_readable`
- `file_is_writable`

Benign pure-string helpers (`file_name`, `file_base_name`, `file_suffix`, `file_path`) and standard GIS functions (`area`, `length`, `aggregate`, etc.) remain allowed. Enforced in `_check_filter_expression`, `evaluate_expression`, and `validate_expression`, paired with fail-fast Pydantic checks in `src/qgis_mcp/validation.py`.

## Processing Allowlist and Parameter Inspection

- **Safe-provider allowlist (`SAFE_PROVIDER_PREFIXES`):** Both `src/qgis_mcp/protocol.py` and `qgis_listener/wire.py` classify only `native:`, `qgis:`, and `3d:` as safe by default (excluding `HIGH_RISK_ALGORITHMS` such as `native:filedownloader` and SQL/DB import substrings in `HIGH_RISK_ALGORITHM_SUBSTRINGS`). Unlisted third-party providers (e.g., `gdal:`, `grass:`, `saga:`, `script:`, `model:`, `r:`, `wbt:`) are treated as high-risk and blocked from `batch`.
- **Recursive parameter inspection:** `find_unsafe_processing_parameter` traverses nested `dict`/`list`/`tuple` parameters with multi-pass unquoting and rejects null bytes, `authcfg=`, inline XML, UNC paths, non-`file://` URI schemes, `/vsi*` paths, and remote GDAL/OGR driver prefixes before `_run_alg`, `start_processing_job`, or `execute_processing_batch` executes.
- **Output file guards:** `_output_paths`, `_output_files_before`, and `_unchanged_outputs` reject symlinks (`os.path.islink`), non-regular files (`stat.S_ISREG` via `os.lstat`), UNC paths, and remote URIs before touching timestamps.

## Secret Redaction and Setting Filters

- **URI redaction (`HandlerBase._redact_uri`):** Redacts userinfo credentials, prefixed secret keys (`sslpassword`, `password`, `passwd`, `pwd`, `secret`, `token`, `apikey`, `api_key`, `api-key`, and delimited `pass`) with literal `=` or encoded `%3d` separators, and sensitive HTTP headers (`http-header:` / `http-header%3a` containing `auth`, `cookie`, `token`, `secret`, or `key`), while leaving benign parameters such as `bypass=true` intact.
- **Message logs:** `SystemHandlers._capture_message` and `get_message_log` apply `_redact_uri` on capture and on read.
- **Setting key blocklists:** Both `src/qgis_mcp/validation.py` and `qgis_listener/handlers/system.py` maintain identical blocklists (enforced by tests) covering credential substrings (`authorization`, `cookie`, `password`, `private_key`, etc.) and connection credential segments (`http-header`, `http-headers`, `authcfg`, `user`, `password`, etc.).

## Destructive Confirmation and Batch Isolation

- MCP tools carry `ToolAnnotations(destructiveHint=True)` so clients can apply their own confirmation gate.
- `_confirm_destructive` skips server-side elicitation by default because double-prompting encourages click-through. Setting `QGIS_MCP_AUTO_CONFIRM=0` (or `false`/`no`/`off`) re-enables server-side elicitation.
- When `QGIS_MCP_AUTO_CONFIRM` requires elicitation and `ctx.elicit()` raises `NoBackChannelError` (no server-initiated request channel), `_confirm_destructive` fails closed by raising `ToolError`.
- `BATCH_BLOCKED_COMMANDS` is enforced identically on both server (`src/qgis_mcp/protocol.py`) and plugin (`qgis_listener/wire.py`) so direct TCP clients cannot wrap destructive or high-risk commands inside `batch`.

## Reporting Security Issues

If you discover a vulnerability, do not open a public issue containing exploit details. Report it privately through GitHub Security Advisories for this repository with reproduction steps, affected version (server and/or plugin), and impact.
