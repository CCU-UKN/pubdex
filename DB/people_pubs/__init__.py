# people_pubs/__init__.py
from __future__ import annotations

# Root package for the people/publications pipeline.
# (Exports kept minimal on purpose.)

# Transform/audit version recorded with every ingested source payload.
# Bump when parsing/transform logic changes
# the rows an importer would write — patch for bugfix-level changes, minor
# for behavior changes, major for output-shape changes. This is the version
# stamped into biblio.publications.source_provenance[*].transform_version.
# It is not the release version of PubDex images and releases (VERSION in
# the repository root).
# 1.15.0 (2026-12-04): every write of a publication's title, year or venue
# records in biblio.publications.field_provenance the source family that
# supplied the value, with the value: the upsert of every search and import,
# the backfills' in-place update, both duplicate merges and the repair of
# title-matched backfills. A value kept from the stored row, or passed back
# where the source has none, keeps its entry; ORCID works and the manual DOI
# import record per field whether Crossref supplied the value; a duplicate
# merge gives a value taken from the dropped record that record's entry.
# The messages of attribution_rules and repair_internal_flags speak of the
# serving snapshots in general, since biblio.refresh_serving_snapshots()
# also refreshes the read API's.
# Apart from this column and the stamp, importers write the same rows.
# 1.14.0 (2026-12-03): the Crossref backfill stamps raw_json.crossref_backfill
# with the time of the backfill alone. repair_title_matched_backfill lists
# every row whose Crossref payload carries a DOI other than the row's own;
# --repair runs the repair and rolls it back, --repair --apply commits it, and
# the repair removes the payload and the source_of_truth token crossref and
# restores the title. The operator refreshes the snapshots afterwards. No
# importer transform changed, so apart from this stamp importers write the
# same rows.
# 1.13.0 (2026-12-02): add_people reads and checks the whole roster before it
# opens a connection. A row with an unknown employment_tracking_policy
# refuses the whole roster: each such row is logged by number and column,
# nothing is written and the run exits 1. No importer transform changed, so
# apart from this stamp importers write the same rows.
# 1.12.0 (2026-12-02): merge_people moves the dropped person's employments as
# they are, so a merge of two people who both have an employment with the
# same organisation and start date stops on the unique index of schema change
# 0004 and changes nothing. merge_publication_duplicates moves each authorship
# row with its person, so a merge in which the kept publication already lists
# that person at another position stops on the unique index of
# (pub_id, person_id) and changes nothing. No importer transform changed, so
# apart from this stamp importers write the same rows.
# 1.11.0 (2026-12-02): canon policies are set with SQL and followed by a
# separate snapshot refresh. No importer transform changed, so apart from
# this stamp importers write the same rows.
# 1.10.0 (2026-12-01): no importer transform changed, so apart from this
# stamp importers write the same rows.
# 1.9.0 (2026-11-30): add_people reads a Membership's tracking policy from
# the roster column employment_tracking_policy (or --employment-tracking-policy);
# upsert_employment writes it, keeps a stored policy when the payload states
# none, and gives a new employment when_mentioned. With the unique index of schema change 0004, a dated
# employment is stored instead of failing.
# 1.8.0 (2026-11-29): the canon type policy controls which kinds of output
# enter the canonical list. No importer transform changed, so apart from
# this stamp importers write the same rows.
# 1.7.0 (2026-11-27): the Crossref backfill searches by title only with
# --title-fallback and accepts a title match on similarity alone (the year
# only ranks candidates); it follows Crossref's redirect for a DOI alias and
# keeps the row's DOI; a row without a DOI is a candidate only with the
# fallback; and a run with a failed row exits 1. The Crossref, Semantic
# Scholar, DataCite, OpenAlex and attribution backfills record their attempts
# in activity.backfill_attempts and rest rows tried within a cooldown; the
# Semantic Scholar backfill commits per row. New command
# people_pubs.sync.repair_title_matched_backfill.
# 1.6.0 (2026-11-27): every writer of an authorship sets is_internal_at_ingest
# from the person the row ends up linked to: the upsert's position-conflict
# update follows the person it keeps, the Crossref DOI merge and the duplicate
# merge recompute the flag of every moved row instead of copying or combining
# stored flags, and merge_people sets it from the kept person. New command
# people_pubs.sync.repair_internal_flags.
# 1.5.4 (2026-11-18): every ingestion connection checks the recorded schema
# version before any write; apart from this stamp, importers write the same rows.
# 1.5.3 (2026-10-28): every database connection requires SCRAM
# authentication and leaves GSSAPI encryption off unless its connection
# string or libpq's environment chooses otherwise
# (people_pubs.connection_security); no importer transform changed, so apart
# from this stamp importers write the same rows.
# 1.5.2 (2026-10-14): configuration loading reads the database password from
# the file PEOPLE_DB_PASSWORD_FILE names, and attribution_rules refreshes the
# serving snapshots through biblio.refresh_serving_snapshots(), so the
# ingestion role can run it; add_people also reads a roster from standard
# input (--csv -) and checks a roster's header before it connects
# (2026-10-19); no importer transform changed, so apart from this stamp
# importers write the same rows.
# 1.5.1 (2026-09-30): configuration loading gains the PEOPLE_PUBS_SKIP_DOTENV
# opt-out, which the offline test suite sets; no importer transform changed,
# so apart from this stamp importers write the same rows.
# 1.5.0 (2026-09-25): organisation-neutrality correction to ORCID employment
# matching. It no longer folds one organisation's names and acronyms into a
# single token, so a configured pattern matches only the forms it lists, plus
# generic spelling variants.
# 1.4.0 (2026-09-23): align metadata ingestion with the supported source
# set; update source selection, the recognised provenance vocabulary,
# authorship reconstruction and the attribution catch-up selector to match.
# 1.3.0 (2026-09-10): two organisation-neutrality corrections to what
# importers write. Primary-email selection is domain-neutral -- the
# institution-specific preference is gone from the Python helper and the SQL
# PII functions, and the first address in stable input order wins when no
# explicit primary is set. And is_internal_at_ingest now reflects the linked
# person's app.people.person_kind instead of merely "a person was matched",
# so a linked external co-author is no longer recorded, or reported, as an
# internal author.
# 1.2.1 (2026-07-30): DOI normalization removes HTML-escaped repository
# landing-page version selectors from the canonical DOI identity.
# 1.2.0 (2026-07-29): attribution catch-up records per-publication provider
# failures as retryable errors instead of completed no-payload lookups.
# 1.1.0 (2026-07-17): new writer surface added; no importer transform
# changed, so existing source_provenance stamps are unaffected.
__version__ = "1.15.0"
