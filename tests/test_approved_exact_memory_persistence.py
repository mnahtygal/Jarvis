from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier, Event
from unittest.mock import Mock

import pytest
from psycopg2 import OperationalError
from psycopg2.extensions import TRANSACTION_STATUS_IDLE, TRANSACTION_STATUS_INTRANS

from core.approved_exact_memory_persistence import ApprovedExactMemoryPersistence
from core.exact_memory_approval import ExactMemoryApprovalEngine, ExactMemoryOperation
from core.exact_memory_repository import ExactMemoryRepository
from core.memory_approval import InteractionSource, MemoryApprovalEngine, MemoryApprovalError, ProposalStatus


LOCAL = InteractionSource.TRUSTED_LOCAL_USER
SESSION = {"interaction_id": "console-session", "source": LOCAL}
KEY = "my test camera"
VALUE = "  Synthetic value  "
TIMEOUT = 5


def connection_for(*, existing=False, conflict=False):
    conn = Mock(closed=0, autocommit=False)
    conn.get_transaction_status.side_effect = [TRANSACTION_STATUS_IDLE, TRANSACTION_STATUS_INTRANS]
    cur = conn.cursor.return_value

    def execute(sql, params=None):
        if sql.lstrip().startswith("SELECT"):
            cur.rowcount = int(existing)
            cur.fetchone.return_value = (17, KEY, "", None, None) if existing else None
        elif sql.lstrip().startswith("INSERT INTO public.memories"):
            cur.rowcount = int(not conflict)
            cur.fetchone.return_value = None if conflict else (17,)
        elif sql.lstrip().startswith(("UPDATE public.memories", "DELETE FROM public.memories")):
            cur.rowcount = 1
            cur.fetchone.return_value = (17,)
        elif sql.lstrip().startswith("INSERT INTO public.memory_history"):
            cur.rowcount = 1

    cur.execute.side_effect = execute
    return conn


def make_adapter(*, existing=False, conflict=False):
    now = [100.0]
    read = connection_for(existing=existing)
    write = connection_for(conflict=conflict, existing=existing)
    factory = Mock(side_effect=[read, write])
    repo = ExactMemoryRepository(factory)
    adapter = ApprovedExactMemoryPersistence(repo, clock=lambda: now[0])
    return adapter, factory, read, write, now


def propose(adapter, *, operation=ExactMemoryOperation.CREATE, **overrides):
    return adapter.propose(
        **(SESSION | overrides), operation=operation, memory_key="  My Test Camera  ",
        proposed_value=None if operation is ExactMemoryOperation.DELETE else VALUE,
    )


def confirm(adapter, pending, **overrides):
    return adapter.approve_and_persist(
        **(SESSION | {"command": f"approve exact memory {pending.proposal_id}"} | overrides),
    )


@pytest.mark.parametrize("operation", list(ExactMemoryOperation))
def test_genuine_approval_uses_one_bound_repository_for_read_and_write(operation):
    adapter, factory, read, write, _ = make_adapter(existing=operation is not ExactMemoryOperation.CREATE)
    pending = propose(adapter, operation=operation)
    assert pending.memory_key == KEY
    assert pending.status is ProposalStatus.PENDING
    assert factory.call_count == 1
    read.close.assert_called_once_with()
    if operation is not ExactMemoryOperation.CREATE:
        assert pending.existing_record.memory_value == ""
    else:
        assert pending.existing_record is None
    assert confirm(adapter, pending).status == "persisted"
    assert factory.call_count == 2
    assert read.set_session.call_args.kwargs["readonly"] is True
    assert write.set_session.call_args.kwargs["readonly"] is False
    read.rollback.assert_called_once_with()
    write.commit.assert_called_once_with()
    write.close.assert_called_once_with()
    assert confirm(adapter, pending).status == "unauthorized"
    assert factory.call_count == 2


def test_cannot_supply_an_independent_engine_or_repository_subclass():
    class RepositorySubclass(ExactMemoryRepository):
        pass

    factory = Mock()
    engine = ExactMemoryApprovalEngine(lambda _: None)
    with pytest.raises(TypeError, match="ExactMemoryRepository"):
        ApprovedExactMemoryPersistence(engine)
    with pytest.raises(TypeError, match="ExactMemoryRepository"):
        ApprovedExactMemoryPersistence(RepositorySubclass(factory))
    with pytest.raises(TypeError):
        ApprovedExactMemoryPersistence(ExactMemoryRepository(factory), engine=engine)
    factory.assert_not_called()


def test_another_adapter_cannot_consume_approval_even_with_same_repository():
    adapter, factory, _, _, _ = make_adapter()
    pending = propose(adapter)
    other = ApprovedExactMemoryPersistence(adapter._repository)
    assert confirm(other, pending).status == "unauthorized"
    assert factory.call_count == 1
    assert confirm(adapter, pending).status == "persisted"


@pytest.mark.parametrize("overrides", [
    {"interaction_id": "another-session"},
    {"source": InteractionSource.REMOTE_USER},
    {"source": InteractionSource.MODEL},
    {"source": "trusted_local_user"},
    {"command": "approve exact memory " + "0" * 32},
    {"command": "approve"},
    {"command": {"approved": True}},
])
def test_invalid_confirmations_open_no_write_connection_and_leave_live_approval(overrides):
    adapter, factory, _, write, _ = make_adapter()
    pending = propose(adapter)
    assert confirm(adapter, pending, **overrides).status == "unauthorized"
    assert factory.call_count == 1
    assert write.mock_calls == []
    assert confirm(adapter, pending).status == "persisted"


def test_project_note_id_and_forged_approved_proposal_have_no_authority():
    adapter, factory, _, write, _ = make_adapter()
    pending = propose(adapter)
    project = MemoryApprovalEngine().propose(**SESSION, text="Calibrate the test fixture.")
    assert confirm(adapter, project).status == "unauthorized"
    assert confirm(adapter, pending, command=f"approve memory {pending.proposal_id}").status == "unauthorized"
    forged = replace(pending, status=ProposalStatus.APPROVED, proposed_value="other value")
    assert confirm(adapter, pending, command=forged).status == "unauthorized"
    with pytest.raises(TypeError):
        confirm(adapter, pending, approved=True)
    assert factory.call_count == 1
    assert write.mock_calls == []
    assert confirm(adapter, pending).status == "persisted"


@pytest.mark.parametrize("end", ["cancel", "expired", "cleaned"])
def test_cancelled_or_expired_approval_opens_no_write_connection(end):
    adapter, factory, _, write, now = make_adapter()
    pending = propose(adapter)
    if end == "cancel":
        cancelled = adapter.cancel(**SESSION, command=f"cancel exact memory {pending.proposal_id}")
        assert cancelled.status is ProposalStatus.CANCELLED
    else:
        now[0] = pending.expires_at
        if end == "cleaned":
            assert adapter.cleanup_expired() == 1
    assert confirm(adapter, pending).status == "unauthorized"
    assert factory.call_count == 1
    assert write.mock_calls == []


def test_unauthorized_proposal_and_absent_approval_do_not_connect():
    adapter, factory, _, _, _ = make_adapter()
    with pytest.raises(MemoryApprovalError, match="^untrusted_source$"):
        propose(adapter, source=InteractionSource.MODEL)
    result = adapter.approve_and_persist(**SESSION, command="approve exact memory " + "0" * 32)
    assert result.status == "unauthorized"
    factory.assert_not_called()


def test_lookup_failure_prevents_proposal_and_is_not_absence():
    adapter, factory, read, write, _ = make_adapter()
    read.cursor.return_value.execute.side_effect = OperationalError("synthetic private detail")
    with pytest.raises(MemoryApprovalError, match="^lookup_failed$"):
        propose(adapter)
    assert factory.call_count == 1
    read.close.assert_called_once_with()
    write.cursor.assert_not_called()


@pytest.mark.parametrize(("failure", "status"), [
    ("conflict", "conflict"),
    ("factory", "persistence_failed"),
    ("configure", "persistence_failed"),
    ("cursor", "persistence_failed"),
    ("mutation", "persistence_failed"),
    ("history", "persistence_failed"),
    ("commit", "commit_uncertain"),
])
def test_each_approval_allows_at_most_one_attempt_even_after_failure(failure, status):
    adapter, factory, read, write, _ = make_adapter(conflict=failure == "conflict")
    pending = propose(adapter)
    error = OperationalError("synthetic private detail")
    if failure == "factory":
        factory.side_effect = [error]
    elif failure == "configure":
        write.set_session.side_effect = error
    elif failure == "cursor":
        write.cursor.side_effect = error
    elif failure in {"mutation", "history"}:
        cur = write.cursor.return_value
        execute = cur.execute.side_effect
        prefix = "INSERT INTO public.memories" if failure == "mutation" else "INSERT INTO public.memory_history"

        def execute_until_failure(sql, params=None):
            if sql.lstrip().startswith(prefix):
                raise error
            execute(sql, params)

        cur.execute.side_effect = execute_until_failure
    elif failure == "commit":
        write.commit.side_effect = error
    result = confirm(adapter, pending)
    assert (result.status, result.record_id) == (status, None)
    assert confirm(adapter, pending).status == "unauthorized"
    assert factory.call_count == 2
    read.close.assert_called_once_with()
    if failure != "factory":
        write.rollback.assert_called_once_with()
        write.close.assert_called_once_with()
    assert write.commit.call_count == int(failure == "commit")


def test_interruption_before_commit_cleans_up_and_consumes_approval():
    adapter, factory, _, write, _ = make_adapter()
    pending = propose(adapter)
    write.cursor.return_value.execute.side_effect = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        confirm(adapter, pending)
    write.rollback.assert_called_once_with()
    write.cursor.return_value.close.assert_called_once_with()
    write.close.assert_called_once_with()
    assert confirm(adapter, pending).status == "unauthorized"
    assert factory.call_count == 2


def test_concurrent_confirmation_consumes_before_opening_only_one_write_connection():
    adapter, factory, _, write, _ = make_adapter()
    pending = propose(adapter)
    barrier = Barrier(2)
    entered, release, unauthorized = Event(), Event(), Event()

    def open_write():
        entered.set()
        assert release.wait(timeout=TIMEOUT)
        return write

    def run():
        barrier.wait(timeout=TIMEOUT)
        result = confirm(adapter, pending)
        if result.status == "unauthorized":
            unauthorized.set()
        return result.status

    factory.side_effect = open_write
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(run) for _ in range(2)]
        try:
            assert entered.wait(timeout=TIMEOUT)
            assert unauthorized.wait(timeout=TIMEOUT)
            assert factory.call_count == 2  # One read and one write attempt.
            write.cursor.assert_not_called()
        finally:
            release.set()
        assert sorted(f.result(timeout=TIMEOUT) for f in futures) == ["persisted", "unauthorized"]
    write.commit.assert_called_once_with()
