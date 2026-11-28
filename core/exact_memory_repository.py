"""Dedicated psycopg2 transactions for the trusted exact-memory adapter."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from psycopg2 import Error
from psycopg2.extensions import (
    TRANSACTION_STATUS_IDLE,
    TRANSACTION_STATUS_INTRANS,
    connection,
    cursor,
)

from core.exact_memory_approval import (
    ExactMemoryOperation,
    ExactMemoryProposal,
    ExactMemoryRecordSnapshot,
    _normalize_key,
)
from core.memory_approval import MemoryApprovalError, ProposalStatus


_SELECT = """
    SELECT id, memory_key, memory_value, created_at, updated_at
    FROM public.memories
    WHERE memory_key = %s
"""
_INSERT = """
    INSERT INTO public.memories (memory_key, memory_value)
    VALUES (%s, %s)
    ON CONFLICT (memory_key) DO NOTHING
    RETURNING id
"""
_UPDATE = """
    UPDATE public.memories
    SET memory_value = %s, updated_at = clock_timestamp()::timestamp
    WHERE id = %s AND memory_key = %s
    RETURNING id
"""
_DELETE = """
    DELETE FROM public.memories
    WHERE id = %s AND memory_key = %s
    RETURNING id
"""
_INSERT_HISTORY = """
    INSERT INTO public.memory_history
        (action_type, memory_key, old_value, new_value, event_timestamp)
    VALUES (%s, %s, %s, %s, clock_timestamp()::timestamp)
"""
_TIMEOUTS = (
    "SET LOCAL lock_timeout = '2s'",
    "SET LOCAL statement_timeout = '5s'",
    "SET LOCAL idle_in_transaction_session_timeout = '10s'",
)

PersistenceStatus = Literal[
    "persisted", "unauthorized", "conflict", "persistence_failed", "commit_uncertain"
]


@dataclass(frozen=True, slots=True)
class ExactMemoryPersistenceResult:
    status: PersistenceStatus
    record_id: int | None = None


class ExactMemoryLookupError(RuntimeError):
    """A lookup failure with a fixed, payload-free code."""

    def __init__(self, code: Literal["invalid_key", "lookup_failed"]) -> None:
        super().__init__(code)
        self.code = code


class _InvalidDatabaseResult(RuntimeError):
    pass


def _valid_id(value: object) -> bool:
    return type(value) is int and 0 < value <= 2**31 - 1


def _valid_timestamp(value: object) -> bool:
    return value is None or (type(value) is datetime and value.tzinfo is None)


def _snapshot(row: tuple | list) -> ExactMemoryRecordSnapshot:
    if len(row) != 5:
        raise _InvalidDatabaseResult
    record_id, key, value, created, updated = row
    if not (
        _valid_id(record_id)
        and type(key) is str and type(value) is str
        and _valid_timestamp(created) and _valid_timestamp(updated)
    ):
        raise _InvalidDatabaseResult
    return ExactMemoryRecordSnapshot(record_id, key, value, created, updated)


def _optional_row(cur: cursor) -> tuple | list | None:
    count = cur.rowcount
    if type(count) is not int or count not in (0, 1):
        raise _InvalidDatabaseResult
    row = cur.fetchone()
    if count == 0 and row is None:
        return None
    if count == 1 and type(row) in (tuple, list):
        return row
    raise _InvalidDatabaseResult


def _returned_id(row: tuple | list) -> int:
    if len(row) != 1 or not _valid_id(row[0]):
        raise _InvalidDatabaseResult
    return row[0]


def _definitive_commit_rejection(error: Exception | KeyboardInterrupt) -> bool:
    if not isinstance(error, Error):
        return False
    try:
        code = error.pgcode
    except Exception:
        return False
    # Integrity, serialization, and deadlock rejections are definitive.
    # Other responses, including connection loss and unknown completion,
    # may arrive after the server has durably committed.
    return type(code) is str and len(code) == 5 and (
        code.startswith("23") or code in {"40001", "40P01"}
    )


class _Transaction:
    def __init__(self, conn: connection) -> None:
        self.conn = conn
        self.cur: cursor | None = None
        self.owns_transaction = False
        self.committed = False

    def begin(self, *, readonly: bool) -> cursor:
        if self.conn.closed != 0 or self.conn.autocommit is not False:
            raise _InvalidDatabaseResult
        state = self.conn.get_transaction_status()
        if type(state) is not int or state != TRANSACTION_STATUS_IDLE:
            raise _InvalidDatabaseResult
        self.owns_transaction = True
        self.conn.set_session(isolation_level="READ COMMITTED", readonly=readonly, deferrable=False)
        self.cur = self.conn.cursor()
        for statement in _TIMEOUTS:
            self.cur.execute(statement)
        if not readonly:
            self.cur.execute("SET LOCAL synchronous_commit = 'on'")
        return self.cur

    def commit(self, record_id: int) -> ExactMemoryPersistenceResult:
        # COMMIT on an already aborted transaction can end in rollback.
        state = self.conn.get_transaction_status()
        if type(state) is not int or state != TRANSACTION_STATUS_INTRANS:
            raise _InvalidDatabaseResult
        try:
            self.conn.commit()
            self.committed = True
        except (Exception, KeyboardInterrupt) as error:
            if _definitive_commit_rejection(error):
                return ExactMemoryPersistenceResult("persistence_failed")
            return ExactMemoryPersistenceResult("commit_uncertain")
        return ExactMemoryPersistenceResult("persisted", record_id)

    def release(self) -> bool:
        """Attempt all applicable cleanup, retaining no driver error details."""
        clean = True
        actions = []
        if self.owns_transaction and not self.committed:
            actions.append((self.conn, "rollback"))
        if self.cur is not None:
            actions.append((self.cur, "close"))
        actions.append((self.conn, "close"))
        for resource, method in actions:
            try:
                getattr(resource, method)()
            except (Exception, KeyboardInterrupt):
                clean = False
        return clean


class ExactMemoryRepository:
    """Look up exact records and supply the adapter's private write primitive.

    The factory must return a new, dedicated, open and idle psycopg2 connection
    with autocommit disabled, ordinary tuple cursors, and a bounded connection
    establishment timeout (recommended 5 seconds). Ownership transfers to the
    repository on return. The factory must clean up if acquisition itself fails.
    """

    def __init__(self, connection_factory: Callable[[], connection]) -> None:
        if not callable(connection_factory):
            raise TypeError("connection_factory must be callable")
        self._connection_factory = connection_factory

    @contextmanager
    def _transaction(self, *, readonly: bool) -> Iterator[tuple[_Transaction, cursor]]:
        tx = _Transaction(self._connection_factory())
        try:
            yield tx, tx.begin(readonly=readonly)
        finally:
            clean = tx.release()
        if readonly and not clean:
            raise _InvalidDatabaseResult

    def lookup(self, normalized_key: str) -> ExactMemoryRecordSnapshot | None:
        """Return the exact row, or None only after a successful absence check."""
        try:
            valid = _normalize_key(normalized_key) == normalized_key
        except MemoryApprovalError:
            valid = False
        if not valid:
            raise ExactMemoryLookupError("invalid_key")
        try:
            with self._transaction(readonly=True) as (_, cur):
                cur.execute(_SELECT, (normalized_key,))
                row = _optional_row(cur)
                snapshot = None if row is None else _snapshot(row)
                if snapshot is not None and snapshot.memory_key != normalized_key:
                    raise _InvalidDatabaseResult
        except Exception:
            pass
        else:
            return snapshot
        raise ExactMemoryLookupError("lookup_failed")

    def _persist(self, proposal: ExactMemoryProposal) -> ExactMemoryPersistenceResult:
        """Internal SQL primitive. The caller must have just consumed approval."""
        if type(proposal) is not ExactMemoryProposal or proposal.status is not ProposalStatus.APPROVED:
            return ExactMemoryPersistenceResult("persistence_failed")
        try:
            with self._transaction(readonly=False) as (tx, cur):
                record_id = self._mutate_and_audit(cur, proposal)
                if record_id is None:
                    return ExactMemoryPersistenceResult("conflict")
                return tx.commit(record_id)
        except Exception:
            return ExactMemoryPersistenceResult("persistence_failed")

    @staticmethod
    def _mutate_and_audit(cur: cursor, proposal: ExactMemoryProposal) -> int | None:
        key, value = proposal.memory_key, proposal.proposed_value
        if proposal.operation is ExactMemoryOperation.CREATE:
            cur.execute(_INSERT, (key, value))
            inserted = _optional_row(cur)
            if inserted is None:
                return None
            record_id = _returned_id(inserted)
            history = ("remember", key, None, value)
        else:
            reviewed = proposal.existing_record
            if reviewed is None:
                raise _InvalidDatabaseResult
            cur.execute(_SELECT + " FOR UPDATE", (key,))
            locked = _optional_row(cur)
            if locked is None or _snapshot(locked) != reviewed:
                return None
            record_id = reviewed.record_id
            if proposal.operation is ExactMemoryOperation.UPDATE:
                cur.execute(_UPDATE, (value, record_id, key))
                history = ("update", key, reviewed.memory_value, value)
            elif proposal.operation is ExactMemoryOperation.DELETE:
                cur.execute(_DELETE, (record_id, key))
                history = ("forget", key, reviewed.memory_value, None)
            else:
                raise _InvalidDatabaseResult
            affected = _optional_row(cur)
            if affected is None or _returned_id(affected) != record_id:
                raise _InvalidDatabaseResult
        cur.execute(_INSERT_HISTORY, history)
        if type(cur.rowcount) is not int or cur.rowcount != 1:
            raise _InvalidDatabaseResult
        return record_id
