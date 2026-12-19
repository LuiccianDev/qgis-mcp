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


def test_import_layer_to_connection_passes_responsive_feedback_and_pumps_events(
    handlers, qgis, plugin_handlers, monkeypatch
):
    from qgis_listener.limits import LONG_LOOP_TIMEOUT

    layer = MagicMock()
    layer.isSpatial.return_value = True
    layer.featureCount.return_value = 250
    qgis.server._get_vector_layer = lambda _lid: layer

    conn = MagicMock()
    conn.providerKey.return_value = "postgres"
    conn.tableExists.return_value = False
    conn.uri.return_value = "dbname='gis'"
    qgis.server._connection = lambda *_: conn

    now = [100.0]
    monkeypatch.setattr(plugin_handlers.base.time, "monotonic", lambda: now[0])
    process_events = plugin_handlers.base.QCoreApplication.processEvents
    process_events.reset_mock()

    captured = {}

    def fake_export(lyr, uri, pkey, crs, only_selected, options, feedback=None):
        captured["feedback"] = feedback
        # Simulate feature export progress ticks across 50ms pump intervals.
        feedback.setProgress(10)
        now[0] += 0.02  # within 50ms throttle window -> no pump
        feedback.setProgress(25)
        now[0] += 0.05  # past 50ms window -> pumps again
        feedback.setProgress(60)
        now[0] += 0.06  # past 50ms window -> pumps again
        feedback.setProgress(100)
        return handlers.EXPORT_SUCCESS, ""

    monkeypatch.setattr(handlers.QgsVectorLayerExporter, "exportLayer", fake_export, raising=False)

    result = qgis.server.import_layer_to_connection(
        layer_id="vec1", provider="postgres", connection="pg", table="roads"
    )

    assert result == {
        "ok": True,
        "provider": "postgres",
        "connection": "pg",
        "schema": None,
        "table": "roads",
        "features": 250,
    }
    fb = captured["feedback"]
    assert isinstance(fb, plugin_handlers.base.ResponsiveFeedback)
    assert fb.budget == LONG_LOOP_TIMEOUT
    assert process_events.call_count == 3


def test_import_layer_to_connection_cancels_and_raises_on_timeout(
    handlers, qgis, plugin_handlers, monkeypatch
):
    layer = MagicMock()
    layer.isSpatial.return_value = True
    qgis.server._get_vector_layer = lambda _lid: layer

    conn = MagicMock()
    conn.providerKey.return_value = "ogr"
    conn.tableExists.return_value = False
    conn.uri.return_value = "/tmp/data.gpkg"
    qgis.server._connection = lambda *_: conn

    now = [50.0]
    monkeypatch.setattr(plugin_handlers.base.time, "monotonic", lambda: now[0])
    cancelled = []

    def slow_export(lyr, uri, pkey, crs, only_selected, options, feedback=None):
        monkeypatch.setattr(feedback, "cancel", lambda: cancelled.append(True))
        now[0] += 2.0
        feedback.setProgress(50)
        return 99, "Canceled"

    monkeypatch.setattr(handlers.QgsVectorLayerExporter, "exportLayer", slow_export, raising=False)

    with pytest.raises(qgis.error, match=r"Import cancelled after 1\.5s \(timeout\).*timeout"):
        qgis.server.import_layer_to_connection(
            layer_id="vec1", provider="ogr", connection="gpkg", table="roads", timeout=1.5
        )
    assert cancelled == [True]


@pytest.mark.parametrize("bad_timeout", [0, -1, 601, True, float("nan"), float("inf")])
def test_connection_commands_reject_invalid_timeout(qgis, bad_timeout):
    with pytest.raises(qgis.error, match="timeout"):
        qgis.server.import_layer_to_connection(
            layer_id="vec1", provider="postgres", connection="pg", table="t", timeout=bad_timeout
        )
    with pytest.raises(qgis.error, match="timeout"):
        qgis.server.execute_connection_sql(
            provider="postgres", connection="pg", sql="SELECT 1", timeout=bad_timeout
        )


def test_execute_connection_sql_passes_feedback_and_shares_one_budget(
    handlers, qgis, plugin_handlers, monkeypatch
):
    now = [10.0]
    monkeypatch.setattr(plugin_handlers.base.time, "monotonic", lambda: now[0])

    conn = MagicMock()
    conn.capabilities.return_value = handlers.CONN_CAP_EXECUTE_SQL
    captured = {}

    class SlowResult:
        def __init__(self):
            self._rows = [[1], [2], [3]]

        def columns(self):
            return ["id"]

        def hasNextRow(self):
            return bool(self._rows)

        def nextRow(self):
            now[0] += 3.0
            return self._rows.pop(0)

    def exec_sql(sql, feedback):
        captured["feedback"] = feedback
        # Consume 8s out of a 10s total budget during query execution.
        now[0] += 8.0
        return SlowResult()

    conn.execSql.side_effect = exec_sql
    qgis.server._connection = lambda *_: conn

    # Row 1 starts at t=18 (within 10s budget ending at t=20), advances to t=21,
    # so Row 2 hits the combined deadline at t=21 > t=20.
    with pytest.raises(qgis.error, match="execute_connection_sql timed out"):
        qgis.server.execute_connection_sql("postgres", "pg", "SELECT id FROM t", timeout=10)

    assert isinstance(captured["feedback"], plugin_handlers.base.ResponsiveFeedback)
    assert captured["feedback"].budget == 10.0


def test_execute_connection_sql_falls_back_when_provider_omits_feedback_param(handlers, qgis):
    conn = MagicMock()
    conn.capabilities.return_value = handlers.CONN_CAP_EXECUTE_SQL

    result_obj = MagicMock()
    result_obj.columns.return_value = ["x"]
    result_obj.hasNextRow.side_effect = [True, False]
    result_obj.nextRow.return_value = [42]

    calls = []

    def one_arg_exec_sql(sql):
        calls.append(sql)
        return result_obj

    conn.execSql = one_arg_exec_sql
    qgis.server._connection = lambda *_: conn

    res = qgis.server.execute_connection_sql("postgres", "pg", "SELECT 42", timeout=15)
    assert res == {"columns": ["x"], "rows": [[42]], "count": 1, "truncated": False}
    assert calls == ["SELECT 42"]


def test_execute_connection_sql_reports_timeout_when_feedback_cancels_exec_sql(
    handlers, qgis, plugin_handlers, monkeypatch
):
    now = [20.0]
    monkeypatch.setattr(plugin_handlers.base.time, "monotonic", lambda: now[0])

    class ConnError(Exception):
        pass

    monkeypatch.setattr(handlers, "QgsProviderConnectionException", ConnError)

    conn = MagicMock()
    conn.capabilities.return_value = handlers.CONN_CAP_EXECUTE_SQL

    def cancelled_exec_sql(sql, feedback):
        now[0] += 5.0
        feedback.setProgress(50)
        raise ConnError("canceling statement due to user request")

    conn.execSql.side_effect = cancelled_exec_sql
    qgis.server._connection = lambda *_: conn

    with pytest.raises(qgis.error, match=r"execute_connection_sql timed out after 2s"):
        qgis.server.execute_connection_sql("postgres", "pg", "SELECT pg_sleep(10)", timeout=2)
