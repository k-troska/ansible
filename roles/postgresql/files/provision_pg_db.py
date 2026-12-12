#!/usr/bin/env python3
"""Idempotently provision a PostgreSQL role, database, and public schema ownership."""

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


def _run_as_postgres(sql: str, *, database: str = "postgres", port: int = 5432) -> str:
    proc = subprocess.run(
        [
            "runuser",
            "-u",
            "postgres",
            "--",
            "psql",
            "-p",
            str(port),
            "-d",
            database,
            "-v",
            "ON_ERROR_STOP=1",
            "-tAc",
            sql,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _test_password_auth(user: str, password: str, *, port: int = 5432) -> bool:
    env = dict(os.environ)
    env["PGPASSWORD"] = password
    proc = subprocess.run(
        [
            "psql",
            "-h",
            "127.0.0.1",
            "-p",
            str(port),
            "-U",
            user,
            "-d",
            "postgres",
            "-tAc",
            "SELECT 1",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0


def provision(db_name: str, db_user: str, password: str, *, port: int = 5432) -> dict[str, object]:
    _validate_ident(db_name, "db_name")
    _validate_ident(db_user, "db_user")
    if not password:
        raise ValueError("PG_PROVISION_PASSWORD must be non-empty")

    changed = False
    role_exists = (
        _run_as_postgres(
            f"SELECT 1 FROM pg_roles WHERE rolname = {_sql_literal(db_user)}",
            port=port,
        )
        == "1"
    )
    if not role_exists:
        _run_as_postgres(
            f'CREATE ROLE "{db_user}" WITH LOGIN PASSWORD {_sql_literal(password)}',
            port=port,
        )
        changed = True
    elif not _test_password_auth(db_user, password, port=port):
        _run_as_postgres(
            f'ALTER ROLE "{db_user}" WITH LOGIN PASSWORD {_sql_literal(password)}',
            port=port,
        )
        changed = True

    db_exists = (
        _run_as_postgres(
            f"SELECT 1 FROM pg_database WHERE datname = {_sql_literal(db_name)}",
            port=port,
        )
        == "1"
    )
    if not db_exists:
        _run_as_postgres(
            f'CREATE DATABASE "{db_name}" OWNER "{db_user}"',
            port=port,
        )
        changed = True

    owner = _run_as_postgres(
        f"SELECT pg_catalog.pg_get_userbyid(datdba) FROM pg_database WHERE datname = {_sql_literal(db_name)}",
        port=port,
    )
    if owner != db_user:
        _run_as_postgres(f'ALTER DATABASE "{db_name}" OWNER TO "{db_user}"', port=port)
        changed = True

    _run_as_postgres(f'GRANT ALL PRIVILEGES ON DATABASE "{db_name}" TO "{db_user}"', port=port)

    public_owner = _run_as_postgres(
        "SELECT pg_catalog.pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'public'",
        database=db_name,
        port=port,
    )
    if public_owner != db_user:
        _run_as_postgres(
            f'ALTER SCHEMA public OWNER TO "{db_user}"',
            database=db_name,
            port=port,
        )
        changed = True

    return {"changed": changed, "db_name": db_name, "db_user": db_user}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Provision PostgreSQL user and database.")
    parser.add_argument("--db-name", required=True)
    parser.add_argument("--db-user", required=True)
    parser.add_argument("--port", type=int, default=5432)
    args = parser.parse_args(argv)
    password = os.environ.get("PG_PROVISION_PASSWORD", "")
    result = provision(args.db_name, args.db_user, password, port=args.port)
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
