import traceback
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from unittest.mock import Mock, call

import pytest
from psycopg2 import Error, OperationalError
from psycopg2.extensions import (
    TRANSACTION_STATUS_ACTIVE,
    TRANSACTION_STATUS_IDLE,
    TRANSACTION_STATUS_INERROR,
    TRANSACTION_STATUS_INTRANS,
    TRANSACTION_STATUS_UNKNOWN,
)

from core.exact_memory_approval import ExactMemoryOperation, ExactMemoryProposal, ExactMemoryRecordSnapshot
from core.exact_memory_repository import ExactMemoryLookupError, ExactMemoryRepository
from core.memory_approval import ProposalStatus


CREATE, UPDATE, DELETE = ExactMemoryOperation
KEY = "my camera's key %s"
VALUE = "  Exact Value, 'quoted'; --  "
CREATED = datetime(2026, 11, 28, 9, 20)
UPDATED = datetime(2026, 11, 28, 9, 21)
ROW = (19, KEY, "  Previous Value  ", CREATED, UPDATED)


class ServerError(Error):
    def __init__(self, code):
        super().__init__("private driver payload")
        self.code = code

    @property
    def pgcode(self):
        return self.code


def database(*responses, initial_status=TRANSACTION_STATUS_IDLE, commit_status=TRANSACTION_STATUS_INTRANS):
    """A scripted DB-API double. Every non-configuration command consumes a response."""
    trace = Mock()
    conn = trace.connection
    conn.closed = 0
    conn.autocommit = False
    conn.get_transaction_status.side_effect = [initial_status, commit_status]
    cur = conn.cursor.return_value
    script = iter(responses)

    def execute(sql, params=None):
        if sql.startswith("SET LOCAL "):
            return
        result = next(script)
        if isinstance(result, BaseException):
            raise result
        cur.rowcount, cur.fetchone.return_value = result

    cur.execute.side_effect = execute
    trace.connect.return_value = conn
    return ExactMemoryRepository(trace.connect), trace, conn, cur


def sql_calls(cur):
    return [
        (" ".join(entry.args[0].split()), entry.args[1])
        for entry in cur.execute.call_args_list if len(entry.args) == 2
    ]


def approved(operation, row=ROW, value=VALUE):
    snapshot = None if operation is CREATE else ExactMemoryRecordSnapshot(*row)
    return ExactMemoryProposal(
        proposal_id="0" * 32, interaction_id="synthetic", operation=operation,
        memory_key=KEY, existing_record=snapshot,
        proposed_value=None if operation is DELETE else value,
        created_at=0.0, expires_at=120.0, status=ProposalStatus.APPROVED,
    )


def assert_finished(conn, cur, *, committed=False):
    if committed:
        conn.commit.assert_called_once_with()
        conn.rollback.assert_not_called()
    else:
        conn.commit.assert_not_called()
        conn.rollback.assert_called_once_with()
    cur.close.assert_called_once_with()
    conn.close.assert_called_once_with()


@pytest.mark.parametrize("row", [None, ROW, (19, KEY, "", None, None), (19, KEY, " ", CREATED, None)])
def test_lookup_preserves_exact_row_and_uses_read_only_transaction(row):
    repo, trace, conn, cur = database((int(row is not None), row))
    snapshot = repo.lookup(KEY)
    assert snapshot == (None if row is None else ExactMemoryRecordSnapshot(*row))
    trace.connect.assert_called_once_with()
    conn.set_session.assert_called_once_with(
        isolation_level="READ COMMITTED", readonly=True, deferrable=False,
    )
    assert cur.execute.call_args_list[:3] == [
        call("SET LOCAL lock_timeout = '2s'"),
        call("SET LOCAL statement_timeout = '5s'"),
        call("SET LOCAL idle_in_transaction_session_timeout = '10s'"),
    ]
    [(sql, params)] = sql_calls(cur)
    assert sql == (
        "SELECT id, memory_key, memory_value, created_at, updated_at "
        "FROM public.memories WHERE memory_key = %s"
    )
    assert params == (KEY,)
    assert_finished(conn, cur)


@pytest.mark.parametrize("key", [None, False, "", " ", "Mixed Case", " key", "key\n", "k" * 257])
def test_lookup_rejects_invalid_or_non_normalized_keys_before_connecting(key):
    repo, trace, _, _ = database()
    with pytest.raises(ExactMemoryLookupError, match="^invalid_key$"):
        repo.lookup(key)
    trace.connect.assert_not_called()


@pytest.mark.parametrize(("count", "row"), [
    (2, ROW), (-1, None), (True, ROW), (0, ROW), (1, None),
    (1, {"id": 19}), (1, (19, KEY, "short")),
    (1, (19, "another key", "value", None, None)),
    (1, (True, KEY, "value", None, None)),
    (1, (0, KEY, "value", None, None)),
    (1, (2**31, KEY, "value", None, None)),
    (1, (19, None, "value", None, None)),
    (1, (19, KEY, None, None, None)),
    (1, (19, KEY, "value", "timestamp", None)),
    (1, (19, KEY, "value", None, UPDATED.replace(tzinfo=timezone.utc))),
])
def test_lookup_fails_closed_on_unexpected_data(count, row):
    repo, _, conn, cur = database((count, row))
    with pytest.raises(ExactMemoryLookupError, match="^lookup_failed$"):
        repo.lookup(KEY)
    assert_finished(conn, cur)


@pytest.mark.parametrize("state", [
    TRANSACTION_STATUS_ACTIVE, TRANSACTION_STATUS_INTRANS, TRANSACTION_STATUS_INERROR,
    TRANSACTION_STATUS_UNKNOWN, False,
])
@pytest.mark.parametrize("read", [False, True])
def test_non_idle_connection_does_not_execute_database_sql(state, read):
    repo, _, conn, cur = database(initial_status=state)
    if read:
        with pytest.raises(ExactMemoryLookupError, match="^lookup_failed$"):
            repo.lookup(KEY)
    else:
        assert repo._persist(approved(CREATE)).status == "persistence_failed"
    conn.set_session.assert_not_called()
    conn.cursor.assert_not_called()
    conn.rollback.assert_not_called()
    conn.commit.assert_not_called()
    cur.execute.assert_not_called()
    conn.close.assert_called_once_with()


@pytest.mark.parametrize(("attribute", "value"), [("autocommit", True), ("closed", 1)])
def test_closed_and_autocommit_connections_are_rejected(attribute, value):
    repo, _, conn, _ = database()
    setattr(conn, attribute, value)
    with pytest.raises(ExactMemoryLookupError, match="^lookup_failed$"):
        repo.lookup(KEY)
    conn.set_session.assert_not_called()
    conn.cursor.assert_not_called()
    conn.close.assert_called_once_with()


def test_factory_is_required():
    with pytest.raises(TypeError, match="connection_factory"):
        ExactMemoryRepository(None)


@pytest.mark.parametrize("stage", ["factory", "configure", "cursor", "set-local", "select", "fetch",
                                  "rollback", "cursor-close", "connection-close"])
def test_lookup_failure_or_cleanup_error_never_means_absent(stage, caplog):
    repo, trace, conn, cur = database((0, None))
    secret = "private driver detail"
    failure = OperationalError(secret)
    step = {
        "factory": trace.connect, "configure": conn.set_session,
        "cursor": conn.cursor, "set-local": cur.execute, "select": cur.execute,
        "fetch": cur.fetchone, "rollback": conn.rollback, "cursor-close": cur.close,
        "connection-close": conn.close,
    }[stage]
    if stage == "select":
        execute = cur.execute.side_effect

        def fail_on_select(sql, params=None):
            if params is not None:
                raise failure
            execute(sql)

        cur.execute.side_effect = fail_on_select
    else:
        step.side_effect = failure
    with pytest.raises(ExactMemoryLookupError, match="^lookup_failed$") as exc:
        repo.lookup(KEY)
    assert exc.value.__context__ is None
    assert secret not in "".join(traceback.format_exception(exc.value)) + caplog.text
    trace.connect.assert_called_once_with()
    conn.commit.assert_not_called()
    if stage == "factory":
        conn.close.assert_not_called()
    else:
        conn.rollback.assert_called_once_with()
        conn.close.assert_called_once_with()
        if stage not in {"configure", "cursor"}:
            cur.close.assert_called_once_with()


@pytest.mark.parametrize(("operation", "row"), [
    (CREATE, ROW),
    (UPDATE, ROW), (UPDATE, (19, KEY, "", None, None)),
    (DELETE, ROW), (DELETE, (19, KEY, "", None, None)),
])
def test_verified_mutation_and_history_commit_on_same_connection(operation, row):
    script = [] if operation is CREATE else [(1, row)]
    repo, trace, conn, cur = database(*script, (1, (19,)), (1, None))
    outcome = repo._persist(approved(operation, row))
    assert (outcome.status, outcome.record_id) == ("persisted", 19)
    with pytest.raises(FrozenInstanceError):
        outcome.record_id = 20
    trace.connect.assert_called_once_with()
    conn.set_session.assert_called_once_with(
        isolation_level="READ COMMITTED", readonly=False, deferrable=False,
    )
    assert cur.execute.call_args_list[:4] == [
        call("SET LOCAL lock_timeout = '2s'"),
        call("SET LOCAL statement_timeout = '5s'"),
        call("SET LOCAL idle_in_transaction_session_timeout = '10s'"),
        call("SET LOCAL synchronous_commit = 'on'"),
    ]
    statements = sql_calls(cur)
    if operation is not CREATE:
        assert statements.pop(0) == (
            "SELECT id, memory_key, memory_value, created_at, updated_at "
            "FROM public.memories WHERE memory_key = %s FOR UPDATE", (KEY,),
        )
    (mutation, params), (audit, values) = statements
    if operation is CREATE:
        assert mutation == (
            "INSERT INTO public.memories (memory_key, memory_value) VALUES (%s, %s) "
            "ON CONFLICT (memory_key) DO NOTHING RETURNING id"
        )
        assert params == (KEY, VALUE)
        assert values == ("remember", KEY, None, VALUE)
    elif operation is UPDATE:
        assert mutation == (
            "UPDATE public.memories SET memory_value = %s, updated_at = clock_timestamp()::timestamp "
            "WHERE id = %s AND memory_key = %s RETURNING id"
        )
        assert params == (VALUE, 19, KEY)
        assert values == ("update", KEY, row[2], VALUE)
    else:
        assert mutation == "DELETE FROM public.memories WHERE id = %s AND memory_key = %s RETURNING id"
        assert params == (19, KEY)
        assert values == ("forget", KEY, row[2], None)
    assert audit == (
        "INSERT INTO public.memory_history (action_type, memory_key, old_value, new_value, event_timestamp) "
        "VALUES (%s, %s, %s, %s, clock_timestamp()::timestamp)"
    )
    assert KEY not in mutation + audit and VALUE not in mutation + audit
    assert KEY not in repr(outcome) and VALUE not in repr(outcome)
    assert trace.mock_calls.index(call.connection.cursor().execute(*cur.execute.call_args.args)) < (
        trace.mock_calls.index(call.connection.commit())
    )
    assert_finished(conn, cur, committed=True)


def test_create_conflict_does_not_insert_history_or_commit():
    repo, _, conn, cur = database((0, None))
    outcome = repo._persist(approved(CREATE))
    assert (outcome.status, outcome.record_id) == ("conflict", None)
    assert len(sql_calls(cur)) == 1
    assert_finished(conn, cur)


@pytest.mark.parametrize("comparison", [
    None,
    (20, KEY, ROW[2], CREATED, UPDATED),
    (19, KEY.upper(), ROW[2], CREATED, UPDATED),
    (19, KEY, ROW[2].strip(), CREATED, UPDATED),
    (19, KEY, ROW[2], CREATED.replace(minute=1), UPDATED),
    (19, KEY, ROW[2], CREATED, UPDATED.replace(minute=1)),
    (19, KEY, ROW[2], None, UPDATED),
    (19, KEY, ROW[2], CREATED, None),
])
@pytest.mark.parametrize("operation", [UPDATE, DELETE])
def test_missing_or_stale_locked_row_conflicts_without_mutation(operation, comparison):
    repo, _, conn, cur = database((int(comparison is not None), comparison))
    assert repo._persist(approved(operation)).status == "conflict"
    [(sql, params)] = sql_calls(cur)
    assert sql.endswith("FOR UPDATE") and params == (KEY,)
    assert_finished(conn, cur)


@pytest.mark.parametrize("result", [(2, ROW), (1, ("malformed",)), (1, (19, KEY, None, CREATED, UPDATED))])
def test_malformed_locked_row_is_an_error_not_a_conflict(result):
    repo, _, conn, cur = database(result)
    assert repo._persist(approved(UPDATE)).status == "persistence_failed"
    assert len(sql_calls(cur)) == 1
    assert_finished(conn, cur)


@pytest.mark.parametrize(("operation", "returned"), [
    (CREATE, (1, (True,))), (CREATE, (1, (0,))), (CREATE, (1, None)),
    (CREATE, (2, (19,))), (CREATE, (0, (19,))), (CREATE, (1, (19, KEY))),
    (UPDATE, (0, None)), (UPDATE, (2, (19,))), (UPDATE, (1, (20,))),
    (DELETE, (0, None)), (DELETE, (2, (19,))), (DELETE, (1, (20,))),
])
def test_bad_affected_row_result_rolls_back_without_history(operation, returned):
    script = [] if operation is CREATE else [(1, ROW)]
    repo, _, conn, cur = database(*script, returned)
    outcome = repo._persist(approved(operation))
    assert (outcome.status, outcome.record_id) == ("persistence_failed", None)
    assert len(sql_calls(cur)) == len(script) + 1
    assert_finished(conn, cur)


@pytest.mark.parametrize("audit", [(0, None), (2, None), (True, None), OperationalError("audit failed")])
def test_audit_failure_prevents_commit_and_rolls_back(audit):
    repo, _, conn, cur = database((1, (19,)), audit)
    assert repo._persist(approved(CREATE)).status == "persistence_failed"
    assert len(sql_calls(cur)) == 2
    assert_finished(conn, cur)


@pytest.mark.parametrize("failure", [OperationalError("mutation failed"), ServerError("55P03"),
                                  ServerError("57014")])
def test_execute_errors_and_timeouts_before_commit_are_persistence_failed(failure):
    repo, _, conn, cur = database(failure)
    assert repo._persist(approved(UPDATE)).status == "persistence_failed"
    assert len(sql_calls(cur)) == 1
    assert_finished(conn, cur)


def test_already_aborted_transaction_cannot_report_successful_commit():
    repo, _, conn, cur = database((1, (19,)), (1, None), commit_status=TRANSACTION_STATUS_INERROR)
    assert repo._persist(approved(CREATE)).status == "persistence_failed"
    assert_finished(conn, cur)


@pytest.mark.parametrize(("failure", "status"), [
    (OperationalError("private connection failure"), "commit_uncertain"),
    (ServerError("08007"), "commit_uncertain"),
    (ServerError("40003"), "commit_uncertain"),
    (ServerError("23invalid"), "commit_uncertain"),
    (ServerError("57014"), "commit_uncertain"),
    (RuntimeError("private wrapper failure"), "commit_uncertain"),
    (KeyboardInterrupt(), "commit_uncertain"),
    (ServerError("23505"), "persistence_failed"),
    (ServerError("40001"), "persistence_failed"),
    (ServerError("40P01"), "persistence_failed"),
])
def test_commit_rejection_vs_uncertainty(failure, status, caplog):
    repo, trace, conn, cur = database((1, (19,)), (1, None))
    conn.commit.side_effect = failure
    outcome = repo._persist(approved(CREATE))
    assert (outcome.status, outcome.record_id) == (status, None)
    assert "private" not in repr(outcome) + caplog.text
    trace.connect.assert_called_once_with()
    assert len(sql_calls(cur)) == 2
    conn.commit.assert_called_once_with()
    conn.rollback.assert_called_once_with()
    cur.close.assert_called_once_with()
    conn.close.assert_called_once_with()


@pytest.mark.parametrize("outcome", ["persistence_failed", "commit_uncertain", "persisted"])
def test_cleanup_errors_do_not_prevent_other_cleanup_or_change_outcome(outcome):
    audit = OperationalError("history unavailable") if outcome == "persistence_failed" else (1, None)
    repo, _, conn, cur = database((1, (19,)), audit)
    if outcome == "commit_uncertain":
        conn.commit.side_effect = OperationalError("response lost")
    conn.rollback.side_effect = OperationalError("rollback failed")
    cur.close.side_effect = OperationalError("cursor close failed")
    conn.close.side_effect = OperationalError("connection close failed")
    result = repo._persist(approved(CREATE))
    assert result.status == outcome
    assert result.record_id == (19 if outcome == "persisted" else None)
    assert conn.rollback.call_count == int(outcome != "persisted")
    cur.close.assert_called_once_with()
    conn.close.assert_called_once_with()


def test_pre_commit_interruption_still_cleans_up():
    repo, _, conn, cur = database(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        repo._persist(approved(CREATE))
    assert_finished(conn, cur)
