"""The serving snapshots of the read API v1 (schema change 0008) on a
disposable database.

A synthetic dataset -- invented people and publications, made canonical by
an attribution rule of its own -- is written in one transaction, the
snapshots are refreshed through biblio.refresh_serving_snapshots() in the
same transaction, and the transaction is rolled back afterwards. The dataset
holds:

- a publication with internal authors created out of name order, an
  external co-author, an unlinked authorship, two sources with their
  envelopes and the field provenance of its three fields;
- a duplicate group whose two members carry different internal authors;
- two internal people of the same name on one publication;
- a person flagged internal at ingest whom the roster marks external (a
  stale flag);
- source tokens in mixed case with spaces, a family suffix, a family
  without an envelope and the manual import's envelope, and a recorded
  title that is no longer the one served;
- a publication without a source.

The tests check every column of each snapshot on it; internal_authors
against publications_canon_web's string for every publication of the
dataset, with its two deliberate differences (people of the same name are
two entries; a stale flag is left out until the roster marks the person
internal); that external people never appear; source coverage against
people_pubs.sync.source_coverage_report, in process on the same data and as
the command on the committed database; that a refresh takes in a new
ingestion; that a write without field provenance leaves the changed field
unknown and the others known; what app_readonly may read and may not do;
that the function and DB/refresh_publications_canon_web.sql refresh all six
serving snapshots together; and that the schema upgrade created the four
with their data and statistics. test_application_roles_integration.py
checks the function's owner, grants, SECURITY DEFINER and search_path for
all six. DOIs use the 10.5555 test prefix; ORCID iDs are invented, outside
the ranges ORCID assigns.
"""
from __future__ import annotations

import csv
import io
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional
from uuid import uuid4

import psycopg
import pytest
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from people_pubs.db.publications import upsert_publication
from people_pubs.sync import source_coverage_report

pytestmark = pytest.mark.integration

REFRESH = "SELECT biblio.refresh_serving_snapshots()"
REFRESH_FILE = Path(__file__).resolve().parents[2] / "refresh_publications_canon_web.sql"
API_V1 = ("biblio.api_v1_publications", "biblio.api_v1_publication_people", "biblio.api_v1_people",
          "biblio.api_v1_coverage")
#: The serving snapshots that carry snapshot_refreshed_at.
STAMPED = ("biblio.publication_dedup_map_web", "biblio.publications_canon_web", "biblio.api_v1_publications",
           "biblio.api_v1_people")
PUBLICATION_COLUMNS = ["pub_id", "doi", "title", "year", "venue", "title_source", "year_source", "venue_source",
                       "internal_authors", "source_families", "sources", "snapshot_refreshed_at"]
PEOPLE_COLUMNS = ["person_id", "display_name", "orcid", "orcids", "snapshot_refreshed_at"]


def _dsn() -> str:
    dsn = os.getenv("PEOPLE_PUBS_INTEGRATION_DSN") or os.getenv("PEOPLE_DB_TEST_DSN")
    if not dsn:
        pytest.skip("set PEOPLE_PUBS_INTEGRATION_DSN to run disposable-DB integration tests")
    return dsn


def _orcid() -> str:
    """An invented ORCID iD, 0000-0000-..., a block ORCID does not assign."""
    digits = f"{uuid4().int % 10**8:08d}"
    return f"0000-0000-{digits[:4]}-{digits[4:]}"


def _envelope(fetched_at: str, version: str) -> Dict[str, str]:
    return {"fetched_at": fetched_at, "transform_version": version, "payload_sha256": "0" * 64}


class Dataset:
    """The synthetic dataset, written on conn inside its transaction."""

    def __init__(self, conn: psycopg.Connection) -> None:
        self.conn = conn
        self.slug = uuid4().hex[:12]
        self.marker = f"Synthetic Snapshot Institute {self.slug}"
        conn.execute("INSERT INTO app.institution_attribution_rules (rule_kind, pattern) VALUES ('affiliation', %s)",
                     (self.marker,))
        # Created out of name order, so that the order by name shows.
        self.zed = self.person("Zed")
        self.ada = self.person("Ada", orcids=[("2021-01-01", "0000-0000-0000-0002"), ("2020-01-01", None)])
        self.cleo = self.person("Cleo")
        self.bert = self.person("Bert", kind="external")
        self.twin_1 = self.person("Twin")
        self.twin_2 = self.person("Twin")
        self.stale = self.person("Stale", kind="external")

        self.main = self.publication(
            "main", year=2024, venue="Journal of Synthetic Metadata", source_of_truth="crossref+orcid",
            source_provenance={"crossref": _envelope("2026-01-02T03:04:05+00:00", "people_pubs/1.15.0"),
                               "orcid": _envelope("2025-12-01T00:00:00+00:00", "people_pubs/1.14.0"),
                               "crossref_backfill": _envelope("2026-06-01T00:00:00+00:00", "people_pubs/1.15.0")},
            field_provenance={"title": {"source": "crossref", "value": self.title("main")},
                              "year": {"source": "orcid", "value": 2024},
                              "venue": {"source": "crossref", "value": "Journal of Synthetic Metadata"}})
        self.author(self.main, self.zed)
        self.author(self.main, self.bert, internal=False)
        self.author(self.main, None)
        self.author(self.main, self.ada)

        # A duplicate group: the same title and year under two DOIs.
        self.duplicates = [
            self.publication("duplicate-a", title=self.title("duplicate"), year=2023, source_of_truth="crossref"),
            self.publication("duplicate-b", title=self.title("duplicate"), year=2023, source_of_truth="orcid"),
        ]
        self.author(self.duplicates[0], self.cleo)
        self.author(self.duplicates[1], self.ada)

        self.twins = self.publication("twins", year=2022, source_of_truth="crossref")
        self.author(self.twins, self.twin_1)
        self.author(self.twins, self.twin_2)

        self.stale_pub = self.publication("stale", year=2021, source_of_truth="orcid")
        self.author(self.stale_pub, self.stale)  # flagged internal at ingest, external in the roster

        self.tokens = self.publication(
            "tokens", doi=None, year=None, source_of_truth=" Crossref + manual+ +datacite-fixture",
            source_provenance={"crossref": _envelope("2026-03-01T00:00:00+00:00", "people_pubs/1.15.0"),
                               "manual": _envelope("2026-01-01T00:00:00+00:00", "people_pubs/1.13.0"),
                               "manual_csv": _envelope("2026-02-01T00:00:00+00:00", "people_pubs/1.14.0")},
            field_provenance={"title": {"source": "manual", "value": "A title no longer served"}})

        self.unsourced = self.publication("unsourced", year=2020, source_of_truth="")

        conn.execute("SELECT biblio.recompute_institution_attribution()")
        self.refresh()
        self.canonical = {row["pub_id"]: row["canonical_pub_id"] for row in conn.execute(
            "SELECT pub_id, canonical_pub_id FROM biblio.publication_dedup_map_web WHERE pub_id = ANY(%s)",
            (self.pub_ids,)).fetchall()}

    def title(self, n: str) -> str:
        return f"Snapshot {n} {self.slug}"

    def person(self, first: str, *, kind: str = "internal", orcids: Optional[List[tuple]] = None) -> int:
        person_id = int(self.conn.execute(
            "INSERT INTO app.people (display_name, person_kind) VALUES (%s, %s) RETURNING person_id",
            (f"{first} Snapshot {self.slug}", kind)).fetchone()["person_id"])
        for created_at, orcid in orcids or []:
            self.conn.execute("INSERT INTO app.identities_orcid (person_id, orcid, created_at) VALUES (%s, %s, %s)",
                              (person_id, orcid or _orcid(), created_at))
        return person_id

    @property
    def pub_ids(self) -> List[int]:
        return [self.main, *self.duplicates, self.twins, self.stale_pub, self.tokens, self.unsourced]

    def publication(self, n: str, *, doi: Optional[bool] = True, title: Optional[str] = None,
                    year: Optional[int], venue: Optional[str] = None, source_of_truth: str,
                    source_provenance: Optional[dict] = None, field_provenance: Optional[dict] = None) -> int:
        return int(self.conn.execute(
            """
            INSERT INTO biblio.publications
              (doi, title, year, venue, source_of_truth, raw_json, source_provenance, field_provenance, is_preprint)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, FALSE) RETURNING pub_id
            """,
            (f"10.5555/snapshots-{self.slug}-{n}" if doi else None, title or self.title(n), year, venue,
             source_of_truth, Jsonb({"crossref": {"affiliation": self.marker}}),
             Jsonb(source_provenance) if source_provenance is not None else None,
             Jsonb(field_provenance) if field_provenance is not None else None),
        ).fetchone()["pub_id"])

    def author(self, pub_id: int, person_id: Optional[int], *, internal: bool = True) -> None:
        position = int(self.conn.execute(
            "SELECT count(*) + 1 AS n FROM biblio.authorships WHERE pub_id = %s", (pub_id,)).fetchone()["n"])
        self.conn.execute(
            "INSERT INTO biblio.authorships (pub_id, person_id, author_position, author_name, is_internal_at_ingest) "
            "VALUES (%s, %s, %s, 'Synthetic Author', %s)", (pub_id, person_id, position, internal))

    def refresh(self) -> None:
        self.conn.execute(REFRESH)

    def name(self, person_id: int) -> str:
        return self.conn.execute("SELECT display_name::text AS n FROM app.people WHERE person_id = %s",
                                 (person_id,)).fetchone()["n"]

    def entry(self, person_id: int) -> Dict[str, Any]:
        return {"person_id": person_id, "display_name": self.name(person_id)}

    def row(self, pub_id: int) -> Optional[Dict[str, Any]]:
        return self.conn.execute("SELECT * FROM biblio.api_v1_publications WHERE pub_id = %s", (pub_id,)).fetchone()

    def served(self) -> Dict[int, Dict[str, Any]]:
        """The rows of the dataset's canonical publications."""
        return {row["pub_id"]: row for row in self.conn.execute(
            "SELECT * FROM biblio.api_v1_publications WHERE pub_id = ANY(%s)", (self.pub_ids,)).fetchall()}

    def canon_web(self) -> Dict[int, Dict[str, Any]]:
        return {row["pub_id"]: row for row in self.conn.execute(
            "SELECT * FROM biblio.publications_canon_web WHERE pub_id = ANY(%s)", (self.pub_ids,)).fetchall()}


@contextmanager
def _dataset() -> Iterator[Dataset]:
    with psycopg.connect(_dsn(), row_factory=dict_row) as conn:
        try:
            yield Dataset(conn)
        finally:
            conn.rollback()


def _v0_names(authors: List[Dict[str, Any]]) -> Optional[str]:
    """internal_authors as publications_canon_web's string names them."""
    return ", ".join(dict.fromkeys(author["display_name"] for author in authors)) or None


def test_the_publications_snapshot_holds_each_column_as_defined() -> None:
    with _dataset() as d:
        served, canon = d.served(), d.canon_web()
        group = d.canonical[d.duplicates[0]]
        assert d.canonical[d.duplicates[1]] == group, "the two members form one duplicate group"
        assert set(served) == set(canon) == {d.main, group, d.twins, d.stale_pub, d.tokens, d.unsourced}
        stamp = canon[d.main]["snapshot_refreshed_at"]
        for pub_id, row in served.items():
            assert list(row) == PUBLICATION_COLUMNS
            assert {k: row[k] for k in ("doi", "title", "year", "venue")} == \
                   {k: canon[pub_id][k] for k in ("doi", "title", "year", "venue")}
            assert row["snapshot_refreshed_at"] == stamp
        assert served[d.main] == {
            "pub_id": d.main, "doi": f"10.5555/snapshots-{d.slug}-main", "title": d.title("main"), "year": 2024,
            "venue": "Journal of Synthetic Metadata",
            "title_source": "crossref", "year_source": "orcid", "venue_source": "crossref",
            "internal_authors": [d.entry(d.ada), d.entry(d.zed)],
            "source_families": ["crossref", "orcid"],
            "sources": [
                {"source": "crossref", "fetched_at": "2026-01-02T03:04:05+00:00",
                 "transform_version": "people_pubs/1.15.0"},
                {"source": "orcid", "fetched_at": "2025-12-01T00:00:00+00:00",
                 "transform_version": "people_pubs/1.14.0"},
            ],
            "snapshot_refreshed_at": stamp,
        }
        # Families from the tokens, as the coverage report derives them; the
        # manual import's envelope counts for manual, the later one wins; a
        # family without an envelope has neither time nor version; a recorded
        # title that no longer matches is unknown.
        tokens = served[d.tokens]
        assert (tokens["doi"], tokens["year"], tokens["venue"]) == (None, None, None)
        assert (tokens["title_source"], tokens["year_source"], tokens["venue_source"]) == (None, None, None)
        assert tokens["source_families"] == ["crossref", "datacite", "manual"]
        assert tokens["sources"] == [
            {"source": "crossref", "fetched_at": "2026-03-01T00:00:00+00:00",
             "transform_version": "people_pubs/1.15.0"},
            {"source": "datacite", "fetched_at": None, "transform_version": None},
            {"source": "manual", "fetched_at": "2026-02-01T00:00:00+00:00",
             "transform_version": "people_pubs/1.14.0"},
        ]
        unsourced = served[d.unsourced]
        assert (unsourced["source_families"], unsourced["sources"], unsourced["internal_authors"]) == ([], [], [])
        # Nothing recorded: every source unknown.
        assert [served[group][f"{f}_source"] for f in ("title", "year", "venue")] == [None, None, None]


def test_the_people_and_publication_people_snapshots_hold_internal_people_only() -> None:
    with _dataset() as d:
        people = {row["person_id"]: row for row in d.conn.execute(
            "SELECT * FROM biblio.api_v1_people WHERE display_name LIKE %s", (f"% Snapshot {d.slug}",)).fetchall()}
        stamp = d.canon_web()[d.main]["snapshot_refreshed_at"]
        assert set(people) == {d.zed, d.ada, d.cleo, d.twin_1, d.twin_2}
        assert all(list(row) == PEOPLE_COLUMNS and row["snapshot_refreshed_at"] == stamp for row in people.values())
        [second] = [row["orcid"] for row in d.conn.execute(
            "SELECT orcid FROM app.identities_orcid WHERE person_id = %s AND orcid <> '0000-0000-0000-0002'",
            (d.ada,)).fetchall()]
        # The iD recorded first, though it sorts after the other; every iD, sorted.
        assert (people[d.ada]["orcid"], people[d.ada]["orcids"]) == (second, sorted(["0000-0000-0000-0002", second]))
        assert (people[d.cleo]["orcid"], people[d.cleo]["orcids"]) == (None, [])
        assert people[d.twin_1]["display_name"] == people[d.twin_2]["display_name"] == d.name(d.twin_1)

        links = {(row["pub_id"], row["person_id"]) for row in d.conn.execute(
            "SELECT pub_id, person_id FROM biblio.api_v1_publication_people WHERE pub_id = ANY(%s)",
            (d.pub_ids,)).fetchall()}
        expected = {(pub_id, author["person_id"]) for pub_id, row in d.served().items()
                    for author in row["internal_authors"]}
        assert links == expected
        group = d.canonical[d.duplicates[0]]
        assert links == {(d.main, d.ada), (d.main, d.zed), (group, d.ada), (group, d.cleo),
                         (d.twins, d.twin_1), (d.twins, d.twin_2)}


def test_internal_authors_name_the_people_of_the_canon_string_in_its_order() -> None:
    with _dataset() as d:
        served, canon = d.served(), d.canon_web()
        group = d.canonical[d.duplicates[0]]
        # Every internal author of the duplicate group, from either member.
        assert served[group]["internal_authors"] == [d.entry(d.ada), d.entry(d.cleo)]
        # Two people of the same name: two entries, by id; the string names them once.
        assert served[d.twins]["internal_authors"] == [d.entry(d.twin_1), d.entry(d.twin_2)]
        assert canon[d.twins]["internal_authors"] == d.name(d.twin_1)
        for pub_id, row in served.items():
            if pub_id == d.stale_pub:
                continue
            assert _v0_names(row["internal_authors"]) == canon[pub_id]["internal_authors"], pub_id
        # The stale flag: the string names the person, the snapshot does not.
        assert canon[d.stale_pub]["internal_authors"] == d.name(d.stale)
        assert served[d.stale_pub]["internal_authors"] == []


def test_a_stale_flag_is_left_out_until_the_roster_marks_the_person_internal() -> None:
    with _dataset() as d:
        assert d.row(d.stale_pub)["internal_authors"] == []
        assert d.conn.execute("SELECT count(*) AS n FROM biblio.api_v1_people WHERE person_id = %s",
                              (d.stale,)).fetchone()["n"] == 0
        d.conn.execute("UPDATE app.people SET person_kind = 'internal' WHERE person_id = %s", (d.stale,))
        d.refresh()
        assert d.row(d.stale_pub)["internal_authors"] == [d.entry(d.stale)]
        assert _v0_names(d.row(d.stale_pub)["internal_authors"]) == d.canon_web()[d.stale_pub]["internal_authors"]
        assert d.conn.execute("SELECT count(*) AS n FROM biblio.api_v1_people WHERE person_id = %s",
                              (d.stale,)).fetchone()["n"] == 1


def test_external_people_never_appear() -> None:
    with _dataset() as d:
        listed = d.conn.execute(
            """
            SELECT p.person_kind::text AS kind FROM biblio.api_v1_people v JOIN app.people p USING (person_id)
            UNION ALL
            SELECT p.person_kind::text FROM biblio.api_v1_publication_people v JOIN app.people p USING (person_id)
            UNION ALL
            SELECT p.person_kind::text
            FROM biblio.api_v1_publications v
            CROSS JOIN LATERAL jsonb_array_elements(v.internal_authors) a
            JOIN app.people p ON p.person_id = (a.value ->> 'person_id')::bigint
            """).fetchall()
        assert listed and {row["kind"] for row in listed} == {"internal"}
        for person_id in (d.bert, d.stale):
            assert d.conn.execute(
                "SELECT count(*) AS n FROM biblio.api_v1_publication_people WHERE person_id = %s",
                (person_id,)).fetchone()["n"] == 0


def _snapshot_coverage(conn: psycopg.Connection) -> Dict[str, int]:
    return {row["metric"]: row["value"] for row in conn.execute(
        "SELECT metric, value FROM biblio.api_v1_coverage").fetchall()}


def test_coverage_equals_the_source_coverage_report_on_the_same_data() -> None:
    with _dataset() as d:
        rows = d.conn.execute(source_coverage_report._COVERAGE_SQL).fetchall()
        report = source_coverage_report.summarize_coverage(source_coverage_report.build_coverage_rows(rows))
        snapshot = _snapshot_coverage(d.conn)
        assert len(snapshot) == len(report) and snapshot == dict(report)
        # The dataset's families, breadths and its publication without a source are among them.
        for metric in ("publications_with_family=datacite", "publications_with_family=manual",
                       "publications_with_n_families=0", "publications_with_n_families=3"):
            assert snapshot[metric] >= 1, metric
        assert snapshot["total_canonical_publications"] == d.conn.execute(
            "SELECT count(*) AS n FROM biblio.publications_canon_web").fetchone()["n"]


def test_coverage_equals_the_report_command_on_the_committed_database(capsys) -> None:
    with psycopg.connect(_dsn(), row_factory=dict_row, autocommit=True) as conn:
        conn.execute(REFRESH)
        snapshot = _snapshot_coverage(conn)
    capsys.readouterr()
    source_coverage_report.main(["--summary", "--dsn", _dsn()])
    printed = list(csv.reader(io.StringIO(capsys.readouterr().out)))
    assert printed[0] == ["metric", "value"]
    assert {metric: int(value) for metric, value in printed[1:]} == snapshot
    assert len(printed) - 1 == len(snapshot)


def test_a_refresh_takes_in_a_new_ingestion() -> None:
    with _dataset() as d:
        doi = f"10.5555/snapshots-{d.slug}-ingested"
        pub_id = upsert_publication(d.conn, {
            "doi": doi, "title": d.title("ingested"), "year": 2025, "venue": "Synthetic Letters",
            "raw_crossref_json": {"DOI": doi, "affiliation": d.marker}, "field_source": "crossref",
        })
        d.conn.execute("INSERT INTO biblio.authorships (pub_id, person_id, author_position, author_name, "
                       "is_internal_at_ingest) VALUES (%s, %s, 1, 'Synthetic Author', TRUE)", (pub_id, d.cleo))
        assert d.row(pub_id) is None, "not served before a refresh"
        d.refresh()
        row = d.row(pub_id)
        assert row is not None and row["doi"] == doi
        assert (row["title_source"], row["year_source"], row["venue_source"]) == ("crossref", "crossref", "crossref")
        assert row["internal_authors"] == [d.entry(d.cleo)]
        assert [s["source"] for s in row["sources"]] == ["crossref"]
        assert row["sources"][0]["transform_version"].startswith("people_pubs/")
        assert d.conn.execute("SELECT count(*) AS n FROM biblio.api_v1_publication_people WHERE pub_id = %s",
                              (pub_id,)).fetchone()["n"] == 1


def test_a_write_without_provenance_leaves_the_changed_field_unknown_and_the_others_known() -> None:
    with _dataset() as d:
        d.conn.execute("UPDATE biblio.publications SET title = 'Changed without provenance' WHERE pub_id = %s",
                       (d.main,))
        d.refresh()
        row = d.row(d.main)
        assert row["title"] == "Changed without provenance"
        assert (row["title_source"], row["year_source"], row["venue_source"]) == (None, "orcid", "crossref")
        # The value written back: its recorded source holds again.
        d.conn.execute("UPDATE biblio.publications SET title = %s WHERE pub_id = %s", (d.title("main"), d.main))
        d.refresh()
        assert d.row(d.main)["title_source"] == "crossref"


def test_app_readonly_reads_the_snapshots_and_may_neither_refresh_nor_write_them() -> None:
    with _dataset() as d:
        conn = d.conn
        conn.execute("SET LOCAL ROLE app_readonly")
        try:
            for snapshot in API_V1:
                conn.execute(f"SELECT * FROM {snapshot} LIMIT 1").fetchall()
            assert d.row(d.main)["internal_authors"] == [d.entry(d.ada), d.entry(d.zed)]
            for statement in (
                REFRESH,
                *(f"REFRESH MATERIALIZED VIEW CONCURRENTLY {snapshot}" for snapshot in API_V1),
                *(f"REFRESH MATERIALIZED VIEW {snapshot}" for snapshot in API_V1),
                *(f"DELETE FROM {snapshot}" for snapshot in API_V1),
                "INSERT INTO biblio.api_v1_coverage (metric, value) VALUES ('probe', 1)",
                "UPDATE biblio.api_v1_people SET display_name = 'probe'",
                "DROP MATERIALIZED VIEW biblio.api_v1_coverage",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    with conn.transaction():
                        conn.execute(statement)
        finally:
            conn.execute("RESET ROLE")


def test_the_function_refreshes_all_six_together() -> None:
    with _dataset() as d:
        before = d.canon_web()[d.main]["snapshot_refreshed_at"]
        d.conn.execute("SELECT pg_sleep(0.01)")
        doi = f"10.5555/snapshots-{d.slug}-together"
        pub_id = upsert_publication(d.conn, {"doi": doi, "title": d.title("together"), "year": 2019,
                                             "raw_crossref_json": {"DOI": doi, "affiliation": d.marker},
                                             "field_source": "crossref"})
        d.conn.execute("INSERT INTO biblio.authorships (pub_id, person_id, author_position, author_name, "
                       "is_internal_at_ingest) VALUES (%s, %s, 1, 'Synthetic Author', TRUE)", (pub_id, d.zed))
        d.conn.execute("UPDATE app.people SET display_name = %s WHERE person_id = %s",
                       (f"Zed Renamed Snapshot {d.slug}", d.zed))
        total = _snapshot_coverage(d.conn)["total_canonical_publications"]
        d.refresh()
        stamps = d.conn.execute(" UNION ".join(
            f"SELECT DISTINCT snapshot_refreshed_at AS t FROM {snapshot}" for snapshot in STAMPED)).fetchall()
        assert len(stamps) == 1 and stamps[0]["t"] > before, "one refresh time, in every row of the four"
        for snapshot in ("biblio.publication_dedup_map_web", "biblio.publications_canon_web",
                         "biblio.api_v1_publications"):
            assert d.conn.execute(f"SELECT count(*) AS n FROM {snapshot} WHERE pub_id = %s",
                                  (pub_id,)).fetchone()["n"] == 1, snapshot
        assert d.conn.execute("SELECT count(*) AS n FROM biblio.api_v1_publication_people "
                              "WHERE pub_id = %s AND person_id = %s", (pub_id, d.zed)).fetchone()["n"] == 1
        assert d.conn.execute("SELECT display_name FROM biblio.api_v1_people WHERE person_id = %s",
                              (d.zed,)).fetchone()["display_name"] == f"Zed Renamed Snapshot {d.slug}"
        assert _snapshot_coverage(d.conn)["total_canonical_publications"] == total + 1


def _psql_file(path: Path) -> subprocess.CompletedProcess:
    # The DSN stays off the command line; -X ignores personal psql settings.
    env = os.environ.copy()
    settings = psycopg.conninfo.conninfo_to_dict(_dsn())
    for key in ("dbname", "host", "hostaddr", "port", "user", "password", "sslmode"):
        if key in settings:
            env["PGDATABASE" if key == "dbname" else "PG" + key.upper()] = settings[key]
    return subprocess.run(["psql", "-X", "-q", "-f", str(path)], env=env, capture_output=True, text=True,
                          timeout=60)


def test_the_refresh_file_refreshes_all_six_together() -> None:
    slug = uuid4().hex[:12]
    marker = f"Synthetic Refresh File Institute {slug}"
    doi = f"10.5555/snapshots-file-{slug}"
    with psycopg.connect(_dsn(), row_factory=dict_row, autocommit=True) as conn:
        try:
            conn.execute("INSERT INTO app.institution_attribution_rules (rule_kind, pattern) "
                         "VALUES ('affiliation', %s)", (marker,))
            person_id = conn.execute("INSERT INTO app.people (display_name, person_kind) VALUES (%s, 'internal') "
                                     "RETURNING person_id", (f"File Snapshot {slug}",)).fetchone()["person_id"]
            pub_id = upsert_publication(conn, {"doi": doi, "title": f"Snapshot file {slug}", "year": 2024,
                                               "raw_crossref_json": {"DOI": doi, "affiliation": marker},
                                               "field_source": "crossref"})
            conn.execute("INSERT INTO biblio.authorships (pub_id, person_id, author_position, author_name, "
                         "is_internal_at_ingest) VALUES (%s, %s, 1, 'Synthetic Author', TRUE)", (pub_id, person_id))
            conn.execute("SELECT biblio.recompute_institution_attribution()")
            assert conn.execute("SELECT count(*) AS n FROM biblio.api_v1_publications WHERE pub_id = %s",
                                (pub_id,)).fetchone()["n"] == 0

            result = _psql_file(REFRESH_FILE)
            assert result.returncode == 0, result.stderr

            stamps = conn.execute(" UNION ".join(
                f"SELECT DISTINCT snapshot_refreshed_at AS t FROM {snapshot}" for snapshot in STAMPED)).fetchall()
            assert len(stamps) == 1, "the six change in one transaction"
            row = conn.execute("SELECT * FROM biblio.api_v1_publications WHERE pub_id = %s", (pub_id,)).fetchone()
            assert row["internal_authors"] == [{"person_id": person_id, "display_name": f"File Snapshot {slug}"}]
            assert row["title_source"] == "crossref"
            assert conn.execute("SELECT count(*) AS n FROM biblio.api_v1_publication_people WHERE pub_id = %s",
                                (pub_id,)).fetchone()["n"] == 1
            assert conn.execute("SELECT count(*) AS n FROM biblio.api_v1_people WHERE person_id = %s",
                                (person_id,)).fetchone()["n"] == 1
            assert _snapshot_coverage(conn)["total_canonical_publications"] == conn.execute(
                "SELECT count(*) AS n FROM biblio.publications_canon_web").fetchone()["n"]
        finally:
            conn.execute("DELETE FROM biblio.publications WHERE doi = %s", (doi,))
            conn.execute("DELETE FROM app.people WHERE display_name = %s", (f"File Snapshot {slug}",))
            conn.execute("DELETE FROM app.institution_attribution_rules WHERE pattern = %s", (marker,))
            conn.execute(REFRESH)


def test_the_schema_upgrade_created_the_four_with_their_data_and_statistics() -> None:
    with psycopg.connect(_dsn(), row_factory=dict_row, autocommit=True) as conn:
        rows = conn.execute(
            """
            SELECT format('%I.%I', s.schemaname, s.relname) AS name, c.relispopulated AS populated,
                   s.last_analyze IS NOT NULL AS analysed
            FROM pg_stat_all_tables s JOIN pg_class c ON c.oid = s.relid
            WHERE s.schemaname = 'biblio' AND s.relname LIKE 'api\\_v1\\_%'
            ORDER BY 1
            """).fetchall()
        recorded = conn.execute(
            "SELECT name FROM pubdex.schema_changes WHERE number = 8").fetchone()["name"]
    assert recorded == "0008_api_v1_snapshots"
    assert [row["name"] for row in rows] == sorted(API_V1)
    assert all(row["populated"] and row["analysed"] for row in rows), rows
