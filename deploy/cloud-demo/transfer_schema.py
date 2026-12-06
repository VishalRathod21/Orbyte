"""Move a freshly migrated, empty Orbyte schema to a managed PostgreSQL that has no superuser.

    python deploy/cloud-demo/transfer_schema.py --source SOURCE_URL --target TARGET_ADMIN_URL

Why this exists: the migrations cannot run on such a database (deploy/cloud-demo/README.md,
"Database"). They are run on a PostgreSQL where a superuser exists, and this script copies the
result. It needs `psql`, `pg_dump` and `pg_restore` (version 16 or newer) on the PATH.

  SOURCE_URL        a local database at the head revision, as a role that can read everything
                    (the local superuser). It must hold no workspace: this tool is for an empty
                    schema, and refuses a source that has tenants.
  TARGET_ADMIN_URL  the provider's account role on the target database, AFTER
                    deploy/postgres/bootstrap-managed.sql has been run there.

URLs are libpq URLs. For a database reached over the internet use
postgresql://user:password@host/db?sslmode=verify-full&sslrootcert=system, so that its
certificate and host name are verified (PostgreSQL 16 client tools). They are passed to
the client programs in the environment, never on a command line, and never printed.

What it does, in order (each step stops on the first error or warning):

  1. checks both ends;
  2. dumps schema `public` of the source;
  3. restores it into the target acting as nexus_owner, so every object is created by its
     owner exactly as the migrations do, with the three definer roles temporarily allowed to
     own functions in the schema (the migrations make the same temporary grant);
  4. applies the privileges of the definer-owned functions acting as each definer role
     (nexus_owner may not, and would silently leave them executable by everyone);
  5. removes the temporary schema grant;
  6. compares the target's schema with the source's, statement by statement;
  7. runs deploy/postgres/bootstrap-managed-finish.sql (removes the account role's temporary
     grants and verifies memberships, ownership and attributes).

It never drops or overwrites anything: a target that already has tables is refused.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlsplit

REPO = Path(__file__).resolve().parents[2]
FINISH_SQL = REPO / "deploy" / "postgres" / "bootstrap-managed-finish.sql"
DEFINER_ROLES = ("nexus_ledger", "nexus_retention", "nexus_dispatch")
SKIPPED_ENTRIES = (" SCHEMA - public ", " COMMENT - SCHEMA public ")


class TransferError(Exception):
    pass


def libpq_env(url: str) -> dict[str, str]:
    """libpq environment for a URL, so no password ever appears in a process list."""
    parts = urlsplit(url)
    if parts.scheme not in {"postgresql", "postgres"} or not parts.hostname or not parts.path:
        raise TransferError("a database URL must look like postgresql://user:password@host/db")
    env = {
        "PGHOST": parts.hostname,
        "PGPORT": str(parts.port or 5432),
        "PGDATABASE": unquote(parts.path.lstrip("/")),
        "PGUSER": unquote(parts.username or ""),
        "PGPASSWORD": unquote(parts.password or ""),
        "PGCONNECT_TIMEOUT": "15",
    }
    for pair in filter(None, parts.query.split("&")):
        key, _, value = pair.partition("=")
        if key == "sslmode":
            env["PGSSLMODE"] = unquote(value)
        elif key == "sslrootcert":
            env["PGSSLROOTCERT"] = unquote(value)
    return env


def run(program: str, args: list[str], env: dict[str, str], *, what: str) -> str:
    """Run a client program; any error or warning on stderr is a failure."""
    result = subprocess.run(  # noqa: S603 - fixed programs, arguments built here
        [program, *args], env={**os.environ, **env}, capture_output=True, text=True, check=False
    )
    noise = [line for line in result.stderr.splitlines() if line.strip()]
    problems = [line for line in noise if not line.startswith("NOTICE:") and "NOTICE:" not in line]
    if result.returncode != 0 or problems:
        detail = "\n".join(problems[:12]) or f"exit status {result.returncode}"
        raise TransferError(f"{what} failed:\n{detail}")
    return result.stdout


def scalar(env: dict[str, str], sql: str, *, what: str) -> str:
    return run("psql", ["-X", "-At", "-v", "ON_ERROR_STOP=1", "-c", sql], env, what=what).strip()


def normalise(schema_sql: str) -> list[str]:
    """Schema text reduced to what must match: no comments, no session lines, one form for the
    two things PostgreSQL prints differently after a reload (nested AND brackets in CHECK
    constraints, and the order of roles in a policy's TO list)."""
    lines = []
    for raw in schema_sql.splitlines():
        line = raw.rstrip()
        if not line or line.startswith(("--", "\\", "SET ", "SELECT pg_catalog.set_config")):
            continue
        if " CHECK (" in line:
            line = line.replace("(", "").replace(")", "")
        match = re.match(r"(CREATE POLICY .*? TO )(.*?)( USING .*| WITH CHECK .*|;)$", line)
        if match:
            roles = ", ".join(sorted(role.strip() for role in match[2].split(",")))
            line = match[1] + roles + match[3]
        lines.append(line)
    return sorted(lines)


def dump_schema(env: dict[str, str], *, role: str | None, what: str) -> str:
    args = ["--schema-only", "--schema=public", "--no-comments"]
    if role:
        args.append(f"--role={role}")
    return run("pg_dump", args, env, what=what)


def transfer(source: dict[str, str], target: dict[str, str]) -> None:
    # 1. Both ends.
    if scalar(source, "SELECT count(*) FROM public.tenants", what="reading the source") != "0":
        raise TransferError("the source holds workspaces: this tool moves an empty schema only")
    revision = scalar(source, "SELECT version_num FROM public.alembic_version", what="source")
    if (
        scalar(
            target,
            "SELECT rolsuper FROM pg_roles WHERE rolname = current_user",
            what="reading the target",
        )
        != "f"
    ):
        raise TransferError("the target role is a superuser: run the migrations there instead")
    if (
        scalar(
            target,
            "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'",
            what="reading the target",
        )
        != "0"
    ):
        raise TransferError("the target already has tables in schema public: nothing was changed")
    missing = scalar(
        target,
        "SELECT string_agg(r, ', ') FROM unnest(ARRAY['nexus_owner', 'nexus_ledger', "
        "'nexus_retention', 'nexus_dispatch']) r "
        "WHERE NOT pg_has_role(current_user, r, 'SET')",
        what="reading the target",
    )
    if missing:
        raise TransferError(f"run bootstrap-managed.sql on the target first (no SET on {missing})")
    print(f"source is at revision {revision}; target is empty and prepared")

    definers = ", ".join(DEFINER_ROLES)
    as_owner = ["-X", "-q", "-v", "ON_ERROR_STOP=1", "-c", "SET ROLE nexus_owner", "-c"]
    with tempfile.TemporaryDirectory(prefix="orbyte-transfer-") as tmp:
        dump = str(Path(tmp) / "schema.dump")
        # 2. Dump.
        run(
            "pg_dump",
            ["--format=custom", "--schema=public", f"--file={dump}"],
            source,
            what="dumping the source",
        )
        entries = run("pg_restore", ["--list", dump], {}, what="listing the dump").splitlines()
        entries = [e for e in entries if not any(skip in e for skip in SKIPPED_ENTRIES)]
        definer_acl = {
            role: [e for e in entries if " ACL " in e and e.rstrip().endswith(f" {role}")]
            for role in DEFINER_ROLES
        }
        taken = {e for acl in definer_acl.values() for e in acl}
        lists = {"nexus_owner": [e for e in entries if e not in taken], **definer_acl}

        # 3. Objects, as their owner.
        run(
            "psql",
            [*as_owner, f"GRANT CREATE ON SCHEMA public TO {definers}"],
            target,
            what="the temporary schema grant",
        )
        try:
            for role, wanted in lists.items():  # nexus_owner first, then 4. the definer roles
                if not wanted:
                    continue
                listing = Path(tmp) / f"{role}.list"
                listing.write_text("\n".join(wanted) + "\n", encoding="utf-8")
                run(
                    "pg_restore",
                    [
                        f"--role={role}",
                        f"--use-list={listing}",
                        "--exit-on-error",
                        "--single-transaction",
                        "--dbname=" + target["PGDATABASE"],
                        dump,
                    ],
                    target,
                    what=f"restoring as {role}",
                )
                print(f"restored {len(wanted)} entries as {role}")
        finally:
            # 5. Always remove the temporary grant, even after a failed restore.
            run(
                "psql",
                [*as_owner, f"REVOKE CREATE ON SCHEMA public FROM {definers}"],
                target,
                what="removing the temporary schema grant",
            )

    # 6. Compare.
    before = normalise(dump_schema(source, role=None, what="reading the source schema"))
    after = normalise(dump_schema(target, role="nexus_owner", what="reading the target schema"))
    if before != after:
        only_source = sorted(set(before) - set(after))[:10]
        only_target = sorted(set(after) - set(before))[:10]
        raise TransferError(
            "the target schema differs from the source:\n"
            + "\n".join(f"  only in source: {line[:160]}" for line in only_source)
            + "\n".join(f"\n  only in target: {line[:160]}" for line in only_target)
        )
    print(f"target schema matches the source ({len(after)} statements compared)")

    # 7. Finish.
    run(
        "psql",
        ["-X", "-q", "-v", "ON_ERROR_STOP=1", "-f", str(FINISH_SQL)],
        target,
        what="bootstrap-managed-finish.sql",
    )
    print("temporary grants removed; memberships, ownership and attributes verified")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--source",
        default=os.environ.get("ORBYTE_TRANSFER_SOURCE_URL"),
        help="or the environment variable ORBYTE_TRANSFER_SOURCE_URL",
    )
    parser.add_argument(
        "--target",
        default=os.environ.get("ORBYTE_TRANSFER_TARGET_URL"),
        help="or the environment variable ORBYTE_TRANSFER_TARGET_URL",
    )
    args = parser.parse_args()
    if not args.source or not args.target:
        parser.error("both --source and --target are required")
    try:
        transfer(libpq_env(args.source), libpq_env(args.target))
    except TransferError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
