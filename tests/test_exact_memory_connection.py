import os
import stat
import traceback
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from psycopg2 import OperationalError
from psycopg2.extensions import TRANSACTION_STATUS_IDLE, TRANSACTION_STATUS_INTRANS

from core import exact_memory_connection as db


LAB = {
    "socket_directory": "/tmp/private-exact-test",
    "port": 15432,
    "database": "jarvis_test",
    "database_oid": 323456,
    "role": "lab_operator",
    "timezone": "UTC",
}
PRIVATE = "driver-private-marker"


@pytest.fixture(autouse=True)
def clear_test_environment(monkeypatch):
    for key in tuple(os.environ):
        if key.startswith(("PG", "JARVIS_DB")):
            monkeypatch.delenv(key)


@pytest.fixture
def fake(monkeypatch):
    config = db.ExactMemoryConnectionConfig(**LAB)
    conn = Mock(closed=0, autocommit=False)
    conn.info = SimpleNamespace(host=config.socket_directory, port=config.port,
                                dbname=config.database, user=config.role)
    conn.get_transaction_status.return_value = TRANSACTION_STATUS_IDLE
    cur = conn.cursor.return_value
    cur.rowcount = 1
    cur.fetchone.return_value = (config.database, config.role, config.role, config.database_oid,
                                config.port, True, config.timezone, "on", "on")
    connect = Mock(return_value=conn)
    monkeypatch.setattr(db.psycopg2, "connect", connect)
    return db.ExactMemoryConnectionFactory(config), connect, conn, cur


def test_config_is_immutable_and_safe_to_log():
    config = db.ExactMemoryConnectionConfig(**LAB)
    with pytest.raises(FrozenInstanceError):
        config.role = "replacement"
    assert config.role not in repr(config) and config.socket_directory not in repr(config)
    with pytest.raises(db.ExactMemoryConnectionError, match="^invalid_configuration$"):
        db.ExactMemoryConnectionFactory(LAB)


@pytest.mark.parametrize(("field", "value"), [
    ("socket_directory", None), ("socket_directory", Path("/tmp/socket")),
    ("socket_directory", "localhost"), ("socket_directory", "127.0.0.1"),
    ("socket_directory", "::1"), ("socket_directory", "relative"),
    ("socket_directory", "/tmp/socket,localhost"), ("socket_directory", "/tmp/../socket"),
    ("socket_directory", "/tmp/./socket"), ("socket_directory", "/tmp//socket"),
    ("socket_directory", "/tmp/socket/"), ("socket_directory", "/"),
    ("socket_directory", "/tmp/s\x00ocket"), ("socket_directory", "/tmp/socket dbname=private"),
    ("socket_directory", "/tmp/" + "s" * 108),
    ("socket_directory", "postgresql:///jarvis"), ("socket_directory", "@postgres"),
    ("port", "5432"), ("port", False), ("port", 0), ("port", 65536),
    ("database", "host=localhost"), ("database", "postgresql://private"),
    ("database", "d" * 64), ("database", 12), ("database", ""),
    ("database_oid", False), ("database_oid", 0), ("database_oid", 2**32),
    ("database_oid", "123"), ("role", "operator,other"), ("role", "u\nser"),
    ("role", {}), ("role", ""), ("timezone", None), ("timezone", "Not/AZone"),
    ("timezone", "../../private"), ("timezone", "UTC -c read_only=off"),
])
def test_invalid_config_is_rejected(field, value):
    with pytest.raises(db.ExactMemoryConnectionError, match="^invalid_configuration$") as exc:
        db.ExactMemoryConnectionConfig(**(LAB | {field: value}))
    assert exc.value.__context__ is None


def test_verified_connection_is_idle_and_uses_only_explicit_passwordless_parameters(fake):
    factory, connect, conn, cur = fake
    before = dict(os.environ)

    def check_passfile(**kwargs):
        path = Path(kwargs["passfile"])
        assert path.is_file() and path.read_bytes() == b""
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert dict(os.environ) == before
        return conn

    connect.side_effect = check_passfile
    assert factory() is conn
    connect.assert_called_once_with(
        host=LAB["socket_directory"], port=LAB["port"], dbname=LAB["database"], user=LAB["role"],
        password="", passfile=connect.call_args.kwargs["passfile"], require_auth="none",
        sslmode="disable", gssencmode="disable", connect_timeout=5,
        application_name="jarvis-exact-memory-console",
        options=(
            "-c statement_timeout=5000 -c lock_timeout=2000 -c idle_in_transaction_session_timeout=10000 "
            "-c default_transaction_read_only=on -c TimeZone=UTC"
        ),
    )
    assert not Path(connect.call_args.kwargs["passfile"]).exists()
    assert dict(os.environ) == before
    cur.execute.assert_called_once()
    sql = cur.execute.call_args.args[0]
    assert sql.strip().startswith("SELECT ")
    for part in ("pg_catalog.pg_database", "current_user", "session_user",
                 "inet_client_addr() IS NULL", "inet_server_addr() IS NULL",
                 "'default_transaction_read_only'", "'transaction_read_only'", "'TimeZone'", "'port'"):
        assert part in sql
    assert "data_directory" not in sql
    assert conn.get_transaction_status.call_args_list == [call(), call()]
    assert conn.mock_calls[-3:] == [call.cursor().close(), call.rollback(), call.get_transaction_status()]
    conn.commit.assert_not_called()
    conn.close.assert_not_called()


def test_thor_configuration_uses_effective_os_identity(monkeypatch, fake):
    _, connect, conn, cur = fake
    monkeypatch.setenv("USER", "forged_user")
    monkeypatch.setenv("LOGNAME", "forged_logname")
    monkeypatch.setattr(db.os, "geteuid", lambda: 712)
    account = Mock(return_value=SimpleNamespace(pw_name="actual_operator"))
    monkeypatch.setattr(db.pwd, "getpwuid", account)
    conn.info = SimpleNamespace(host="/var/run/postgresql", port=5432, dbname="jarvis", user="actual_operator")
    cur.fetchone.return_value = ("jarvis", "actual_operator", "actual_operator", 16391, 5432,
                                True, "America/Detroit", "on", "on")
    factory = db.thor_connection_factory()
    account.assert_called_once_with(712)
    connect.assert_not_called()
    assert factory() is conn
    assert connect.call_args.kwargs["user"] == "actual_operator"
    assert "-c TimeZone=America/Detroit" in connect.call_args.kwargs["options"]


def test_os_account_failure_is_sanitized(monkeypatch, fake):
    _, connect, _, _ = fake
    monkeypatch.setattr(db.pwd, "getpwuid", Mock(side_effect=KeyError(PRIVATE)))
    with pytest.raises(db.ExactMemoryConnectionError, match="^os_identity_unavailable$") as exc:
        db.thor_connection_factory()
    assert exc.value.__context__ is None
    connect.assert_not_called()


@pytest.mark.parametrize("name", [
    "PGPASSWORD", "PGPASSFILE", "PGSERVICE", "PGSERVICEFILE", "PGSYSCONFDIR",
    "PGHOST", "PGHOSTADDR", "PGPORT", "PGDATABASE", "PGUSER", "PGOPTIONS",
    "PGREQUIREAUTH", "JARVIS_DB_PASSWORD", "JARVIS_DB_PORT", "JARVIS_DB_HOST",
])
def test_environment_overrides_fail_before_connection_and_are_never_echoed(monkeypatch, fake, name, caplog):
    factory, connect, _, _ = fake
    monkeypatch.setenv(name, PRIVATE)
    before = dict(os.environ)
    with pytest.raises(db.ExactMemoryConnectionError, match="^environment_override_rejected$") as exc:
        factory()
    connect.assert_not_called()
    assert PRIVATE not in str(exc.value) + caplog.text
    assert dict(os.environ) == before


@pytest.mark.parametrize(("index", "value"), [
    (0, "wrong_database"), (1, "wrong_role"), (2, "wrong_session_role"),
    (3, 12), (3, "323456"), (4, 5432), (5, False), (5, 1),
    (6, "America/Detroit"), (7, "off"), (8, "off"),
])
def test_query_identity_mismatch_closes_the_connection(fake, index, value):
    factory, connect, conn, cur = fake
    row = list(cur.fetchone.return_value)
    row[index] = value
    cur.fetchone.return_value = tuple(row)
    with pytest.raises(db.ExactMemoryConnectionError, match="^connection_failed$"):
        factory()
    connect.assert_called_once()
    cur.close.assert_called_once()
    conn.rollback.assert_called_once()
    conn.close.assert_called_once()
    conn.commit.assert_not_called()


@pytest.mark.parametrize(("count", "row"), [(0, None), (2, ()), (True, ()), (1, None), (1, {}), (1, ("short",))])
def test_unexpected_verification_results_are_rejected(fake, count, row):
    factory, _, conn, cur = fake
    cur.rowcount, cur.fetchone.return_value = count, row
    with pytest.raises(db.ExactMemoryConnectionError, match="^connection_failed$"):
        factory()
    cur.close.assert_called_once()
    conn.rollback.assert_called_once()
    conn.close.assert_called_once()


@pytest.mark.parametrize(("attribute", "value"), [
    ("host", "127.0.0.1"), ("dbname", "other"), ("user", "other"), ("port", 5432), ("port", "15432"),
])
def test_driver_metadata_is_checked_before_query(fake, attribute, value):
    factory, _, conn, _ = fake
    setattr(conn.info, attribute, value)
    with pytest.raises(db.ExactMemoryConnectionError, match="^connection_failed$"):
        factory()
    conn.cursor.assert_not_called()
    conn.close.assert_called_once()


@pytest.mark.parametrize("stage", ["closed", "autocommit", "busy", "bad-idle", "busy-after-rollback"])
def test_connection_must_be_open_non_autocommit_and_idle(fake, stage):
    factory, _, conn, _ = fake
    if stage == "closed":
        conn.closed = 1
    elif stage == "autocommit":
        conn.autocommit = True
    elif stage == "bad-idle":
        conn.get_transaction_status.return_value = False
    elif stage == "busy":
        conn.get_transaction_status.return_value = TRANSACTION_STATUS_INTRANS
    else:
        conn.get_transaction_status.side_effect = [TRANSACTION_STATUS_IDLE, TRANSACTION_STATUS_INTRANS]
    with pytest.raises(db.ExactMemoryConnectionError, match="^connection_failed$"):
        factory()
    assert conn.cursor.call_count == int(stage == "busy-after-rollback")
    conn.close.assert_called_once()


@pytest.mark.parametrize("stage", ["connect", "cursor", "execute", "fetch", "cursor-close", "rollback"])
def test_driver_errors_fail_once_and_cleanup_without_leaking_payload(fake, stage, caplog):
    factory, connect, conn, cur = fake
    operation = {"connect": connect, "cursor": conn.cursor, "execute": cur.execute,
                 "fetch": cur.fetchone, "cursor-close": cur.close, "rollback": conn.rollback}[stage]
    operation.side_effect = OperationalError(PRIVATE)
    with pytest.raises(db.ExactMemoryConnectionError, match="^connection_failed$") as exc:
        factory()
    assert exc.value.__context__ is None
    assert PRIVATE not in "".join(traceback.format_exception(exc.value)) + caplog.text
    connect.assert_called_once()
    assert not Path(connect.call_args.kwargs["passfile"]).exists()
    assert conn.close.call_count == int(stage != "connect")
    assert cur.close.call_count == conn.rollback.call_count == int(stage not in {"connect", "cursor"})


@pytest.mark.parametrize("stage", ["connect", "verification"])
def test_interrupt_unlinks_passfile_and_releases_acquired_resources(fake, stage):
    factory, connect, conn, cur = fake
    (connect if stage == "connect" else cur.execute).side_effect = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        factory()
    assert not Path(connect.call_args.kwargs["passfile"]).exists()
    assert conn.close.call_count == cur.close.call_count == conn.rollback.call_count == int(stage == "verification")
