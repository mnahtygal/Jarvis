"""Passwordless, verified Unix-socket connections for trusted exact-memory tools."""

from __future__ import annotations

import os
import pwd
import re
from contextlib import suppress
from dataclasses import dataclass
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo

import psycopg2
from psycopg2.extensions import TRANSACTION_STATUS_IDLE, connection


_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,62}")
_DIRECTORY = re.compile(r"(?:/[A-Za-z0-9_.-]+)+")
_TIMEZONE = re.compile(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*")
_APPLICATION_NAME = "jarvis-exact-memory-console"
_VERIFY = """
    SELECT pg_catalog.current_database()::text, current_user::text, session_user::text,
           (SELECT oid::bigint FROM pg_catalog.pg_database
            WHERE datname = pg_catalog.current_database()),
           pg_catalog.current_setting('port')::integer,
           pg_catalog.inet_server_addr() IS NULL AND pg_catalog.inet_client_addr() IS NULL,
           pg_catalog.current_setting('TimeZone'),
           pg_catalog.current_setting('default_transaction_read_only'),
           pg_catalog.current_setting('transaction_read_only')
"""


class ExactMemoryConnectionError(RuntimeError):
    """Fixed, payload-free configuration or connection failure."""


@dataclass(frozen=True, slots=True, repr=False)
class ExactMemoryConnectionConfig:
    socket_directory: str
    port: int
    database: str
    database_oid: int
    role: str
    timezone: str

    def __post_init__(self) -> None:
        if (
            type(self.port) is not int or not 1 <= self.port <= 65535
            or type(self.database_oid) is not int or not 1 <= self.database_oid <= 2**32 - 1
            or type(self.socket_directory) is not str
            or not _DIRECTORY.fullmatch(self.socket_directory)
            or any(part in {".", ".."} for part in self.socket_directory.split("/"))
            # Linux sun_path has 108 bytes including the NUL terminator.
            or len(f"{self.socket_directory}/.s.PGSQL.{self.port}") > 107
            or any(type(name) is not str or not _IDENTIFIER.fullmatch(name)
                   for name in (self.database, self.role))
            or type(self.timezone) is not str or len(self.timezone) > 128
            or not _TIMEZONE.fullmatch(self.timezone)
        ):
            raise ExactMemoryConnectionError("invalid_configuration")
        try:
            ZoneInfo(self.timezone)
        except Exception:
            pass
        else:
            return
        raise ExactMemoryConnectionError("invalid_configuration")


def _check_environment() -> None:
    if any(name.startswith(("PG", "JARVIS_DB")) for name in os.environ):
        raise ExactMemoryConnectionError("environment_override_rejected")


def _is_idle(conn: connection) -> bool:
    return (
        conn.closed == 0 and conn.autocommit is False
        and type(status := conn.get_transaction_status()) is int
        and status == TRANSACTION_STATUS_IDLE
    )


def _matches(actual: object, expected: tuple) -> bool:
    return (
        type(actual) is tuple and len(actual) == len(expected)
        and all(type(a) is type(e) and a == e for a, e in zip(actual, expected))
    )


def _verify_connection(conn: connection, config: ExactMemoryConnectionConfig) -> None:
    if not _is_idle(conn) or not _matches(
        (conn.info.host, conn.info.port, conn.info.dbname, conn.info.user),
        (config.socket_directory, config.port, config.database, config.role),
    ):
        raise ExactMemoryConnectionError("connection_failed")
    cur = conn.cursor()
    try:
        cur.execute(_VERIFY)
        if type(cur.rowcount) is not int or cur.rowcount != 1 or not _matches(
            cur.fetchone(),
            (config.database, config.role, config.role, config.database_oid, config.port,
             True, config.timezone, "on", "on"),
        ):
            raise ExactMemoryConnectionError("connection_failed")
    finally:
        try:
            cur.close()
        finally:
            conn.rollback()
    if not _is_idle(conn):
        raise ExactMemoryConnectionError("connection_failed")


class ExactMemoryConnectionFactory:
    """Transfer a dedicated verified connection to the exact-memory repository."""

    def __init__(self, config: ExactMemoryConnectionConfig) -> None:
        if type(config) is not ExactMemoryConnectionConfig:
            raise ExactMemoryConnectionError("invalid_configuration")
        self._config = config

    def __call__(self) -> connection:
        _check_environment()
        config = self._config
        conn = None
        verified = False
        try:
            # Override libpq's default ~/.pgpass with a fresh, empty file.
            # mkstemp creates it exclusively and the context unlinks it.
            with NamedTemporaryFile(prefix="jarvis-exact-pgpass-", dir="/tmp") as passfile:
                os.fchmod(passfile.fileno(), 0o600)
                conn = psycopg2.connect(
                    host=config.socket_directory, port=config.port, dbname=config.database,
                    user=config.role, password="", passfile=passfile.name, require_auth="none",
                    sslmode="disable", gssencmode="disable",
                    connect_timeout=5, application_name=_APPLICATION_NAME,
                    options=(
                        "-c statement_timeout=5000 -c lock_timeout=2000 "
                        "-c idle_in_transaction_session_timeout=10000 "
                        f"-c default_transaction_read_only=on -c TimeZone={config.timezone}"
                    ),
                )
            _verify_connection(conn, config)
            verified = True
            return conn
        except Exception:
            pass
        finally:
            if conn is not None and not verified:
                with suppress(Exception, KeyboardInterrupt):
                    conn.close()
        raise ExactMemoryConnectionError("connection_failed")


def thor_connection_factory() -> ExactMemoryConnectionFactory:
    """Build the fixed CLI target using the account of the effective OS UID."""
    _check_environment()
    try:
        role = pwd.getpwuid(os.geteuid()).pw_name
    except Exception:
        pass
    else:
        return ExactMemoryConnectionFactory(ExactMemoryConnectionConfig(
            socket_directory="/var/run/postgresql", port=5432, database="jarvis",
            database_oid=16391, role=role, timezone="America/Detroit",
        ))
    raise ExactMemoryConnectionError("os_identity_unavailable")
