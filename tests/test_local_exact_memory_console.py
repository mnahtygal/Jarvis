import json
import os
import re
import termios
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime
from io import BytesIO, StringIO
from queue import Queue
from select import select
from time import monotonic
from unittest.mock import Mock

import pytest
from psycopg2.extensions import TRANSACTION_STATUS_IDLE, TRANSACTION_STATUS_INTRANS

from core import approved_exact_memory_persistence as persistence
from core import exact_memory_connection
from core.exact_memory_approval import ExactMemoryApprovalEngine, ExactMemoryRecordSnapshot
from core.exact_memory_repository import ExactMemoryPersistenceResult
from core.memory_approval import InteractionSource, MemoryApprovalError
from tools import local_exact_memory_console as console


class Terminal(StringIO):
    def isatty(self):
        return True

    def fileno(self):
        return 9


def run_console(monkeypatch, script, args=(), *, stdin=None, output=None, clock=lambda: 100.0,
                use_test_terminal_settings=False):
    source = Terminal() if stdin is None else stdin
    sink = Terminal() if output is None else output
    errors = StringIO()
    items = iter(script)
    current = BytesIO()

    def read(_, size):
        nonlocal current
        data = current.read(size)
        if data:
            return data
        item = next(items, b"")
        if callable(item):
            item = item()
        if isinstance(item, str):
            if "{id}" in item:
                ids = re.findall(r"Proposal ID: ([a-f0-9]{32})", sink.getvalue())
                item = item.replace("{id}", ids[-1])
            item = item.encode("utf-8")
        current = BytesIO(item)
        return current.read(size)

    with monkeypatch.context() as m:
        m.setattr(console.sys, "stdin", source)
        m.setattr(console.sys, "stdout", sink)
        m.setattr(console.sys, "stderr", errors)
        m.setattr(console, "read", read)
        m.setattr(console, "monotonic", clock)
        if not use_test_terminal_settings:
            m.setattr(console, "_hidden_input", lambda _: nullcontext())
        status = console.main(list(args))
    return status, sink.getvalue(), errors.getvalue()


def engine_spy(monkeypatch, *, lookup=None, clock=lambda: 100.0):
    lookup = Mock(return_value=None) if lookup is None else lookup
    engine = ExactMemoryApprovalEngine(lookup, clock=clock, max_pending=1)
    for name in ("propose", "approve", "cancel", "cleanup_expired"):
        setattr(engine, name, Mock(wraps=getattr(engine, name)))
    monkeypatch.setattr(console, "_build_backend", Mock(return_value=engine))
    return engine, lookup


def fake_db_connection(row=None, *, writing=False):
    conn = Mock(closed=0, autocommit=False)
    conn.get_transaction_status.side_effect = [TRANSACTION_STATUS_IDLE, TRANSACTION_STATUS_INTRANS]
    cur = conn.cursor.return_value

    def execute(sql, params=None):
        if sql.lstrip().startswith("SELECT"):
            cur.rowcount, cur.fetchone.return_value = int(row is not None), row
        elif writing and sql.lstrip().startswith("INSERT INTO public.memories"):
            cur.rowcount, cur.fetchone.return_value = 1, (19,)
        elif writing and sql.lstrip().startswith("INSERT INTO public.memory_history"):
            cur.rowcount = 1
        elif not sql.startswith("SET LOCAL "):
            pytest.fail("unexpected SQL category for test connection")

    cur.execute.side_effect = execute
    return conn


def test_default_synthetic_console_never_constructs_database_factory_or_adapter(monkeypatch):
    untouched = Mock(side_effect=AssertionError("database mode must not initialize"))
    monkeypatch.setattr(exact_memory_connection, "thor_connection_factory", untouched)
    monkeypatch.setattr(persistence, "ApprovedExactMemoryPersistence", untouched)
    status, output, _ = run_console(monkeypatch, [
        "help\n", "create\n", "  My New Device  \n", "  New Device: A  \n",
        "approve exact memory {id}\n", "create\n", "my new device\n", "Another value\n",
        "cancel exact memory {id}\n", "exit\n",
    ])
    assert status == 0
    assert "SYNTHETIC DRY RUN. All fixture data is synthetic." in output
    assert output.count("Existing record ID: ABSENT") == 2
    assert 'Normalized key: "my new device"' in output
    assert 'Proposed value: "  New Device\\u003a A  "' in output
    assert "Approved with persistence disabled. Nothing was written or changed." in output
    untouched.assert_not_called()


@pytest.mark.parametrize(("operation", "key", "value", "old", "new"), [
    ("create", " absent ", "  New value  ", "ABSENT", '"  New value  "'),
    ("update", " Synthetic Device ", "  New value  ", '"  Synthetic calibration fixture  "', '"  New value  "'),
    ("delete", "Synthetic Empty", None, '""', "ABSENT"),
])
def test_guided_review_preserves_exact_values_and_nulls(monkeypatch, operation, key, value, old, new):
    args = [f"{operation}\n", f"{key}\n"]
    if value is not None:
        args.append(f"{value}\n")
    status, output, _ = run_console(monkeypatch, [*args, "approve exact memory {id}\n"])
    assert status == 0
    assert f"Operation: {operation.upper()}" in output
    assert f'Normalized key: "{key.strip().lower()}"' in output
    assert f"Existing record ID: {dict(create='ABSENT', update='1', delete='2')[operation]}" in output
    assert f"Existing value: {old}" in output
    assert f"Proposed value: {new}" in output
    assert output.count("Proposed value>") == int(operation != "delete")
    if operation == "update":
        assert "Existing created_at: 2026-01-01 00:00:00" in output
    if operation != "create":
        assert "Existing updated_at: NULL" in output
    if operation == "delete":
        assert "Existing created_at: NULL" in output
    assert "Expires in at most 120 seconds." in output


def test_db_review_looks_up_once_and_never_constructs_persistence(monkeypatch):
    conn = fake_db_connection((19, "db key", "", None, None))
    factory = Mock(return_value=conn)
    build = Mock(return_value=factory)
    forbidden = Mock(side_effect=AssertionError("database review must never instantiate adapter"))
    monkeypatch.setattr(exact_memory_connection, "thor_connection_factory", build)
    monkeypatch.setattr(persistence, "ApprovedExactMemoryPersistence", forbidden)
    status, output, _ = run_console(monkeypatch, [
        "update\n", " DB Key  \n", "  Actual review  \n", "review\n",
        "approve exact memory {id}\n", "exit\n",
    ], ["--review-db"])
    assert status == 0
    assert "DATABASE REVIEW. Actual database records. Persistence is disabled." in output
    assert output.count('Existing value: ""') == 2
    assert output.count('Proposed value: "  Actual review  "') == 2
    build.assert_called_once_with()
    factory.assert_called_once_with()
    forbidden.assert_not_called()
    conn.set_session.assert_called_once_with(isolation_level="READ COMMITTED", readonly=True, deferrable=False)
    conn.rollback.assert_called_once()
    conn.commit.assert_not_called()


def test_persist_uses_real_adapter_and_only_one_explicit_approval(monkeypatch):
    reader = fake_db_connection()
    writer = fake_db_connection(writing=True)
    factory = Mock(side_effect=[reader, writer])
    monkeypatch.setattr(exact_memory_connection, "thor_connection_factory", lambda: factory)
    compose = Mock(wraps=persistence.ApprovedExactMemoryPersistence)
    monkeypatch.setattr(persistence, "ApprovedExactMemoryPersistence", compose)
    monkeypatch.setattr(console, "ExactMemoryApprovalEngine",
                        Mock(side_effect=AssertionError("console must not own a second engine")))
    status, output, _ = run_console(monkeypatch, [
        "create\n", "Db Key\n", "  Exact Value  \n", "status\n",
        "yes\n", "approve exact memory {id}\n", "approve exact memory {id}\n",
    ], ["--persist"])
    assert status == 0
    assert "PERSISTENCE ENABLED" in output
    assert output.count("Committed the approved exact-memory operation.") == 1
    assert "No valid matching approval" in output
    compose.assert_called_once()
    assert factory.call_count == 2
    reader.commit.assert_not_called()
    writer.commit.assert_called_once()
    history = writer.cursor.return_value.execute.call_args
    assert history.args[1] == ("remember", "db key", None, "  Exact Value  ")


@pytest.mark.parametrize("mode", ["--review-db", "--persist"])
def test_db_startup_or_lookup_error_never_falls_back(monkeypatch, mode):
    failure = Mock(side_effect=RuntimeError("private driver marker"))
    monkeypatch.setattr(exact_memory_connection, "thor_connection_factory", failure)
    status, output, errors = run_console(monkeypatch, ["exit\n"], [mode])
    assert status == 2
    assert "SYNTHETIC DRY RUN" not in output
    assert "Console failed" in errors
    assert "private driver marker" not in output + errors
    failure.assert_called_once_with()

    monkeypatch.setattr(exact_memory_connection, "thor_connection_factory", lambda: failure)
    failure.reset_mock()
    status, output, errors = run_console(monkeypatch, ["create\n", "some key\n", "some value\n"], [mode])
    assert status == 2
    assert "SYNTHETIC DRY RUN" not in output
    assert "Guided input or proposal rejected" in output
    assert "private driver marker" not in output + errors
    failure.assert_called_once_with()


@pytest.mark.parametrize("args", [
    ["--review-db", "--persist"], ["--interaction-id=private-arg"], ["--source=private-arg"],
    ["--password=private-arg"], ["--host=private-arg"], ["--pers"],
])
def test_invalid_options_are_sanitized(monkeypatch, capsys, args):
    backend = Mock()
    monkeypatch.setattr(console, "_build_backend", backend)
    with pytest.raises(SystemExit) as error:
        console.main(args)
    assert error.value.code == 2
    errors = capsys.readouterr().err
    assert "invalid startup options" in errors
    assert "private-arg" not in errors + str(error.value)
    backend.assert_not_called()


@pytest.mark.parametrize(("input_tty", "output_tty"), [(True, False), (False, True)])
def test_both_streams_must_be_interactive(monkeypatch, input_tty, output_tty):
    backend = Mock()
    monkeypatch.setattr(console, "_build_backend", backend)
    status, _, errors = run_console(monkeypatch, [], ["--persist"],
                                     stdin=Terminal() if input_tty else StringIO(),
                                     output=Terminal() if output_tty else StringIO())
    assert status == 2
    assert "Interactive terminal input and output are required." in errors
    backend.assert_not_called()


def test_interaction_identity_is_generated_for_each_session(monkeypatch):
    engine, _ = engine_spy(monkeypatch)
    for _ in range(2):
        status, output, _ = run_console(monkeypatch, ["create\n", "key\n", "value\n", "exit\n"])
        assert status == 0
    calls = [entry.kwargs for entry in engine.propose.call_args_list]
    ids = {call["interaction_id"] for call in calls}
    assert len(ids) == 2 and all(re.fullmatch(r"[a-f0-9]{32}", value) for value in ids)
    assert all(call["source"] is InteractionSource.TRUSTED_LOCAL_USER for call in calls)
    assert all(value not in output for value in ids)
    assert engine.cancel.call_count == 2


def test_approval_and_cancellation_have_exact_syntax_and_are_single_use(monkeypatch):
    engine, _ = engine_spy(monkeypatch)
    status, output, _ = run_console(monkeypatch, [
        "create\n", "key\n", "value\n", "approve\n", "yes\n", "approve memory {id}\n",
        "approve exact memory {id} extra\n", "approve exact memory " + "0" * 32 + "\n",
        " cancel exact memory {id}\n", "cancel exact memory {id}\n", "approve exact memory {id}\n",
        "create\n", "second key\n", "value\n", "approve exact memory {id}\n",
        "approve exact memory {id}\n",
    ])
    assert status == 0
    assert output.count("No valid matching approval") == 3
    engine.approve.assert_called_once()
    engine.cancel.assert_called_once()
    assert engine.propose.call_count == 2


def test_review_does_not_refresh_deadline_or_do_another_lookup(monkeypatch):
    now = [100.0]
    clock = lambda: now[0]
    engine, lookup = engine_spy(monkeypatch, clock=clock)

    def review_later():
        now[0] = 219.0
        return "review\n"

    def expiry_status():
        now[0] = 220.0
        return "status\n"

    status, output, _ = run_console(monkeypatch, [
        "create\n", "key\n", "value\n", review_later, expiry_status,
        "approve exact memory {id}\n", "review\n",
    ], clock=clock)
    assert status == 0
    assert "Expires in at most 120 seconds." in output
    assert "Expires in at most 1 seconds." in output
    assert output.count("Previous proposal expired. No pending proposal.") == 2
    ids = re.findall(r"Proposal ID: ([a-f0-9]{32})", output)
    assert len(ids) == 2 and ids[0] == ids[1]
    lookup.assert_called_once_with("key")
    engine.approve.assert_not_called()


def test_new_guided_request_while_pending_cancels_and_does_not_parse_leftovers(monkeypatch):
    engine, lookup = engine_spy(monkeypatch)
    status, output, _ = run_console(monkeypatch, [
        "create\n", "first key\n", "first value\n", "update\n", "approve exact memory {id}\n",
    ])
    assert status == 2
    assert "already pending" in output
    assert output.count("Memory key>") == 1
    lookup.assert_called_once_with("first key")
    engine.cancel.assert_called_once()
    engine.approve.assert_not_called()


@pytest.mark.parametrize(("key", "value"), [
    (b"bad\x1b[31m", b"leftover"), (b"bad\tkey", b"leftover"),
    ("bad\u202ekey".encode(), b"leftover"), ("bad\u2028key".encode(), b"leftover"),
    (b"k" * 6000, b"leftover"), (b"safe", b"v" * 6400),
    (b"safe", b"invalid\xff"), (b"safe", b""), (b"", b"any"),
    (b"password", b"private input"),
])
def test_rejected_guided_input_cannot_become_a_proposal_or_parse_queued_commands(monkeypatch, key, value):
    engine, lookup = engine_spy(monkeypatch)
    status, output, errors = run_console(monkeypatch, [
        b"create\n", key + b"\n", value + b"\n", b"help\n",
        b"approve exact memory " + b"a" * 32 + b"\n",
    ])
    assert status == 2
    assert "Session closed without approval" in output
    assert "create | update | delete" not in output
    assert "private input" not in output + errors
    assert "\x1b" not in output
    assert "Proposal ID:" not in output
    lookup.assert_not_called()
    engine.approve.assert_not_called()


def test_overlong_command_is_drained_at_the_line_boundary(monkeypatch):
    status, output, _ = run_console(monkeypatch, [b"x" * 7000 + b"help\n", b"status\n"])
    assert status == 0
    assert "Input is too long" in output
    assert "create | update | delete" not in output
    assert "No pending proposal" in output


@pytest.mark.parametrize("endings", [
    ("\n",) * 5,
    ("\r",) * 5,
    ("\r\n",) * 5,
    ("\r\n", "\n", "\r", "\r\n", "\n"),
], ids=["lf", "cr", "crlf", "mixed"])
def test_guided_delimiters_preserve_fields_and_require_confirmation(monkeypatch, endings):
    engine, lookup = engine_spy(monkeypatch)
    value = "  Caf\u00e9 \U0001f600  "
    lines = ["create", "  Mixed Key  ", value, "approve exact memory {id}", "exit"]
    status, output, errors = run_console(monkeypatch, [line + end for line, end in zip(lines, endings)])
    assert status == 0 and not errors
    assert "Unknown command" not in output
    lookup.assert_called_once_with("mixed key")
    engine.propose.assert_called_once()
    assert engine.propose.call_args.kwargs["proposed_value"] == value
    engine.approve.assert_called_once()
    engine.cancel.assert_not_called()
    assert "Approved with persistence disabled" in output


@pytest.mark.parametrize("ending", ["\n", "\r", "\r\n"], ids=["lf", "cr", "crlf"])
@pytest.mark.parametrize("field", ["key", "value"])
def test_empty_guided_fields_stay_empty_and_do_not_parse_queued_commands(monkeypatch, ending, field):
    engine, lookup = engine_spy(monkeypatch)
    key, value = ("", "nonempty value") if field == "key" else ("nonempty key", "")
    status, output, _ = run_console(monkeypatch, [
        ending.join(["create", key, value, "approve exact memory " + "0" * 32, "status", ""]),
    ])
    assert status == 2
    assert "Session closed without approval" in output
    assert "Unauthorized" not in output and "No pending proposal" not in output
    engine.propose.assert_called_once()
    assert engine.propose.call_args.kwargs["memory_key"] == key
    assert engine.propose.call_args.kwargs["proposed_value"] == value
    lookup.assert_not_called()
    engine.approve.assert_not_called()


def test_overlong_crlf_command_drains_and_suppresses_only_its_trailing_lf(monkeypatch):
    status, output, _ = run_console(monkeypatch, [b"x" * 7000 + b"help\r", b"\nstatus\r\n"])
    assert status == 0
    assert output.count("Input is too long") == 1
    assert "Unknown command" not in output and "create | update | delete" not in output
    assert output.count("No pending proposal") == 1


def test_overlong_crlf_guided_value_cannot_leave_an_approval_command(monkeypatch):
    engine, lookup = engine_spy(monkeypatch)
    status, output, _ = run_console(monkeypatch, [
        b"create\r\nkey\r\n", b"v" * 5000 + b"\r", b"\napprove exact memory " + b"a" * 32 + b"\r\n",
    ])
    assert status == 2
    assert "Session closed without approval" in output and "Unauthorized" not in output
    engine.propose.assert_not_called()
    lookup.assert_not_called()
    engine.approve.assert_not_called()


@pytest.mark.parametrize("complete", [False, True])
def test_eof_after_cr_never_approves_or_accepts_an_incomplete_field(monkeypatch, complete):
    engine, lookup = engine_spy(monkeypatch)
    tail = b"value\r" if complete else b""
    status, _, _ = run_console(monkeypatch, [b"create\rkey\r" + tail])
    assert status == 0
    assert lookup.call_count == engine.propose.call_count == engine.cancel.call_count == int(complete)
    engine.approve.assert_not_called()


def test_cr_followed_by_two_lfs_preserves_one_empty_command(monkeypatch):
    status, output, _ = run_console(monkeypatch, [b"status\r\n\nexit\r"])
    assert status == 0
    assert output.count("No pending proposal") == 1
    assert output.count("Unknown command") == 1


def test_new_session_does_not_inherit_optional_lf_state(monkeypatch):
    status, output, _ = run_console(monkeypatch, [b"exit\r"])
    assert status == 0 and "Unknown command" not in output
    status, output, _ = run_console(monkeypatch, [b"\nstatus\nexit\n"])
    assert status == 0
    assert output.count("Unknown command") == 1
    assert "No pending proposal" in output


@pytest.mark.parametrize(("input_lines", "code"), [
    (["create\n"], 0), (["create\n", b"partial"], 0),
    (["create\n", "key\n"], 0), (["create\n", "key\n", b"partial\x04"], 0),
    (["create\n", "key\n", b"partial\x03"], 130),
])
def test_incomplete_guided_input_and_interrupt_never_create_a_proposal(monkeypatch, input_lines, code):
    engine, lookup = engine_spy(monkeypatch)
    status, output, _ = run_console(monkeypatch, input_lines)
    assert status == code
    assert "Proposal ID:" not in output
    lookup.assert_not_called()
    engine.propose.assert_not_called()


@pytest.mark.parametrize("ending", [b"exit\n", b"", b"\x03"])
def test_session_exit_cancels_outstanding_proposals(monkeypatch, ending):
    engine, _ = engine_spy(monkeypatch)
    status, _, _ = run_console(monkeypatch, ["create\n", "key\n", "value\n", ending])
    assert status == (130 if ending == b"\x03" else 0)
    engine.cancel.assert_called_once()
    with pytest.raises(MemoryApprovalError, match="^no_matching_proposal$"):
        approval = engine.cancel.call_args.kwargs | {
            "command": engine.cancel.call_args.kwargs["command"].replace("cancel ", "approve ", 1),
        }
        engine.approve(**approval)


def test_review_rendering_failure_cancels_and_prevents_confirmation(monkeypatch):
    engine, _ = engine_spy(monkeypatch)
    monkeypatch.setattr(console, "_review", Mock(side_effect=OSError("private terminal marker")))
    status, output, errors = run_console(monkeypatch, [
        "create\n", "key\n", "value\n", "approve exact memory " + "0" * 32 + "\n",
    ])
    assert status == 2
    assert "private terminal marker" not in output + errors
    engine.cancel.assert_called_once()
    engine.approve.assert_not_called()


def test_display_is_reversible_and_cannot_mimic_trusted_messages_when_wrapped(monkeypatch):
    monkeypatch.setenv("COLUMNS", "8")
    value = '  Console: Committed "it" \\ Café 😀  '
    status, output, _ = run_console(monkeypatch, ["create\n", "key\n", value + "\n", "review\n"])
    assert status == 0
    lines = [line.removeprefix("Proposed value: ") for line in output.splitlines()
             if line.startswith("Proposed value: ")]
    assert len(lines) == 2
    for escaped in lines:
        assert escaped.isascii()
        assert ":" not in escaped
        assert json.loads(escaped) == value
    assert "Console: Committed" not in output


def test_real_terminal_keeps_overlong_input_separate_from_next_command():
    master, slave = os.openpty()
    with os.fdopen(slave, "r") as stdin, ThreadPoolExecutor(max_workers=1) as worker:
        try:
            original = termios.tcgetattr(stdin)
            with console._hidden_input(stdin):
                active = termios.tcgetattr(stdin)
                assert not active[3] & (termios.ICANON | termios.ECHO | termios.ECHONL)
                out = StringIO()

                def receive():
                    reader = console._InputReader(stdin, out)
                    with pytest.raises(console._RejectedInput, match="too long"):
                        reader.read_line("Value>", 1000)
                    return reader.read_line("Command>", 64)

                result = worker.submit(receive)
                os.set_blocking(master, False)
                packet = memoryview(b"x" * 6000 + b"approve\nstatus\r")
                deadline = monotonic() + 5
                while packet:
                    assert select([], [master], [], max(0, deadline - monotonic()))[1]
                    try:
                        packet = packet[os.write(master, packet):]
                    except BlockingIOError:
                        assert monotonic() < deadline
                assert result.result(timeout=5) == "status"
            assert termios.tcgetattr(stdin) == original
        finally:
            os.close(master)


@pytest.mark.parametrize("style", ["paired", "split", "standalone"])
def test_real_terminal_guided_cr_and_crlf_framing(style):
    events = Queue()

    class ObservedOutput(StringIO):
        def write(self, data):
            if data.startswith("Console: "):
                events.put(data)
            return super().write(data)

    def wait_for(message):
        deadline = monotonic() + 5
        while (line := events.get(timeout=max(0, deadline - monotonic()))) != message:
            assert monotonic() < deadline
        return line

    master, slave = os.openpty()
    with os.fdopen(slave, "r") as stdin, ThreadPoolExecutor(max_workers=1) as worker:
        try:
            original = termios.tcgetattr(stdin)
            output, errors = ObservedOutput(), StringIO()

            def session():
                with console._hidden_input(stdin):
                    return console._run_session(stdin, output, errors, console._Mode.SYNTHETIC, monotonic)

            result = worker.submit(session)
            wait_for("Console: Command>")
            end = b"\r\n" if style == "paired" else b"\r"
            os.write(master, b"create" + end)
            # In the split and standalone cases no LF or other byte has
            # arrived yet. The key prompt proves CR completed immediately.
            wait_for("Console: Memory key>")
            if style == "split":
                os.write(master, b"\n")
            os.write(master, b"  PTY Key  " + end)
            wait_for("Console: Proposed value>")
            if style == "split":
                os.write(master, b"\n")
            os.write(master, "  PTY Caf\u00e9  ".encode() + end)
            wait_for("Console: Command>")
            assert 'Normalized key: "pty key"' in output.getvalue()
            assert 'Proposed value: "  PTY Caf\\u00e9  "' in output.getvalue()
            proposal_id = re.search(r"Proposal ID: ([a-f0-9]{32})", output.getvalue())[1]
            assert "Approved with persistence disabled" not in output.getvalue()
            if style == "split":
                os.write(master, b"\n")
            os.write(master, f"approve exact memory {proposal_id}\r\nexit\r".encode())
            assert result.result(timeout=5) == 0
            assert output.getvalue().count("Approved with persistence disabled") == 1
            assert not errors.getvalue()
            assert termios.tcgetattr(stdin) == original
        finally:
            os.close(master)


@pytest.mark.parametrize(("result", "expected", "continue_session"), [
    (ExactMemoryPersistenceResult("persisted", 17), "Committed the approved", True),
    (ExactMemoryPersistenceResult("unauthorized"), "No valid matching", True),
    (ExactMemoryPersistenceResult("conflict"), "fresh proposal and explicit approval", True),
    (ExactMemoryPersistenceResult("persistence_failed"), "No automatic retry", True),
    (ExactMemoryPersistenceResult("commit_uncertain"), "may already have committed", False),
    (ExactMemoryPersistenceResult("private bogus status"), "may already have committed", False),
    (ExactMemoryPersistenceResult("persisted", True), "may already have committed", False),
    (ExactMemoryPersistenceResult("unauthorized", 17), "may already have committed", False),
    ({"status": "persisted"}, "may already have committed", False),
    (None, "may already have committed", False),
])
def test_persistence_outcomes_are_sanitized_and_never_retried(monkeypatch, result, expected, continue_session):
    engine, _ = engine_spy(monkeypatch)

    def persist(**params):
        engine.approve(**params)
        return result

    engine.approve_and_persist = Mock(side_effect=persist)
    status, output, _ = run_console(monkeypatch, [
        "create\n", "key\n", "value\n", "approve exact memory {id}\n",
        "approve exact memory {id}\n", "help\n",
    ], ["--persist"])
    assert status == (0 if continue_session else 2)
    assert expected in output
    assert ("create | update | delete" in output) is continue_session
    assert "private bogus status" not in output
    if not continue_session:
        assert "Verify current database state and history" in output
        assert "Nothing was written or changed." not in output
    engine.approve_and_persist.assert_called_once()


@pytest.mark.parametrize(("failure", "code"), [
    (KeyboardInterrupt(), 130), (OSError("private driver marker"), 2),
])
def test_persistence_interruption_or_io_error_warns_about_uncertain_commit(monkeypatch, failure, code):
    engine, _ = engine_spy(monkeypatch)
    engine.approve_and_persist = Mock(side_effect=failure)
    status, output, errors = run_console(monkeypatch, [
        "create\n", "key\n", "value\n", "approve exact memory {id}\n", "approve exact memory {id}\n",
    ], ["--persist"])
    assert status == code
    assert "may already have committed" in errors
    assert "private driver marker" not in output + errors
    engine.approve_and_persist.assert_called_once()
    engine.cancel.assert_called_once()


def test_failure_delivering_a_commit_outcome_reports_uncertainty(monkeypatch):
    class BrokenOutcomeOutput(Terminal):
        def write(self, message):
            if "Committed the approved" in message:
                raise OSError("private output marker")
            return super().write(message)

    engine, _ = engine_spy(monkeypatch)
    engine.approve_and_persist = Mock(return_value=ExactMemoryPersistenceResult("persisted", 17))
    status, output, errors = run_console(monkeypatch, [
        "create\n", "key\n", "value\n", "approve exact memory {id}\n",
    ], ["--persist"], output=BrokenOutcomeOutput())
    assert status == 2
    assert "may already have committed" in errors
    assert "private output marker" not in output + errors
    engine.approve_and_persist.assert_called_once()


@pytest.mark.parametrize(("action", "code"), [
    (b"exit\n", 0), (b"", 0), (b"\x03", 130), (b"status\r\n\x03", 130), ("exception", 2),
])
def test_terminal_flags_and_queued_input_are_restored(monkeypatch, action, code):
    flags = termios.ICANON | termios.ECHO | termios.ECHONL | termios.IEXTEN
    original = [termios.ICRNL | termios.IXON, 0, termios.CS8, flags, 0, 0,
                [b"\xff"] * termios.NCCS]
    set_settings = Mock()
    monkeypatch.setattr(console.termios, "tcgetattr", Mock(return_value=original))
    monkeypatch.setattr(console.termios, "tcsetattr", set_settings)
    monkeypatch.setattr(console.os, "fpathconf", lambda *_: 0)

    def error():
        raise OSError("private input detail")

    status, _, errors = run_console(monkeypatch, [error if action == "exception" else action],
                                     use_test_terminal_settings=True)
    assert status == code
    assert "private input detail" not in errors
    assert set_settings.call_count == 2
    fd, when, active = set_settings.call_args_list[0].args
    assert fd == 9 and when == termios.TCSAFLUSH
    assert active[0] == 0 and active[3] & flags == 0 and active[3] & termios.ISIG
    assert active[6][termios.VINTR] == b"\x03"
    assert active[6][termios.VQUIT] == active[6][termios.VSUSP] == b"\x00"
    assert active[6][termios.VMIN] == 1 and active[6][termios.VTIME] == 0
    set_settings.assert_called_with(9, termios.TCSAFLUSH, original)
    assert original[3] == flags and original[6] == [b"\xff"] * termios.NCCS
