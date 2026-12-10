#!/usr/bin/env python3
"""
people_pubs.sync.repair_title_matched_backfill

Find, and on request undo, publications whose Crossref payload was adopted
from a different work.

When Crossref holds no record for a publication's DOI, the Crossref backfill
can search Crossref by title and adopt the best match; it does so only with
--title-fallback. Where the match was wrong, the publication kept its own DOI
but took another paper's title, year, venue and payload. This command repairs
what such a match wrote.

A row is listed when its stored Crossref payload carries a DOI other than the
publication's own. A title search yields such a payload. So does a DOI that
Crossref resolves as an alias of another, which the backfill follows: those
rows are listed too, and their adopted title normally agrees with the
publication's own. A publication that had no DOI takes the DOI of its title
match, so its payload and DOI agree and it is not listed.

Whether a given row is wrong is a judgement, so the default is a report. The
adopted title is scored against an independent one from another provider
(ORCID, else OpenAlex): a source keyed by the record's own identity, so it did
not come from the same bad match.

    likely_correct        similarity >= 0.90: almost certainly the same work
    suspect               0.70 to 0.90: a person should look
    likely_wrong          below 0.70
    no_independent_title  nothing to compare with; never repaired

The repair removes the Crossref payload from raw_json and the token
`crossref` from source_of_truth, and restores the title from the independent
source, which field_provenance records as the title's source. It does not delete the publication, touch its DOI, or alter
authorships. The backfill's timestamp raw_json.crossref_backfill and the
payload's entries in source_provenance stay. A row whose source_of_truth is
`crossref` alone cannot be repaired: the column may not be empty, so the
statement fails and nothing is written.

--repair without --apply is a rehearsal: it runs the repair's statements in a
transaction and rolls them back, so it fails where --apply would fail and
writes nothing. --repair --apply commits them. Neither refreshes the serving
snapshots: after --apply, refresh them and back up the database.

Examples:
  # report only (default); writes nothing
  python -m people_pubs.sync.repair_title_matched_backfill --out audit.csv

  # rehearse the repair: run it, then roll it back
  python -m people_pubs.sync.repair_title_matched_backfill --repair

  # write it, then refresh the snapshots and back up
  python -m people_pubs.sync.repair_title_matched_backfill --repair --apply
  python -m people_pubs.sync.attribution_rules recompute --refresh-only
"""

from __future__ import annotations

import argparse
import csv
import logging
import os
from typing import Any, Dict, List, Optional, Sequence, Set

import psycopg
from psycopg.rows import dict_row

from psycopg.types.json import Jsonb

from people_pubs.db.connection import db_conn
from people_pubs.db.publications import field_provenance_patch
from people_pubs.sync.crossref_backfill import title_similarity

LOGGER = logging.getLogger("people_pubs.repair_title_matched_backfill")

REFRESH_COMMAND = "python -m people_pubs.sync.attribution_rules recompute --refresh-only"

# A payload whose DOI differs from the publication's own DOI came from a title
# search, or from a DOI alias that Crossref resolved to its primary DOI.
AFFECTED_SQL = """
SELECT
  p.pub_id,
  p.doi,
  p.title,
  p.year,
  p.venue,
  p.source_of_truth,
  p.raw_json->'crossref'->>'DOI'                  AS adopted_doi,
  p.raw_json->'crossref'->'title'->>0             AS adopted_title,
  p.raw_json->'orcid'->'title'->'title'->>'value' AS orcid_title,
  p.raw_json->'openalex'->>'display_name'         AS openalex_title,
  (c.pub_id IS NOT NULL)                          AS in_canon
FROM biblio.publications p
LEFT JOIN biblio.publications_canon c ON c.pub_id = p.pub_id
WHERE p.raw_json->'crossref'->>'DOI' IS NOT NULL
  AND p.doi IS NOT NULL
  AND lower(p.raw_json->'crossref'->>'DOI') <> lower(p.doi)
ORDER BY p.pub_id
"""

# Drops the payload and the token `crossref` of source_of_truth; other tokens
# are left alone. NULLIF turns a source_of_truth of `crossref` alone into
# NULL, which the column's NOT NULL refuses. The restored title's field
# provenance names the provider it came from; year and venue keep theirs.
REPAIR_SQL = """
UPDATE biblio.publications
SET raw_json = raw_json - 'crossref',
    title = COALESCE(%(title)s, title),
    field_provenance = CASE
      WHEN %(field_provenance)s::jsonb IS NULL THEN field_provenance
      ELSE COALESCE(field_provenance, '{}'::jsonb) || %(field_provenance)s::jsonb
    END,
    source_of_truth = NULLIF(
      array_to_string(
        array_remove(string_to_array(source_of_truth, '+'), 'crossref'),
        '+'),
      ''),
    updated_at = now()
WHERE pub_id = %(pub_id)s
"""

#: The provider of each independent title, as field provenance names it.
INDEPENDENT_SOURCES = (("orcid_title", "orcid"), ("openalex_title", "openalex"))


def parse_pub_ids(value: str) -> Set[int]:
    """A comma-separated list of pub_ids, or a CSV file with a pub_id column.

    The middle band has to be read by a person, and what comes back from that
    reading is a list of rows, not a threshold. Same input convention as
    --only-pub-id on the backfills.
    """
    if os.path.exists(value):
        with open(value, encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            if reader.fieldnames and "pub_id" in reader.fieldnames:
                return {int(r["pub_id"]) for r in reader if (r.get("pub_id") or "").strip()}
        # Headerless: one id per line.
        with open(value, encoding="utf-8") as fh:
            return {int(line.strip()) for line in fh if line.strip()}
    return {int(part) for part in value.replace(",", " ").split() if part}


def independent_source(row: Dict[str, Any]) -> Optional[str]:
    """The provider of independent_title(row): orcid, else openalex."""
    for key, source in INDEPENDENT_SOURCES:
        if (row.get(key) or "").strip():
            return source
    return None


def independent_title(row: Dict[str, Any]) -> Optional[str]:
    """A title from a provider that was not keyed by the bad match."""
    for key, _source in INDEPENDENT_SOURCES:
        value = (row.get(key) or "").strip()
        if value:
            return value
    return None


def classify(row: Dict[str, Any]) -> Dict[str, Any]:
    other = independent_title(row)
    adopted = (row.get("adopted_title") or "").strip()
    if not other:
        return {**row, "independent_title": None, "similarity": None, "verdict": "no_independent_title"}
    score = title_similarity(adopted, other)
    verdict = "likely_correct" if score >= 0.90 else "suspect" if score >= 0.70 else "likely_wrong"
    return {**row, "independent_title": other, "similarity": score, "verdict": verdict}


def find_affected(conn: psycopg.Connection) -> List[Dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(AFFECTED_SQL)
        return [classify(dict(r)) for r in cur.fetchall()]


def repair_row(conn: psycopg.Connection, row: Dict[str, Any]) -> None:
    """Drop the adopted payload and restore the record's own title.

    The statement runs in the rehearsal too; the caller commits it or rolls
    it back.
    """
    title = row["independent_title"]
    patch = field_provenance_patch({"title": title}, {"title": independent_source(row)}) if title else {}
    with conn.cursor() as cur:
        cur.execute(REPAIR_SQL, {
            "title": title,
            "field_provenance": Jsonb(patch) if patch else None,
            "pub_id": row["pub_id"],
        })


def write_report(rows: Sequence[Dict[str, Any]], path: str) -> int:
    cols = ["verdict", "similarity", "pub_id", "doi", "adopted_doi", "in_canon",
            "adopted_title", "independent_title"]
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in sorted(rows, key=lambda r: (r["similarity"] is None, r["similarity"] or 0)):
            w.writerow({**r, "similarity": "" if r["similarity"] is None else f"{r['similarity']:.3f}"})
    return len(rows)


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        prog="python -m people_pubs.sync.repair_title_matched_backfill",
        description=(
            "Report publications whose Crossref payload carries another DOI than their own; "
            "with --repair, rehearse their repair, and with --repair --apply, write it."
        ),
    )
    ap.add_argument("--dsn", help="PostgreSQL DSN (else PEOPLE_DB_DSN / PG* env vars).")
    ap.add_argument("--out", help="Write the full audit to this CSV.")
    ap.add_argument(
        "--repair", action="store_true",
        help="Repair rows below --threshold instead of only reporting.",
    )
    ap.add_argument(
        "--threshold", type=float, default=0.90,
        help=(
            "Repair rows whose adopted title scores below this against an "
            "independent one (default: 0.90). Rows with no independent title "
            "are never repaired automatically."
        ),
    )
    ap.add_argument(
        "--only-pub-id",
        help=(
            "Restrict to these pub_ids: a comma-separated list, or a CSV file "
            "with a pub_id column. Use it to repair rows a person approved after "
            "reading the 0.70-0.90 band. --threshold still applies, so a "
            "mistyped id that scores above it is skipped rather than repaired."
        ),
    )
    ap.add_argument(
        "--apply", action="store_true",
        help=(
            "Actually write. Without it --repair only rehearses: it runs the "
            "repair, then rolls it back."
        ),
    )
    ap.add_argument("--debug", action="store_true")
    return ap.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> None:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO, format="%(message)s"
    )

    with db_conn(args.dsn) as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT current_database() AS db")
            LOGGER.info("database: %s", cur.fetchone()["db"])

        rows = find_affected(conn)
        if not rows:
            LOGGER.info("no publications carry a Crossref payload from another DOI")
            return

        if args.only_pub_id:
            wanted = parse_pub_ids(args.only_pub_id)
            rows = [r for r in rows if r["pub_id"] in wanted]
            missing = wanted - {r["pub_id"] for r in rows}
            LOGGER.info("restricted to %s requested pub_id(s)", len(wanted))
            if missing:
                # Not an error: an id can be absent because it was already
                # repaired. Saying so beats silently doing less than asked.
                LOGGER.warning(
                    "  %s requested pub_id(s) are not affected (already repaired, "
                    "or never title-matched): %s",
                    len(missing), ", ".join(str(i) for i in sorted(missing)),
                )
            if not rows:
                LOGGER.info("nothing to do")
                return

        counts: Dict[str, int] = {}
        for r in rows:
            counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
        LOGGER.info("%s affected publication(s):", len(rows))
        for verdict in ("likely_wrong", "suspect", "likely_correct", "no_independent_title"):
            if counts.get(verdict):
                LOGGER.info("  %-22s %s", verdict, counts[verdict])
        LOGGER.info("  %-22s %s", "of which in canon", sum(1 for r in rows if r["in_canon"]))

        if args.out:
            write_report(rows, args.out)
            LOGGER.info("audit written to %s", args.out)

        if not args.repair:
            LOGGER.info("report only; pass --repair to rehearse the repair, --repair --apply to write")
            return

        targets = [
            r for r in rows
            if r["similarity"] is not None and r["similarity"] < args.threshold
        ]
        LOGGER.info(
            "repairing %s row(s) below %.2f (%s skipped for having no independent title)",
            len(targets), args.threshold,
            sum(1 for r in rows if r["similarity"] is None),
        )
        for r in targets:
            if not args.apply:
                LOGGER.info(
                    "  [rehearsal] pub_id=%s: dropping the crossref payload adopted from %s "
                    "and restoring the title to %r",
                    r["pub_id"], r["adopted_doi"], (r["independent_title"] or "")[:60],
                )
            repair_row(conn, r)

        if args.apply:
            conn.commit()
            LOGGER.info(
                "committed. Refresh the snapshots (%s) and back up the database: "
                "this changed stored metadata.",
                REFRESH_COMMAND,
            )
        else:
            conn.rollback()
            LOGGER.info("rehearsal only; nothing written. Add --apply to commit.")


if __name__ == "__main__":
    main()
