"""Results that are partial, capped or defaulted say so.

A capped list with no flag reads as the whole answer; these tests pin the
indicator on each handler that caps.
"""

from unittest.mock import MagicMock

import pytest

from test_silent_success import CommandError, project, server, vector  # noqa: F401


def test_unique_values_flags_a_capped_list_and_nulls(server, vector):  # noqa: F811
    vector.fields.return_value.indexOf.return_value = 0
    vector.uniqueValues.return_value = {"a", "b", "c", None}

    result = server.get_unique_values("lid", "f", limit=2)

    vector.uniqueValues.assert_called_once_with(0, 4)  # room for NULL plus one past the limit
    assert result["values"] == ["a", "b"]
    assert result["truncated"] is True
    assert result["has_null"] is True


def test_unique_values_capped_sample_without_null_asks_for_one(server, vector):  # noqa: F811
    """The capped sample can miss NULL; a truncated list asks the layer directly."""
    vector.fields.return_value.indexOf.return_value = 0
    vector.uniqueValues.return_value = {"a", "b", "c", "d"}
    vector.getFeatures.return_value = iter([MagicMock()])

    result = server.get_unique_values("lid", "f", limit=2)

    assert (result["truncated"], result["has_null"]) == (True, True)


def test_unique_values_complete_list_is_not_truncated(server, vector):  # noqa: F811
    vector.fields.return_value.indexOf.return_value = 0
    vector.uniqueValues.return_value = {"a", "b"}

    result = server.get_unique_values("lid", "f", limit=2)

    assert (result["truncated"], result["has_null"]) == (False, False)


def test_unique_values_null_does_not_count_toward_the_limit(server, vector):  # noqa: F811
    vector.fields.return_value.indexOf.return_value = 0
    vector.uniqueValues.return_value = {"a", "b", None}

    result = server.get_unique_values("lid", "f", limit=2)

    assert (result["truncated"], result["has_null"]) == (False, True)


def test_unique_values_unlimited_caps_at_max_unique_values(server, vector):  # noqa: F811
    from qgis_listener.limits import MAX_UNIQUE_VALUES

    vector.fields.return_value.indexOf.return_value = 0
    vector.uniqueValues.return_value = {"a"}

    assert server.get_unique_values("lid", "f", limit=-1)["truncated"] is False
    vector.uniqueValues.assert_called_once_with(0, MAX_UNIQUE_VALUES + 2)


@pytest.fixture
def identify_hits(plugin_handlers, server, project, vector, monkeypatch):  # noqa: F811
    """identify_features where every feature in the layer is a hit, same CRS."""
    monkeypatch.setattr(plugin_handlers.features, "QgsGeometry", MagicMock())
    crs = project.crs.return_value
    vector.crs.return_value = crs
    vector.fields.return_value = []

    def load(n):
        feats = []
        for i in range(n):
            f = MagicMock()
            f.geometry.return_value.isEmpty.return_value = False
            f.geometry.return_value.intersects.return_value = True
            f.id.return_value = i
            feats.append(f)
        vector.getFeatures.return_value = feats

    return load


@pytest.mark.parametrize(("hits", "truncated"), [(3, True), (2, False)])
def test_identify_flags_a_layer_capped_by_limit(server, identify_hits, hits, truncated):  # noqa: F811
    identify_hits(hits)

    layer = server.identify_features([0.0, 0.0], layer_ids=["lid"], limit=2)["results"][0]

    assert layer["count"] == 2
    assert layer["truncated"] is truncated


@pytest.fixture
def log_server(server):  # noqa: F811
    server._message_log = [{"level": "info", "tag": "MCP", "message": str(i)} for i in range(5)] + [
        {"level": "warning", "tag": "MCP", "message": "w"}
    ]
    return server


def test_message_log_reports_total_and_truncation(log_server):
    result = log_server.get_message_log(limit=2)

    assert (result["count"], result["total"], result["truncated"]) == (2, 6, True)


def test_message_log_level_is_case_insensitive(log_server):
    assert log_server.get_message_log(level="WARNING")["count"] == 1


def test_message_log_refuses_an_unknown_level(log_server, CommandError):  # noqa: F811
    """An unknown level ("error") used to filter everything out silently."""
    with pytest.raises(CommandError, match="Unknown level: 'error'"):
        log_server.get_message_log(level="error")


def test_message_log_redacts_captured_credentials(server):  # noqa: F811
    server._message_log = []
    server._capture_message(
        "Failed: password=CANARY_LOG_PASSWORD api_key=CANARY_LOG_API_KEY "
        "client_secret=CANARY_CLIENT_SECRET api_key%3DCANARY_PERCENT_EQ "
        "http-header:cookie=CANARY_COOKIE http-header:x-api-key=CANARY_X_API_KEY "
        "http-header:proxy-authorization=Basic%20CANARY_PROXY_AUTH bypass=true",
        "WMS",
        1,
    )

    stored = server._message_log[0]["message"]
    returned = server.get_message_log()["messages"][0]["message"]
    for text in (stored, returned):
        for canary in (
            "CANARY_LOG_PASSWORD",
            "CANARY_LOG_API_KEY",
            "CANARY_CLIENT_SECRET",
            "CANARY_PERCENT_EQ",
            "CANARY_COOKIE",
            "CANARY_X_API_KEY",
            "CANARY_PROXY_AUTH",
        ):
            assert canary not in text
        assert "password=***" in text
        assert "api_key=***" in text
        assert "client_secret=***" in text
        assert "api_key%3D***" in text
        assert "http-header:cookie=***" in text
        assert "http-header:x-api-key=***" in text
        assert "http-header:proxy-authorization=***" in text
        assert "bypass=true" in text


def test_message_log_redacts_preexisting_entries_and_handles_non_strings(server):  # noqa: F811
    server._message_log = [
        {"level": "warning", "tag": "WMS", "message": "refresh_token=CANARY_RAW_ENTRY"}
    ]
    server._capture_message(None, "WMS", 0)
    server._capture_message(404, "WMS", 1)

    messages = [entry["message"] for entry in server.get_message_log()["messages"]]
    assert messages == ["404", "", "refresh_token=***"]


@pytest.mark.parametrize(("n", "truncated"), [(12, True), (10, False)])
def test_project_info_flags_the_ten_layer_cap(server, project, n, truncated):  # noqa: F811
    project.mapLayers.return_value = {f"l{i}": MagicMock() for i in range(n)}

    info = server.get_project_info()

    assert info["layer_count"] == n
    assert len(info["layers"]) == min(n, 10)
    assert info["layers_truncated"] is truncated
