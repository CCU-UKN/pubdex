"""Disposable-DB results of people_pubs.sync.merge_people for Memberships.

merge_people moves the dropped person's Memberships (app.employments) to the
kept person as they are. When both people have a Membership with the same
organisation and start date, the unique index of (person_id, org_name,
start_date) refuses the move: the merge stops with an error and, as it runs
in one transaction, changes nothing. A preview, which writes nothing, does
not reach the index and completes.

The command runs as an operator runs it, in its own process and connection,
so the fixture is committed and deleted afterwards.
"""
from __future__ import annotations

import os
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Optional
from uuid import uuid4

import psycopg
import pytest
from psycopg.rows import dict_row


pytestmark = pytest.mark.integration

DB_DIR = Path(__file__).resolve().parents[2]
UNIVERSITY = "Example University"
INSTITUTE = "Example Institute"
MARCH_2021 = date(2021, 3, 1)


def _dsn() -> str:
    dsn = os.getenv("PEOPLE_PUBS_INTEGRATION_DSN") or os.getenv("PEOPLE_DB_TEST_DSN")
    if not dsn:
        pytest.skip("set PEOPLE_PUBS_INTEGRATION_DSN to run disposable-DB integration tests")
    return dsn


def _merge_people(dsn: str, *args: str) -> subprocess.CompletedProcess:
    env = {key: value for key, value in os.environ.items() if key != "PEOPLE_DB_PASSWORD_FILE"}
    env.update(PEOPLE_DB_DSN=dsn, PEOPLE_PUBS_SKIP_DOTENV="1")
    return subprocess.run([sys.executable, "-m", "people_pubs.sync.merge_people", *args], cwd=DB_DIR,
                          env=env, capture_output=True, text=True, timeout=60)


def _person(conn: psycopg.Connection, name: str) -> int:
    return int(conn.execute("INSERT INTO app.people (person_kind, display_name) VALUES ('internal', %s) "
                            "RETURNING person_id", (name,)).fetchone()["person_id"])


def _membership(conn: psycopg.Connection, person: int, org: str, start: Optional[date], policy: str) -> None:
    conn.execute(
        "INSERT INTO app.employments (person_id, org_name, start_date, tracking_policy, source) "
        "VALUES (%s, %s, %s, %s, 'roster')", (person, org, start, policy))


def _state(conn: psycopg.Connection, people: list[int], pub_id: int) -> tuple:
    """Everything of the two people that a merge would change."""
    return (
        conn.execute("SELECT * FROM app.people WHERE person_id = ANY(%s) ORDER BY person_id",
                     (people,)).fetchall(),
        conn.execute("SELECT * FROM app.employments WHERE person_id = ANY(%s) ORDER BY employment_id",
                     (people,)).fetchall(),
        conn.execute("SELECT * FROM biblio.authorships WHERE pub_id = %s ORDER BY author_position",
                     (pub_id,)).fetchall(),
    )


def test_a_membership_both_people_have_stops_the_merge_and_changes_nothing() -> None:
    dsn = _dsn()
    slug = uuid4().hex[:12]
    doi = f"10.5555/merge-people-stop-{slug}"
    people: list[int] = []
    with psycopg.connect(dsn, row_factory=dict_row, autocommit=True) as conn:
        try:
            ada = _person(conn, f"Ada Example {slug}")
            duplicate = _person(conn, f"Ada Example {slug}")
            people = [ada, duplicate]
            _membership(conn, ada, UNIVERSITY, MARCH_2021, "when_mentioned")
            _membership(conn, duplicate, UNIVERSITY, MARCH_2021, "always")
            _membership(conn, duplicate, INSTITUTE, None, "when_mentioned")
            # An authorship the merge moves before it reaches the Memberships.
            pub = int(conn.execute(
                "INSERT INTO biblio.publications (doi, title, year, source_of_truth) "
                "VALUES (%s, %s, 2024, 'crossref') RETURNING pub_id",
                (doi, f"Merge People {slug}")).fetchone()["pub_id"])
            conn.execute(
                "INSERT INTO biblio.authorships (pub_id, person_id, author_position, author_name, "
                "is_internal_at_ingest) VALUES (%s, %s, 1, %s, TRUE)",
                (pub, duplicate, f"Ada Example {slug}"))
            before = _state(conn, people, pub)
            ids = ["--keep-person-id", str(ada), "--drop-person-id", str(duplicate)]

            preview = _merge_people(dsn, *ids)
            assert preview.returncode == 0, preview.stderr
            assert "Dry-run complete; rolled back." in preview.stderr
            assert _state(conn, people, pub) == before

            merge = _merge_people(dsn, *ids, "--execute")
            assert merge.returncode == 1, merge.stderr
            assert ('duplicate key value violates unique constraint "ux_employments_person_org_start"'
                    in merge.stderr)
            assert "Merge committed." not in merge.stderr
            assert _state(conn, people, pub) == before
        finally:
            conn.execute("DELETE FROM biblio.publications WHERE doi = %s", (doi,))
            if people:
                conn.execute("DELETE FROM app.people WHERE person_id = ANY(%s)", (people,))
