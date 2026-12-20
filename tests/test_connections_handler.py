"""create_postgresql_connection handler against a stubbed qgis (no QGIS needed).

Regression for #37: the endpoint mode once passed the literal string "auth_config_id"
to QgsDataSourceUri.setConnection, which nothing short of a live database would catch.
"""

import types
from unittest.mock import MagicMock

import pytest


@pytest.fixture(scope="module")
def handlers(plugin_handlers):
    return plugin_handlers.connections


@pytest.fixture(scope="module")
def server_class(handlers, plugin_handlers):
    """The connections mixin combined with HandlerBase, for these tests only.

    Kept local: assigning it onto the shared handlers module, as this fixture
    used to, leaks a test-only class into every module that imports it.
    """

    class Server(handlers.ConnectionHandlers, plugin_handlers.base.HandlerBase):
        pass

    return Server


@pytest.fixture
def qgis(handlers, server_class):
    handlers.QgsApplication.authManager.return_value.configIds.return_value = ["authcfg1"]
    metadata = MagicMock()
    metadata.connections.return_value = {"taken": object()}
    handlers.QgsProviderRegistry.instance.return_value.providerMetadata.return_value = metadata
    uri = handlers.QgsDataSourceUri.return_value
    uri.reset_mock()
    return types.SimpleNamespace(
        server=server_class(), metadata=metadata, uri=uri, error=handlers.CommandError
    )


def test_endpoint_mode_passes_the_auth_config_id(handlers, plugin_handlers, qgis, monkeypatch):
    monkeypatch.delenv("QGIS_MCP_ALLOW_LOCAL_URLS", raising=False)
    monkeypatch.setattr(
        plugin_handlers.base.socket,
        "getaddrinfo",
        lambda host, port, **kw: [(2, 1, 6, "", ("93.184.216.34", port))],
    )
    result = qgis.server.create_postgresql_connection(
        name=" warehouse ",
        connection_mode="endpoint_using_auth_manager",
        host="db.example.test",
        port=5433,
        database="gis",
        auth_config_id="authcfg1",
        ssl_mode="verify_full",
    )
    qgis.uri.setConnection.assert_called_once_with(
        "db.example.test", "5433", "gis", "", "", handlers.URI_SSL_VERIFY_FULL, "authcfg1"
    )
    qgis.metadata.saveConnection.assert_called_once_with(
        qgis.metadata.createConnection.return_value, "warehouse"
    )
    assert result["name"] == "warehouse"
    assert result["port"] == 5433
    assert result["ssl_mode"] == "verify-full"
    assert "service" not in result


def test_service_only_mode_uses_the_service_overload(qgis):
    result = qgis.server.create_postgresql_connection(
        name="prod", connection_mode="service_only", service="prod_gis", database="override"
    )
    qgis.uri.setConnection.assert_called_once_with(
        "prod_gis", "override", "", "", qgis.uri.setConnection.call_args[0][4], ""
    )
    assert result["service"] == "prod_gis"
    assert result["database"] == "override"
    assert "auth_config_id" not in result and "port" not in result


def test_service_with_auth_manager_checks_the_config_exists(qgis):
    with pytest.raises(qgis.error, match="does not exist"):
        qgis.server.create_postgresql_connection(
            name="prod",
            connection_mode="service_using_auth_manager",
            service="prod_gis",
            auth_config_id="nope",
        )


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"connection_mode": "magic"}, "Unknown connection mode"),
        ({"connection_mode": "service_only"}, "service is required"),
        (
            {"connection_mode": "service_using_auth_manager", "service": "s"},
            "auth_config_id is required",
        ),
        (
            {"connection_mode": "service_only", "service": "s", "auth_config_id": "authcfg1"},
            "not used by",
        ),
        ({"connection_mode": "service_only", "service": "s", "host": "h"}, "not used by"),
        (
            {"host": "h", "port": "abc", "database": "d", "auth_config_id": "authcfg1"},
            "port must be an integer",
        ),
        (
            {"host": "h", "port": 0, "database": "d", "auth_config_id": "authcfg1"},
            "port must be an integer",
        ),
        (
            {
                "host": "h",
                "port": 1,
                "database": "d",
                "auth_config_id": "authcfg1",
                "ssl_mode": "x",
            },
            "Unknown SSL",
        ),
        (
            {
                "host": "db' password='leak",
                "port": 5432,
                "database": "d",
                "auth_config_id": "authcfg1",
            },
            "must not contain",
        ),
        (
            {
                "connection_mode": "service_only",
                "service": "svc password=leak",
            },
            "must not contain",
        ),
    ],
)
def test_rejects_bad_parameters_before_touching_qgis(qgis, params, message):
    with pytest.raises(qgis.error, match=message):
        qgis.server.create_postgresql_connection(name="n", **params)
    qgis.uri.setConnection.assert_not_called()


def test_duplicate_name_and_connect_failure(qgis):
    with pytest.raises(qgis.error, match="already exists"):
        qgis.server.create_postgresql_connection(
            name="taken", connection_mode="service_only", service="s"
        )
    qgis.metadata.createConnection.side_effect = RuntimeError("boom")
    with pytest.raises(qgis.error, match=r"service 's'.*boom"):
        qgis.server.create_postgresql_connection(
            name="fresh", connection_mode="service_only", service="s"
        )
    qgis.metadata.saveConnection.assert_not_called()


def test_connection_test_never_opens_the_credentials_dialog(handlers, qgis):
    """QgsPostgresConn prompts on any libpq refusal; the quiet instance must be in place during the test."""
    import qgis_listener.credentials as creds_mod

    seen = []

    def create_connection(*_):
        seen.append(creds_mod.QgsCredentials.instance())
        return MagicMock()

    qgis.metadata.createConnection.side_effect = create_connection
    qgis.server.create_postgresql_connection(
        name="fresh", connection_mode="service_only", service="s"
    )
    assert isinstance(seen[0], handlers._QuietCredentials)
    assert creds_mod.QgsCredentials.instance() == "gui-dialog"
    qgis.metadata.createConnection.side_effect = RuntimeError("refused")
    with pytest.raises(qgis.error, match="refused"):
        qgis.server.create_postgresql_connection(
            name="fresh", connection_mode="service_only", service="s"
        )
    assert creds_mod.QgsCredentials.instance() == "gui-dialog"


@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        ("dbname='gis' password='secret' host=db", "dbname='gis' password=*** host=db"),
        (r"dbname='gis' password='se\'cret' host=db", "dbname='gis' password=*** host=db"),
        ('dbname="gis" password="se\\"cret"', 'dbname="gis" password=***'),
        ("host=db sslpassword=secret port=5432", "host=db sslpassword=*** port=5432"),
        ("host=db pwd=secret", "host=db pwd=***"),
        (
            "https://alice:s3cr3t@tiles.example.test/{z}/{x}/{y}.png",
            "https://alice:***@tiles.example.test/{z}/{x}/{y}.png",
        ),
        (
            "https://alice:p@ss@tiles.example.test/{z}/{x}/{y}.png",
            "https://alice:***@tiles.example.test/{z}/{x}/{y}.png",
        ),
        (
            "https://:tok3n@tiles.example.test/{z}/{x}/{y}.png",
            "https://:***@tiles.example.test/{z}/{x}/{y}.png",
        ),
        (
            "https://tiles.example.test/map?apikey=KEY_01&token=TOK_02&layer=roads#top",
            "https://tiles.example.test/map?apikey=***&token=***&layer=roads#top",
        ),
        (
            "https://tiles.example.test/map?apikey=KEY_01%26token=TOK_02%26z=10",
            "https://tiles.example.test/map?apikey=***%26token=***%26z=10",
        ),
        (
            "https://api.example.test/v1?api_key=AK_01&access_token=AT_02&secret=SEC_03#frag",
            "https://api.example.test/v1?api_key=***&access_token=***&secret=***#frag",
        ),
        (
            "type=xyz&url=https://tiles.example.test/{z}/{x}/{y}.png&http-header:Authorization=Bearer%20tok123&zmax=18",
            "type=xyz&url=https://tiles.example.test/{z}/{x}/{y}.png&http-header:Authorization=***&zmax=18",
        ),
        (
            "url=https://wms.example.test/ows http-header:Authorization=Bearer tok123 layers=roads",
            "url=https://wms.example.test/ows http-header:Authorization=*** layers=roads",
        ),
        (
            "url=https://wms.example.test/ows http-header:Authorization='Basic dXNlcjpwYXNz' layers=roads",
            "url=https://wms.example.test/ows http-header:Authorization=*** layers=roads",
        ),
        (
            "https://tiles.example.test/map?bypass=true&format=png",
            "https://tiles.example.test/map?bypass=true&format=png",
        ),
        (
            "https://tiles.example.test/map?compass=north&layers=roads&zmax=18",
            "https://tiles.example.test/map?compass=north&layers=roads&zmax=18",
        ),
        (
            "host=db pg_password=SECRET_PG auth_passwd=SECRET_PW db_pass=SECRET_DB my-api-key=SECRET_AK",
            "host=db pg_password=*** auth_passwd=*** db_pass=*** my-api-key=***",
        ),
        (
            "https://api.example.test/oauth?client_secret=SEC_1&refresh_token=TOK_2&bypass=true",
            "https://api.example.test/oauth?client_secret=***&refresh_token=***&bypass=true",
        ),
        (
            "type=xyz&url=https://tiles.example.test/map?api_key%3DCANARY_PERCENT_EQ%26layers%3Droads",
            "type=xyz&url=https://tiles.example.test/map?api_key%3D***%26layers%3Droads",
        ),
        (
            "https://tiles.example.test/map?token%3dtok_lower&format=png",
            "https://tiles.example.test/map?token%3d***&format=png",
        ),
        (
            "type=xyz&http-header:cookie=CANARY_COOKIE&http-header:set-cookie=sid=CANARY_SET"
            "&http-header:x-api-key=CANARY_X_API_KEY&http-header:x-auth-token=Bearer CANARY_TOK"
            "&http-header:proxy-authorization=Basic%20CANARY_PROXY&http-header:user-agent=QGIS/3.34",
            "type=xyz&http-header:cookie=***&http-header:set-cookie=***"
            "&http-header:x-api-key=***&http-header:x-auth-token=***"
            "&http-header:proxy-authorization=***&http-header:user-agent=QGIS/3.34",
        ),
        (
            "url=https://wms.example.test/ows&http-header%3ax-api-key%3dCANARY_ENC&format=png",
            "url=https://wms.example.test/ows&http-header%3ax-api-key%3d***&format=png",
        ),
        (None, ""),
        (12345, "12345"),
    ],
)
def test_redact_uri_leaves_no_secret_behind(server_class, uri, expected):
    """An escaped quote once ended the match early and leaked the tail of the value."""
    assert server_class._redact_uri(uri) == expected


def test_list_connections_redacts_uri_secrets(handlers, qgis):
    conn = MagicMock()
    conn.uri.return_value = (
        "url=https://tiles.example.test/map?apikey=SECRET_KEY_1&access_token=SECRET_TOK_2"
        "&http-header:Authorization=Bearer%20SECRET_HDR_3&format=png"
    )
    qgis.metadata.connections.return_value = {"secured": conn}

    result = qgis.server.list_connections(provider="postgres")

    uri = result["connections"][0]["uri"]
    for marker in ("SECRET_KEY_1", "SECRET_TOK_2", "SECRET_HDR_3"):
        assert marker not in uri
    assert "apikey=***" in uri
    assert "access_token=***" in uri
    assert "http-header:Authorization=***" in uri
    assert "&format=png" in uri


def test_hardened_uri_redaction_across_connections_layers_and_journal(plugin_handlers, qgis):
    from qgis_listener.server import QgisMCPServer

    test_uri = (
        "type=xyz&url=https://tiles.example.test/map?api_key%3DCANARY_PERCENT_EQ"
        "&client_secret=CANARY_CLIENT_SECRET&refresh_token=CANARY_REFRESH_TOKEN"
        "&http-header:cookie=CANARY_COOKIE&http-header:x-api-key=CANARY_X_API_KEY"
        "&http-header:proxy-authorization=Basic%20CANARY_PROXY_AUTH&bypass=true"
    )
    canaries = (
        "CANARY_PERCENT_EQ",
        "CANARY_CLIENT_SECRET",
        "CANARY_REFRESH_TOKEN",
        "CANARY_COOKIE",
        "CANARY_X_API_KEY",
        "CANARY_PROXY_AUTH",
    )

    conn = MagicMock()
    conn.uri.return_value = test_uri
    qgis.metadata.connections.return_value = {"wms_conn": conn}
    conn_uri = qgis.server.list_connections(provider="wms")["connections"][0]["uri"]

    class LayerServer(plugin_handlers.layers.LayerHandlers, plugin_handlers.base.HandlerBase):
        pass

    layer = MagicMock()
    layer.id.return_value = "layer_1"
    layer.name.return_value = "tiles"
    layer.source.return_value = test_uri
    layer.providerType.return_value = "wms"
    layer.isValid.return_value = True
    layer.crs.return_value.authid.return_value = "EPSG:3857"
    layer_server = LayerServer()
    layer_server._layer = lambda _lid: layer
    layer_server._get_layer_type = lambda _l: "raster"
    layer_server._extent_dict = lambda _e: {}
    layer_source = layer_server.get_layer_info(layer_id="layer_1")["source"]

    journal_url = QgisMCPServer._sanitize_journal_params("add_raster_layer", {"url": test_uri})[
        "url"
    ]

    for redacted in (conn_uri, layer_source, journal_url):
        for canary in canaries:
            assert canary not in redacted
        assert "api_key%3D***" in redacted
        assert "client_secret=***" in redacted
        assert "refresh_token=***" in redacted
        assert "http-header:cookie=***" in redacted
        assert "http-header:x-api-key=***" in redacted
        assert "http-header:proxy-authorization=***" in redacted
        assert "&bypass=true" in redacted


@pytest.mark.parametrize(
    ("params", "geometry_column"),
    [({"geometry_column": "geom", "primary_key": "gid"}, "geom"), ({}, "detected")],
)
def test_table_layer_uri_names_the_geometry_column(handlers, qgis, params, geometry_column):
    """#53: tableUri() alone loaded PostGIS tables as geometryless layers."""
    conn = MagicMock()
    conn.providerKey.return_value = "postgres"
    conn.table.return_value.geometryColumn.return_value = "detected"
    qgis.server._connection = lambda *_: conn
    handlers.QgsVectorLayer.reset_mock()
    qgis.server.add_layer_from_connection(
        provider="postgres", connection="c", schema="admin", table="regions", **params
    )
    handlers.QgsDataSourceUri.assert_called_with(conn.tableUri.return_value)
    qgis.uri.setGeometryColumn.assert_called_once_with(geometry_column)
    if "primary_key" in params:
        qgis.uri.setKeyColumn.assert_called_once_with("gid")
    else:
        qgis.uri.setKeyColumn.assert_not_called()
    handlers.QgsVectorLayer.assert_called_once_with(
        qgis.uri.uri.return_value, "regions", "postgres"
    )


def test_list_connection_tables_catches_provider_connection_exception(handlers, qgis):
    conn = MagicMock()
    conn.capabilities.return_value = 0
    conn.tables.side_effect = handlers.QgsProviderConnectionException("password expired")
    qgis.server._connection = lambda *_: conn

    with pytest.raises(qgis.error, match=r"Failed to list tables from 'pg'.*password expired"):
        qgis.server.list_connection_tables(provider="postgres", connection="pg")


@pytest.mark.parametrize(
    ("kwargs", "method_name", "expected_target"),
    [
        ({"sql": "SELECT 1"}, "createSqlVectorLayer", "query 'SELECT 1'"),
        ({"table": "regions"}, "tableUri", "table 'regions'"),
    ],
)
def test_add_layer_from_connection_catches_provider_connection_exception(
    handlers, qgis, kwargs, method_name, expected_target
):
    conn = MagicMock()
    conn.capabilities.return_value = handlers.CONN_CAP_SQL_LAYERS
    getattr(conn, method_name).side_effect = handlers.QgsProviderConnectionException(
        "FATAL: authentication failed"
    )
    qgis.server._connection = lambda *_: conn

    with pytest.raises(
        qgis.error, match=f"Failed to load {expected_target}.*authentication failed"
    ):
        qgis.server.add_layer_from_connection(provider="postgres", connection="pg", **kwargs)


@pytest.mark.parametrize(
    ("layer_error", "expected_suffix"),
    [
        ("connection refused", ": connection refused"),
        ("", ""),
    ],
)
def test_add_layer_from_connection_handles_none_data_provider(
    handlers, qgis, layer_error, expected_suffix
):
    conn = MagicMock()
    conn.providerKey.return_value = "ogr"
    conn.tableUri.return_value = "/tmp/missing.gpkg|layername=regions"
    qgis.server._connection = lambda *_: conn

    invalid_layer = MagicMock()
    invalid_layer.isValid.return_value = False
    invalid_layer.dataProvider.return_value = None
    invalid_layer.error.return_value.summary.return_value = layer_error
    handlers.QgsVectorLayer.return_value = invalid_layer

    try:
        with pytest.raises(qgis.error) as exc_info:
            qgis.server.add_layer_from_connection(
                provider="ogr", connection="gpkg", table="regions"
            )
    finally:
        handlers.QgsVectorLayer.return_value = MagicMock()

    assert str(exc_info.value) == f"Failed to load table 'regions' from 'gpkg'{expected_suffix}"


def test_add_layer_from_connection_handles_none_layer(handlers, qgis):
    conn = MagicMock()
    conn.capabilities.return_value = handlers.CONN_CAP_SQL_LAYERS
    conn.createSqlVectorLayer.return_value = None
    qgis.server._connection = lambda *_: conn

    with pytest.raises(qgis.error, match=r"^Failed to load query 'SELECT 1' from 'pg'$"):
        qgis.server.add_layer_from_connection(provider="postgres", connection="pg", sql="SELECT 1")


def test_probe_connection_adds_auth_hint_when_credentials_refused(handlers, qgis):
    import qgis_listener.credentials as creds_mod

    def refuse_creds(*_):
        ok, _, _ = creds_mod.QgsCredentials.instance().request("pg", "", "", "Login required")
        assert ok is False
        raise RuntimeError("no password supplied")

    qgis.metadata.createConnection.side_effect = refuse_creds
    with pytest.raises(qgis.error, match="credential prompt was suppressed"):
        qgis.server.create_postgresql_connection(
            name="fresh", connection_mode="service_only", service="s"
        )
    assert creds_mod.QgsCredentials.instance() == "gui-dialog"

    def refuse_master(*_):
        ok, _ = creds_mod.QgsCredentials.instance().requestMasterPassword("")
        assert ok is False
        raise RuntimeError("auth db locked")

    qgis.metadata.createConnection.side_effect = refuse_master
    with pytest.raises(qgis.error, match="master password prompt was suppressed"):
        qgis.server.create_postgresql_connection(
            name="fresh", connection_mode="service_only", service="s"
        )
    assert creds_mod.QgsCredentials.instance() == "gui-dialog"


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "10.0.0.5",
        "192.168.1.10",
        "169.254.169.254",
        "::1",
        "[::1]",
        "fe80::1",
        "[fe80::1]",
        "fe80::1%eth0",
        "[fe80::1%eth0]",
        "::ffff:169.254.169.254",
        "[::ffff:169.254.169.254]",
        "::ffff:127.0.0.1",
        "0.0.0.0",
        "224.0.0.1",
    ],
)
def test_create_postgresql_connection_blocks_disallowed_ip_literals_by_default(
    qgis, monkeypatch, host
):
    monkeypatch.delenv("QGIS_MCP_ALLOW_LOCAL_URLS", raising=False)
    with pytest.raises(qgis.error, match="PostgreSQL host target address is not allowed"):
        qgis.server.create_postgresql_connection(
            name="probe",
            connection_mode="endpoint_using_auth_manager",
            host=host,
            port=5432,
            database="gis",
            auth_config_id="authcfg1",
        )
    qgis.metadata.createConnection.assert_not_called()
    qgis.metadata.saveConnection.assert_not_called()


@pytest.mark.parametrize(
    "resolved_ip",
    ["127.0.0.1", "10.0.0.5", "169.254.169.254", "::1", "::ffff:169.254.169.254"],
)
def test_create_postgresql_connection_blocks_hostnames_resolving_to_disallowed_ips(
    plugin_handlers, qgis, monkeypatch, resolved_ip
):
    monkeypatch.delenv("QGIS_MCP_ALLOW_LOCAL_URLS", raising=False)
    monkeypatch.setattr(
        plugin_handlers.base.socket,
        "getaddrinfo",
        lambda host, port, **kw: [(2, 1, 6, "", (resolved_ip, port))],
    )
    with pytest.raises(qgis.error, match="PostgreSQL host target address is not allowed"):
        qgis.server.create_postgresql_connection(
            name="probe",
            connection_mode="endpoint_using_auth_manager",
            host="internal.example.test",
            port=5432,
            database="gis",
            auth_config_id="authcfg1",
        )
    qgis.metadata.createConnection.assert_not_called()
    qgis.metadata.saveConnection.assert_not_called()


def test_create_postgresql_connection_allows_local_hosts_when_opted_in_but_blocks_metadata(
    qgis, monkeypatch
):
    monkeypatch.setenv("QGIS_MCP_ALLOW_LOCAL_URLS", "1")
    for allowed_host in ("127.0.0.1", "[::1]", "10.0.0.5"):
        qgis.metadata.createConnection.reset_mock()
        result = qgis.server.create_postgresql_connection(
            name="local_pg",
            connection_mode="endpoint_using_auth_manager",
            host=allowed_host,
            port=5432,
            database="gis",
            auth_config_id="authcfg1",
        )
        assert result["ok"] is True
        qgis.metadata.createConnection.assert_called_once()

    for blocked_host in (
        "169.254.169.254",
        "[::ffff:169.254.169.254]",
        "[fe80::1]",
        "fe80::1%eth0",
        "0.0.0.0",
        "::",
        "224.0.0.1",
        "240.0.0.1",
    ):
        qgis.metadata.createConnection.reset_mock()
        with pytest.raises(qgis.error, match="PostgreSQL host target address is not allowed"):
            qgis.server.create_postgresql_connection(
                name="meta_pg",
                connection_mode="endpoint_using_auth_manager",
                host=blocked_host,
                port=80,
                database="gis",
                auth_config_id="authcfg1",
            )
        qgis.metadata.createConnection.assert_not_called()


def test_create_postgresql_connection_blocks_dns_errors_and_timeouts_before_probe(
    plugin_handlers, qgis, monkeypatch
):
    import socket
    import threading

    monkeypatch.delenv("QGIS_MCP_ALLOW_LOCAL_URLS", raising=False)

    def fail_dns(host, port, **kw):
        raise socket.gaierror("name or service not known")

    monkeypatch.setattr(plugin_handlers.base.socket, "getaddrinfo", fail_dns)
    with pytest.raises(qgis.error, match="Could not resolve host in PostgreSQL host"):
        qgis.server.create_postgresql_connection(
            name="unresolvable",
            connection_mode="endpoint_using_auth_manager",
            host="nonexistent.example.test",
            port=5432,
            database="gis",
            auth_config_id="authcfg1",
        )
    qgis.metadata.createConnection.assert_not_called()

    release = threading.Event()

    def slow_dns(host, port, **kw):
        release.wait(2.0)
        return [(2, 1, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(plugin_handlers.base.socket, "getaddrinfo", slow_dns)
    monkeypatch.setattr(plugin_handlers.base.HandlerBase, "_DNS_TIMEOUT", 0.05)
    monkeypatch.setattr(plugin_handlers.base.HandlerBase, "_DNS_TOTAL_BUDGET", 0.05)
    try:
        with pytest.raises(qgis.error, match="DNS lookup timed out"):
            qgis.server.create_postgresql_connection(
                name="slow",
                connection_mode="endpoint_using_auth_manager",
                host="slow.example.test",
                port=5432,
                database="gis",
                auth_config_id="authcfg1",
            )
        qgis.metadata.createConnection.assert_not_called()
    finally:
        release.set()


def test_create_postgresql_connection_blocks_multihost_with_disallowed_target(
    plugin_handlers, qgis, monkeypatch
):
    monkeypatch.delenv("QGIS_MCP_ALLOW_LOCAL_URLS", raising=False)
    monkeypatch.setattr(
        plugin_handlers.base.socket,
        "getaddrinfo",
        lambda host, port, **kw: [(2, 1, 6, "", ("93.184.216.34", port))],
    )
    with pytest.raises(qgis.error, match="PostgreSQL host target address is not allowed"):
        qgis.server.create_postgresql_connection(
            name="multi",
            connection_mode="endpoint_using_auth_manager",
            host="db.example.test,169.254.169.254",
            port=5432,
            database="gis",
            auth_config_id="authcfg1",
        )
    qgis.metadata.createConnection.assert_not_called()
