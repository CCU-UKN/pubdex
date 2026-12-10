"""The example clients of examples/, read but not run.

tests/integration/test_examples_integration.py runs both against the read
service on a disposable database (stage 5). These checks hold what their
headers promise without a service: the Python example imports nothing but
Python's standard library and parses as Python 3.9; the shell example is a
POSIX sh script that the system's sh accepts; both are executable and name
no host but example.org.
"""
from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
CURL_EXAMPLE = EXAMPLES / "curl.sh"
PYTHON_EXAMPLE = EXAMPLES / "person_publications.py"


def test_the_examples_are_the_two_executable_clients() -> None:
    assert sorted(path.name for path in EXAMPLES.iterdir() if path.name != "__pycache__") == [
        "curl.sh", "person_publications.py"]
    for path in (CURL_EXAMPLE, PYTHON_EXAMPLE):
        assert os.access(path, os.X_OK), path


def test_the_python_example_needs_only_the_standard_library_of_python_3_9() -> None:
    source = PYTHON_EXAMPLE.read_text(encoding="utf-8")
    assert source.startswith("#!/usr/bin/env python3\n")
    tree = ast.parse(source, feature_version=(3, 9))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "no relative import"
            imported.add(node.module.split(".")[0])
    assert imported == {"argparse", "csv", "json", "sys", "urllib"}
    assert imported <= set(sys.stdlib_module_names)


def test_the_curl_example_is_a_posix_shell_script() -> None:
    source = CURL_EXAMPLE.read_text(encoding="utf-8")
    assert source.startswith("#!/bin/sh\n") and "\nset -eu\n" in source
    assert "[[" not in source and "local " not in source and "function " not in source, "no bash syntax"
    sh = shutil.which("sh")
    assert sh, "a POSIX shell"
    proc = subprocess.run([sh, "-n", str(CURL_EXAMPLE)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize("path", [CURL_EXAMPLE, PYTHON_EXAMPLE], ids=lambda path: path.name)
def test_the_examples_name_no_host_but_example_org(path: Path) -> None:
    hosts = set(re.findall(r"https?://([A-Za-z0-9][A-Za-z0-9.-]*)", path.read_text(encoding="utf-8")))
    assert hosts == {"pubdex.example.org"}
