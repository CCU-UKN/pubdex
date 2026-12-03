"""Disposable-DB coverage for internal-versus-external author classification.

PubDex links every author it can resolve, including external co-authors. Being
linked is not the same as being one of the organisation's own authors:
`biblio.authorships.is_internal_at_ingest` is documented as a snapshot of the
linked person's `app.people.person_kind`, and `biblio.publications_clean`
builds `internal_authors` from exactly that flag.

These tests pin the rule end to end: the link survives, the classification
does not leak, and neither a rerun, a merge of publications or of people, a
relink nor a curator overlay can promote an external person or demote an
internal one. Each writer sets the flag from the person the row ends up
linked to, and the repair command fixes rows whose flag disagrees with their
person.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg.rows import dict_row

from people_pubs.db.authorships import upsert_authorship
from people_pubs.db.people import person_is_internal
from people_pubs.sync import crossref_backfill, merge_publication_duplicates, repair_internal_flags
from people_pubs.sync.merge_people import run_merge_people
from people_pubs.sync.relink_authorships import run_relink_authorships

pytestmark = pytest.mark.integration

DB_DIR = Path(__file__).resolve().parents[2]


def _dsn() -> str:
    dsn = os.getenv("PEOPLE_PUBS_INTEGRATION_DSN") or os.getenv("PEOPLE_DB_TEST_DSN")
    if not dsn:
        pytest.skip("set PEOPLE_PUBS_INTEGRATION_DSN to run disposable-DB integration tests")
    return dsn


def _person(conn: psycopg.Connection, kind: str, name: str) -> int:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "INSERT INTO app.people (person_kind, display_name) "
            "VALUES (%s, %s) RETURNING person_id",
            (kind, name),
        )
        return cur.fetchone()["person_id"]


def _publication(conn: psycopg.Connection, doi: str, title: str) -> int:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "INSERT INTO biblio.publications (doi, title, year, venue, source_of_truth) "
            "VALUES (%s, %s, 2024, 'Journal of Synthetic Metadata', 'crossref') "
            "RETURNING pub_id",
            (doi, title),
        )
        return cur.fetchone()["pub_id"]


def _add_author(conn: psycopg.Connection, pub_id: int, position: int, name: str, person_id: int | None) -> None:
    upsert_authorship(
        conn=conn,
        publication_id=pub_id,
        author_position=position,
        author_name=name,
        author_orcid=None,
        person_id=person_id,
        affiliations=["Synthetic Institute for Collective Behaviour"],
        is_corresponding=False,
        order_tag="first" if position == 1 else "last",
        equal_contrib_tag=None,
        raw_author_json={"given": name.split()[0], "family": name.split()[-1]},
    )


def _authorship_rows(conn: psycopg.Connection, pub_id: int) -> list[dict]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT author_position, author_name, person_id, is_internal_at_ingest "
            "FROM biblio.authorships_curated WHERE pub_id = %s ORDER BY author_position",
            (pub_id,),
        )
        return cur.fetchall()


def _raw_author(
    conn: psycopg.Connection, pub_id: int, position: int, name: str, person_id: int | None, flag: bool,
) -> None:
    """Insert a row with the flag given, which may disagree with its person."""
    conn.execute(
        "INSERT INTO biblio.authorships "
        "(pub_id, person_id, author_position, author_name, is_internal_at_ingest) "
        "VALUES (%s, %s, %s, %s, %s)",
        (pub_id, person_id, position, name, flag),
    )


def _flags(conn: psycopg.Connection, pub_id: int) -> dict[int, tuple]:
    """{author_position: (person_id, is_internal_at_ingest)} of the stored rows."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT author_position, person_id, is_internal_at_ingest "
            "FROM biblio.authorships WHERE pub_id = %s ORDER BY author_position",
            (pub_id,),
        )
        return {r["author_position"]: (r["person_id"], r["is_internal_at_ingest"]) for r in cur.fetchall()}


def _internal_authors(conn: psycopg.Connection, pub_id: int) -> str | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT internal_authors FROM biblio.publications_clean WHERE pub_id = %s",
            (pub_id,),
        )
        row = cur.fetchone()
    return row["internal_authors"] if row else None


class _Fixture:
    """One publication with an internal and an external author."""

    def __init__(self, conn: psycopg.Connection) -> None:
        self.slug = slug = uuid4().hex[:12]
        self.internal_name = f"Ada Example {slug}"
        self.external_name = f"Bert Example {slug}"
        self.internal_id = _person(conn, "internal", self.internal_name)
        self.external_id = _person(conn, "external", self.external_name)
        self.pub_id = _publication(
            conn, f"10.5555/internal-class-{slug}", f"Classification Fixture {slug}"
        )
        _add_author(conn, self.pub_id, 1, self.internal_name, self.internal_id)
        _add_author(conn, self.pub_id, 2, self.external_name, self.external_id)


def _in_rollback(test) -> None:
    """Run test(conn) in a transaction that is always rolled back."""
    with psycopg.connect(_dsn(), row_factory=dict_row) as conn:
        conn.execute("BEGIN")
        try:
            test(conn)
        finally:
            conn.rollback()


def test_person_is_internal_reads_person_kind() -> None:
    with psycopg.connect(_dsn(), row_factory=dict_row) as conn:
        conn.execute("BEGIN")
        try:
            internal_id = _person(conn, "internal", f"Internal {uuid4().hex[:8]}")
            external_id = _person(conn, "external", f"External {uuid4().hex[:8]}")
            assert person_is_internal(conn, internal_id) is True
            assert person_is_internal(conn, external_id) is False
            assert person_is_internal(conn, None) is False
            # An id that does not exist is not internal, and does not raise.
            assert person_is_internal(conn, 2_147_483_600) is False
        finally:
            conn.rollback()


def test_internal_author_is_linked_and_reported() -> None:
    with psycopg.connect(_dsn(), row_factory=dict_row) as conn:
        conn.execute("BEGIN")
        try:
            fx = _Fixture(conn)
            rows = _authorship_rows(conn, fx.pub_id)
            internal_row = next(r for r in rows if r["author_name"] == fx.internal_name)
            assert internal_row["person_id"] == fx.internal_id
            assert internal_row["is_internal_at_ingest"] is True
            assert _internal_authors(conn, fx.pub_id) == fx.internal_name
        finally:
            conn.rollback()


def test_external_author_stays_linked_and_visible() -> None:
    """Classification must not cost us the authorship record itself."""
    with psycopg.connect(_dsn(), row_factory=dict_row) as conn:
        conn.execute("BEGIN")
        try:
            fx = _Fixture(conn)
            rows = _authorship_rows(conn, fx.pub_id)
            assert [r["author_name"] for r in rows] == [fx.internal_name, fx.external_name]
            external_row = next(r for r in rows if r["author_name"] == fx.external_name)
            assert external_row["person_id"] == fx.external_id, "the link must survive"
            assert external_row["author_position"] == 2, "source order must survive"
        finally:
            conn.rollback()


def test_matched_external_person_is_not_marked_internal() -> None:
    with psycopg.connect(_dsn(), row_factory=dict_row) as conn:
        conn.execute("BEGIN")
        try:
            fx = _Fixture(conn)
            rows = _authorship_rows(conn, fx.pub_id)
            external_row = next(r for r in rows if r["author_name"] == fx.external_name)
            assert external_row["is_internal_at_ingest"] is False
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    "SELECT is_internal_at_ingest FROM biblio.authorships "
                    "WHERE pub_id = %s AND person_id = %s",
                    (fx.pub_id, fx.external_id),
                )
                assert cur.fetchone()["is_internal_at_ingest"] is False
        finally:
            conn.rollback()


def test_external_author_is_absent_from_internal_authors() -> None:
    with psycopg.connect(_dsn(), row_factory=dict_row) as conn:
        conn.execute("BEGIN")
        try:
            fx = _Fixture(conn)
            internal_authors = _internal_authors(conn, fx.pub_id)
            assert internal_authors == fx.internal_name
            assert fx.external_name not in (internal_authors or "")
        finally:
            conn.rollback()


def test_rerunning_ingestion_is_stable() -> None:
    with psycopg.connect(_dsn(), row_factory=dict_row) as conn:
        conn.execute("BEGIN")
        try:
            fx = _Fixture(conn)
            before = _authorship_rows(conn, fx.pub_id)
            # Same payload again, as a rerun of the importer would send it.
            _add_author(conn, fx.pub_id, 1, fx.internal_name, fx.internal_id)
            _add_author(conn, fx.pub_id, 2, fx.external_name, fx.external_id)
            after = _authorship_rows(conn, fx.pub_id)
            assert after == before
            assert _internal_authors(conn, fx.pub_id) == fx.internal_name
        finally:
            conn.rollback()


def test_manual_override_does_not_promote_an_external_person() -> None:
    """A curator forcing a person records who they are, not that they are ours."""
    with psycopg.connect(_dsn(), row_factory=dict_row) as conn:
        conn.execute("BEGIN")
        try:
            fx = _Fixture(conn)
            # Force position 1 -- the internal author's row -- onto the external
            # person. The overlay must follow that person's classification.
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO biblio.authorship_manual_overrides "
                    "(pub_id, author_position, mode, person_id, reason) "
                    "VALUES (%s, 1, 'force_person', %s, 'classification regression')",
                    (fx.pub_id, fx.external_id),
                )
            rows = _authorship_rows(conn, fx.pub_id)
            forced = next(r for r in rows if r["author_position"] == 1)
            assert forced["person_id"] == fx.external_id, "the override must still apply"
            assert forced["is_internal_at_ingest"] is False
            # With the only internal row overridden away, nobody is internal.
            assert _internal_authors(conn, fx.pub_id) is None
        finally:
            conn.rollback()


def test_manual_override_onto_an_internal_person_still_counts() -> None:
    """The overlay follows person_kind in both directions, not just downwards."""
    with psycopg.connect(_dsn(), row_factory=dict_row) as conn:
        conn.execute("BEGIN")
        try:
            fx = _Fixture(conn)
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO biblio.authorship_manual_overrides "
                    "(pub_id, author_position, mode, person_id, reason) "
                    "VALUES (%s, 2, 'force_person', %s, 'classification regression')",
                    (fx.pub_id, fx.internal_id),
                )
            rows = _authorship_rows(conn, fx.pub_id)
            forced = next(r for r in rows if r["author_position"] == 2)
            assert forced["person_id"] == fx.internal_id
            assert forced["is_internal_at_ingest"] is True
        finally:
            conn.rollback()


def test_unmatched_rerun_classifies_the_stored_person() -> None:
    """The upsert's update at an author's position keeps the stored person.

    An importer that cannot match the author this time sends no person. The
    stored link stays, so the flag follows the stored person: it stays TRUE
    for the internal author, and a wrong TRUE on the external author is
    cleared.
    """
    def run(conn):
        fx = _Fixture(conn)
        conn.execute(
            "UPDATE biblio.authorships SET is_internal_at_ingest = TRUE "
            "WHERE pub_id = %s AND author_position = 2",
            (fx.pub_id,),
        )
        _add_author(conn, fx.pub_id, 1, fx.internal_name, None)
        _add_author(conn, fx.pub_id, 2, fx.external_name, None)
        assert _flags(conn, fx.pub_id) == {1: (fx.internal_id, True), 2: (fx.external_id, False)}
        assert _internal_authors(conn, fx.pub_id) == fx.internal_name

    _in_rollback(run)


def test_crossref_doi_merge_clears_a_wrong_true() -> None:
    def run(conn):
        fx = _Fixture(conn)
        winner = fx.pub_id
        cara_name = f"Cara Example {fx.slug}"
        cara_id = _person(conn, "internal", cara_name)
        # The winner's external author carries a wrong TRUE; position 3 is
        # stored without a person.
        conn.execute(
            "UPDATE biblio.authorships SET is_internal_at_ingest = TRUE "
            "WHERE pub_id = %s AND author_position = 2",
            (winner,),
        )
        _raw_author(conn, winner, 3, cara_name, None, False)
        loser = _publication(conn, f"10.5555/internal-class-loser-{fx.slug}", f"Loser {fx.slug}")
        _raw_author(conn, loser, 2, fx.external_name, fx.external_id, True)  # the winner keeps its person
        _raw_author(conn, loser, 3, cara_name, cara_id, False)               # links the winner's unlinked row
        _raw_author(conn, loser, 4, fx.internal_name, fx.internal_id, True)  # person already on the winner
        _raw_author(conn, loser, 5, "Unlinked Author", None, True)           # new position, no person

        crossref_backfill.merge_publications(conn, winner_pub_id=winner, loser_pub_id=loser, dry_run=False)

        assert _flags(conn, winner) == {
            1: (fx.internal_id, True),
            2: (fx.external_id, False),  # the stored wrong TRUE is cleared, not combined
            3: (cara_id, True),          # follows the person the row ends up with
            4: (None, False),            # the person is dropped, and with it the flag
            5: (None, False),
        }
        internal_authors = _internal_authors(conn, winner) or ""
        assert fx.internal_name in internal_authors and cara_name in internal_authors
        assert fx.external_name not in internal_authors

    _in_rollback(run)


def test_duplicate_merge_recomputes_flags() -> None:
    def run(conn):
        fx = _Fixture(conn)
        keep = _publication(conn, f"10.5555/internal-class-keep-{fx.slug}", f"Keep {fx.slug}")
        drop = _publication(conn, f"10.5555/internal-class-drop-{fx.slug}", f"Drop {fx.slug}")
        _raw_author(conn, drop, 1, fx.internal_name, fx.internal_id, False)
        _raw_author(conn, drop, 2, fx.external_name, fx.external_id, True)
        _raw_author(conn, drop, 3, "Unlinked Author", None, True)

        merge_publication_duplicates.merge_publications(conn, keep, drop, dry_run=False)

        assert _flags(conn, keep) == {
            1: (fx.internal_id, True),
            2: (fx.external_id, False),
            3: (None, False),
        }
        assert _internal_authors(conn, keep) == fx.internal_name

    _in_rollback(run)


def test_duplicate_merge_stops_when_the_kept_publication_lists_the_person() -> None:
    """Two rows of one DOI, written in different case, list the internal
    author at positions 1 and 3.

    Whichever row is kept, the other's row moves with its person and breaks
    the (pub_id, person_id) unique index, so the command stops and changes
    nothing. A dry run writes nothing and completes. The command runs as an
    operator runs it, in its own process and connection, so the fixture is
    committed and deleted afterwards.
    """
    dsn = _dsn()
    slug = uuid4().hex[:12]
    doi = f"10.5555/internal-class-listed-{slug}"
    dois = [doi, doi.upper()]
    ada_name, bert_name = f"Ada Example {slug}", f"Bert Example {slug}"
    person_ids: list[int] = []
    env = {key: value for key, value in os.environ.items() if key != "PEOPLE_DB_PASSWORD_FILE"}
    env.update(PEOPLE_DB_DSN=dsn, PEOPLE_PUBS_SKIP_DOTENV="1")

    def merge(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "people_pubs.sync.merge_publication_duplicates", "--doi", doi, *args],
            cwd=DB_DIR, env=env, capture_output=True, text=True, timeout=60)

    with psycopg.connect(dsn, row_factory=dict_row, autocommit=True) as conn:
        try:
            ada = _person(conn, "internal", ada_name)
            bert = _person(conn, "external", bert_name)
            person_ids = [ada, bert]
            first = _publication(conn, dois[0], f"Listed {slug}")
            second = _publication(conn, dois[1], f"Listed {slug}")
            _raw_author(conn, first, 1, ada_name, ada, True)
            _raw_author(conn, first, 2, bert_name, bert, False)
            _raw_author(conn, second, 3, ada_name, ada, True)

            def state() -> tuple:
                return (
                    conn.execute("SELECT * FROM biblio.publications WHERE pub_id = ANY(%s) ORDER BY pub_id",
                                 ([first, second],)).fetchall(),
                    conn.execute("SELECT * FROM biblio.authorships WHERE pub_id = ANY(%s) "
                                 "ORDER BY pub_id, author_position", ([first, second],)).fetchall(),
                )

            before = state()
            dry_run = merge("--dry-run")
            assert dry_run.returncode == 0, dry_run.stderr
            assert "merge_publication_duplicates summary:" in dry_run.stderr
            assert state() == before

            result = merge()
            assert result.returncode == 1, result.stderr
            assert 'duplicate key value violates unique constraint "authorships_pub_person_uniq"' in result.stderr
            assert "merge_publication_duplicates summary:" not in result.stderr
            assert state() == before
        finally:
            conn.execute("DELETE FROM biblio.publications WHERE doi = ANY(%s)", (dois,))
            if person_ids:
                conn.execute("DELETE FROM app.people WHERE person_id = ANY(%s)", (person_ids,))


@pytest.mark.parametrize("keep_kind, expected", [("internal", True), ("external", False)])
def test_merge_people_moved_rows_follow_the_kept_person(keep_kind: str, expected: bool) -> None:
    def run(conn):
        slug = uuid4().hex[:12]
        drop_kind = "external" if keep_kind == "internal" else "internal"
        keep_id = _person(conn, keep_kind, f"Ada Example {slug}")
        drop_id = _person(conn, drop_kind, f"Ada Example Duplicate {slug}")
        pub = _publication(conn, f"10.5555/internal-class-people-{slug}", f"Merge People {slug}")
        _raw_author(conn, pub, 1, f"Ada Example {slug}", drop_id, drop_kind == "internal")

        run_merge_people(conn, keep_id, drop_id, dry_run=False, keep_orcids=[])

        assert _flags(conn, pub) == {1: (keep_id, expected)}

    _in_rollback(run)


@pytest.mark.parametrize("keep_kind, expected", [("internal", True), ("external", False)])
def test_force_person_override_follows_the_kept_person_after_merge_people(keep_kind: str, expected: bool) -> None:
    """merge_people moves a curator's force_person override to the kept person.

    The curated overlay then reads the kept person's kind, whatever the
    dropped person's was.
    """
    def run(conn):
        fx = _Fixture(conn)
        drop_kind = "external" if keep_kind == "internal" else "internal"
        keep_id = _person(conn, keep_kind, f"Dora Example {fx.slug}")
        drop_id = _person(conn, drop_kind, f"Dora Example Duplicate {fx.slug}")
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO biblio.authorship_manual_overrides "
                "(pub_id, author_position, mode, person_id, reason) "
                "VALUES (%s, 2, 'force_person', %s, 'classification regression')",
                (fx.pub_id, drop_id),
            )
        forced = next(r for r in _authorship_rows(conn, fx.pub_id) if r["author_position"] == 2)
        assert (forced["person_id"], forced["is_internal_at_ingest"]) == (drop_id, drop_kind == "internal")

        run_merge_people(conn, keep_id, drop_id, dry_run=False, keep_orcids=[])

        forced = next(r for r in _authorship_rows(conn, fx.pub_id) if r["author_position"] == 2)
        assert (forced["person_id"], forced["is_internal_at_ingest"]) == (keep_id, expected)

    _in_rollback(run)


def test_relink_flag_follows_person_kind() -> None:
    """run_relink_authorships opens and commits its own connection."""
    dsn = _dsn()
    slug = uuid4().hex[:12]
    doi = f"10.5555/internal-class-relink-{slug}"
    names = {"internal": f"Ada Relink {slug}", "external": f"Bert Relink {slug}"}
    person_ids: list[int] = []
    with psycopg.connect(dsn, row_factory=dict_row, autocommit=True) as conn:
        try:
            ids = {kind: _person(conn, kind, name) for kind, name in names.items()}
            person_ids = list(ids.values())
            pub = _publication(conn, doi, f"Relink {slug}")
            for position, kind in enumerate(names, start=1):
                _raw_author(conn, pub, position, names[kind], None, kind == "external")

            stats = run_relink_authorships(
                dsn=dsn, only_pub_id=pub, max_n=10, overwrite=False, write_aliases=False, dry_run=False,
            )
            assert stats.updated == 2
            assert _flags(conn, pub) == {1: (ids["internal"], True), 2: (ids["external"], False)}
        finally:
            conn.execute("DELETE FROM biblio.publications WHERE doi = %s", (doi,))
            if person_ids:
                conn.execute("DELETE FROM app.people WHERE person_id = ANY(%s)", (person_ids,))


def test_repair_command_reports_then_fixes_and_then_finds_nothing(capsys) -> None:
    """The command opens and commits its own connection, as an operator runs it."""
    dsn = _dsn()
    slug = uuid4().hex[:12]
    doi = f"10.5555/internal-class-repair-{slug}"
    ada_name, bert_name = f"Ada Example {slug}", f"Bert Example {slug}"
    person_ids: list[int] = []
    with psycopg.connect(dsn, row_factory=dict_row, autocommit=True) as conn:
        try:
            before = repair_internal_flags.find_disagreements(conn)
            ada = _person(conn, "internal", ada_name)
            bert = _person(conn, "external", bert_name)
            person_ids = [ada, bert]
            pub = _publication(conn, doi, f"Repair {slug}")
            # Flags that disagree with their person: one row of each cause,
            # and one row that agrees.
            _raw_author(conn, pub, 1, ada_name, ada, False)
            _raw_author(conn, pub, 2, bert_name, bert, True)
            _raw_author(conn, pub, 3, "Unlinked Author", None, True)
            _raw_author(conn, pub, 4, f"Ada Example Second {slug}", None, False)
            wrong = {1: (ada, False), 2: (bert, True), 3: (None, True), 4: (None, False)}
            found = repair_internal_flags.find_disagreements(conn)
            assert (found.internal_flagged_external - before.internal_flagged_external,
                    found.external_flagged_internal - before.external_flagged_internal,
                    found.unlinked_flagged_internal - before.unlinked_flagged_internal) == (1, 1, 1)
            assert _internal_authors(conn, pub) == bert_name

            # The report changes nothing.
            capsys.readouterr()
            assert repair_internal_flags.main(["--dsn", dsn]) == 0
            out = capsys.readouterr().out
            assert "report only: nothing changed" in out
            assert ada_name not in out and bert_name not in out, "the report names nobody"
            assert _flags(conn, pub) == wrong

            # --apply fixes every row and refreshes the snapshots.
            assert repair_internal_flags.main(["--apply", "--dsn", dsn]) == 0
            out = capsys.readouterr().out
            assert f"fixed {found.rows} authorship row(s) and refreshed the serving snapshots" in out
            assert _flags(conn, pub) == {1: (ada, True), 2: (bert, False), 3: (None, False), 4: (None, False)}
            assert _internal_authors(conn, pub) == ada_name

            # A second run finds nothing.
            assert repair_internal_flags.main(["--apply", "--dsn", dsn]) == 0
            assert capsys.readouterr().out == (
                "internal flags: every authorship row agrees with its person; nothing to fix\n"
            )
            assert repair_internal_flags.find_disagreements(conn).rows == 0
        finally:
            conn.execute("DELETE FROM biblio.publications WHERE doi = %s", (doi,))
            if person_ids:
                conn.execute("DELETE FROM app.people WHERE person_id = ANY(%s)", (person_ids,))
