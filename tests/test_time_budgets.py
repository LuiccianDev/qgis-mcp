"""execute_code and execute_processing_batch time budgets against a stubbed qgis (#43).

Both run synchronously inside QGIS's event loop under a 60s client socket timeout. Past
that the client gives up while QGIS keeps working and the result is lost for good, so the
plugin has to give up first and say why, the way execute_processing already does.
"""

import sys
import time

import pytest


@pytest.fixture
def system(plugin_handlers):
    class Server(plugin_handlers.system.SystemHandlers, plugin_handlers.base.HandlerBase):
        LOG_TAG = "test"
        iface = None

    return Server()


def test_execute_code_reports_elapsed(system):
    result = system.execute_code("print('hi')")
    assert result["executed"] is True
    assert result["stdout"] == "hi\n"
    assert 0 <= result["elapsed"] < 5


def test_execute_code_stops_a_runaway_loop_at_the_deadline(system):
    started = time.monotonic()
    result = system.execute_code("print('before')\nwhile True:\n    pass\n", timeout=0.3)
    assert time.monotonic() - started < 5
    assert result["executed"] is False
    assert result["timed_out"] is True
    assert "0.3s" in result["error"] and "timeout" in result["error"]
    assert result["stdout"] == "before\n", "output printed before the deadline must survive"
    assert result["elapsed"] >= 0.3


def test_execute_code_deadline_reaches_loops_inside_script_functions(system):
    code = "def spin():\n    while True:\n        pass\n\nspin()\n"
    assert system.execute_code(code, timeout=0.3)["timed_out"] is True


def test_execute_code_cuts_the_line_after_a_blocking_call(system):
    """A blocking call cannot be interrupted; the script stops at the next line instead."""
    result = system.execute_code("import time\ntime.sleep(0.3)\nprint('late')\n", timeout=0.1)
    assert result["timed_out"] is True
    assert result["stdout"] == ""
    assert result["elapsed"] >= 0.3


def test_execute_code_that_finishes_late_is_not_reported_cancelled(system):
    result = system.execute_code("import time\ntime.sleep(0.3)\n", timeout=0.1)
    assert result["executed"] is True
    assert "timed_out" not in result
    assert result["elapsed"] >= 0.3


def test_execute_code_restores_the_trace_function(system):
    before = sys.gettrace()
    system.execute_code("x = 1")
    system.execute_code("while True: pass", timeout=0.1)
    assert sys.gettrace() is before


def test_execute_code_errors_still_carry_elapsed(system):
    result = system.execute_code("1/0")
    assert result["executed"] is False
    assert "ZeroDivisionError" in result["traceback"]
    assert "elapsed" in result


@pytest.mark.parametrize("bad_code", [None, 123, ["print(1)"], {}])
def test_execute_code_rejects_non_string_code(plugin_handlers, system, bad_code):
    with pytest.raises(plugin_handlers.base.CommandError, match="code must be a string"):
        system.execute_code(bad_code)


@pytest.mark.parametrize(
    "bad_timeout",
    [True, False, 0, -1, -0.5, float("nan"), float("inf"), float("-inf"), "5", []],
)
def test_execute_code_rejects_invalid_timeout(plugin_handlers, system, bad_timeout):
    with pytest.raises(plugin_handlers.base.CommandError, match="timeout"):
        system.execute_code("x = 1", timeout=bad_timeout)


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("print('out'); import sys; sys.exit(2)", "SystemExit: 2"),
        ("print('out'); raise KeyboardInterrupt()", "KeyboardInterrupt"),
    ],
)
def test_execute_code_catches_base_exception_and_restores_hooks(system, code, expected):
    before_stdout, before_stderr, before_trace = sys.stdout, sys.stderr, sys.gettrace()

    result = system.execute_code(code)

    assert result["executed"] is False
    assert result["error"] == expected
    assert result["stdout"] == "out\n"
    assert "elapsed" in result
    assert sys.stdout is before_stdout
    assert sys.stderr is before_stderr
    assert sys.gettrace() is before_trace


@pytest.fixture
def processing(plugin_handlers, monkeypatch):
    class Server(plugin_handlers.processing.ProcessingHandlers, plugin_handlers.base.HandlerBase):
        LOG_TAG = "test"

    server = Server()
    budgets = []

    def slow_run(algorithm, params, feedback=None, context=None):
        budgets.append(feedback.budget)
        time.sleep(params["sleep"])
        return {"OUTPUT": params["sleep"]}

    monkeypatch.setattr(server, "_run_alg", slow_run)
    return server, budgets


def test_batch_skips_the_runs_that_would_start_after_the_budget(processing):
    server, budgets = processing
    result = server.execute_processing_batch("native:buffer", [{"sleep": 0.2}] * 4, timeout=0.3)
    assert [r["status"] for r in result["results"]] == ["success", "success", "skipped", "skipped"]
    assert result["count"] == 4
    assert result["timed_out"] is True
    assert "0.3s" in result["results"][2]["message"]
    assert 0 < budgets[1] < 0.15, "a run only gets what is left of the batch budget"


def test_batch_default_budget_is_the_processing_timeout(processing):
    server, budgets = processing
    result = server.execute_processing_batch("native:buffer", [{"sleep": 0}] * 2)
    assert [r["status"] for r in result["results"]] == ["success", "success"]
    assert "timed_out" not in result
    assert budgets[0] == pytest.approx(server._PROCESSING_TIMEOUT, abs=0.1)


def test_batch_custom_timeout_above_default_is_not_capped(processing):
    server, budgets = processing
    result = server.execute_processing_batch("native:buffer", [{"sleep": 0}], timeout=120)
    assert [r["status"] for r in result["results"]] == ["success"]
    assert budgets[0] > 100.0


@pytest.mark.parametrize(
    "bad_timeout",
    [
        float("nan"),
        float("inf"),
        float("-inf"),
        "nan",
        "NaN",
        "inf",
        "-inf",
        0,
        -1,
        601,
        True,
        False,
    ],
)
def test_timeout_guards_reject_non_finite_non_positive_and_unbounded_values(
    system, processing, plugin_handlers, bad_timeout
):
    server, _budgets = processing
    command_error = plugin_handlers.base.CommandError

    with pytest.raises(command_error, match="timeout"):
        system.execute_code("x = 1", timeout=bad_timeout)

    with pytest.raises(command_error, match="timeout"):
        server.execute_processing("native:buffer", {}, timeout=bad_timeout)

    with pytest.raises(command_error, match="timeout"):
        server.execute_processing_batch("native:buffer", [{"sleep": 0}], timeout=bad_timeout)


def test_responsive_feedback_pumps_with_throttling_and_cancels_at_deadline(
    plugin_handlers, monkeypatch
):
    now = [10.0]
    monkeypatch.setattr(plugin_handlers.base.time, "monotonic", lambda: now[0])
    process_events = plugin_handlers.base.QCoreApplication.processEvents
    process_events.reset_mock()

    fb = plugin_handlers.base.ResponsiveFeedback(1.0)
    cancelled = []
    monkeypatch.setattr(fb, "cancel", lambda: cancelled.append(True))

    fb.setProgress(10)
    assert process_events.call_count == 1
    assert fb.timed_out is False

    # Within the 0.05s pump interval: should not pump again.
    now[0] += 0.02
    fb.setProgress(20)
    assert process_events.call_count == 1

    # Past the 0.05s interval: pumps again.
    now[0] += 0.04
    fb.setProgress(30)
    assert process_events.call_count == 2
    assert fb.timed_out is False

    # At/past deadline: marks timed_out and cancels without pumping.
    now[0] = 11.0
    fb.setProgress(40)
    assert fb.timed_out is True
    assert cancelled == [True]
    assert process_events.call_count == 2


def test_processing_feedback_reuses_shared_responsive_mixin(plugin_handlers, monkeypatch):
    now = [20.0]
    monkeypatch.setattr(plugin_handlers.base.time, "monotonic", lambda: now[0])
    process_events = plugin_handlers.base.QCoreApplication.processEvents
    process_events.reset_mock()

    fb = plugin_handlers.processing._ResponsiveFeedback(0.5)
    cancelled = []
    monkeypatch.setattr(fb, "cancel", lambda: cancelled.append(True))

    fb.pushInfo("step 1")
    assert process_events.call_count == 1
    assert fb.timed_out is False

    now[0] = 20.6
    fb.pushInfo("step 2")
    assert fb.timed_out is True
    assert cancelled == [True]
