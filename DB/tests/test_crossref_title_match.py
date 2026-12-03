"""Title matching in the Crossref backfill.

A title match is evidence, not identity. The normalized DOI is the only
automatic identity key: adopting a title match replaces a record's title,
year and venue with another paper's. So the title search runs only with
--title-fallback, and it accepts a candidate on title similarity alone; the
year ranks candidates and never lowers the threshold.

Offline: Crossref is an httpx.MockTransport or a stand-in client. All titles
are invented.
"""
from __future__ import annotations

import httpx

from people_pubs.sync import crossref_backfill as cb
from people_pubs.sync.crossref_backfill import parse_args, title_similarity
from people_pubs.sync.scaffold import BackfillStats

# Two different studies whose titles differ in the names that carry the whole
# difference, and still score far above the acceptance threshold.
ONE_WORD_A = "Nest choice in Tundra-Steppe voles"
ONE_WORD_B = "Nest choice in three Desert-Steppe voles"
# Too dissimilar to accept, but within 0.10 of the threshold: the year bonus
# would carry it over if it entered the acceptance test.
NEAR_A = "Le pourquoi et le comment des essaims urbains 2/2"
NEAR_B = "Grand débat : et si on commençait par des essaims urbains"


def test_title_fallback_is_off_by_default():
    """Opt-in. Silently adopting another paper's metadata is not a default."""
    assert parse_args([]).title_fallback is False
    assert parse_args(["--title-fallback"]).title_fallback is True


def test_one_word_can_carry_the_whole_difference():
    """Why a threshold alone cannot make the fallback safe: string distance
    cannot see that the differing word is the whole paper."""
    s = title_similarity(ONE_WORD_A, ONE_WORD_B)
    assert s > 0.80, f"expected a deceptively high score, got {s:.3f}"


def test_a_genuine_match_still_scores_high():
    """Case and article differences must not defeat a real match."""
    s = title_similarity(
        "This is what a crowded nest looks like: Visual cues",
        "This Is What Crowded Nest Looks Like: Visual Cues",
    )
    assert s >= 0.95, f"expected a near-identical score, got {s:.3f}"


def test_the_near_case_scores_below_the_threshold_and_the_bonus_would_lift_it():
    s = title_similarity(NEAR_A, NEAR_B)
    assert s < cb.TITLE_ACCEPT_SIMILARITY, f"expected below threshold, got {s:.3f}"
    assert s + 0.10 >= cb.TITLE_ACCEPT_SIMILARITY, "the year bonus would push this over the line"


# --------------------------------------------------------------------------- #
# search_best_by_title: acceptance on similarity alone
# --------------------------------------------------------------------------- #
def _search(query_title: str, year, items: list) -> dict | None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/works"
        return httpx.Response(200, json={"message": {"items": items}})

    cr = cb.CrossrefHTTP(mailto=None, transport=httpx.MockTransport(handler))
    try:
        return cr.search_best_by_title(query_title, year)
    finally:
        cr.close()


def _item(doi: str, title: str, year: int) -> dict:
    return {"DOI": doi, "title": [title], "issued": {"date-parts": [[year]]}}


def test_a_candidate_below_the_threshold_is_rejected_even_when_its_year_agrees():
    assert _search(NEAR_A, 2024, [_item("10.5555/near", NEAR_B, 2024)]) is None


def test_a_similar_candidate_is_accepted():
    found = _search(
        "This is what a crowded nest looks like: Visual cues", 2024,
        [_item("10.5555/same", "This Is What Crowded Nest Looks Like: Visual Cues", 2024)],
    )
    assert found is not None and found["DOI"] == "10.5555/same"


def test_the_year_ranks_accepted_candidates():
    """Between two candidates that both pass, the one whose year agrees wins,
    although its title scores a little lower."""
    title = "Schooling rules of a synthetic minnow"
    found = _search(title, 2024, [
        _item("10.5555/exact-title-other-year", title, 2019),
        _item("10.5555/close-title-same-year", "Schooling rules of the synthetic minnow", 2024),
    ])
    assert found is not None and found["DOI"] == "10.5555/close-title-same-year"


def test_the_ranking_bonus_does_not_lift_a_rejected_best_candidate():
    """The best-ranked candidate is judged by its own similarity: a weak title
    with the right year beats a weaker one, and is still rejected."""
    found = _search(NEAR_A, 2024, [
        _item("10.5555/near", NEAR_B, 2024),
        _item("10.5555/far", "Design of synthetic flocking controllers", 2010),
    ])
    assert found is None


# --------------------------------------------------------------------------- #
# backfill_one: the fallback runs only when asked for
# --------------------------------------------------------------------------- #
class _NoDoiRecord:
    def __init__(self) -> None:
        self.title_searches = 0

    def get_work(self, doi):
        return None

    def search_best_by_title(self, title, year):
        self.title_searches += 1
        return {"DOI": "10.5555/someone-else", "title": [ONE_WORD_B]}


def _pub() -> cb.PubRow:
    return cb.PubRow(
        pub_id=5, doi="10.5555/own", title=ONE_WORD_A, year=2024, venue=None,
        source_of_truth="orcid", raw_json={}, is_preprint=False,
    )


def test_without_the_fallback_no_title_search_runs(monkeypatch):
    monkeypatch.setattr(cb, "update_publication_in_place", lambda *a, **kw: None)
    cr = _NoDoiRecord()
    outcome = cb.backfill_one(
        None, cr, _pub(), source_token="crossref", merge_mode="doi", dry_run=True,
        refresh_authorships=False, include_department=False, stats=BackfillStats(),
    )
    assert outcome == "no_match" and cr.title_searches == 0


def test_with_the_fallback_a_title_match_is_adopted_and_logged(monkeypatch, caplog):
    updates: list = []
    monkeypatch.setattr(cb, "find_pub_by_doi", lambda conn, doi: None)
    monkeypatch.setattr(cb, "update_publication_in_place", lambda conn, pub_id, **kw: updates.append(kw))
    cr = _NoDoiRecord()
    outcome = cb.backfill_one(
        None, cr, _pub(), source_token="crossref", merge_mode="doi", dry_run=True,
        refresh_authorships=False, include_department=False, stats=BackfillStats(),
        title_fallback=True,
    )
    assert outcome == "updated" and cr.title_searches == 1
    assert "matched by TITLE, not DOI" in caplog.text
    assert updates[0]["raw_json_patch"]["crossref"]["DOI"] == "10.5555/someone-else"
    assert updates[0]["doi"] is None, "the row's own DOI is never rewritten"
