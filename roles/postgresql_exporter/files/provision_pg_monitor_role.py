#!/usr/bin/env python3
"""Idempotently provision a least-privilege PostgreSQL monitoring login role."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys

IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")


def _validate_ident(value: str, label: str) -> str:
    if not IDENT_RE.match(value):
        raise ValueError(f"Invalid PostgreSQL identifier for {label}: {value!r}")
    return value


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _run_as_postgres(sql: str, *, database: str, port: int) -> str:
    proc = subprocess.run(
        [
            "runuser",
            "-u",
            "postgres",
            "--",
            "psql",
            "-q",
            "-tA",
            "-p",
            str(port),
            "-d",
            database,
            "-v",
            "ON_ERROR_STOP=1",
        ],
        input=sql,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _test_password_auth(
    user: str, password: str, *, host: str, database: str, port: int
) -> bool:
    env = dict(os.environ)
    env["PGPASSWORD"] = password
    proc = subprocess.run(
        [
            "psql",
            "-h",
            host,
            "-p",
            str(port),
            "-U",
            user,
            "-d",
            database,
            "-tAc",
            "SELECT 1",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0


def provision(
    role: str, password: str, *, host: str, database: str, port: int
) -> dict[str, object]:
    _validate_ident(role, "role")
    _validate_ident(database, "database")
    if not password:
        raise ValueError("PG_MONITOR_ROLE_PASSWORD must be non-empty")

    changed = False
    role_exists = (
        _run_as_postgres(
            f"SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = {_sql_literal(role)};",
            database=database,
            port=port,
        )
        == "1"
    )
    if not role_exists:
        _run_as_postgres(
            f'CREATE ROLE "{role}" WITH LOGIN PASSWORD {_sql_literal(password)};\n',
            database=database,
            port=port,
        )
        changed = True
    elif not _test_password_auth(
        role, password, host=host, database=database, port=port
    ):
        _run_as_postgres(
            f'ALTER ROLE "{role}" WITH LOGIN PASSWORD {_sql_literal(password)};\n',
            database=database,
            port=port,
        )
        changed = True

    is_monitor = (
        _run_as_postgres(
            "SELECT 1 FROM pg_catalog.pg_auth_members m "
            "JOIN pg_catalog.pg_roles granted ON granted.oid = m.roleid "
            "JOIN pg_catalog.pg_roles member ON member.oid = m.member "
            "WHERE granted.rolname = 'pg_monitor' "
            f"AND member.rolname = {_sql_literal(role)};",
            database=database,
            port=port,
        )
        == "1"
    )
    if not is_monitor:
        _run_as_postgres(
            f'GRANT pg_monitor TO "{role}";\n',
            database=database,
            port=port,
        )
        changed = True

    can_connect = (
        _run_as_postgres(
            f"SELECT pg_catalog.has_database_privilege({_sql_literal(role)}, {_sql_literal(database)}, 'CONNECT');",
            database=database,
            port=port,
        )
        == "t"
    )
    if not can_connect:
        _run_as_postgres(
            f'GRANT CONNECT ON DATABASE "{database}" TO "{role}";\n',
            database=database,
            port=port,
        )
        changed = True

    return {"changed": changed, "role": role}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Provision a PostgreSQL monitoring role with pg_monitor."
    )
    parser.add_argument("--role", required=True)
    parser.add_argument("--database", default="postgres")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=5432)
    args = parser.parse_args(argv)
    password = os.environ.get("PG_MONITOR_ROLE_PASSWORD", "")
    result = provision(
        args.role,
        password,
        host=args.host,
        database=args.database,
        port=args.port,
    )
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
