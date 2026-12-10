#!/usr/bin/env python3
"""
people_pubs.sync.repair_internal_flags

Find, and with --apply fix, authorship rows whose internal flag disagrees with
the person they are linked to.

`biblio.authorships.is_internal_at_ingest` is TRUE exactly when the row is
linked to a person whose `app.people.person_kind` is `internal`; a row linked
to any other person, or to no person, is external. `biblio.publications_clean`
builds `internal_authors` from this flag, and the read service serves it from
the serving snapshots; the read API's snapshots list a flagged person only
while the roster marks the person internal. Every writer of an authorship
sets the flag from the person the row ends up linked to, and a row keeps the
flag it was last written with. A row therefore disagrees with its person when
that person's `person_kind` changes afterwards, for example through
`add_people --update-existing`. A re-ingestion of the publication corrects its
rows; this command corrects every row at once.

Without --apply the command only reports: how many rows disagree, by cause,
and on how many publications. It prints no names and changes nothing.

With --apply it sets every disagreeing row's flag from its person and then
refreshes the serving snapshots through `biblio.refresh_serving_snapshots()`,
in one transaction: the flags and every serving snapshot change together at
its commit, or nothing changes. The ingestion role app_writer can run it. When no
row disagrees, nothing is written and no snapshot is refreshed. A second run
finds nothing to fix.

The schema upgrade never runs this command; an operator runs it, report first.

Examples:
  # Report only
  python -m people_pubs.sync.repair_internal_flags

  # Fix the rows and refresh the snapshots
  python -m people_pubs.sync.repair_internal_flags --apply

Exit status: 0 when the report or the repair completed, 1 when the database
refused or failed it (nothing is changed then), 2 for a usage error.
"""

from __future__ import annotations

import argparse
import logging
import sys
from dataclasses import dataclass
from typing import Optional, Sequence, TextIO

import psycopg
from psycopg.rows import dict_row

from people_pubs.config import DEFAULT_DSN
from people_pubs.db.connection import db_conn
from people_pubs.db.people import person_is_internal_sql

# The flag a row should carry: its person's classification, FALSE without one.
_EXPECTED = person_is_internal_sql("a.person_id")

REPORT_SQL = f"""
WITH disagreeing AS (
  SELECT a.pub_id, a.person_id, {_EXPECTED} AS expected
  FROM biblio.authorships a
  WHERE a.is_internal_at_ingest IS DISTINCT FROM {_EXPECTED}
)
SELECT
  count(*) FILTER (WHERE person_id IS NOT NULL AND expected) AS internal_flagged_external,
  count(*) FILTER (WHERE person_id IS NOT NULL AND NOT expected) AS external_flagged_internal,
  count(*) FILTER (WHERE person_id IS NULL) AS unlinked_flagged_internal,
  count(DISTINCT pub_id) AS publications
FROM disagreeing
"""

REPAIR_SQL = f"""
UPDATE biblio.authorships a
SET is_internal_at_ingest = {_EXPECTED},
    updated_at = now()
WHERE a.is_internal_at_ingest IS DISTINCT FROM {_EXPECTED}
"""

# Refreshes the serving snapshots in the calling transaction, as their owner,
# under the refresh lock (DB/init/010_ingestion_runtime_schema.sql).
REFRESH_SQL = "SELECT biblio.refresh_serving_snapshots()"
SNAPSHOT_SQL = "SELECT count(*) AS publications FROM biblio.publications_canon_web"


@dataclass(frozen=True)
class Disagreements:
    """Authorship rows whose flag disagrees with their person, by cause."""

    internal_flagged_external: int = 0
    external_flagged_internal: int = 0
    unlinked_flagged_internal: int = 0
    publications: int = 0

    @property
    def rows(self) -> int:
        return self.internal_flagged_external + self.external_flagged_internal + self.unlinked_flagged_internal


def find_disagreements(conn: psycopg.Connection) -> Disagreements:
    """Count the rows whose flag disagrees with their person; reads only."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(REPORT_SQL)
        row = cur.fetchone() or {}
    return Disagreements(
        internal_flagged_external=int(row.get("internal_flagged_external") or 0),
        external_flagged_internal=int(row.get("external_flagged_internal") or 0),
        unlinked_flagged_internal=int(row.get("unlinked_flagged_internal") or 0),
        publications=int(row.get("publications") or 0),
    )


def repair(conn: psycopg.Connection) -> int:
    """Set every disagreeing row's flag from its person; the caller commits.

    Returns the number of rows changed.
    """
    with conn.cursor() as cur:
        cur.execute(REPAIR_SQL)
        return int(cur.rowcount or 0)


def refresh_snapshots(conn: psycopg.Connection) -> int:
    """Refresh the serving snapshots; the caller commits.

    Returns the number of publications the refreshed canonical snapshot holds.
    """
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(REFRESH_SQL)
        cur.execute(SNAPSHOT_SQL)
        row = cur.fetchone() or {}
    return int(row.get("publications") or 0)


def _print_report(found: Disagreements, out: TextIO) -> None:
    if not found.rows:
        print("internal flags: every authorship row agrees with its person; nothing to fix", file=out)
        return
    print(
        f"internal flags: {found.rows} authorship row(s) on {found.publications} publication(s) "
        "disagree with their person",
        file=out,
    )
    for label, count in (
        ("linked to an internal person, flagged external", found.internal_flagged_external),
        ("linked to an external person, flagged internal", found.external_flagged_internal),
        ("linked to no person, flagged internal", found.unlinked_flagged_internal),
    ):
        print(f"  {label + ':':<48} {count}", file=out)


def run(*, dsn: Optional[str], apply: bool, out: Optional[TextIO] = None) -> int:
    """Report, and with apply fix and refresh, in one transaction.

    The report goes to out, standard output at the time of the call by default.
    """
    out = out if out is not None else sys.stdout
    with db_conn(dsn) as conn:
        conn.autocommit = False
        try:
            found = find_disagreements(conn)
            _print_report(found, out)
            if not found.rows:
                conn.rollback()
                return 0
            if not apply:
                conn.rollback()
                print("report only: nothing changed; --apply fixes these rows and refreshes the serving snapshots",
                      file=out)
                return 0
            fixed = repair(conn)
            publications = refresh_snapshots(conn)
            conn.commit()
        except psycopg.Error as exc:
            conn.rollback()
            print(f"repair_internal_flags: {exc.__class__.__name__}: {exc}".rstrip(), file=sys.stderr)
            print("repair_internal_flags: rolled back; no flag and no snapshot changed", file=sys.stderr)
            return 1
    print(
        f"fixed {fixed} authorship row(s) and refreshed the serving snapshots: "
        f"{publications} canonical publication(s)",
        file=out,
    )
    return 0


def _parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="python -m people_pubs.sync.repair_internal_flags",
        description=(
            "Report authorship rows whose internal flag disagrees with their person; "
            "with --apply, fix them and refresh the serving snapshots."
        ),
    )
    p.add_argument(
        "--apply",
        action="store_true",
        help="Fix the rows and refresh the serving snapshots in one transaction (default: report only).",
    )
    p.add_argument("--dsn", default=DEFAULT_DSN, help="Postgres DSN (or use PEOPLE_DB_DSN / PG* env vars).")
    p.add_argument("--debug", action="store_true", help="Verbose logging.")
    return p.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(message)s",
    )
    return run(dsn=args.dsn, apply=args.apply)


if __name__ == "__main__":
    raise SystemExit(main())
