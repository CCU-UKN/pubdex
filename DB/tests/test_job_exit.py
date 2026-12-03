"""A job's error count becomes its exit status.

The scheduled runner records a success only for exit status 0. A command that
catches per-item failures and carries on has to report them through its exit
status, or a run in which every item failed is recorded as a success and the
job is skipped until it is stale again.
"""
from __future__ import annotations

import logging

import pytest

from people_pubs.sync.job_exit import exit_if_errors


@pytest.mark.parametrize("errors", [None, 0])
def test_no_error_is_success(errors):
    assert exit_if_errors(errors, job="example_job") is None


@pytest.mark.parametrize("errors", [1, 21])
def test_any_error_exits_1_and_says_why(errors, caplog):
    caplog.set_level(logging.ERROR, logger="people_pubs.job_exit")
    with pytest.raises(SystemExit) as exc:
        exit_if_errors(errors, job="example_job", detail="pub_ids 3, 4")
    assert exc.value.code == 1
    assert f"example_job: {errors} item(s) failed (pub_ids 3, 4)" in caplog.text
