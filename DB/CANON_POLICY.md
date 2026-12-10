# Canon policies

PubDex stores every publication its sources return. The *canonical list* is
the part of them the institution reports: the view
`biblio.publications_canon`, which the export
(`people_pubs.sync.export_publications`) reads, and its snapshot
`biblio.publications_canon_web`, which the read service serves
(`GET /v1/publications`, [`../API.md`](../API.md)). Which publications belong there is
the institution's decision, held as data, not code:

- the attribution rules say whose a publication is
  ([`SCRIPTS.md`](SCRIPTS.md), *Institutional attribution*);
- the **type policy** says which kinds of output count: journal articles
  only, for example, or every output except data sets;
- the **tracking policy** of each of a person's Memberships, the person's
  times at an organisation, says whether the person's publications count
  only when their metadata names the institution, or every one written
  while the person was a member;
- the **date policy** says which of a publication's dates decides when they
  fall on both sides of the start or the end of such a Membership.

None of them changes what ingestion stores. A publication outside the
canonical list stays in `biblio.publications`, with its authors and its
payloads.

Run Python commands from `DB/`, or set `PYTHONPATH=DB` when working from
the repository root. Use your own libpq connection settings for host psql.

## The type policy

### What it says

The table `app.canon_type_policy` holds one row:

| Column | Meaning |
|---|---|
| `mode` | `deny` or `allow` |
| `types` | the list of types the mode applies to |
| `note` | free text recording the decision: who took it, when and why |
| `updated_at` | when the policy was last set; the `UPDATE` that sets it sets this column too |

- **`deny`** admits every publication except those whose type is listed. A
  publication whose type no source states is **admitted**.
- **`allow`** admits only publications whose type is listed. A publication
  whose type no source states is **refused**.

The two differ most on publications without a stated type: a manual entry,
or a record that only a source without a type field holds. Decide that case
deliberately.

### The default

A new database, and one upgraded to PubDex 0.3.0, has the policy `deny` with
these 13 types:

```text
dataset, data-set, posted-content, preprint, peer-review, reference-entry,
other, paratext, editorial, erratum, data paper, software, working-paper
```

They include every type the per-provider filters exclude (below) and ORCID's
types for data sets, software and working papers. A data set or a piece of
software that only ORCID lists therefore stays out of the canonical list, as
one that Crossref lists does.

The canonical list needs the row. Without it, for example after someone
deleted it, the canonical list is empty, and so are the serving snapshots
after their next refresh. Change the policy with an `UPDATE`, never by
deleting the row. The table's column defaults are the default policy, so
`INSERT INTO app.canon_type_policy (note) VALUES ('…')` puts back a deleted
row with the default list; refresh the snapshots after it.

### A publication's type

A publication's type is the first one its sources state, in this order:
Crossref, ORCID, OpenAlex, then trimmed and lower-cased. A blank type counts
as stated: when the first type stated is blank, the publication has no type,
and the next source's type is not read. When no source states a type, the
publication has none. The function
`biblio.publication_resolved_type(raw_json)` gives it:

```sql
SELECT pub_id, biblio.publication_resolved_type(raw_json) AS type
FROM biblio.publications
LIMIT 20;
```

Types are compared as the sources spell them. Crossref and ORCID call a
journal article `journal-article`; OpenAlex calls it `article`. An `allow`
list names every spelling it means.

### What else decides

The policy is one step of the view `biblio.publication_dedup_memberships`,
which every canonical view reads:

1. **The per-provider filters** come first, and the policy cannot undo them.
   A Crossref type `dataset`, `posted-content`, `peer-review`,
   `reference-entry`, `other` or `preprint` stays out, and so does an
   OpenAlex type `dataset`, `preprint`, `paratext`, `peer-review`, `other`,
   `editorial` or `erratum` when Crossref states no type.
2. **The type policy** narrows what the filters admit.
3. **Deduplication** chooses one publication of each group of duplicates
   among those admitted.

`biblio.publications_canon` then keeps the admitted publications that a
curator includes, whose group of duplicates the attribution rules
attribute, or that a Membership tracked `always` admits (*How a publication
enters the canonical list*, below), without preprints, and leaves out those
a curator excludes. A curator's decision acts on what the policy admits: an exclusion removes an admitted publication, an inclusion
admits an unattributed publication of an admitted type, and neither brings
back a publication the policy refuses.

### Showing and setting it

Read the policy with SQL:

```sql
SELECT mode, types, note, updated_at FROM app.canon_type_policy;
```

Set it with a plain `UPDATE`, as `app_writer` or the database owner. The
note records the decision, who took it, when and why:

```sql
UPDATE app.canon_type_policy
SET mode = 'allow',
    types = ARRAY['journal-article'],
    note = 'Reporting board, 2026-12-01: published journal articles only',
    updated_at = now();
```

Then refresh the serving snapshots:

```bash
python -m people_pubs.sync.attribution_rules recompute --refresh-only
```

To return to the default list:

```sql
UPDATE app.canon_type_policy
SET mode = 'deny',
    types = ARRAY['dataset', 'data-set', 'posted-content', 'preprint',
                  'peer-review', 'reference-entry', 'other', 'paratext',
                  'editorial', 'erratum', 'data paper', 'software', 'working-paper'],
    note = 'Reporting board, 2026-12-08: the default list again',
    updated_at = now();
```

Refresh after this change too:

```bash
python -m people_pubs.sync.attribution_rules recompute --refresh-only
```

The views read a changed policy at once; the read service serves the changed
list after the separate refresh. Take a backup after a reporting-policy
change ([`../DEPLOYMENT.md`](../DEPLOYMENT.md), *Backup and restore*).
The deployment guides show the psql invocations for Compose and Kubernetes
([`../DEPLOYMENT.md`](../DEPLOYMENT.md) and
[`../KUBERNETES.md`](../KUBERNETES.md), *Ingestion*).

To see which types the canonical list holds before deciding:

```sql
SELECT biblio.publication_resolved_type(p.raw_json) AS type, count(*) AS publications
FROM biblio.publications_canon c
JOIN biblio.publications p USING (pub_id)
GROUP BY 1
ORDER BY 2 DESC;
```

`biblio.publication_type_admitted(raw_json)` tells whether the policy
admits one publication; it applies the policy alone, without the
per-provider filters. It differs from the canonical list in three ways: it
lower-cases the listed types without trimming them; under `allow` it gives
NULL, not false, for a publication whose type no source states; and without
the row it admits every publication.

### What ran these commands

`tests/integration/test_canon_type_policy_integration.py`, in stage 5 of
`../run_ci_suite.sh`, runs the SQL blocks and the statement that puts back a
deleted row against a disposable database, and checks that updating the
policy affects the snapshot after a refresh.
`../run_operator_acceptance.sh`, stage 7, reads the default policies with
psql in the Compose `postgres` service, runs the type-policy updates and
the date-policy query file, and refreshes after each change.
`attribution_rules recompute --refresh-only` also runs in stage 11.

## The tracking policy

### What it says

A *Membership* is one row of `app.employments`: a person's time at an
organisation, with the organisation's name and the Membership's start and
end dates. The roster import writes one for a row that names an
organisation ([`SCRIPTS.md`](SCRIPTS.md), *Add people*); the ORCID profile
refresh writes those of a person's ORCID employments that match the
configured organisation patterns (*ORCID profiles* there). A person can have
several Memberships.

Each Membership has a *tracking policy*, the column `tracking_policy`:

| Policy | Meaning |
|---|---|
| `when_mentioned` | the default: a publication of the person counts when its metadata names the institution, as the attribution rules decide |
| `always` | every publication the person wrote within the Membership, between its start and end dates, both included, counts, also one whose metadata does not name the institution |

The policy belongs to the Membership, not to the person: the same person
can be tracked `always` for one period and `when_mentioned` for another.

A Membership tracked `always` admits its person's publications by their
dates and its own: *Publication dates and the date policy*, below, gives the
rule, and what happens when the dates cannot decide. It needs both a start
and an end date: a Membership tracked `always` without one of them admits
nothing, and makes each publication its person wrote a review case
(`membership_window_missing`). A Membership tracked `when_mentioned` adds
nothing to what the attribution rules decide.

### Setting it from the roster

The roster column `employment_tracking_policy` sets the policy of the
row's Membership, and `--employment-tracking-policy` sets it for one person
on the command line:

- The values are `always` and `when_mentioned`. A roster may also write
  `when mentioned` or `when-mentioned`, in any case and with spaces around;
  the option takes the two values only, as written here.
- A blank, or a roster without the column, states no policy: a new
  Membership gets `when_mentioned`, and a stored Membership keeps its
  policy. A roster therefore changes a policy only where it states one, and
  the ORCID profile refresh, which never states one, keeps the policy the
  roster set.
- Any other value, on any row, refuses the whole roster. The import reads
  and checks every row before it connects to the database, logs each such
  row as `row <number>: employment_tracking_policy: Invalid
  employment_tracking_policy; expected always|when_mentioned or blank`,
  numbering the data rows from 1 and never quoting the value, writes
  nothing and exits with status 1 and `add_people: refusing to import —
  <errors> validation error(s) in <rows> row(s). Nothing was written; fix
  the rows listed above and rerun.`, where `<rows>` counts every row of
  the roster. Correct the rows and import the roster again.

A Membership is found again by its person, its organisation's name and its
start date, or the absence of one. To change a stored policy, import the
row again with the new policy and `--update-existing`; a policy cannot be
reset to "not stated", only set to `when_mentioned`. A Membership needs an
organisation: a row that states a policy but no `employment_org_name`
writes no Membership and logs a warning.

```bash
# One person and one Membership with both dates, tracked always
python -m people_pubs.sync.add_people --update-existing \
  --orcid 0000-0000-0000-0001 --display-name "Ada Example" \
  --employment-org-name "Example University" --employment-start-date 2021-03-01 \
  --employment-end-date 2023-06-30 --employment-tracking-policy always
```

To see the Memberships tracked `always`:

```sql
SELECT io.orcid, e.org_name, e.start_date, e.end_date
FROM app.employments e
JOIN app.identities_orcid io USING (person_id)
WHERE e.tracking_policy = 'always'
ORDER BY io.orcid, e.start_date;
```

### What ran these commands

`tests/integration/test_add_people_tracking_policy_integration.py`, in stage
5 of `../run_ci_suite.sh`, runs the `add_people` command above with
`--no-orcid-lookup`, which keeps it from asking ORCID, and runs the SQL
query, against a disposable database; it does not run them through Compose
or Kubernetes.

## Publication dates and the date policy

### The dates of a publication

`biblio.publications` stores a publication's year. Its month and its day
are in the payloads of its sources, and three dates are read from them:

- The **Publication date** is the stored year with the month and the day of
  the first source that states them: Crossref `issued`, then Crossref
  `published`, then Crossref `published-print`, then ORCID, then OpenAlex.
  The month and the day are resolved on their own, so they may come from
  different sources, and a day beyond the end of the resolved month becomes
  its last day. A missing month or day is the first of the year or the
  month. Its *precision* is `day`, `month` or `year`: what the sources
  state, not what was filled in. A publication without a stored year of
  1 to 9999 has no Publication date. The view
  `biblio.publications_with_pub_date` gives it for every canonical
  publication (`pub_date`, `pub_month`, `pub_day`, `pub_date_precision`),
  and the function `biblio.publication_pub_date(year, raw_json)` for one.
- The **Online date** is Crossref's `published-online`, the date the work
  was published online (`biblio.publication_online_date(raw_json)`).
- The **Print date** is Crossref's `published-print`, the date the work was
  published in print (`biblio.publication_print_date(raw_json)`).

No other field is read as an Online or a Print date: Crossref's `issued` and
`published` are the earlier of the two, and the dates of a journal issue are
not those of the article.

A source's date counts only when it is a real date: a year of 1 to 9999, a
month of 1 to 12 and a day that exists in that month, each written in
digits. Anything else, such as 2023-02-30, a month 13, an ORCID month
without its year, or text, counts as no date, and the next source is read. No
stored payload makes a view fail.

The Online and the Print date are intervals at the precision their source
states: a month is its first to its last day, a year 1 January to
31 December. Each has a status: `ok`, `missing` (not stated), `malformed`
(not a real date) or `conflicting` (two different dates stated).

### How a publication enters the canonical list

A publication enters the canonical list when a curator includes it, when
the attribution rules attribute its group of duplicates, or when a
Membership tracked `always` admits it. It stays out, whatever else applies,
when a curator excludes it, when it is a preprint, or when the type policy
refuses it (*What else decides*, above).

A Membership tracked `always` admits a publication its person wrote when the
Publication date lies between the Membership's start and end dates, both
included. The person wrote it when an authorship of the publication, or of
one of its duplicates, is linked to the person and flagged internal, which
it is when the roster marks the person internal. Where the dates cannot
decide, the Membership admits nothing and the publication is canonical only
by another path. The view `biblio.publication_tracking_matches` has one row
for each canonical publication, internal author and Membership tracked
`always`, with the verdict in `window_verdict`:

| Verdict | When | Admits |
|---|---|---|
| `in_window` | the Publication date lies within the Membership | yes |
| `outside_window` | it lies outside | no |
| `membership_window_missing` | the Membership has no start or no end date | no, a review case |
| `missing_date` | the publication has no year of 1 to 9999 | no, a review case |
| `year_only_boundary` | only the year is known, and it is the year of the Membership's start or end | no, a review case |
| `online_issue_boundary` | the payloads state dates on both sides of the start or the end, an Online date inside and a Print date outside, for example | the date policy decides |

`biblio.publications_canon` reports why a publication is canonical in
`canon_reason`, the strongest reason first: `curator_include`,
`attribution_signal` or `tracking_always`. It lists the review cases of its
Memberships in `canon_review_reasons`, also when the publication is
canonical by another path. The serving snapshot
`biblio.publications_canon_web`, and so the read service, does not show
these two columns.

While no Membership is tracked `always`, the canonical list is exactly the
one the curators and the attribution rules give.

### The date policy

The table `app.canon_date_policy` holds one row, with a `mode`, a `note`
recording the decision and `updated_at`. The mode decides an
`online_issue_boundary`:

- **`legacy`**, the default: the boundary stays undecided, a review case.
  Without the row, `legacy` applies.
- **`online_first`**: the date that demonstrably came first decides. That
  is the Online date when its whole interval ends before the Print date's
  begins, and the Print date when it ends before the Online date's begins.
  The deciding date admits the publication when its whole interval lies
  within the Membership (`online_date_inside`, `print_date_inside`); wholly
  before or after, the publication is decided out (`online_date_before`,
  `online_date_after`, `print_date_before`, `print_date_after`). Everything
  else stays a review case: an interval that straddles the start or the end
  (`online_date_too_coarse`, `print_date_too_coarse`); an Online date that
  is missing, malformed or conflicting (`online_date_missing`,
  `online_date_malformed`, `online_date_conflicting`); and an order the
  dates cannot show (`online_print_order_unknown`), because the Print date
  is not usable, the two intervals touch or overlap, or another stated date
  (Crossref `issued` or `published`, or OpenAlex's) lies wholly before the
  one that would decide.

Under `online_first`, an article put online during a Membership and printed
after it is admitted, and an article printed before a Membership and put
online during it is not. Only `online_issue_boundary` rows are decided again;
every other verdict stays. Leaving `legacy` needs a note that records the
decision. Under either policy, the column `online_rule_verdict` of
`biblio.publication_tracking_matches` shows what `online_first` decides for
each such row, so the effect of a switch can be seen before it.

### Showing and setting the date policy

Read the date policy with SQL:

```sql
SELECT mode, note, updated_at FROM app.canon_date_policy;
```

Set it through [`queries/set_canon_date_policy.sql`](queries/set_canon_date_policy.sql),
with the operator's libpq connection settings. Run from the repository root:

```bash
psql -X -q -v ON_ERROR_STOP=1 -v mode=online_first \
  -v note='Reporting board, 2026-12-01: the date a work first appeared counts' \
  -f DB/queries/set_canon_date_policy.sql
PYTHONPATH=DB python -m people_pubs.sync.attribution_rules recompute --refresh-only
```

The query requires both `mode` and `note`. The table admits `legacy` and
`online_first` and refuses a blank or placeholder note for `online_first`,
such as `<who>` or `TODO`. Exactly one row changes in a transaction, or
nothing does. After the commit it prints exactly one line:
`CANON_DATE_POLICY result=success mode=<mode> updated_at=<timestamptz>`.
The snapshot refresh is a separate step; take a backup afterwards.

Withdraw the policy with the same query and a note recording why, then
refresh again:

```bash
psql -X -q -v ON_ERROR_STOP=1 -v mode=legacy \
  -v note='Reporting board, 2026-12-08: the date rule withdrawn' \
  -f DB/queries/set_canon_date_policy.sql
PYTHONPATH=DB python -m people_pubs.sync.attribution_rules recompute --refresh-only
```

What the Memberships tracked `always` decide, and what `online_first` would
decide:

```sql
SELECT pub_id, person_id, start_date, end_date, pub_date, pub_date_precision,
       window_verdict, online_rule_verdict
FROM biblio.publication_tracking_matches
ORDER BY pub_id, person_id;
```

The canonical publications with review cases:

```sql
SELECT pub_id, doi, title, canon_reason, canon_review_reasons
FROM biblio.publications_canon
WHERE canon_review_reasons IS NOT NULL
ORDER BY pub_id;
```

### What ran these commands

`tests/integration/test_canon_tracking_integration.py`, in stage 5 of
`../run_ci_suite.sh`, runs the query file through psql against a disposable
database. It checks success and its single line, both missing variables,
a placeholder note refused without a change, and a missing policy row.
It also runs this section's SQL queries and checks that `online_first`
changes the served snapshot after a refresh. The host psql command blocks
above are not run verbatim by the suite. Stage 7 runs the query file in the
Compose `postgres` service; the deployment guides give that invocation.
