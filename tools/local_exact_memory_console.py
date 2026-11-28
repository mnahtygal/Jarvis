"""Review and explicitly approve exact-memory operations in a trusted terminal."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import termios
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from datetime import datetime
from enum import Enum
from math import ceil
from os import read
from time import monotonic
from typing import TextIO
from unicodedata import category
from uuid import uuid4

from core.exact_memory_approval import (
    MAX_KEY_CHARS,
    MAX_VALUE_CHARS,
    ExactMemoryApprovalEngine,
    ExactMemoryOperation,
    ExactMemoryProposal,
    ExactMemoryRecordSnapshot,
)
from core.memory_approval import InteractionSource, MemoryApprovalError


class _Mode(Enum):
    SYNTHETIC = "SYNTHETIC DRY RUN. All fixture data is synthetic. Persistence is disabled."
    REVIEW = "DATABASE REVIEW. Actual database records. Persistence is disabled."
    PERSIST = "PERSISTENCE ENABLED. Explicit approval can commit to the database."


_GUIDED = {
    "create": ExactMemoryOperation.CREATE,
    "update": ExactMemoryOperation.UPDATE,
    "delete": ExactMemoryOperation.DELETE,
}
_CONFIRMATION = re.compile(r"(approve|cancel) exact memory ([0-9a-f]{32})")
_COMMAND_LIMIT = 64
_UNSAFE = {"Cc", "Cf", "Cs", "Zl", "Zp"}
_FIXTURES = {
    "synthetic device": ExactMemoryRecordSnapshot(
        1, "synthetic device", "  Synthetic calibration fixture  ", datetime(2026, 1, 1), None,
    ),
    "synthetic empty": ExactMemoryRecordSnapshot(2, "synthetic empty", "", None, None),
}
_UNAUTHORIZED = "Unauthorized. No valid matching approval was accepted."
_UNCERTAIN = (
    "WARNING: Commit outcome is uncertain. The operation may already have committed. "
    "Verify current database state and history independently before another operation. No retry was attempted."
)
_OUTCOMES = {
    "persisted": "Committed the approved exact-memory operation.",
    "unauthorized": _UNAUTHORIZED,
    "conflict": "Conflict. The reviewed state changed. A fresh proposal and explicit approval are required.",
    "persistence_failed": "Persistence failed. No automatic retry.",
    "commit_uncertain": _UNCERTAIN,
}


class _Arguments(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        super().error("invalid startup options. Use --help for usage.")


class _RejectedInput(ValueError):
    pass


@contextmanager
def _hidden_input(stdin: TextIO) -> Iterator[None]:
    fd = stdin.fileno()
    original = termios.tcgetattr(fd)
    settings = original.copy()
    settings[6] = original[6].copy()
    # Disable canonical buffering and input transformations. Read delimiters
    # ourselves so the kernel cannot silently clip a long canonical line.
    settings[0] = 0
    settings[2] = (settings[2] & ~(termios.CSIZE | termios.PARENB)) | termios.CS8
    settings[3] &= ~(termios.ICANON | termios.ECHO | termios.ECHONL | termios.IEXTEN)
    settings[3] |= termios.ISIG
    disabled = os.fpathconf(fd, "PC_VDISABLE")
    for name in ("VQUIT", "VSUSP", "VDSUSP", "VSTATUS"):
        index = getattr(termios, name, None)
        if index is not None:
            settings[6][index] = bytes([disabled])
    settings[6][termios.VINTR] = b"\x03"
    settings[6][termios.VMIN] = 1
    settings[6][termios.VTIME] = 0
    try:
        termios.tcsetattr(fd, termios.TCSAFLUSH, settings)
        yield
    finally:
        # Discard queued input, especially abandoned guided input, on exit.
        termios.tcsetattr(fd, termios.TCSAFLUSH, original)


def _notice(output: TextIO, message: str) -> None:
    print(f"Console: {message}", file=output, flush=True)


def _best_effort_notice(output: TextIO, message: str) -> None:
    with suppress(Exception, KeyboardInterrupt):
        _notice(output, message)


class _InputReader:
    """Read logical terminal lines with delimiter state scoped to one session."""

    def __init__(self, stdin: TextIO, output: TextIO) -> None:
        self._fd = stdin.fileno()
        self._output = output
        self._skip_optional_lf = False

    def read_line(self, prompt: str, limit: int) -> str | None:
        _notice(self._output, prompt)
        payload = bytearray()
        overlong = False
        while True:
            char = read(self._fd, 1)
            if self._skip_optional_lf:
                self._skip_optional_lf = False
                if char == b"\n":
                    continue
            if not char or char == b"\x04":
                return None  # Never accept an incomplete line, even at EOF.
            if char == b"\x03":
                raise KeyboardInterrupt
            if char in (b"\n", b"\r"):
                # Return at CR now. Only the next read can consume its LF.
                self._skip_optional_lf = char == b"\r"
                break
            if len(payload) < 4 * limit:
                payload.extend(char)
            else:
                overlong = True  # Drain the rest of the line without retaining it.
        if overlong:
            raise _RejectedInput("Input is too long.")
        try:
            line = payload.decode("utf-8")
        except UnicodeError:
            pass
        else:
            if len(line) > limit:
                raise _RejectedInput("Input is too long.")
            if any(category(char) in _UNSAFE for char in line):
                raise _RejectedInput("Unsafe input was rejected.")
            return line
        raise _RejectedInput("Input must be valid UTF-8.")


def _quoted(value: str | None) -> str:
    if value is None:
        return "ABSENT"
    # ASCII JSON quoting is reversible. Even if a narrow terminal wraps in
    # the middle of the field, candidate text cannot spell the status prefix.
    return json.dumps(value, ensure_ascii=True).replace(":", r"\u003a")


def _timestamp(value: datetime | None) -> str:
    return "NULL" if value is None else value.isoformat(sep=" ")


def _review(
    output: TextIO, mode: _Mode, proposal: ExactMemoryProposal, clock: Callable[[], float],
) -> None:
    _notice(output, mode.value)
    _notice(output, f"Operation: {proposal.operation.name}")
    _notice(output, f"Proposal ID: {proposal.proposal_id}")
    _notice(output, "Review text uses JSON quoting and escapes. Surrounding quotes are not part of the value.")
    print(f"Normalized key: {_quoted(proposal.memory_key)}", file=output, flush=True)
    row = proposal.existing_record
    _notice(output, f"Existing record ID: {row.record_id if row is not None else 'ABSENT'}")
    if row is not None:
        _notice(output, f"Existing created_at: {_timestamp(row.created_at)}")
        _notice(output, f"Existing updated_at: {_timestamp(row.updated_at)}")
    print(f"Existing value: {_quoted(row.memory_value if row is not None else None)}",
          file=output, flush=True)
    print(f"Proposed value: {_quoted(proposal.proposed_value)}", file=output, flush=True)
    remaining = max(0, ceil(proposal.expires_at - clock()))
    _notice(output, f"Expires in at most {remaining} seconds. Nothing has been written.")
    _notice(output, "Confirm with approve exact memory <proposal_id> or cancel exact memory <proposal_id>.")


def _build_backend(mode: _Mode, clock: Callable[[], float]):
    if mode is _Mode.SYNTHETIC:
        return ExactMemoryApprovalEngine(_FIXTURES.get, clock=clock, max_pending=1)

    from core.exact_memory_connection import thor_connection_factory
    from core.exact_memory_repository import ExactMemoryRepository

    repository = ExactMemoryRepository(thor_connection_factory())
    if mode is _Mode.REVIEW:
        return ExactMemoryApprovalEngine(repository.lookup, clock=clock, max_pending=1)

    from core.approved_exact_memory_persistence import ApprovedExactMemoryPersistence

    return ApprovedExactMemoryPersistence(repository, clock=clock, max_pending=1)


def _persist(backend, interaction, command: str, output: TextIO, errors: TextIO) -> bool:
    """Report a persistence attempt. Stop the session if the outcome is uncertain."""
    from core.exact_memory_repository import ExactMemoryPersistenceResult

    try:
        result = backend.approve_and_persist(**interaction, command=command)
        if (
            type(result) is not ExactMemoryPersistenceResult
            or type(result.status) is not str or result.status not in _OUTCOMES
            or (
                (type(result.record_id) is not int or result.record_id <= 0)
                if result.status == "persisted" else result.record_id is not None
            )
        ):
            _notice(output, _UNCERTAIN)
            return False
        _notice(output, _OUTCOMES[result.status])
        return result.status != "commit_uncertain"
    except (Exception, KeyboardInterrupt):
        # A driver interruption or failure delivering the outcome must not
        # suggest that no commit took place.
        _best_effort_notice(errors, _UNCERTAIN)
        raise


def _run_session(
    stdin: TextIO, output: TextIO, errors: TextIO, mode: _Mode, clock: Callable[[], float],
) -> int:
    backend = _build_backend(mode, clock)
    reader = _InputReader(stdin, output)
    interaction = {"interaction_id": uuid4().hex, "source": InteractionSource.TRUSTED_LOCAL_USER}
    pending = None
    expired = False
    _notice(output, mode.value)
    _notice(output, "Input is hidden. Type help for commands.")
    try:
        while True:
            try:
                command = reader.read_line("Command>", _COMMAND_LIMIT)
            except _RejectedInput as error:
                _notice(output, str(error))
                continue
            if command is None or command == "exit":
                return 0
            if backend.cleanup_expired():
                pending = None
                expired = True
            if command == "help":
                _notice(output, "create | update | delete | review | status | help | exit")
                _notice(output, "approve exact memory <proposal_id> | cancel exact memory <proposal_id>")
                if mode is _Mode.SYNTHETIC:
                    _notice(output, "Synthetic existing keys: synthetic device, synthetic empty. Other keys are absent.")
                continue
            if command in {"status", "review"}:
                if command == "review" and pending is not None:
                    _review(output, mode, pending, clock)
                else:
                    _notice(output, mode.value)
                    if pending is not None:
                        _notice(output, f"Pending proposal {pending.proposal_id}.")
                    elif expired:
                        _notice(output, "Previous proposal expired. No pending proposal.")
                    else:
                        _notice(output, "No pending proposal.")
                continue
            if command in _GUIDED:
                if pending is not None:
                    _notice(output, "A proposal is already pending. Closing this session and cancelling it.")
                    return 2
                try:
                    key = reader.read_line("Memory key>", MAX_KEY_CHARS)
                    if key is None:
                        return 0
                    value = None
                    if command != "delete":
                        value = reader.read_line("Proposed value>", MAX_VALUE_CHARS)
                        if value is None:
                            return 0
                    pending = backend.propose(
                        **interaction, operation=_GUIDED[command], memory_key=key, proposed_value=value,
                    )
                except (_RejectedInput, MemoryApprovalError):
                    # End the session rather than interpreting any queued
                    # remainder of a failed guided sequence as a command.
                    _notice(output, "Guided input or proposal rejected. Session closed without approval.")
                    return 2
                expired = False
                _review(output, mode, pending, clock)
                continue

            confirmation = _CONFIRMATION.fullmatch(command)
            if confirmation is None:
                _notice(output, "Unknown command. Type help.")
                continue
            if pending is None or confirmation[2] != pending.proposal_id:
                _notice(output, _UNAUTHORIZED)
                continue
            if confirmation[1] == "approve" and mode is _Mode.PERSIST:
                if not _persist(backend, interaction, command, output, errors):
                    return 2
            else:
                try:
                    if confirmation[1] == "cancel":
                        backend.cancel(**interaction, command=command)
                        _notice(output, "Cancelled. Nothing was written.")
                    else:
                        backend.approve(**interaction, command=command)
                        _notice(output, "Approved with persistence disabled. Nothing was written or changed.")
                except MemoryApprovalError as error:
                    expired = error.code == "expired"
                    _notice(output, _UNAUTHORIZED)
            pending = None
    finally:
        if pending is not None:
            with suppress(Exception, KeyboardInterrupt):
                backend.cancel(**interaction, command=f"cancel exact memory {pending.proposal_id}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _Arguments(description=__doc__, allow_abbrev=False)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--review-db", action="store_true", help="review actual rows without writing")
    modes.add_argument("--persist", action="store_true", help="enable approved database writes")
    options = parser.parse_args(argv)
    mode = _Mode.PERSIST if options.persist else _Mode.REVIEW if options.review_db else _Mode.SYNTHETIC
    try:
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            _best_effort_notice(sys.stderr, "Interactive terminal input and output are required.")
            return 2
        with _hidden_input(sys.stdin):
            return _run_session(sys.stdin, sys.stdout, sys.stderr, mode, monotonic)
    except KeyboardInterrupt:
        _best_effort_notice(sys.stderr, "Session interrupted.")
        return 130
    except Exception:
        _best_effort_notice(sys.stderr, "Console failed. Session closed.")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
