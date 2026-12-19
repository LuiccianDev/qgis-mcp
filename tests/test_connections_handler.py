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


def test_endpoint_mode_passes_the_auth_config_id(handlers, qgis):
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


def _make_fake_table(name, schema="public"):
    tbl = MagicMock()
    tbl.tableName.return_value = name
    tbl.schema.return_value = schema
    tbl.geometryColumn.return_value = "geom"
    tbl.primaryKeyColumns.return_value = ["id"]
    tbl.comment.return_value = ""
    tbl.crsList.return_value = []
    tbl.flags.return_value = 0
    return tbl


def test_list_connection_tables_returns_truncation_metadata_and_honors_limit(handlers, qgis):
    conn = MagicMock()
    conn.capabilities.return_value = 0
    conn.tables.return_value = [_make_fake_table(f"t{i}") for i in range(4)]
    qgis.server._connection = lambda *_: conn

    # Bounded limit truncates cleanly
    res = qgis.server.list_connection_tables(
        provider="postgres", connection="pg", schema="public", limit=2
    )
    assert res["count"] == 2
    assert res["total_count"] == 4
    assert res["truncated"] is True
    assert [t["name"] for t in res["tables"]] == ["t0", "t1"]

    # Zero limit returns empty list with truncated=True when tables exist
    zero = qgis.server.list_connection_tables(
        provider="postgres", connection="pg", schema="public", limit=0
    )
    assert zero["tables"] == []
    assert zero["count"] == 0
    assert zero["total_count"] == 4
    assert zero["truncated"] is True

    # Default limit returns all 4 tables without truncation
    all_tables = qgis.server.list_connection_tables(
        provider="postgres", connection="pg", schema="public"
    )
    assert all_tables["count"] == 4
    assert all_tables["total_count"] == 4
    assert all_tables["truncated"] is False


def test_list_connection_tables_enforces_limit_cap_and_deadline(
    handlers, plugin_handlers, qgis, monkeypatch
):
    from qgis_listener.limits import MAX_CONNECTION_TABLES

    conn = MagicMock()
    conn.capabilities.return_value = 0
    conn.tables.return_value = [_make_fake_table(f"t{i}") for i in range(3)]
    qgis.server._connection = lambda *_: conn

    # Limit above cap rejected before touching connection
    conn.tables.reset_mock()
    with pytest.raises(qgis.error, match="limit"):
        qgis.server.list_connection_tables(
            provider="postgres", connection="pg", limit=MAX_CONNECTION_TABLES + 1
        )
    conn.tables.assert_not_called()

    # CooperativeDeadline expiry raises CommandError
    ticks = iter([0.0, 0.0, 100.0])
    monkeypatch.setattr(plugin_handlers.base.time, "monotonic", lambda: next(ticks))
    with pytest.raises(qgis.error, match="list_connection_tables timed out"):
        qgis.server.list_connection_tables(provider="postgres", connection="pg", schema="public")
