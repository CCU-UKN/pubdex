"""The example clients of examples/ against the real read service on a
disposable PostgreSQL.

The read service runs as a process of its own, started with the entry point
the image runs (python -m people_pubs.api) and configured by its own
environment variables alone: on 127.0.0.1 and a free port, as app_readonly
on the disposable database the integration DSN names, switched to that role
by the role option of the connection string with the superuser's password in
a password file, as test_api_integration.py does. The test allows that
loopback port to itself and to the processes it starts
(tests/network_guard.py, serving_locally) and runs each example as a
consumer would: examples/curl.sh with sh and the curl on PATH,
examples/person_publications.py with this interpreter, both under the test
network guard as far as it reaches (curl is not a Python process).

They read the synthetic dataset of test_api_v1_snapshots_integration.py,
committed: the CSV has to hold exactly the publications of its person Ada,
field by field as the service serves them, and curl.sh the first two pages
of publications, the first person and the coverage, in that order. The
examples' failures are checked too: an unknown person, a service that is
not there, a base URL that answers 404, usage errors.
"""
from __future__ import annotations

import csv
import io
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterator, List

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row

from people_pubs.api.app import MAX_ID
from tests import network_guard
from tests.integration.test_api_v1_snapshots_integration import Dataset

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[3]
DB_DIR = ROOT / "DB"
CURL_EXAMPLE = ROOT / "examples" / "curl.sh"
PYTHON_EXAMPLE = ROOT / "examples" / "person_publications.py"
COLUMNS = ["id", "doi", "title", "year", "venue", "title_source", "year_source", "venue_source", "sources"]
PROXY_VARIABLES = {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}
START_SECONDS = 30
NOT_FOUND = "not_found: no such resource"


def _dsn() -> str:
    dsn = os.getenv("PEOPLE_PUBS_INTEGRATION_DSN") or os.getenv("PEOPLE_DB_TEST_DSN")
    if not dsn:
        pytest.skip("set PEOPLE_PUBS_INTEGRATION_DSN to run disposable-DB integration tests")
    return dsn


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def environment(**extra: str) -> Dict[str, str]:
    """This process's environment for a started process: the guard's
    variables and the allowance included, no proxy, no libpq setting."""
    env = {name: value for name, value in os.environ.items()
           if name.lower() not in PROXY_VARIABLES and not name.startswith("PG")}
    env.update(extra)
    return env


def fetch(url: str) -> tuple:
    """(status, JSON) of GET url, straight, without a proxy."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=10) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, json.load(error)


@pytest.fixture
def admin() -> Iterator[psycopg.Connection]:
    with psycopg.connect(_dsn(), row_factory=dict_row, autocommit=True) as conn:
        yield conn


@pytest.fixture
def dataset(admin) -> Iterator[Dataset]:
    """The synthetic dataset, committed so that the service sees it; deleted
    again afterwards."""
    d = None
    try:
        d = Dataset(admin)
        yield d
    finally:
        if d is not None:
            people = [d.zed, d.ada, d.cleo, d.bert, d.twin_1, d.twin_2, d.stale]
            admin.execute("DELETE FROM biblio.publications WHERE pub_id = ANY(%s)", (d.pub_ids,))
            admin.execute("DELETE FROM app.people WHERE person_id = ANY(%s)", (people,))
            admin.execute("DELETE FROM app.institution_attribution_rules WHERE pattern = %s", (d.marker,))
            admin.execute("SELECT biblio.recompute_institution_attribution()")
            admin.execute("SELECT biblio.refresh_serving_snapshots()")


@pytest.fixture
def service(tmp_path: Path, dataset: Dataset) -> Iterator[str]:
    """The base URL of the read service, running as a process of its own
    while the test lasts."""
    target = conninfo_to_dict(_dsn())
    password_file = tmp_path / "app-password"
    password_file.write_text(target.pop("password") + "\n", encoding="utf-8")
    password_file.chmod(0o600)
    target["options"] = "-c role=app_readonly"
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    log_path = tmp_path / "service.log"
    with network_guard.serving_locally(port), open(log_path, "wb") as log:
        env = environment(
            PEOPLE_PUBS_API_DSN=make_conninfo("", **target),
            PEOPLE_PUBS_API_DB_PASSWORD_FILE=str(password_file),
            PEOPLE_PUBS_API_HOST="127.0.0.1",
            PEOPLE_PUBS_API_PORT=str(port),
            PEOPLE_PUBS_API_LOG_LEVEL="WARNING",
        )
        process = subprocess.Popen([sys.executable, "-m", "people_pubs.api"], cwd=DB_DIR, env=env,
                                   stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + START_SECONDS
            while True:
                assert process.poll() is None, f"the read service ended: {log_path.read_text(errors='replace')}"
                try:
                    if fetch(f"{base}/readyz") == (200, {"status": "ready"}):
                        break
                except OSError:
                    pass
                assert time.monotonic() < deadline, f"the read service was not ready within {START_SECONDS}s"
                time.sleep(0.2)
            yield base
        finally:
            process.send_signal(signal.SIGTERM)
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
    assert "Traceback" not in log_path.read_text(errors="replace"), log_path.read_text(errors="replace")


def run_curl_example(*args: str, home: Path, **extra: str) -> subprocess.CompletedProcess:
    """examples/curl.sh with sh; HOME elsewhere, so that no curl configuration
    of the caller's applies."""
    return subprocess.run(["sh", str(CURL_EXAMPLE), *args], env=environment(HOME=str(home), **extra),
                          capture_output=True, text=True, timeout=120)


def run_python_example(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(PYTHON_EXAMPLE), *args], cwd=cwd, env=environment(),
                          capture_output=True, text=True, timeout=120)


def requests_and_answers(output: str) -> List[tuple]:
    """(request, JSON answer) pairs of curl.sh's output."""
    lines = output.splitlines()
    pairs = []
    while lines:
        request = lines.pop(0)
        assert request.startswith("GET /v1/"), (request, output)
        pairs.append((request[len("GET "):], json.loads(lines.pop(0))))
    return pairs


def expected_row(item: Dict[str, Any]) -> Dict[str, str]:
    """A CSV row as the example writes it from a served item."""
    provenance = item["field_provenance"]
    values = {name: item[name] for name in ("id", "doi", "title", "year", "venue")}
    for field in ("title", "year", "venue"):
        values[f"{field}_source"] = provenance[field]["source"] if provenance[field] else None
    values["sources"] = "+".join(source["source"] for source in item["sources"])
    return {name: "" if value is None else str(value) for name, value in values.items()}


def test_the_curl_example_pages_once_and_fetches_a_person_and_the_coverage(admin, service, tmp_path) -> None:
    assert shutil.which("curl"), "curl is a prerequisite of stage 5"
    publications = [row["pub_id"] for row in admin.execute(
        "SELECT pub_id FROM biblio.api_v1_publications ORDER BY pub_id LIMIT 4").fetchall()]
    first_person = admin.execute("SELECT min(person_id) AS id FROM biblio.api_v1_people").fetchone()["id"]
    assert len(publications) == 4 and first_person is not None, "the dataset gives more than one page and a person"

    by_argument = run_curl_example(service, home=tmp_path)
    by_variable = run_curl_example(home=tmp_path, API_BASE_URL=f"{service}/")
    assert by_argument.returncode == 0, by_argument.stderr
    assert by_variable.returncode == 0 and by_variable.stdout == by_argument.stdout, by_variable.stderr

    pairs = requests_and_answers(by_argument.stdout)
    assert [request for request, _ in pairs] == [
        "/v1/publications?limit=2", f"/v1/publications?limit=2&after={publications[1]}",
        "/v1/people?limit=1", f"/v1/people/{first_person}", "/v1/coverage",
    ]
    (_, first), (_, second), (_, people), (_, person), (_, coverage) = pairs
    assert [item["id"] for item in first["items"]] == publications[:2] and first["next_after"] == publications[1]
    assert [item["id"] for item in second["items"]] == publications[2:]
    assert people["items"] == [person] and person["id"] == first_person
    assert list(coverage) == ["publications", "single_source_publications", "by_source", "by_number_of_sources"]
    for request, answer in pairs:
        assert (200, answer) == fetch(service + request), "printed as the service answers"


def test_the_curl_example_stops_at_an_http_error_or_a_usage_error(service, tmp_path) -> None:
    proc = run_curl_example(f"{service}/nothing", home=tmp_path)
    assert proc.returncode == 22, (proc.returncode, proc.stderr)
    assert proc.stdout == "GET /v1/publications?limit=2\n" and "404" in proc.stderr
    for args, extra in (((), {}), (("ftp://pubdex.example.org",), {}), ((service, service), {})):
        proc = run_curl_example(*args, home=tmp_path, **extra)
        assert proc.returncode == 2 and proc.stdout == "", (args, proc.stdout, proc.stderr)
        assert "usage: examples/curl.sh [BASE_URL]" in proc.stderr and "pubdex.example.org" in proc.stderr


@pytest.mark.parametrize("page_size", [1, 100])
def test_the_python_example_writes_the_persons_publications_as_csv(admin, dataset, service, tmp_path,
                                                                   page_size: int) -> None:
    d = dataset
    authored = sorted({d.main, d.canonical[d.duplicates[0]]})
    assert authored == [row["pub_id"] for row in admin.execute(
        "SELECT pub_id FROM biblio.api_v1_publication_people WHERE person_id = %s ORDER BY pub_id",
        (d.ada,)).fetchall()], "Ada wrote the main publication and the duplicate group's kept one"

    proc = run_python_example("--base-url", f"{service}/", "--person", str(d.ada), "--page-size", str(page_size),
                              cwd=tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == f"person_publications.py: 2 publications of {d.name(d.ada)}\n"
    rows = list(csv.DictReader(io.StringIO(proc.stdout, newline="")))
    assert list(rows[0]) == COLUMNS
    assert [int(row["id"]) for row in rows] == authored
    assert rows == [expected_row(fetch(f"{service}/v1/publications/{pub_id}")[1]) for pub_id in authored]
    main = next(row for row in rows if int(row["id"]) == d.main)
    assert main == {
        "id": str(d.main), "doi": f"10.5555/snapshots-{d.slug}-main", "title": d.title("main"), "year": "2024",
        "venue": "Journal of Synthetic Metadata", "title_source": "crossref", "year_source": "orcid",
        "venue_source": "crossref", "sources": "crossref+orcid",
    }

    output = tmp_path / "ada.csv"
    to_file = run_python_example("--base-url", service, "--person", str(d.ada), "--output", str(output),
                                 cwd=tmp_path)
    assert to_file.returncode == 0 and to_file.stdout == "", to_file.stderr
    assert output.read_text(encoding="utf-8") == proc.stdout


def test_the_python_example_counts_a_single_publication_in_the_singular(admin, dataset, service,
                                                                         tmp_path) -> None:
    d = dataset
    assert [d.main] == [row["pub_id"] for row in admin.execute(
        "SELECT pub_id FROM biblio.api_v1_publication_people WHERE person_id = %s", (d.zed,)).fetchall()], \
        "Zed wrote the main publication alone"

    proc = run_python_example("--base-url", service, "--person", str(d.zed), cwd=tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == f"person_publications.py: 1 publication of {d.name(d.zed)}\n"
    assert [int(row["id"]) for row in csv.DictReader(io.StringIO(proc.stdout, newline=""))] == [d.main]


def test_the_python_example_reports_api_errors_and_usage_errors(dataset, service, tmp_path) -> None:
    for person in (MAX_ID, dataset.bert):  # no such person; a person the roster marks external
        proc = run_python_example("--base-url", service, "--person", str(person), "--output", "out.csv",
                                  cwd=tmp_path)
        assert proc.returncode == 1 and proc.stdout == "", proc.stderr
        assert proc.stderr == f"person_publications.py: GET /v1/people/{person} answered 404: {NOT_FOUND}\n"
        assert not (tmp_path / "out.csv").exists(), "no file is written after an error"

    nobody = free_port()
    with network_guard.serving_locally(nobody):
        proc = run_python_example("--base-url", f"http://127.0.0.1:{nobody}", "--person", "1", cwd=tmp_path)
    assert proc.returncode == 1 and proc.stderr.startswith(f"person_publications.py: cannot reach http://127.0.0.1:{nobody}")

    for args in ((), ("--base-url", service), ("--base-url", "ftp://pubdex.example.org", "--person", "1"),
                 ("--base-url", service, "--person", "0"), ("--base-url", service, "--person", "1", "--page-size", "101")):
        proc = run_python_example(*args, cwd=tmp_path)
        assert proc.returncode == 2 and proc.stdout == "" and "usage: person_publications.py" in proc.stderr, args
