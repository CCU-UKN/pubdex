#!/usr/bin/env python3
"""An example client of the PubDex read API, version 1, that needs nothing
but Python 3.9 or later and its standard library.

It writes one internal person's publications as CSV. It asks the read
service for the person (GET /v1/people/<id>), then pages through
GET /v1/publications?person=<id>, following next_after until the last page,
and writes one row per publication with the columns

  id, doi, title, year, venue, title_source, year_source, venue_source, sources

where title_source, year_source and venue_source name the source the field's
value came from, empty while it is unknown, and sources lists the
publication's source families, joined by "+". An empty cell is a value the
service does not have. The read service describes every route, parameter
and answer in its OpenAPI document, GET /v1/openapi.json.

  python3 examples/person_publications.py --base-url https://pubdex.example.org --person 7
  python3 examples/person_publications.py --base-url https://pubdex.example.org --person 7 --output person-7.csv

The CSV goes to standard output, or to the file --output names, which is
written only once every page has been read. A summary goes to standard
error. Exit status: 0 on success; 1 when the service answers with an error,
whose code and message are printed, or cannot be reached, or answers with
something that is not the API's JSON, or the file cannot be written; 2 for a
usage error.
"""
import argparse
import csv
import json
import sys
import urllib.error
import urllib.parse
import urllib.request

PROG = "person_publications.py"
COLUMNS = ["id", "doi", "title", "year", "venue", "title_source", "year_source", "venue_source", "sources"]
PROVENANCE_FIELDS = ("title", "year", "venue")
MAX_ID = 2**63 - 1
MAX_PAGE_SIZE = 100  # the largest page the service serves
TIMEOUT_SECONDS = 30


class Failure(Exception):
    """Ends the run with exit status 1 and this message."""


def get(base_url, path, query=None):
    """The JSON the service answers to GET path?query."""
    url = base_url + path + ("?" + urllib.parse.urlencode(query) if query else "")
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            body = response.read()
    except urllib.error.HTTPError as error:
        raise Failure(f"GET {path} answered {error.code}: {error_object(error)}") from None
    except OSError as error:  # urllib.error.URLError included
        raise Failure(f"cannot reach {base_url}: {getattr(error, 'reason', error)}") from None
    try:
        return json.loads(body)
    except ValueError:
        raise Failure(f"GET {path} did not answer with JSON") from None


def error_object(error):
    """The code and message of the error object the service answered with."""
    try:
        detail = json.loads(error.read())["error"]
        text = f"{detail['code']}: {detail['message']}"
    except (OSError, ValueError, KeyError, TypeError):
        return "the answer holds no error object"
    if detail.get("parameter"):
        text += f" (parameter {detail['parameter']})"
    return text


def publications(base_url, person, page_size):
    """Every publication of the person, page by page, in id order."""
    after = 0
    while True:
        page = get(base_url, "/v1/publications", {"person": person, "limit": page_size, "after": after})
        try:
            items, next_after = page["items"], page["next_after"]
        except (KeyError, TypeError):
            raise Failure("GET /v1/publications did not answer with a page") from None
        yield from items
        if next_after is None:
            return
        if not isinstance(next_after, int) or next_after <= after:
            raise Failure(f"GET /v1/publications answered next_after {next_after!r} after {after}")
        after = next_after


def row(item):
    """The CSV row of a publication as the service serves it."""
    try:
        provenance = item["field_provenance"]
        values = {name: item[name] for name in ("id", "doi", "title", "year", "venue")}
        for field in PROVENANCE_FIELDS:
            values[f"{field}_source"] = provenance[field]["source"] if provenance[field] else None
        values["sources"] = "+".join(source["source"] for source in item["sources"])
    except (KeyError, TypeError):
        raise Failure(f"a publication is not as the API serves it: {item!r}") from None
    return values


def whole_number(low, high):
    def parse(text):
        if not (text.isascii() and text.isdigit()) or not low <= int(text) <= high:
            raise argparse.ArgumentTypeError(f"needs a whole number from {low} to {high}, not {text!r}")
        return int(text)
    return parse


def base_url(text):
    parts = urllib.parse.urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.netloc or parts.query or parts.fragment:
        raise argparse.ArgumentTypeError(f"needs an http:// or https:// address without a query, not {text!r}")
    return text.rstrip("/")


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog=PROG,
        description="Write one internal person's publications from a PubDex read API as CSV.",
        epilog="example: %(prog)s --base-url https://pubdex.example.org --person 7",
    )
    parser.add_argument("--base-url", required=True, type=base_url,
                        help="the address the read service answers at, e.g. https://pubdex.example.org")
    parser.add_argument("--person", required=True, type=whole_number(1, MAX_ID),
                        help="the internal person's id, as GET /v1/people serves it")
    parser.add_argument("--output", default="-", help="the CSV file to write; - (the default) for standard output")
    parser.add_argument("--page-size", type=whole_number(1, MAX_PAGE_SIZE), default=MAX_PAGE_SIZE,
                        help=f"publications per request, 1 to {MAX_PAGE_SIZE} (default {MAX_PAGE_SIZE})")
    args = parser.parse_args(argv)
    try:
        person = get(args.base_url, f"/v1/people/{args.person}")
        rows = [row(item) for item in publications(args.base_url, args.person, args.page_size)]
        if args.output == "-":
            write(sys.stdout, rows)
        else:
            try:
                with open(args.output, "w", encoding="utf-8", newline="") as out:
                    write(out, rows)
            except OSError as error:
                raise Failure(f"cannot write {args.output}: {error.strerror or error}") from None
    except Failure as failure:
        print(f"{PROG}: {failure}", file=sys.stderr)
        return 1
    name = person.get("display_name") if isinstance(person, dict) else None
    noun = "publication" if len(rows) == 1 else "publications"
    print(f"{PROG}: {len(rows)} {noun} of {name or f'person {args.person}'}", file=sys.stderr)
    return 0


def write(out, rows):
    writer = csv.DictWriter(out, fieldnames=COLUMNS)
    writer.writeheader()
    writer.writerows(rows)


if __name__ == "__main__":
    sys.exit(main())
