"""The session journal, its export as a script, checkpoints and background jobs.

Against a stubbed qgis: what is checked here is the plugin's bookkeeping - what gets
journaled, what a restore rewinds, what a finished job reports - not QGIS itself.
"""

import ast
import copy
import json
import sys
import threading
import time
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def server(plugin_handlers):
    import qgis_listener.server as mod

    srv = mod.QgisMCPServer()
    yield srv
    srv.stop()


def _commands(server):
    return [entry["command"] for entry in server._journal]


def test_mutating_commands_are_journaled_and_read_only_ones_are_not(server):
    assert server._dispatch({"type": "ping"})["status"] == "success"
    response = server._dispatch(
        {"type": "set_project_variable", "params": {"key": "k", "value": "v"}}
    )

    assert response["status"] == "success"
    assert _commands(server) == ["set_project_variable"]
    assert server._journal[0]["params"] == {"key": "k", "value": "v"}


def test_failed_commands_and_scripts_that_raised_are_not_journaled(server, plugin_handlers):
    def refuse(key, value, **kwargs):
        raise plugin_handlers.processing.CommandError("no")

    server.set_project_variable = refuse
    server._dispatch({"type": "set_project_variable", "params": {"key": "k", "value": "v"}})
    server._dispatch({"type": "execute_code", "params": {"code": "raise ValueError('x')"}})
    server._dispatch({"type": "execute_code", "params": {"code": "x = 1"}})

    assert _commands(server) == ["execute_code"]
    assert server._journal[0]["params"] == {"code": "x = 1"}


def test_journal_keeps_the_parameters_as_sent_not_as_the_handler_left_them(server, monkeypatch):
    def fake_run_and_load(algorithm, parameters, feedback=None, context=None):
        # processing.runAndLoadResults rewrites output paths in place into
        # QgsProcessingOutputLayerDefinition objects.
        parameters["OUTPUT"] = object()
        return {"OUTPUT": "/o.gpkg"}

    fake_processing = MagicMock(runAndLoadResults=fake_run_and_load)
    monkeypatch.setitem(sys.modules, "processing", fake_processing)
    monkeypatch.setattr(server, "_output_files_before", lambda alg, params: {})
    monkeypatch.setattr(server, "_output_failure", lambda alg, declared, stale, fb: None)

    params = {
        "algorithm": "native:buffer",
        "parameters": {"INPUT": "roads", "OUTPUT": "/o.gpkg"},
        "load_results": True,
    }
    response = server._dispatch({"type": "execute_processing", "params": params})

    assert response["status"] == "success", response
    assert params["parameters"] == {"INPUT": "roads", "OUTPUT": "/o.gpkg"}
    assert server._journal[0]["params"]["parameters"] == {"INPUT": "roads", "OUTPUT": "/o.gpkg"}


def test_dispatch_does_not_deepcopy_recorded_params(server, monkeypatch):
    monkeypatch.setattr(
        server, "add_features", lambda layer_id, features, **kwargs: {"added": len(features)}
    )
    payload = {
        "layer_id": "roads_1",
        "features": [{"geometry": {"type": "Point", "coordinates": [0.0, 0.0]}, "attributes": {}}],
    }

    with patch.object(
        copy, "deepcopy", side_effect=AssertionError("copy.deepcopy must not be called")
    ):
        response = server._dispatch({"type": "add_features", "params": payload})

    assert response["status"] == "success"
    assert server._journal[0]["command"] == "add_features"
    assert server._journal[0]["params"] == payload


def test_journal_evicts_oldest_entries_when_byte_cap_exceeded(server, monkeypatch):
    monkeypatch.setattr(server, "MAX_JOURNAL_BYTES", 1500)
    server._record("set_project_variable", {"key": "k1", "value": "a" * 500})
    server._record("set_project_variable", {"key": "k2", "value": "b" * 500})
    server._record("set_project_variable", {"key": "k3", "value": "c" * 500})

    keys = [entry["params"]["key"] for entry in server._journal]
    assert keys == ["k3"]
    assert server._journal_bytes == sum(entry["bytes"] for entry in server._journal)
    assert server._journal_bytes <= server.MAX_JOURNAL_BYTES
    assert server._journal_truncated is True

    exported = server.export_session()
    assert exported["truncated"] is True
    assert str(server.MAX_JOURNAL) in exported["note"]
    assert "1500 bytes" in exported["note"]


def test_journal_drops_oversized_single_entry_and_clears_older_entries(server, monkeypatch):
    monkeypatch.setattr(server, "MAX_JOURNAL_BYTES", 1000)
    server._record("set_project_variable", {"key": "small", "value": "ok"})
    assert len(server._journal) == 1
    assert server._journal_bytes > 0

    server._record("set_project_variable", {"key": "huge", "value": "x" * 2000})

    assert list(server._journal) == []
    assert server._journal_bytes == 0
    assert server._journal_truncated is True


def test_journal_count_eviction_updates_bytes_and_sets_truncated(server, monkeypatch):
    monkeypatch.setattr(server, "MAX_JOURNAL", 2)
    server._record("set_project_variable", {"key": "k1", "value": "v1"})
    server._record("set_project_variable", {"key": "k2", "value": "v2"})
    server._record("set_project_variable", {"key": "k3", "value": "v3"})

    assert [entry["params"]["key"] for entry in server._journal] == ["k2", "k3"]
    assert server._journal_bytes == sum(entry["bytes"] for entry in server._journal)
    assert server._journal_truncated is True

    exported = server.export_session()
    assert exported["truncated"] is True
    assert "32 MiB" in exported["note"]


def test_checkpoint_restore_and_export_clear_update_journal_bytes(server):
    server.iface = MagicMock()
    server._record("set_project_variable", {"key": "a", "value": "first"})
    bytes_at_cp = server._journal_bytes
    checkpoint = server.create_checkpoint(name="cp_bytes")

    server._record("set_project_variable", {"key": "b", "value": "second" * 50})
    server._record("set_project_variable", {"key": "c", "value": "third" * 50})
    assert server._journal_bytes > bytes_at_cp

    server.restore_checkpoint(checkpoint["id"])
    assert [e["params"]["key"] for e in server._journal] == ["a"]
    assert server._journal_bytes == bytes_at_cp

    server.export_session(clear=True)
    assert list(server._journal) == []
    assert server._journal_bytes == 0
    server.stop()


def test_batch_journals_each_command_not_the_batch(server):
    command = {"type": "set_project_variable", "params": {"key": "k", "value": "v"}}
    server._dispatch({"type": "batch", "params": {"commands": [command, command]}})

    assert _commands(server) == ["set_project_variable", "set_project_variable"]


def test_exported_script_is_valid_python_replaying_each_command(server):
    code = "for layer in QgsProject.instance().mapLayers().values():\n    print('\\d', layer)"
    server._record("execute_code", {"code": code})
    server._record("add_vector_layer", {"path": "/data/roads.gpkg"}, [("roads_1", "roads")])
    server._record("set_layer_style", {"layer_id": "roads_1", "style": "single"})

    script = server.export_session()["script"]

    compile(script, "replay.py", "exec")
    assert f"code=r'''{code}'''" in script  # as written, not as an escaped repr
    assert "_creates=[('roads_1', 'roads')]" in script
    assert "mcp('set_layer_style', layer_id='roads_1', style='single')" in script


def test_exported_script_replays_through_dispatch_and_remaps_layer_ids(server, monkeypatch):
    server._record("add_vector_layer", {"path": "/r.gpkg"}, [("old_id", "roads")])
    server._record("zoom_to_layer", {"layer_id": "old_id"})
    script = server.export_session()["script"]

    class Layer:
        def __init__(self, lid, name):
            self._id, self._name = lid, name

        def id(self):
            return self._id

        def name(self):
            return self._name

    layers = {}
    project = MagicMock()
    project.mapLayers.side_effect = lambda: dict(layers)
    project.mapLayer.side_effect = layers.get
    sent = []

    def dispatch(command):
        sent.append(command)
        if command["type"] == "add_vector_layer":
            layers["new_id"] = Layer("new_id", "roads")
        return {"status": "success", "result": {}}

    replayer = MagicMock(_dispatch=dispatch)
    with (
        patch.object(
            sys.modules["qgis.utils"], "plugins", {"qgis_listener": MagicMock(server=replayer)}
        ),
        patch.object(sys.modules["qgis.core"].QgsProject, "instance", return_value=project),
    ):
        exec(compile(script, "replay.py", "exec"), {})

    assert sent[1] == {"type": "zoom_to_layer", "params": {"layer_id": "new_id"}}


def test_export_writes_to_a_path_and_clear_starts_over(server, tmp_path):
    server._record("set_project_variable", {"key": "k", "value": "v"})
    path = tmp_path / "session.py"

    response = server.export_session(path=str(path), clear=True)

    assert response == {"command_count": 1, "path": str(path)}
    assert "set_project_variable" in path.read_text(encoding="utf-8")
    assert list(server._journal) == []


def test_restoring_a_checkpoint_rewinds_the_journal(server):
    server.iface = MagicMock()
    server._record("set_project_variable", {"key": "a", "value": 1})
    checkpoint = server.create_checkpoint(name="before")
    server._record("set_project_variable", {"key": "b", "value": 2})

    server.restore_checkpoint(checkpoint["id"])

    assert [e["params"]["key"] for e in server._journal] == ["a"]
    assert server.list_checkpoints()["checkpoints"][0]["name"] == "before"
    server.stop()


def test_checkpoint_leaves_the_project_file_name_alone(server, plugin_handlers, monkeypatch):
    project = MagicMock()
    project.fileName.return_value = "/work/city.qgz"
    project.isDirty.return_value = False
    project.mapLayers.return_value = {}
    monkeypatch.setattr(
        plugin_handlers.session, "QgsProject", MagicMock(**{"instance.return_value": project})
    )

    server.create_checkpoint()

    written_to = project.write.call_args.args[0]
    assert written_to.endswith("cp1.qgz") and written_to != "/work/city.qgz"
    project.setFileName.assert_called_with("/work/city.qgz")
    project.setDirty.assert_called_with(False)
    server.stop()


def test_unknown_checkpoint_names_the_known_ones(server, plugin_handlers):
    with pytest.raises(plugin_handlers.session.CommandError, match="Known checkpoints: none"):
        server.restore_checkpoint("cp9")


# --- background jobs ---


class _Param:
    def __init__(self, name):
        self._name = name

    def name(self):
        return self._name

    def flags(self):
        return 0


@pytest.fixture
def algorithm(plugin_handlers, monkeypatch):
    processing = plugin_handlers.processing
    alg = MagicMock()
    alg.flags.return_value = 0
    alg.destinationParameterDefinitions.return_value = [_Param("OUTPUT")]
    alg.checkParameterValues.return_value = (True, "")
    registry = processing.QgsApplication.processingRegistry.return_value
    monkeypatch.setattr(processing, "PROC_ALG_NO_THREADING", 4)
    # The stub feedback base answers every call with None; QGIS's reports a float.
    monkeypatch.setattr(processing._CollectingFeedback, "progress", lambda self: 0.0, raising=False)
    # OUTPUT is a feature sink: a temporary one is a memory layer the job would drop.
    with (
        patch.object(registry, "algorithmById", side_effect=lambda alg_id: alg),
        patch.object(sys.modules["qgis.core"], "QgsProcessingParameterFeatureSink", _Param),
        patch.dict(sys.modules, {"processing.tools": MagicMock()}),
    ):
        yield alg


def test_a_job_refuses_a_temporary_output_it_would_discard(server, algorithm, plugin_handlers):
    with pytest.raises(plugin_handlers.processing.CommandError, match="load_results=True"):
        server.start_processing_job("native:buffer", {"INPUT": "a", "OUTPUT": "TEMPORARY_OUTPUT"})
    assert server._jobs == {}


def test_a_main_thread_algorithm_is_refused(server, algorithm, plugin_handlers):
    algorithm.flags.return_value = 4
    with pytest.raises(plugin_handlers.processing.CommandError, match="execute_processing"):
        server.start_processing_job("qgis:something", {"OUTPUT": "/tmp/o.gpkg"})


def test_a_finished_job_reports_its_result_and_is_journaled_as_blocking(
    server, algorithm, monkeypatch
):
    monkeypatch.setattr(server, "_missing_outputs", lambda alg, params: [])
    job = server.start_processing_job("native:buffer", {"INPUT": "a", "OUTPUT": "/tmp/o.gpkg"})
    assert job["state"] == "running" and _commands(server) == []

    server._finish_job(server._jobs[job["id"]], True, {"OUTPUT": "/tmp/o.gpkg"})

    done = server.get_processing_job(job["id"])
    assert done["state"] == "succeeded" and done["result"] == {"OUTPUT": "/tmp/o.gpkg"}
    assert _commands(server) == ["execute_processing"]
    params = server._journal[0]["params"]
    assert params["parameters"] == {"INPUT": "a", "OUTPUT": "/tmp/o.gpkg"}
    assert params["timeout"] >= 55


def test_a_job_that_wrote_nothing_fails_and_is_not_journaled(server, algorithm, monkeypatch):
    monkeypatch.setattr(server, "_missing_outputs", lambda alg, params: ["/tmp/o.gpkg"])
    job = server.start_processing_job("native:buffer", {"OUTPUT": "/tmp/o.gpkg"})

    server._finish_job(server._jobs[job["id"]], True, {"OUTPUT": "/tmp/o.gpkg"})

    done = server.get_processing_job(job["id"])
    assert done["state"] == "failed" and "wrote no /tmp/o.gpkg" in done["error"]
    assert list(server._journal) == []


def test_a_cancelled_job_says_so(server, algorithm, monkeypatch):
    job_id = server.start_processing_job("native:buffer", {"OUTPUT": "/tmp/o.gpkg"})["id"]
    job = server._jobs[job_id]
    monkeypatch.setattr(job["feedback"], "isCanceled", lambda: True, raising=False)

    server.cancel_processing_job(job_id)
    server._finish_job(job, False, {})

    assert server.get_processing_job(job_id)["state"] == "cancelled"
    assert server.get_processing_job()["count"] == 1


@pytest.mark.parametrize("outcome", ["succeeded", "failed", "cancelled", "stopped"])
def test_finish_job_cleans_up_heavy_objects_and_temp_layers_across_states(
    server, algorithm, monkeypatch, outcome
):
    import qgis_listener.credentials as creds_mod

    monkeypatch.setattr(server, "_missing_outputs", lambda alg, params: [])
    job_id = server.start_processing_job("native:buffer", {"OUTPUT": "/tmp/o.gpkg"})["id"]
    job = server._jobs[job_id]
    context = job["context"]
    assert {"task", "context", "feedback", "existing", "_cred_lease"} <= set(job)

    if outcome == "succeeded":
        server._finish_job(job, True, {"OUTPUT": "/tmp/o.gpkg"})
        expected_state = "succeeded"
    elif outcome == "failed":
        monkeypatch.setattr(job["feedback"], "isCanceled", lambda: False, raising=False)
        server._finish_job(job, False, {})
        expected_state = "failed"
    elif outcome == "cancelled":
        monkeypatch.setattr(job["feedback"], "isCanceled", lambda: True, raising=False)
        server._finish_job(job, False, {})
        expected_state = "cancelled"
    else:
        server.stop()
        server._finish_job(job, True, {"OUTPUT": "/tmp/o.gpkg"})
        expected_state = "cancelled"

    assert job["state"] == expected_state
    for key in ("task", "context", "feedback", "existing", "_cred_lease"):
        assert key not in job
    context.temporaryLayerStore.return_value.removeAllMapLayers.assert_called_once_with()
    assert server.get_processing_job(job_id)["state"] == expected_state
    assert creds_mod.QgsCredentials.instance() == "gui-dialog"


def test_background_job_credential_lease_spans_execution_and_concurrent_dispatch(
    server, algorithm, plugin_handlers, monkeypatch
):
    import qgis_listener.credentials as creds_mod

    monkeypatch.setattr(server, "_missing_outputs", lambda alg, params: [])
    fake_log = MagicMock()
    monkeypatch.setattr(creds_mod, "QgsMessageLog", fake_log)

    resp1 = server._dispatch(
        {
            "type": "start_processing_job",
            "params": {"algorithm": "native:buffer", "parameters": {"OUTPUT": "/tmp/o1.gpkg"}},
        }
    )
    assert resp1["status"] == "success"
    quiet = creds_mod.QgsCredentials.instance()
    assert isinstance(quiet, creds_mod._QuietCredentials)
    assert fake_log.logMessage.call_count == 1
    assert "Background credential suppression active" in fake_log.logMessage.call_args.args[0]

    resp2 = server._dispatch(
        {
            "type": "start_processing_job",
            "params": {"algorithm": "native:buffer", "parameters": {"OUTPUT": "/tmp/o2.gpkg"}},
        }
    )
    assert resp2["status"] == "success"
    assert creds_mod.QgsCredentials.instance() is quiet
    # Second overlapping job does not spam the activation log.
    assert fake_log.logMessage.call_count == 1

    # Concurrent synchronous dispatch shares the active _QuietCredentials and does not restore GUI.
    seen_sync = []

    def fake_ping(**_kwargs):
        seen_sync.append(creds_mod.QgsCredentials.instance())
        return {"pong": True}

    monkeypatch.setattr(server, "ping", fake_ping)
    server._signatures.pop("ping", None)
    assert server._dispatch({"type": "ping", "params": {}})["status"] == "success"
    assert seen_sync == [quiet]
    assert creds_mod.QgsCredentials.instance() is quiet

    # Finishing only the first job keeps suppression active for the second job.
    server._finish_job(server._jobs[resp1["result"]["id"]], True, {"OUTPUT": "/tmp/o1.gpkg"})
    assert creds_mod.QgsCredentials.instance() is quiet

    # Finishing the last job restores the original GUI QgsCredentials instance.
    server._finish_job(server._jobs[resp2["result"]["id"]], True, {"OUTPUT": "/tmp/o2.gpkg"})
    assert creds_mod.QgsCredentials.instance() == "gui-dialog"


def test_start_processing_job_rolls_back_lease_and_mtime_if_add_task_raises(
    server, algorithm, plugin_handlers, monkeypatch, tmp_path
):
    import os

    import qgis_listener.credentials as creds_mod

    out_file = tmp_path / "existing.gpkg"
    out_file.write_bytes(b"original")
    orig_ns = os.stat(out_file).st_mtime_ns

    monkeypatch.setattr(server, "_output_paths", lambda alg, params: [str(out_file)])
    task_mgr = plugin_handlers.processing.QgsApplication.taskManager.return_value

    with (
        patch.object(task_mgr, "addTask", side_effect=RuntimeError("queue full")),
        pytest.raises(RuntimeError, match="queue full"),
    ):
        server.start_processing_job("native:buffer", {"OUTPUT": str(out_file)})

    assert server._jobs == {}
    assert creds_mod.QgsCredentials.instance() == "gui-dialog"
    assert os.stat(out_file).st_mtime_ns == orig_ns


def test_background_job_annotates_credential_refusal_during_worker_and_load_outputs(
    server, algorithm, monkeypatch
):
    import qgis_listener.credentials as creds_mod

    # 1. Refusal during worker thread execution.
    job_id = server.start_processing_job("native:buffer", {"OUTPUT": "/tmp/o.gpkg"})["id"]
    job = server._jobs[job_id]
    monkeypatch.setattr(job["feedback"], "isCanceled", lambda: False, raising=False)

    def worker():
        inst = creds_mod.QgsCredentials.instance()
        ok1, _, _ = inst.request("postgres", "", "", "Expired password")
        ok2, _ = inst.requestMasterPassword("")
        assert ok1 is False and ok2 is False

    t = threading.Thread(target=worker)
    t.start()
    t.join()

    server._finish_job(job, False, {})
    done = server.get_processing_job(job_id)
    assert done["state"] == "failed"
    assert "master password and credential prompts were suppressed" in done["error"]
    assert creds_mod.QgsCredentials.instance() == "gui-dialog"

    # 2. Refusal during _load_job_outputs on the main thread.
    monkeypatch.setattr(server, "_missing_outputs", lambda alg, params: [])
    job2_id = server.start_processing_job(
        "native:buffer", {"OUTPUT": "/tmp/o2.gpkg"}, load_results=True
    )["id"]
    job2 = server._jobs[job2_id]

    def failing_load(_context, _feedback):
        inst = creds_mod.QgsCredentials.instance()
        assert isinstance(inst, creds_mod._QuietCredentials)
        inst.request("wms", "", "", "Auth required")
        raise RuntimeError("layer load failed")

    monkeypatch.setattr(server, "_load_job_outputs", failing_load)
    server._finish_job(job2, True, {"OUTPUT": "/tmp/o2.gpkg"})

    done2 = server.get_processing_job(job2_id)
    assert done2["state"] == "failed"
    assert "layer load failed" in done2["error"]
    assert "credential prompt was suppressed" in done2["error"]
    assert creds_mod.QgsCredentials.instance() == "gui-dialog"


def test_quiet_credentials_thread_safety_and_idempotent_lease_release(plugin_handlers):
    import qgis_listener.credentials as creds_mod

    lease = creds_mod.acquire_credential_lease(background=True)
    num_threads = 6
    per_thread = 25

    def hammer():
        inst = creds_mod.QgsCredentials.instance()
        for i in range(per_thread):
            inst.request(f"realm-{i}", "", "")
            inst.requestMasterPassword("")

    threads = [threading.Thread(target=hammer) for _ in range(num_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert lease.credential_requests == num_threads * per_thread
    assert lease.master_password_requests == num_threads * per_thread

    lease.release()
    lease.release()  # idempotent
    assert lease.released is True
    assert creds_mod.QgsCredentials.instance() == "gui-dialog"


def test_exported_script_keeps_code_that_ends_in_a_quote(server):
    code = "x = 1\nname = 'roads'"
    server._record("execute_code", {"code": code})
    script = server.export_session()["script"]

    tree = ast.parse(script)
    call = tree.body[-1].value
    assert ast.literal_eval(call.keywords[0].value) == code


def test_layers_a_job_journaled_mid_command_are_not_the_commands(server, monkeypatch):
    import qgis_listener.server as mod

    layers = {}
    project = MagicMock()
    project.mapLayers.side_effect = lambda: dict(layers)
    monkeypatch.setattr(mod, "QgsProject", MagicMock(**{"instance.return_value": project}))

    def handler(key, value, **kwargs):
        # A background job finishes while this handler pumps the event loop.
        layers["job_layer"] = MagicMock(**{"name.return_value": "job"})
        server._record("execute_processing", {}, [("job_layer", "job")])
        layers["own_layer"] = MagicMock(**{"name.return_value": "own"})
        return {}

    monkeypatch.setattr(server, "set_project_variable", handler)
    response = server._dispatch(
        {"type": "set_project_variable", "params": {"key": "k", "value": "v"}}
    )

    assert response["status"] == "success", response
    assert server._journal[-1]["creates"] == [("own_layer", "own")]


def test_only_the_unavailable_layers_dialog_is_dismissed(plugin_handlers, monkeypatch):
    base = plugin_handlers.base
    dialogs = []

    def modal(class_name):
        dialog = MagicMock()
        dialog.metaObject.return_value.className.return_value = class_name
        dialogs.append(dialog)
        return dialog

    for name in ("QgsHandleBadLayers", "QMessageBox"):
        monkeypatch.setattr(
            base, "QApplication", MagicMock(activeModalWidget=lambda n=name: modal(n))
        )
        base.HandlerBase._dismiss_unavailable_layers_dialog()

    assert dialogs[0].reject.called and not dialogs[1].reject.called


def test_restore_reports_layers_whose_source_went_missing(server, plugin_handlers, monkeypatch):
    server.iface = MagicMock()
    checkpoint = server.create_checkpoint()
    monkeypatch.setattr(server, "_read_project", lambda path: (True, ["roads"]))

    response = server.restore_checkpoint(checkpoint["id"])

    assert response["unavailable_layers"] == ["roads"]
    server.stop()


def test_start_processing_job_caps_concurrent_running_jobs(server, algorithm, plugin_handlers):
    for i in range(server._MAX_RUNNING_JOBS):
        server.start_processing_job("native:buffer", {"OUTPUT": f"/tmp/o_{i}.gpkg"})
    with pytest.raises(plugin_handlers.processing.CommandError, match="concurrent"):
        server.start_processing_job("native:buffer", {"OUTPUT": "/tmp/o_overflow.gpkg"})


@pytest.mark.parametrize(
    "bad_name", ["../escape", "sub/model", r"sub\model", "/abs/model", "C:escape"]
)
def test_create_processing_model_rejects_path_traversal_names(server, plugin_handlers, bad_name):
    with pytest.raises(plugin_handlers.processing.CommandError, match="path"):
        server.create_processing_model(
            name=bad_name,
            steps=[{"id": "s1", "algorithm": "native:buffer", "parameters": {}}],
        )


@pytest.mark.parametrize(
    ("service", "bad_url"),
    [
        ("xyz", "file:///etc/passwd"),
        ("wms", "file:///etc/passwd"),
        ("wms", "file:///etc/passwd?http://x"),
        ("wms", "type=xyz&url=file:///etc/passwd&referer=https://x"),
        ("wfs", "url='https://wfs.example.test'authcfg='leak'"),
        ("xyz", "https://tiles.example.test/{z}/{x}/{y}.png&authcfg=leak"),
        ("wms", "https://wms.example.test/ows?SERVICE=WMS&authcfg=leak"),
        ("wms", "url=https://example.invalid/ows&%61uthcfg=marker123"),
        ("wms", "url=https://example.invalid/ows&authcfg%3Dmarker123"),
        ("wfs", "url='https://example.invalid/wfs' %61uthcfg='marker123'"),
        ("wms", "url=https://example.invalid/ows&%2561uthcfg=marker123"),
        ("wms", "url=https://example.invalid/ows&authcfg%253Dmarker123"),
    ],
)
def test_add_web_layer_rejects_non_http_and_injected_provider_params(
    server, plugin_handlers, service, bad_url, monkeypatch
):
    raster_ctor = MagicMock()
    vector_ctor = MagicMock()
    monkeypatch.setattr(plugin_handlers.layers, "QgsRasterLayer", raster_ctor)
    monkeypatch.setattr(plugin_handlers.layers, "QgsVectorLayer", vector_ctor)

    with pytest.raises(plugin_handlers.layers.CommandError):
        server.add_web_layer(url=bad_url, service=service)

    raster_ctor.assert_not_called()
    vector_ctor.assert_not_called()


@pytest.mark.parametrize("bad_provider", ["wms", "WMS", "wcs", "arcgismapserver", "vectortile", ""])
def test_add_raster_layer_rejects_disallowed_providers(
    server, plugin_handlers, bad_provider, monkeypatch
):
    raster_ctor = MagicMock()
    monkeypatch.setattr(plugin_handlers.layers, "QgsRasterLayer", raster_ctor)

    with pytest.raises(plugin_handlers.layers.CommandError):
        server.add_raster_layer(
            path="type=xyz&url=https://example.invalid/{z}/{x}/{y}.png&authcfg=marker123",
            provider=bad_provider,
        )

    raster_ctor.assert_not_called()


@pytest.mark.parametrize(
    "bad_provider", ["WFS", "wfs", "postgres", "POSTGRES", "arcgismapserver", "vectortile", ""]
)
def test_add_vector_layer_rejects_disallowed_providers(
    server, plugin_handlers, bad_provider, monkeypatch
):
    vector_ctor = MagicMock()
    monkeypatch.setattr(plugin_handlers.layers, "QgsVectorLayer", vector_ctor)

    with pytest.raises(plugin_handlers.layers.CommandError):
        server.add_vector_layer(
            path="url='https://example.invalid/wfs' authcfg='marker123'",
            provider=bad_provider,
        )

    vector_ctor.assert_not_called()


@pytest.mark.parametrize(
    "bad_path",
    [
        "/tmp/roads.gpkg|authcfg=marker123",
        "/tmp/roads.gpkg|%61uthcfg=marker123",
        "/tmp/roads.gpkg|%2561uthcfg%253Dmarker123",
        "/tmp/roads.gpkg|&#97;uthcfg&#61;marker123",
        "/tmp/roads.gpkg|&#x61;uthcfg&#x3d;marker123",
        "https://example.invalid/roads.geojson",
        "http&#58;//192.0.2.1/probe.tif",
        "https&#x3a;//192.0.2.1/probe.geojson",
        "/vsicurl/https://example.invalid/dem.tif",
        "&#47;vsicurl&#47;http&#58;//192.0.2.1/probe.geojson",
        "&#x2f;vsicurl&#x2f;https&#x3a;//192.0.2.1/probe.tif",
        "/vsis3/my-bucket/dem.tif",
        "PG:dbname=gis host=db.invalid password=secret",
        "OAPIF:https://example.invalid/collections",
        "esrijson:https://example.invalid/query",
        "EEDA:projects/example/assets/img",
        "NGW:https://example.invalid/resource/1",
        "STACIT:https://example.invalid/stac",
        "STACTA:https://example.invalid/stac.json",
        "http:example.invalid/data.tif",
        "https:example.invalid/data.tif",
        "ftp:example.invalid/data.tif",
        "<GDAL_WMS><Service name='WMS'><ServerUrl>http&#58;//192.0.2.1/probe</ServerUrl></Service></GDAL_WMS>",
        "  <VRTDataset rasterXSize='1' rasterYSize='1'></VRTDataset>",
        "<OGRVRTDataSource><OGRVRTLayer name='p'><SrcDataSource>&#47;vsicurl&#47;http&#58;//192.0.2.1/probe.geojson</SrcDataSource></OGRVRTLayer></OGRVRTDataSource>",
        "<OGRVRTDataSource><OGRVRTLayer name='p'><SrcDataSource>&#x2f;vsicurl&#x2f;http&#x3a;//192.0.2.1/probe.geojson</SrcDataSource></OGRVRTLayer></OGRVRTDataSource>",
        "&lt;GDAL_WMS&gt;&lt;Service name='WMS'&gt;&lt;/Service&gt;&lt;/GDAL_WMS&gt;",
        r"\\192.0.2.1\share\probe.gpkg",
        "//192.0.2.1/share/probe.gpkg",
        "&#47;&#47;192.0.2.1/share/probe.gpkg",
    ],
)
def test_local_layer_handlers_reject_authcfg_and_remote_sources(
    server, plugin_handlers, bad_path, monkeypatch
):
    vector_ctor = MagicMock()
    raster_ctor = MagicMock()
    monkeypatch.setattr(plugin_handlers.layers, "QgsVectorLayer", vector_ctor)
    monkeypatch.setattr(plugin_handlers.layers, "QgsRasterLayer", raster_ctor)

    with pytest.raises(plugin_handlers.layers.CommandError):
        server.add_vector_layer(path=bad_path, provider="ogr")
    with pytest.raises(plugin_handlers.layers.CommandError):
        server.add_raster_layer(path=bad_path, provider="gdal")

    vector_ctor.assert_not_called()
    raster_ctor.assert_not_called()


def test_local_layer_handlers_accept_allowed_providers_case_insensitively(
    server, plugin_handlers, monkeypatch
):
    layer = MagicMock()
    layer.isValid.return_value = True
    layer.id.return_value = "L1"
    layer.name.return_value = "data"
    layer.featureCount.return_value = 3
    layer.width.return_value = 10
    layer.height.return_value = 10
    layer.crs.return_value.authid.return_value = "EPSG:4326"
    layer.crs.return_value.isValid.return_value = True
    layer.isSpatial.return_value = True

    vector_ctor = MagicMock(return_value=layer)
    raster_ctor = MagicMock(return_value=layer)
    monkeypatch.setattr(plugin_handlers.layers, "QgsVectorLayer", vector_ctor)
    monkeypatch.setattr(plugin_handlers.layers, "QgsRasterLayer", raster_ctor)

    server.add_vector_layer(path="/tmp/roads.gpkg", provider="OGR")
    server.add_vector_layer(path="/data/roads.gpkg|layername=streets", provider="ogr")
    server.add_vector_layer(path=r"C:\data\roads.gpkg", provider="ogr")
    server.add_vector_layer(
        path="file:///tmp/points.csv?delimiter=,&xField=x&yField=y", provider="DelimitedText"
    )
    server.add_vector_layer(path="Point?crs=epsg:4326&field=id:integer", provider="memory")
    server.add_raster_layer(path="/tmp/dem.tif", provider="GDAL")
    server.add_raster_layer(path="/tmp/mosaic.vrt", provider="gdal")
    server.add_raster_layer(path=r"C:\data\dem.tif", provider="gdal")

    assert vector_ctor.call_args_list[0].args[2] == "ogr"
    assert vector_ctor.call_args_list[1].args[2] == "ogr"
    assert vector_ctor.call_args_list[2].args[2] == "ogr"
    assert vector_ctor.call_args_list[3].args[2] == "delimitedtext"
    assert vector_ctor.call_args_list[4].args[2] == "memory"
    assert raster_ctor.call_args_list[0].args[2] == "gdal"
    assert raster_ctor.call_args_list[1].args[2] == "gdal"
    assert raster_ctor.call_args_list[2].args[2] == "gdal"


def test_dispatch_blocks_all_provider_and_encoded_authcfg_bypasses(
    server, plugin_handlers, monkeypatch
):
    raster_ctor = MagicMock()
    vector_ctor = MagicMock()
    monkeypatch.setattr(plugin_handlers.layers, "QgsRasterLayer", raster_ctor)
    monkeypatch.setattr(plugin_handlers.layers, "QgsVectorLayer", vector_ctor)

    cases = [
        (
            "add_raster_layer",
            {
                "path": "type=xyz&url=https://example.invalid/{z}/{x}/{y}.png&authcfg=marker123",
                "provider": "wms",
            },
        ),
        (
            "add_vector_layer",
            {
                "path": "url='https://example.invalid/wfs' authcfg='marker123'",
                "provider": "WFS",
            },
        ),
        (
            "add_web_layer",
            {
                "service": "wms",
                "url": "url=https://example.invalid/ows&%61uthcfg=marker123",
            },
        ),
    ]

    for cmd_type, params in cases:
        response = server._dispatch({"type": cmd_type, "params": params})
        assert response["status"] == "error", (cmd_type, response)

    raster_ctor.assert_not_called()
    vector_ctor.assert_not_called()


def test_get_layer_info_redacts_embedded_credentials_in_source(server, monkeypatch):
    layer = MagicMock()
    layer.id.return_value = "L1"
    layer.name.return_value = "db_layer"
    layer.source.return_value = (
        "dbname='gis' host=db port=5432 password='topsecret' table=\"public\".\"t\""
    )
    layer.providerType.return_value = "postgres"
    layer.isValid.return_value = True
    monkeypatch.setattr(server, "_layer", lambda lid: layer)

    info = server.get_layer_info("L1")

    assert "topsecret" not in info["source"]
    assert "password=***" in info["source"]


@pytest.mark.parametrize(
    ("source", "markers", "preserved"),
    [
        (
            "type=xyz&url=https://tiles.example.test/map?apikey=MARKER_API_KEY_02%26token=MARKER_TOKEN_03",
            ("MARKER_API_KEY_02", "MARKER_TOKEN_03"),
            "apikey=***%26token=***",
        ),
        (
            "url=https://api.example.test/wms?api_key=AK_99&access_token=AT_88&secret=SEC_77&layers=roads",
            ("AK_99", "AT_88", "SEC_77"),
            "&layers=roads",
        ),
        (
            "type=xyz&url=https://tiles.example.test/{z}/{x}/{y}.png&http-header:Authorization=Bearer%20HDR_66&zmax=18",
            ("HDR_66",),
            "&zmax=18",
        ),
    ],
)
def test_get_layer_info_redacts_extended_uri_secrets(
    server, monkeypatch, source, markers, preserved
):
    layer = MagicMock()
    layer.id.return_value = "L2"
    layer.name.return_value = "web_layer"
    layer.source.return_value = source
    layer.providerType.return_value = "wms"
    layer.isValid.return_value = True
    monkeypatch.setattr(server, "_layer", lambda lid: layer)

    info = server.get_layer_info("L2")

    for marker in markers:
        assert marker not in info["source"]
    assert preserved in info["source"]


def test_journal_and_export_session_redact_credentials_at_record_time(server, tmp_path):
    pg_uri = "dbname='gis' host='127.0.0.1' user='u' password='MARKER_PG_PASSWORD_01'"
    xyz_url = "https://tiles.example.test/map?apikey=MARKER_API_KEY_02%26token=MARKER_TOKEN_03"
    code = (
        "uri = \"dbname='gis' password='MARKER_CODE_PASS_05'\"\n"
        "url = 'https://alice:MARKER_CODE_USERINFO_06@tiles.example.test/m?api_key=MARKER_CODE_KEY_07&z=1'\n"
    )

    server._record(
        "add_vector_layer",
        {"path": pg_uri, "name": "pg_layer", "provider": "postgres"},
    )
    server._dispatch(
        {
            "type": "add_web_layer",
            "params": {"url": xyz_url, "service": "xyz", "name": "web_layer"},
        }
    )
    server._record(
        "set_setting",
        {
            "key": "qgis/connections-postgres/prod/password",
            "value": "MARKER_SETTING_SECRET_04",
        },
    )
    server._dispatch(
        {
            "type": "set_setting",
            "params": {"key": "qgis/locale/userLocale", "value": "en_US"},
        }
    )
    server._dispatch({"type": "execute_code", "params": {"code": code}})
    server._record(
        "execute_processing",
        {
            "algorithm": "native:buffer",
            "parameters": {
                "INPUT": "https://api.example.test/data?access_token=MARKER_NESTED_08&fmt=json",
                "EXTRAS": ["secret=MARKER_LIST_09"],
            },
        },
    )

    markers = (
        "MARKER_PG_PASSWORD_01",
        "MARKER_API_KEY_02",
        "MARKER_TOKEN_03",
        "MARKER_SETTING_SECRET_04",
        "MARKER_CODE_PASS_05",
        "MARKER_CODE_USERINFO_06",
        "MARKER_CODE_KEY_07",
        "MARKER_NESTED_08",
        "MARKER_LIST_09",
    )

    # Secrets must not be stored in memory in self._journal.
    journal_repr = repr(list(server._journal))
    for marker in markers:
        assert marker not in journal_repr

    # Non-sensitive settings and trailing query params stay intact.
    script = server.export_session()["script"]
    compile(script, "replay.py", "exec")
    for marker in markers:
        assert marker not in script
    assert "value='en_US'" in script
    assert "value='***'" in script
    assert "&fmt=json" in script
    assert "&z=1" in script

    # Export to disk is equally scrubbed.
    out_path = tmp_path / "exported.py"
    server.export_session(path=str(out_path))
    disk_script = out_path.read_text(encoding="utf-8")
    for marker in markers:
        assert marker not in disk_script


@pytest.mark.parametrize(
    "key",
    [
        "qgis/connections-postgres/prod/password",
        "qgis/proxy/proxyPasswd",
        "plugins/custom/db_pwd",
        "plugins/custom/client_secret",
        "plugins/custom/accessToken",
        "plugins/custom/apikey",
        "plugins/custom/api_key",
        "qgis/connections-wms/prod/authcfg",
        "plugins/custom/aws_credential",
    ],
)
def test_set_setting_masks_sensitive_keys_in_journal(server, key):
    server._record("set_setting", {"key": key, "value": "SUPER_SECRET_VALUE"})

    assert server._journal[-1]["params"]["value"] == "***"
    assert "SUPER_SECRET_VALUE" not in server.export_session()["script"]


@pytest.mark.parametrize("service", ["xyz", "wms", "wfs"])
@pytest.mark.parametrize(
    "bad_url",
    [
        "http://169.254.169.254/latest/meta-data/marker",
        "http://127.0.0.1:1/internal-marker",
        "http://[::1]/",
        "http://[::ffff:169.254.169.254]/",
        "http://[fe80::1]/",
        "http://0.0.0.0/",
        "http://10.0.0.1/geoserver",
        "http://user:pass@93.184.216.34/tiles",
    ],
)
def test_add_web_layer_blocks_internal_metadata_and_credential_urls(
    server, plugin_handlers, monkeypatch, service, bad_url
):
    monkeypatch.delenv("QGIS_MCP_ALLOW_LOCAL_URLS", raising=False)
    created = []
    monkeypatch.setitem(
        server._WEB_SERVICES,
        service,
        (
            lambda *a, **kw: created.append((service, a)),
            server._WEB_SERVICES[service][1],
            server._WEB_SERVICES[service][2],
            server._WEB_SERVICES[service][3],
        ),
    )

    with pytest.raises(plugin_handlers.layers.CommandError):
        server.add_web_layer(url=bad_url, service=service)
    assert created == []


@pytest.mark.parametrize(
    ("service", "bad_uri"),
    [
        ("wms", "layers=foo&url=http://169.254.169.254/latest/meta-data/marker"),
        ("wms", "layers=foo&url='http://127.0.0.1:8080/geoserver/wms'"),
        ("wfs", "typename='ns:layer' url='http://[::ffff:169.254.169.254]/wfs'"),
        ("wms", "%75rl=http://127.0.0.1:9/marker"),
        ("wms", "url=https://93.184.216.34/wms&%75rl=http://127.0.0.1:9/marker"),
        ("wms", "url=https://93.184.216.34/wms&%2575rl=http://127.0.0.1:9/marker"),
        ("wms", "url=https://93.184.216.34/wms&url%3Dhttp://127.0.0.1:9/marker"),
        ("wms", "url=https://93.184.216.34/wms&url%253Dhttp://127.0.0.1:9/marker"),
        ("wms", "%74ype=xyz&url=https://93.184.216.34/tiles"),
        ("wms", "type=%78yz&url=https://93.184.216.34/tiles"),
        ("wms", "type%3Dxyz&url=https://93.184.216.34/tiles"),
        ("wms", "%2574ype=xyz&url=https://93.184.216.34/tiles"),
        (
            "wms",
            "url=https://93.184.216.34/wms&%75rl=http://169.254.169.254/latest/meta-data/",
        ),
        (
            "wms",
            "url=https://93.184.216.34/wms&%75rl=http%3A%2F%2F169.254.169.254%2Flatest%2Fmeta-data%2F",
        ),
        (
            "wms",
            "layers=foo&url=http%3A%2F%2F169.254.169.254%2Flatest%2Fmeta-data%2F",
        ),
        ("wfs", "typename='ns:layer' %75rl='http://127.0.0.1:9/wfs'"),
        ("wfs", "url='https://93.184.216.34/wfs' %2575rl='http://169.254.169.254/wfs'"),
        ("wfs", "typename='ns:layer' url%3D'http://169.254.169.254/wfs'"),
    ],
)
def test_add_web_layer_blocks_embedded_internal_url_params(
    server, plugin_handlers, monkeypatch, service, bad_uri
):
    monkeypatch.delenv("QGIS_MCP_ALLOW_LOCAL_URLS", raising=False)
    raster_ctor = MagicMock()
    vector_ctor = MagicMock()
    monkeypatch.setattr(plugin_handlers.layers, "QgsRasterLayer", raster_ctor)
    monkeypatch.setattr(plugin_handlers.layers, "QgsVectorLayer", vector_ctor)
    _, provider, default_name, prefix = server._WEB_SERVICES[service]
    ctor = raster_ctor if service == "wms" else vector_ctor
    monkeypatch.setitem(server._WEB_SERVICES, service, (ctor, provider, default_name, prefix))

    with pytest.raises(plugin_handlers.layers.CommandError):
        server.add_web_layer(url=bad_uri, service=service)

    raster_ctor.assert_not_called()
    vector_ctor.assert_not_called()


@pytest.mark.parametrize(
    ("service", "valid_uri"),
    [
        (
            "wms",
            "layers=roads&format=image/png&url=https://93.184.216.34/wms?version=1.3.0%26service=WMS%3Fextra=1",
        ),
        (
            "wfs",
            "typename='ns:roads' url='https://93.184.216.34/wfs?service=WFS'",
        ),
    ],
)
def test_add_web_layer_allows_valid_encoded_query_params_and_quoted_wfs_urls(
    server, plugin_handlers, monkeypatch, service, valid_uri
):
    monkeypatch.delenv("QGIS_MCP_ALLOW_LOCAL_URLS", raising=False)
    fake_layer = MagicMock()
    fake_layer.isValid.return_value = True
    fake_layer.id.return_value = f"{service}_1"
    fake_layer.name.return_value = "Public Layer"
    fake_layer.type.return_value = (
        plugin_handlers.layers.LAYER_RASTER
        if service == "wms"
        else plugin_handlers.layers.LAYER_VECTOR
    )
    fake_layer.crs.return_value.authid.return_value = "EPSG:4326"
    _, provider, default_name, prefix = server._WEB_SERVICES[service]
    monkeypatch.setitem(
        server._WEB_SERVICES,
        service,
        (lambda *a, **kw: fake_layer, provider, default_name, prefix),
    )
    monkeypatch.setattr(
        plugin_handlers.layers,
        "QgsProject",
        MagicMock(**{"instance.return_value": MagicMock()}),
    )

    result = server.add_web_layer(url=valid_uri, service=service)
    assert result["id"] == f"{service}_1"


@pytest.mark.parametrize(
    "resolved_ip",
    ["169.254.169.254", "127.0.0.1", "10.0.0.5", "192.168.1.10", "::1", "::ffff:169.254.169.254"],
)
def test_add_web_layer_blocks_hostnames_resolving_to_disallowed_ips(
    server, plugin_handlers, monkeypatch, resolved_ip
):
    monkeypatch.delenv("QGIS_MCP_ALLOW_LOCAL_URLS", raising=False)
    monkeypatch.setattr(
        plugin_handlers.base.socket,
        "getaddrinfo",
        lambda host, port, **kw: [(2, 1, 6, "", (resolved_ip, port))],
    )

    with pytest.raises(plugin_handlers.layers.CommandError):
        server.add_web_layer(url="https://internal.example.test/tiles", service="xyz")


def test_add_web_layer_allows_public_hostname_and_local_opt_in_still_blocks_metadata(
    server, plugin_handlers, monkeypatch
):
    fake_layer = MagicMock()
    fake_layer.isValid.return_value = True
    fake_layer.id.return_value = "web_1"
    fake_layer.name.return_value = "Public Tiles"
    fake_layer.type.return_value = plugin_handlers.layers.LAYER_RASTER
    fake_layer.crs.return_value.authid.return_value = "EPSG:3857"

    for svc in ("xyz", "wms"):
        _, provider, default_name, prefix = server._WEB_SERVICES[svc]
        monkeypatch.setitem(
            server._WEB_SERVICES, svc, (lambda *a, **kw: fake_layer, provider, default_name, prefix)
        )
    monkeypatch.setattr(
        plugin_handlers.layers,
        "QgsProject",
        MagicMock(**{"instance.return_value": MagicMock()}),
    )
    monkeypatch.setattr(
        plugin_handlers.base.socket,
        "getaddrinfo",
        lambda host, port, **kw: [(2, 1, 6, "", ("93.184.216.34", port))],
    )
    monkeypatch.delenv("QGIS_MCP_ALLOW_LOCAL_URLS", raising=False)

    res = server.add_web_layer(url="https://tiles.example.com/{z}/{x}/{y}.png", service="xyz")
    assert res["id"] == "web_1"

    # Opt-in allows local/private GIS servers, but link-local metadata stays blocked.
    monkeypatch.setenv("QGIS_MCP_ALLOW_LOCAL_URLS", "1")
    local_res = server.add_web_layer(url="http://127.0.0.1:8080/geoserver/wms", service="wms")
    assert local_res["id"] == "web_1"
    private_res = server.add_web_layer(url="http://10.0.0.10:8080/geoserver/wms", service="wms")
    assert private_res["id"] == "web_1"

    for blocked in (
        "http://169.254.169.254/latest/meta-data/marker",
        "http://[::ffff:169.254.169.254]/",
        "http://[fe80::1]/",
        "http://0.0.0.0/",
    ):
        with pytest.raises(plugin_handlers.layers.CommandError):
            server.add_web_layer(url=blocked, service="wms")


def test_add_web_layer_dns_timeout_fails_closed_on_daemon_thread(
    server, plugin_handlers, monkeypatch
):
    release = threading.Event()
    worker_info = {}

    def hanging_getaddrinfo(host, port, **kw):
        t = threading.current_thread()
        worker_info["daemon"] = t.daemon
        worker_info["is_main"] = t is threading.main_thread()
        release.wait(timeout=5.0)
        return [(2, 1, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(plugin_handlers.base.HandlerBase, "_DNS_TIMEOUT", 0.12)
    monkeypatch.setattr(plugin_handlers.base.HandlerBase, "_DNS_PUMP_INTERVAL", 0.02)
    monkeypatch.setattr(
        plugin_handlers.base.HandlerBase, "_dns_slots", threading.BoundedSemaphore(2)
    )
    monkeypatch.setattr(plugin_handlers.base.socket, "getaddrinfo", hanging_getaddrinfo)
    monkeypatch.delenv("QGIS_MCP_ALLOW_LOCAL_URLS", raising=False)

    started = time.monotonic()
    try:
        with pytest.raises(plugin_handlers.layers.CommandError, match="timed out") as exc_info:
            server.add_web_layer(
                url="https://slow.example.test/tiles?api_key=supersecret", service="xyz"
            )
        elapsed = time.monotonic() - started
        assert elapsed < 1.0
        assert "supersecret" not in str(exc_info.value)
        assert worker_info == {"daemon": True, "is_main": False}
    finally:
        release.set()


def test_add_web_layer_pumps_qt_events_without_nested_dispatch(
    server, plugin_handlers, monkeypatch
):
    main_thread = threading.current_thread()
    pump_threads = []
    nested_executed = []

    def slow_getaddrinfo(host, port, **kw):
        time.sleep(0.15)
        return [(2, 1, 6, "", ("93.184.216.34", port))]

    def fake_process_events():
        pump_threads.append(threading.current_thread())
        assert server._in_dispatch is True
        # Simulate Qt timer firing process_server while a DNS lookup is in flight.
        server.process_server()

    fake_layer = MagicMock()
    fake_layer.isValid.return_value = True
    fake_layer.id.return_value = "web_pump"
    fake_layer.name.return_value = "Public Tiles"
    fake_layer.type.return_value = plugin_handlers.layers.LAYER_RASTER
    fake_layer.crs.return_value.authid.return_value = "EPSG:3857"

    _, provider, default_name, prefix = server._WEB_SERVICES["xyz"]
    monkeypatch.setitem(
        server._WEB_SERVICES, "xyz", (lambda *a, **kw: fake_layer, provider, default_name, prefix)
    )
    monkeypatch.setattr(
        plugin_handlers.layers,
        "QgsProject",
        MagicMock(**{"instance.return_value": MagicMock()}),
    )
    monkeypatch.setattr(plugin_handlers.base.HandlerBase, "_DNS_TIMEOUT", 1.0)
    monkeypatch.setattr(plugin_handlers.base.HandlerBase, "_DNS_PUMP_INTERVAL", 0.02)
    monkeypatch.setattr(plugin_handlers.base.socket, "getaddrinfo", slow_getaddrinfo)
    monkeypatch.setattr(
        plugin_handlers.base,
        "QCoreApplication",
        MagicMock(processEvents=fake_process_events),
    )
    monkeypatch.setattr(server, "_accept_clients", lambda: nested_executed.append("accept"))
    monkeypatch.delenv("QGIS_MCP_ALLOW_LOCAL_URLS", raising=False)

    fake_sock = MagicMock()
    server.running = True
    server.clients = [fake_sock]
    responses = []
    monkeypatch.setattr(server, "_send_response", lambda sock, resp: responses.append(resp))

    msg = json.dumps(
        {
            "type": "add_web_layer",
            "params": {"url": "https://tiles.example.test/{z}/{x}/{y}.png", "service": "xyz"},
        }
    ).encode("utf-8")
    assert server._handle_request(fake_sock, msg) is True
    assert responses and responses[0]["status"] == "success"
    assert len(pump_threads) >= 2
    assert all(t is main_thread for t in pump_threads)
    assert nested_executed == []
    assert server._in_dispatch is False


def test_validate_web_source_deduplicates_host_and_port_pairs(server, plugin_handlers, monkeypatch):
    calls = []

    def tracking_getaddrinfo(host, port, **kw):
        calls.append((host, port))
        return [(2, 1, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(plugin_handlers.base.socket, "getaddrinfo", tracking_getaddrinfo)
    monkeypatch.delenv("QGIS_MCP_ALLOW_LOCAL_URLS", raising=False)

    uri = (
        "layers=a"
        "&url=https://gis.example.test/wms"
        "&url=https://GIS.EXAMPLE.TEST:443/wms2"
        "&url=https://gis.example.test/wms3"
        "&url=https://gis.example.test:8443/wms4"
    )
    server._validate_web_source("wms", uri)

    assert calls == [("gis.example.test", 443), ("gis.example.test", 8443)]


def test_validate_web_source_rejects_excessive_distinct_hosts_immediately(
    server, plugin_handlers, monkeypatch
):
    calls = []

    def tracking_getaddrinfo(host, port, **kw):
        calls.append((host, port))
        return [(2, 1, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(plugin_handlers.base.socket, "getaddrinfo", tracking_getaddrinfo)
    monkeypatch.delenv("QGIS_MCP_ALLOW_LOCAL_URLS", raising=False)

    uri = "&".join(f"url=https://h{i}.example.test/wms" for i in range(1, 6))
    with pytest.raises(plugin_handlers.layers.CommandError, match="too many distinct hosts"):
        server._validate_web_source("wms", uri)

    assert calls == []


def test_validate_web_source_enforces_shared_total_dns_budget(server, plugin_handlers, monkeypatch):
    calls = []

    def slow_getaddrinfo(host, port, **kw):
        calls.append(host)
        time.sleep(0.12)
        return [(2, 1, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(plugin_handlers.base.HandlerBase, "_DNS_TIMEOUT", 0.5)
    monkeypatch.setattr(plugin_handlers.base.HandlerBase, "_DNS_TOTAL_BUDGET", 0.2)
    monkeypatch.setattr(plugin_handlers.base.HandlerBase, "_DNS_PUMP_INTERVAL", 0.02)
    monkeypatch.setattr(plugin_handlers.base.socket, "getaddrinfo", slow_getaddrinfo)
    monkeypatch.delenv("QGIS_MCP_ALLOW_LOCAL_URLS", raising=False)

    uri = (
        "url=https://h1.example.test/wms"
        "&url=https://h2.example.test/wms"
        "&url=https://h3.example.test/wms"
    )
    started = time.monotonic()
    with pytest.raises(plugin_handlers.layers.CommandError, match=r"timed out|budget exceeded"):
        server._validate_web_source("wms", uri)
    assert time.monotonic() - started < 0.8
    assert len(calls) < 3


def test_validate_http_url_fails_closed_when_dns_worker_slots_exhausted(
    server, plugin_handlers, monkeypatch
):
    release = threading.Event()
    calls = []

    def hanging_getaddrinfo(host, port, **kw):
        calls.append(host)
        release.wait(timeout=5.0)
        return [(2, 1, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(plugin_handlers.base.HandlerBase, "_DNS_TIMEOUT", 0.06)
    monkeypatch.setattr(plugin_handlers.base.HandlerBase, "_DNS_PUMP_INTERVAL", 0.02)
    monkeypatch.setattr(
        plugin_handlers.base.HandlerBase, "_dns_slots", threading.BoundedSemaphore(1)
    )
    monkeypatch.setattr(plugin_handlers.base.socket, "getaddrinfo", hanging_getaddrinfo)
    monkeypatch.delenv("QGIS_MCP_ALLOW_LOCAL_URLS", raising=False)

    try:
        with pytest.raises(plugin_handlers.layers.CommandError, match="timed out"):
            server._validate_http_url("https://hung1.example.test/tiles")

        # Worker slot is still held by the lingering lookup; second lookup must fail immediately.
        started = time.monotonic()
        with pytest.raises(plugin_handlers.layers.CommandError, match="Too many pending DNS"):
            server._validate_http_url("https://hung2.example.test/tiles")
        assert time.monotonic() - started < 0.05
        assert calls == ["hung1.example.test"]
    finally:
        release.set()


@pytest.mark.parametrize(
    "bad_path",
    [
        "http://169.254.169.254/latest/meta-data/marker",
        "http://127.0.0.1:1/internal-marker",
        "http://[::1]/",
        "http://[::ffff:169.254.169.254]/",
        "https://example.com/logo.svg",
        "ftp://example.com/logo.png",
        "file:///etc/passwd",
        "data:image/svg+xml,<svg/>",
        "//169.254.169.254/latest/meta-data/marker",
        r"\\192.0.2.1\share\logo.svg",
        r"\\?\UNC\192.0.2.1\share\logo.svg",
        r"\\.\pipe\test",
        r"\/192.0.2.1\share\logo.svg",
        r"/\192.0.2.1\share\logo.svg",
        r"  \\192.0.2.1\share\logo.svg",
        r"\\?\C:\logo.svg",
    ],
)
def test_add_layout_picture_rejects_remote_urls(server, plugin_handlers, monkeypatch, bad_path):
    called = []
    pic_cls = MagicMock(side_effect=lambda *a, **kw: called.append(a))
    monkeypatch.setattr(sys.modules["qgis.core"], "QgsLayoutItemPicture", pic_cls, raising=False)

    with pytest.raises(plugin_handlers.layout.CommandError):
        server.add_layout_picture(layout_name="Map1", path=bad_path)
    assert called == []


@pytest.mark.parametrize(
    "local_path",
    ["/tmp/logo.svg", "assets/logo.png", r"C:\logo.svg", "C:/images/north_arrow.svg"],
)
def test_add_layout_picture_allows_local_and_windows_paths(server, monkeypatch, local_path):
    layout = MagicMock()
    pic = MagicMock()
    pic.uuid.return_value = "pic-uuid-1"
    monkeypatch.setattr(server, "_get_layout", lambda name: layout)
    monkeypatch.setattr(
        sys.modules["qgis.core"], "QgsLayoutItemPicture", lambda lay: pic, raising=False
    )

    result = server.add_layout_picture(layout_name="Map1", path=local_path)

    assert result == {"ok": True, "uuid": "pic-uuid-1"}
    pic.setPicturePath.assert_called_once_with(local_path)


@pytest.mark.parametrize(
    "bad_path",
    [
        r"\\marker.invalid\share\file",
        "//marker.invalid/share/file",
        r"\\?\UNC\marker.invalid\share\file",
        r"\/marker.invalid\share\file",
        r"/\marker.invalid\share\file",
        r"  \\marker.invalid\share\file",
        "http://marker.invalid/file",
        "https://marker.invalid/file",
        "file:///etc/passwd",
        "",
        "   ",
        "/tmp/bad\x00.qml",
        "/tmp/bad\n.qml",
        123,
    ],
)
def test_style_and_export_handlers_reject_unc_and_remote_paths_directly_and_in_batch(
    server, plugin_handlers, monkeypatch, bad_path
):
    sink_hits = []
    real_open = open

    def spy_open(file, *args, **kwargs):
        sink_hits.append(("open", file))
        return real_open(file, *args, **kwargs)

    layer = MagicMock()
    layer.type.return_value = plugin_handlers.base.LAYER_VECTOR
    layer.loadNamedStyle.side_effect = lambda p: sink_hits.append(("loadNamedStyle", p))
    layer.saveNamedStyle.side_effect = lambda p: sink_hits.append(("saveNamedStyle", p))
    monkeypatch.setattr(server, "_layer", lambda _lid: layer)

    layout = MagicMock()
    atlas = MagicMock()
    atlas.enabled.return_value = True
    atlas.count.return_value = 1
    layout.atlas.return_value = atlas
    monkeypatch.setattr(server, "_get_layout", lambda _name: layout)

    exporter_cls = MagicMock(
        side_effect=lambda *a, **kw: sink_hits.append(("QgsLayoutExporter", a))
    )
    exporter_cls.exportToPdf = MagicMock(
        side_effect=lambda *a, **kw: sink_hits.append(("exportToPdf", a))
    )
    exporter_cls.exportToImage = MagicMock(
        side_effect=lambda *a, **kw: sink_hits.append(("exportToImage", a))
    )
    monkeypatch.setattr(plugin_handlers.layout, "QgsLayoutExporter", exporter_cls)
    monkeypatch.setattr(
        plugin_handlers.layout.os,
        "makedirs",
        lambda *a, **kw: sink_hits.append(("makedirs", a)),
    )
    monkeypatch.setattr(
        server,
        "_run_alg_with_warnings",
        lambda *a, **kw: sink_hits.append(("run_alg_with_warnings", a)),
    )
    monkeypatch.setattr(
        server,
        "_run_alg",
        lambda *a, **kw: sink_hits.append(("run_alg", a)),
    )
    monkeypatch.setattr("builtins.open", spy_open)

    cases = [
        ("apply_style_qml", {"layer_id": "layer_1", "path": bad_path}),
        ("save_style_qml", {"layer_id": "layer_1", "path": bad_path}),
        ("export_layout", {"layout_name": "Layout1", "path": bad_path, "format": "pdf"}),
        ("export_atlas", {"layout_name": "Layout1", "output_path": bad_path, "format": "pdf"}),
        ("export_layer", {"layer_id": "layer_1", "output_path": bad_path}),
    ]

    for cmd_type, params in cases:
        resp = server._dispatch({"type": cmd_type, "params": params})
        assert resp["status"] == "error", f"{cmd_type} accepted {bad_path!r}"

    batch_resp = server._dispatch(
        {
            "type": "batch",
            "params": {"commands": [{"type": t, "params": p} for t, p in cases]},
        }
    )
    assert batch_resp["status"] == "success"
    results = batch_resp["result"]
    assert len(results) == len(cases)
    assert all(r["status"] == "error" for r in results)
    assert sink_hits == []


@pytest.mark.parametrize(
    "local_path",
    [
        "/tmp/out.pdf",
        "relative/style.qml",
        r"C:\Users\alice\style.qml",
        "D:/maps/out.pdf",
    ],
)
def test_style_and_layout_handlers_allow_local_and_windows_drive_paths(
    server, plugin_handlers, monkeypatch, local_path
):
    layer = MagicMock()
    layer.saveNamedStyle.return_value = ("", True)
    monkeypatch.setattr(server, "_layer", lambda _lid: layer)

    save_res = server.save_style_qml("layer_1", local_path)
    assert save_res == {"ok": True, "path": local_path}
    layer.saveNamedStyle.assert_called_once_with(local_path)

    layout = MagicMock()
    monkeypatch.setattr(server, "_get_layout", lambda _name: layout)
    exporter = MagicMock()
    exporter.exportToPdf.return_value = plugin_handlers.layout.LAYOUT_SUCCESS
    exporter_cls = MagicMock(return_value=exporter)
    exporter_cls.PdfExportSettings = MagicMock(return_value=MagicMock())
    monkeypatch.setattr(plugin_handlers.layout, "QgsLayoutExporter", exporter_cls)

    export_res = server.export_layout("Layout1", local_path, format="pdf")
    assert export_res == {"ok": True, "path": local_path}
    exporter.exportToPdf.assert_called_once()
    assert exporter.exportToPdf.call_args[0][0] == local_path
