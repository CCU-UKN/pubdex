"""The tracking policy of a Membership in the roster import, offline.

A Membership is one employment of app.employments; its tracking policy,
always or when_mentioned, comes from the roster column
employment_tracking_policy or the option --employment-tracking-policy. These
tests pin, without a database: the spellings a roster may use, that a blank
states no policy (which is not when_mentioned), that any other value on any
row refuses the whole roster before a connection is opened, with messages
that name the row and the column and quote nothing, and what
upsert_employment binds in each of its three statements.
tests/integration/test_add_people_tracking_policy_integration.py pins what the
database stores.
"""
from __future__ import annotations

import contextlib
import io
import logging
from typing import Any, List, Optional, Tuple

import pytest

from people_pubs.db import people
from people_pubs.sync import add_people
from people_pubs.sync.add_people import (
    _normalize_tracking_policy,
    _prepare_employment,
    _prepare_record,
)

ADA = "0000-0000-0000-0001"
BERT = "0000-0000-0000-001X"


def _row(**overrides: Any) -> dict:
    base = {
        "orcid": ADA,
        "display_name": "Ada Example",
        "employment_org_name": "Example University",
        "employment_start_date": "2021-03-01",
        "employment_end_date": "2023-06-30",
    }
    base.update(overrides)
    return base


# --------------------------------------------------------------------------- #
# The vocabulary
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(("raw", "expected"), [
    ("always", "always"),
    ("Always", "always"),
    ("  ALWAYS  ", "always"),
    ("when_mentioned", "when_mentioned"),
    ("When mentioned", "when_mentioned"),
    ("when-mentioned", "when_mentioned"),
    (" WHEN_MENTIONED\t", "when_mentioned"),
])
def test_the_documented_spellings_give_the_two_policies(raw: str, expected: str) -> None:
    assert _normalize_tracking_policy(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "   "])
def test_a_blank_states_no_policy(raw: Optional[str]) -> None:
    # None tells upsert_employment to keep a stored policy; when_mentioned
    # would reset it.
    assert _normalize_tracking_policy(raw) is None


@pytest.mark.parametrize("raw", ["sometimes", "yes", "true", "never", "when mentionned", "always!", "when__mentioned"])
def test_any_other_value_is_refused_naming_the_column_not_the_value(raw: str) -> None:
    with pytest.raises(ValueError) as excinfo:
        _normalize_tracking_policy(raw)
    assert str(excinfo.value) == "Invalid employment_tracking_policy; expected always|when_mentioned or blank"
    assert raw.strip() not in str(excinfo.value).replace("always|when_mentioned", "")


def test_the_option_offers_exactly_the_two_policies() -> None:
    assert add_people.TRACKING_POLICIES == ("always", "when_mentioned")
    assert set(add_people._TRACKING_POLICY_SPELLINGS.values()) == set(add_people.TRACKING_POLICIES)


# --------------------------------------------------------------------------- #
# The employment payload
# --------------------------------------------------------------------------- #

def test_the_policy_reaches_the_employment_payload() -> None:
    employment = _prepare_employment(_row(employment_tracking_policy="Always"))
    assert employment is not None and employment["tracking_policy"] == "always"
    assert employment["org_name"] == "Example University"


def test_an_employment_without_the_column_or_with_a_blank_carries_none() -> None:
    assert _prepare_employment(_row())["tracking_policy"] is None
    assert _prepare_employment(_row(employment_tracking_policy=" "))["tracking_policy"] is None


def test_a_row_without_employment_columns_has_no_employment() -> None:
    assert _prepare_employment({"orcid": ADA, "display_name": "Ada Example"}) is None
    assert _prepare_employment({"employment_tracking_policy": ""}) is None


def test_a_policy_alone_makes_a_payload_but_no_row_without_an_organisation(monkeypatch, caplog) -> None:
    employment = _prepare_employment({"employment_tracking_policy": "always"})
    assert employment == {
        "org_name": None, "department": None, "role_title": None, "start_date": None,
        "end_date": None, "is_current": None, "source": "manual", "tracking_policy": "always",
    }
    monkeypatch.setattr(add_people, "upsert_employment",
                        lambda *args, **kwargs: pytest.fail("an employment without an organisation was written"))
    with caplog.at_level(logging.WARNING):
        add_people._ensure_employment(object(), 7, employment, dry_run=False)
    assert "Skipping employment for person_id=7: missing employment_org_name" in caplog.text


def test_the_record_carries_the_policy_and_an_invalid_one_rejects_the_record() -> None:
    assert _prepare_record(_row(employment_tracking_policy="when-mentioned"), "internal")[
        "employment"]["tracking_policy"] == "when_mentioned"
    with pytest.raises(ValueError, match="Invalid employment_tracking_policy"):
        _prepare_record(_row(employment_tracking_policy="sometimes"), "internal")


def test_a_dry_run_shows_the_policy_it_would_write(caplog) -> None:
    employment = _prepare_employment(_row(employment_tracking_policy="always"))
    with caplog.at_level(logging.INFO):
        add_people._ensure_employment(object(), 7, employment, dry_run=True)
    assert "would upsert employment person_id=7 org='Example University' start_date='2021-03-01' " \
           "tracking_policy='always'" in caplog.text


# --------------------------------------------------------------------------- #
# The check of the whole roster: an unknown policy refuses it
# --------------------------------------------------------------------------- #

REFUSAL = "add_people: refusing to import — {errors} validation error(s) in {rows} row(s). " \
          "Nothing was written; fix the rows listed above and rerun."
INVALID = "Invalid employment_tracking_policy; expected always|when_mentioned or blank"


def test_a_roster_with_known_or_blank_policies_passes() -> None:
    report = add_people.preflight_records([
        _row(employment_tracking_policy="Always"),
        _row(orcid=BERT, display_name="Bert Example", employment_tracking_policy="When mentioned"),
        _row(orcid="0000-0000-0000-0028", display_name="Cleo Example"),
        _row(orcid="0000-0000-0000-0036", display_name="Dora Example", employment_tracking_policy=" "),
    ])
    assert report.ok and report.errors == [] and report.total_rows == 4


def test_an_unknown_policy_is_an_error_naming_its_row_and_column_not_the_value() -> None:
    report = add_people.preflight_records([
        _row(),
        _row(orcid=BERT, display_name="Bert Example", employment_tracking_policy="sometimes"),
    ])
    assert not report.ok
    assert [str(issue) for issue in report.errors] == [f"row 2: employment_tracking_policy: {INVALID}"]
    assert str(add_people.PreflightError(report)) == "1 validation error(s) in 2 row(s)"


def test_every_row_with_an_unknown_policy_is_reported_not_just_the_first() -> None:
    report = add_people.preflight_records([
        _row(employment_tracking_policy="nope"),
        _row(orcid=BERT, display_name="Bert Example"),
        _row(orcid="0000-0000-0000-0028", display_name="Cleo Example", employment_tracking_policy="never"),
    ])
    assert [issue.row_number for issue in report.errors] == [1, 3]
    assert {issue.field for issue in report.errors} == {"employment_tracking_policy"}


def test_the_check_leaves_every_other_invalid_value_to_the_import() -> None:
    # A missing ORCID iD, an unknown person_kind and a missing name are still
    # skipped row by row (tests/test_roster_and_export.py).
    report = add_people.preflight_records([
        _row(orcid=""),
        _row(orcid=BERT, display_name="Bert Example", person_kind="somebody"),
        _row(orcid="0000-0000-0000-0028", display_name=""),
    ])
    assert report.ok


class _Conn:
    def __init__(self) -> None:
        self.commits = 0

    def commit(self) -> None:
        self.commits += 1


def _offline(monkeypatch) -> List[dict]:
    """add_people without a database: the records that reach the writer."""
    seen: List[dict] = []
    conn = _Conn()

    @contextlib.contextmanager
    def db_conn(dsn):
        yield conn

    def ensure_person(conn, record, *, update_existing, dry_run, stats, oc):
        stats.total += 1
        stats.inserted += 1
        seen.append(record)

    monkeypatch.setattr(add_people, "db_conn", db_conn)
    monkeypatch.setattr(add_people, "_ensure_person", ensure_person)
    return seen


def _never_connect(monkeypatch) -> None:
    monkeypatch.setattr(add_people, "db_conn", lambda dsn: pytest.fail("connected to the database"))
    monkeypatch.setattr(add_people, "OrcidClient", lambda: pytest.fail("contacted ORCID"))


@pytest.mark.parametrize("dry_run", [False, True])
def test_an_unknown_policy_refuses_the_roster_before_connecting(monkeypatch, caplog, dry_run: bool) -> None:
    _never_connect(monkeypatch)
    rows = [
        _row(employment_tracking_policy="always"),
        _row(orcid=BERT, display_name="Bert Example", employment_tracking_policy="occasionally"),
        _row(orcid="0000-0000-0000-0028", display_name="Cleo Example"),
    ]
    with caplog.at_level(logging.INFO), pytest.raises(add_people.PreflightError) as excinfo:
        add_people.run_add_people(dsn=None, records=iter(rows), default_person_kind="internal",
                                  update_existing=False, dry_run=dry_run, lookup_orcid=True)
    assert str(excinfo.value) == "1 validation error(s) in 3 row(s)"
    assert [(record.levelname, record.getMessage()) for record in caplog.records] == [
        ("ERROR", f"  row 2: employment_tracking_policy: {INVALID}")]
    assert "occasionally" not in caplog.text and "Bert" not in caplog.text


def test_a_valid_roster_is_imported_in_full(monkeypatch) -> None:
    seen = _offline(monkeypatch)
    rows = [
        _row(employment_tracking_policy="always"),
        _row(orcid=BERT, display_name="Bert Example", employment_tracking_policy="when-mentioned"),
        _row(orcid="0000-0000-0000-0028", display_name="Cleo Example"),
    ]
    stats = add_people.run_add_people(dsn=None, records=iter(rows), default_person_kind="internal",
                                      update_existing=False, dry_run=False, lookup_orcid=False)
    assert (stats.inserted, stats.skipped_invalid) == (3, 0)
    assert [record["employment"]["tracking_policy"] for record in seen] == ["always", "when_mentioned", None]


_REFUSED_ROSTER = (
    "orcid,display_name,employment_org_name,employment_tracking_policy\n"
    f"{ADA},Ada Example,Example University,sometimes\n"
    f"{BERT},Bert Example,Example University,always\n"
    "0000-0000-0000-0028,Cleo Example,Example University,maybe\n"
)


def test_main_refuses_a_roster_on_standard_input_with_the_message(monkeypatch, caplog) -> None:
    _never_connect(monkeypatch)
    stdin = io.TextIOWrapper(io.BytesIO(_REFUSED_ROSTER.encode("utf-8")), encoding="utf-8")
    monkeypatch.setattr("sys.stdin", stdin)
    with caplog.at_level(logging.INFO), pytest.raises(SystemExit) as excinfo:
        add_people.main(["--csv", "-", "--no-orcid-lookup"])
    assert excinfo.value.code == REFUSAL.format(errors=2, rows=3)
    assert caplog.messages == [f"  row 1: employment_tracking_policy: {INVALID}",
                               f"  row 3: employment_tracking_policy: {INVALID}"]
    assert "sometimes" not in caplog.text + str(excinfo.value.code) and "Ada" not in caplog.text


def test_main_refuses_a_roster_file_with_the_message(monkeypatch, tmp_path) -> None:
    _never_connect(monkeypatch)
    roster = tmp_path / "roster.csv"
    roster.write_text(_REFUSED_ROSTER, encoding="utf-8")
    with pytest.raises(SystemExit) as excinfo:
        add_people.main(["--csv", str(roster), "--no-orcid-lookup", "--dry-run"])
    assert excinfo.value.code == REFUSAL.format(errors=2, rows=3)


def test_the_option_reaches_the_single_person_record(monkeypatch) -> None:
    seen = _offline(monkeypatch)
    add_people.main(["--orcid", ADA, "--display-name", "Ada Example", "--no-orcid-lookup",
                     "--employment-org-name", "Example University", "--employment-start-date", "2021-03-01",
                     "--employment-tracking-policy", "always"])
    assert seen[0]["employment"]["tracking_policy"] == "always"


def test_without_the_option_the_single_person_record_states_no_policy(monkeypatch) -> None:
    seen = _offline(monkeypatch)
    add_people.main(["--orcid", ADA, "--display-name", "Ada Example", "--no-orcid-lookup",
                     "--employment-org-name", "Example University"])
    assert seen[0]["employment"]["tracking_policy"] is None


@pytest.mark.parametrize("value", ["when mentioned", "Always", "sometimes"])
def test_the_option_accepts_only_the_two_policies_as_written(monkeypatch, capsys, value: str) -> None:
    _offline(monkeypatch)
    with pytest.raises(SystemExit) as excinfo:
        add_people.main(["--orcid", ADA, "--display-name", "Ada Example", "--no-orcid-lookup",
                         "--employment-org-name", "Example University", "--employment-tracking-policy", value])
    assert excinfo.value.code == 2
    assert "--employment-tracking-policy: invalid choice" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# upsert_employment: what each statement binds
# --------------------------------------------------------------------------- #

class _Cursor:
    def __init__(self, log: List[Tuple[str, tuple]], rowcount: int) -> None:
        self.log = log
        self.rowcount = rowcount

    def __enter__(self) -> "_Cursor":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def execute(self, query: str, params: tuple) -> None:
        self.log.append((" ".join(query.split()), params))


class _UpsertConn:
    def __init__(self, rowcount: int) -> None:
        self.log: List[Tuple[str, tuple]] = []
        self.rowcount = rowcount

    def cursor(self) -> _Cursor:
        return _Cursor(self.log, self.rowcount)


def _employment(**overrides: Any) -> dict:
    base = {"org_name": "Example University", "start_date": "2021-03-01", "end_date": None,
            "is_current": True, "source": "manual"}
    base.update(overrides)
    return base


@pytest.mark.parametrize("policy", ["always", "when_mentioned", None])
def test_a_dated_upsert_inserts_the_policy_or_the_default_and_keeps_a_stored_one_when_none(policy) -> None:
    conn = _UpsertConn(rowcount=1)
    people.upsert_employment(conn, 7, _employment(tracking_policy=policy))
    [(query, params)] = conn.log
    assert "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s, COALESCE(%s, 'when_mentioned')) " \
           "ON CONFLICT (person_id, org_name, start_date) DO UPDATE" in query
    assert query.endswith("tracking_policy = COALESCE(%s, app.employments.tracking_policy)")
    assert params[-2:] == (policy, policy)


@pytest.mark.parametrize("policy", ["always", None])
def test_an_undated_upsert_updates_with_the_policy_or_keeps_the_stored_one(policy) -> None:
    conn = _UpsertConn(rowcount=1)
    people.upsert_employment(conn, 7, _employment(start_date=None, tracking_policy=policy))
    [(query, params)] = conn.log
    assert query.startswith("UPDATE app.employments")
    assert "tracking_policy = COALESCE(%s, app.employments.tracking_policy) WHERE" in query
    assert params[-3:] == (policy, 7, "Example University")


@pytest.mark.parametrize("policy", ["always", None])
def test_an_undated_upsert_that_finds_no_row_inserts_the_policy_or_the_default(policy) -> None:
    conn = _UpsertConn(rowcount=0)
    people.upsert_employment(conn, 7, _employment(start_date=None, tracking_policy=policy))
    [_, (query, params)] = conn.log
    assert query.startswith("INSERT INTO app.employments")
    assert "COALESCE(%s, 'when_mentioned'))" in query and "ON CONFLICT" not in query
    assert params[-1] == policy


def test_a_payload_without_the_key_states_no_policy() -> None:
    # The ORCID profile refresh's payload has no tracking_policy key.
    conn = _UpsertConn(rowcount=1)
    people.upsert_employment(conn, 7, {"org_name": "Example University", "start_date": "2021-03-01",
                                       "end_date": None, "department": None, "role_title": None,
                                       "is_current": True})
    [(_, params)] = conn.log
    assert params[-2:] == (None, None)
