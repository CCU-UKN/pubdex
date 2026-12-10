"""Classifying publications whose Crossref payload came from another work.

A payload whose DOI differs from the publication's own came from a title
search, or from a DOI alias that Crossref resolved to its primary DOI. Whether
the adopted payload is right is judged against a title from a provider keyed
by the record's own identity. The report is the default; --repair rehearses
(it runs the repair and rolls it back), and only --repair --apply writes.

Offline: the database is a stand-in that records statements. The repair's SQL
runs against PostgreSQL in
tests/integration/test_repair_title_matched_integration.py. All titles and
DOIs are invented.
"""
from __future__ import annotations

import logging
from contextlib import contextmanager

import pytest

from people_pubs.sync import repair_title_matched_backfill as repair
from people_pubs.sync.repair_title_matched_backfill import (
    classify,
    independent_source,
    independent_title,
    parse_args,
    parse_pub_ids,
)


def row(**kw):
    base = dict(pub_id=1, doi="10.5555/own", title="t", year=2020, venue=None,
                source_of_truth="crossref+orcid", adopted_doi="10.5555/other",
                adopted_title="", orcid_title=None, openalex_title=None, in_canon=False)
    base.update(kw)
    return base


def test_orcid_title_is_preferred_over_openalex():
    """ORCID is higher in the trust order than OpenAlex."""
    assert independent_title(row(orcid_title="A", openalex_title="B")) == "A"
    assert independent_title(row(openalex_title="B")) == "B"
    assert independent_title(row()) is None


def test_the_independent_titles_provider_is_its_source():
    assert independent_source(row(orcid_title="A", openalex_title="B")) == "orcid"
    assert independent_source(row(openalex_title="B")) == "openalex"
    assert independent_source(row(orcid_title="  ", openalex_title="B")) == "openalex"
    assert independent_source(row()) is None


def test_agreeing_title_is_left_alone():
    r = classify(row(adopted_title="This Is What Crowded Nest Looks Like: Visual Cues",
                     openalex_title="This is what a crowded nest looks like: Visual cues"))
    assert r["verdict"] == "likely_correct"


def test_a_different_work_is_flagged():
    r = classify(row(adopted_title="The swarm is a single learning agent",
                     openalex_title="Design of synthetic flocking controllers"))
    assert r["verdict"] == "likely_wrong"
    assert r["similarity"] < 0.70


def test_partial_agreement_asks_for_a_person():
    """The band that must not be decided automatically in either direction."""
    r = classify(row(adopted_title="Nest choice in three Desert-Steppe voles",
                     openalex_title="Nest choice in Tundra-Steppe voles"))
    assert r["verdict"] == "suspect"
    assert 0.70 <= r["similarity"] < 0.90


def test_no_independent_title_is_never_judged():
    """Nothing to check against is not evidence of being wrong."""
    r = classify(row(adopted_title="Anything"))
    assert r["verdict"] == "no_independent_title"
    assert r["similarity"] is None


def test_reporting_is_the_default_and_writing_needs_two_flags():
    """--repair rehearses; only --apply writes."""
    a = parse_args([])
    assert a.repair is False and a.apply is False and a.threshold == 0.90
    assert parse_args(["--repair"]).apply is False
    assert parse_args(["--repair", "--apply"]).apply is True


# --------------------------------------------------------------------------- #
# --only-pub-id: what a person's reading of the middle band comes back as
# --------------------------------------------------------------------------- #
def test_pub_ids_parse_from_a_list():
    assert parse_pub_ids("1,2,3") == {1, 2, 3}
    assert parse_pub_ids("1, 2 3") == {1, 2, 3}
    assert parse_pub_ids("42") == {42}


def test_pub_ids_parse_from_a_csv_with_a_header(tmp_path):
    """The audit CSV itself can be filtered down and handed straight back."""
    p = tmp_path / "approved.csv"
    p.write_text("verdict,similarity,pub_id\nsuspect,0.71,11\nsuspect,0.80,12\n", encoding="utf-8")
    assert parse_pub_ids(str(p)) == {11, 12}


def test_pub_ids_parse_from_a_bare_list_file(tmp_path):
    p = tmp_path / "ids.txt"
    p.write_text("11\n12\n\n13\n", encoding="utf-8")
    assert parse_pub_ids(str(p)) == {11, 12, 13}


def test_selection_defaults_to_everything():
    assert parse_args([]).only_pub_id is None


# --------------------------------------------------------------------------- #
# The command against a stand-in database
# --------------------------------------------------------------------------- #
class _Cursor:
    def __init__(self, conn):
        self.conn = conn
        self._rows = []

    def execute(self, sql, params=None):
        self.conn.statements.append((sql, params))
        if sql == repair.AFFECTED_SQL:
            self._rows = [dict(r) for r in self.conn.affected]
        elif "current_database()" in sql:
            self._rows = [{"db": "standin"}]

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Conn:
    def __init__(self, affected):
        self.affected = affected
        self.statements: list = []
        self.events: list = []

    def cursor(self, *a, **kw):
        return _Cursor(self)

    def commit(self):
        self.events.append("commit")

    def rollback(self):
        self.events.append("rollback")

    def repaired(self):
        return [params["pub_id"] for sql, params in self.statements if sql == repair.REPAIR_SQL]


AFFECTED = [
    row(pub_id=1, adopted_title="The swarm is a single learning agent",
        orcid_title="Design of synthetic flocking controllers"),
    row(pub_id=2, adopted_title="Nest choice in three Desert-Steppe voles",
        openalex_title="Nest choice in Tundra-Steppe voles"),
    row(pub_id=3, adopted_title="This Is What Crowded Nest Looks Like: Visual Cues",
        openalex_title="This is what a crowded nest looks like: Visual cues", in_canon=True),
    row(pub_id=4, adopted_title="Anything at all"),
]


def _main(monkeypatch, caplog, conn, argv):
    @contextmanager
    def fake_db_conn(_dsn=None):
        yield conn

    monkeypatch.setattr(repair, "db_conn", fake_db_conn)
    caplog.set_level(logging.INFO, logger=repair.LOGGER.name)
    repair.main(argv)
    return caplog.text


@pytest.mark.parametrize("argv", [[], ["--apply"]])
def test_the_report_runs_no_repair(monkeypatch, caplog, argv):
    """--apply without --repair is a report too."""
    conn = _Conn(AFFECTED)
    text = _main(monkeypatch, caplog, conn, argv)
    assert conn.repaired() == [] and conn.events == []
    assert "4 affected publication(s)" in text and "report only" in text


def test_the_rehearsal_runs_the_repair_then_rolls_it_back(monkeypatch, caplog):
    """A rehearsal that runs nothing cannot fail where the repair would; this
    one runs every statement --apply runs, and rolls them back."""
    conn = _Conn(AFFECTED)
    text = _main(monkeypatch, caplog, conn, ["--repair"])
    assert conn.repaired() == [1, 2], "below 0.90 with an independent title"
    assert conn.events == ["rollback"]
    assert "[rehearsal] pub_id=1" in text
    assert "rehearsal only; nothing written" in text


def test_apply_commits_the_same_statements_and_names_the_refresh(monkeypatch, caplog):
    conn = _Conn(AFFECTED)
    text = _main(monkeypatch, caplog, conn, ["--repair", "--apply"])
    assert conn.repaired() == [1, 2]
    restored = [params["title"] for sql, params in conn.statements if sql == repair.REPAIR_SQL]
    assert restored == ["Design of synthetic flocking controllers", "Nest choice in Tundra-Steppe voles"]
    assert conn.events == ["commit"]
    assert repair.REFRESH_COMMAND in text


def test_selection_does_not_bypass_the_threshold(monkeypatch, caplog):
    """A mistyped id must not repair a row the threshold protects.

    --only-pub-id narrows what is considered; it never widens what is written.
    """
    conn = _Conn([
        row(pub_id=11, adopted_title="A shared title", openalex_title="A shared title"),
        row(pub_id=12, adopted_title="Something else entirely", openalex_title="A shared title"),
        row(pub_id=13, adopted_title="Not selected", openalex_title="A shared title"),
    ])
    text = _main(monkeypatch, caplog, conn, ["--repair", "--apply", "--only-pub-id", "11,12,99", "--threshold", "0.90"])
    assert conn.repaired() == [12]
    assert "1 requested pub_id(s) are not affected" in text and "99" in text


def test_the_audit_csv_lists_every_row_lowest_score_first(monkeypatch, caplog, tmp_path):
    conn = _Conn(AFFECTED)
    path = tmp_path / "audit.csv"
    _main(monkeypatch, caplog, conn, ["--out", str(path)])
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "verdict,similarity,pub_id,doi,adopted_doi,in_canon,adopted_title,independent_title"
    assert [line.split(",")[0] for line in lines[1:]] == [
        "likely_wrong", "suspect", "likely_correct", "no_independent_title",
    ]


def test_the_repair_drops_the_payload_and_the_crossref_token_only():
    sql = repair.REPAIR_SQL
    assert "raw_json = raw_json - 'crossref'," in sql
    assert "array_remove(string_to_array(source_of_truth, '+'), 'crossref')" in sql
    assert "source_provenance" not in sql and "crossref_backfill" not in sql
    assert "doi" not in sql.lower(), "the DOI is never touched"
    # The restored title's provenance is merged over the stored entries;
    # year and venue are not written, so theirs stay.
    assert "ELSE COALESCE(field_provenance, '{}'::jsonb) || %(field_provenance)s::jsonb" in sql
    assert "year" not in sql and "venue" not in sql


def test_the_repair_records_the_provider_of_the_restored_title(monkeypatch, caplog):
    conn = _Conn(AFFECTED)
    _main(monkeypatch, caplog, conn, ["--repair", "--apply"])
    recorded = [params["field_provenance"].obj for sql, params in conn.statements if sql == repair.REPAIR_SQL]
    assert recorded == [
        {"title": {"source": "orcid", "value": "Design of synthetic flocking controllers"}},
        {"title": {"source": "openalex", "value": "Nest choice in Tundra-Steppe voles"}},
    ]
