"""Turn a job's error count into its exit status.

The scheduled runner (people_pubs.sync.refresh_state_runner) decides whether
a job succeeded from its exit status alone: 0 records a success and moves the
job's staleness clock, anything else records an error and leaves the job due.
An ingestion command catches the failure of a single item and carries on, so
that one bad record does not abandon a batch. Without an exit status that
reflects those failures, a run in which every item failed would still exit 0,
be recorded as a success, and the staleness gate would then skip the job for
a whole window.

A command calls exit_if_errors() at the end of main(): a batch with any
failed item exits 1, the runner records an error, and the job stays due.
"""
from __future__ import annotations

import logging
from typing import Optional

LOGGER = logging.getLogger("people_pubs.job_exit")


def exit_if_errors(errors: Optional[int], *, job: str, detail: str = "") -> None:
    """Raise SystemExit(1) when errors is not zero.

    errors may be None for a run that had nothing to do; that is a success.
    """
    if not errors:
        return
    suffix = f" ({detail})" if detail else ""
    LOGGER.error(
        "%s: %d item(s) failed%s; exiting with status 1 so that the run is recorded as failed and stays due",
        job,
        int(errors),
        suffix,
    )
    raise SystemExit(1)
