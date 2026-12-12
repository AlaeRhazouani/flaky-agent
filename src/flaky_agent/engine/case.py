"""Load everything the agent may consult about one failed job: the case file.

Use the log of the selected failed attempt, its commit diff and comparable job outcomes
that were already available at that point. Rerun outcomes from the target run belong to
evaluation. All sources come from the crawler's Store.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta

from flaky_agent.data.collector import FAILED
from flaky_agent.data.storage import Store

HISTORY_LIMIT = 5


class MissingEvidence(Exception):
    """A needed piece of evidence is not in the dataset (e.g. an expired log)."""


@dataclass(frozen=True)
class Case:
    job_id: int
    repo: str
    run_id: int
    name: str
    attempt: int  # the diagnosed attempt: the first failed one
    event: str
    head_branch: str
    history: list[str]
    failed_steps: list[str]
    files: list[dict]  # commit files: filename, status, additions, deletions, patch
    log: str
    failed_step_windows: tuple[tuple[datetime, datetime], ...] = ()


def load_case(store: Store, job_id: int) -> Case:
    job = store.job(job_id)
    if job is None:
        raise MissingEvidence(f"job {job_id} is not in the dataset")
    if job["conclusion"] not in FAILED:
        raise MissingEvidence(f"job {job_id} is not a failed attempt")
    if not store.log_path(job["repo"], job_id).exists():
        raise MissingEvidence(f"log of job {job_id} expired before it was collected")

    raw = json.loads(job["raw"])
    run = store.run(job["repo"], job["run_id"])
    head_sha = raw.get("head_sha") or (run["head_sha"] if run else None)
    commit = store.read_commit(job["repo"], head_sha) if head_sha else None

    history = []
    if run is not None and run["workflow_id"] is not None and job["completed_at"]:
        prior = store.prior_job_attempts(job, run["workflow_id"], limit=HISTORY_LIMIT)
        history = [
            f"run {row['run_id']}, attempt {row['run_attempt']}: "
            f"{row['conclusion']} ({row['completed_at']})"
            for row in prior
        ]
    steps = [step for step in raw.get("steps", []) if step.get("conclusion") in FAILED]
    windows = []
    for step in steps:
        try:
            start = datetime.fromisoformat(step.get("started_at") or "")
            end = datetime.fromisoformat(step.get("completed_at") or "")
        except (TypeError, ValueError):
            continue
        if start.tzinfo is not None and end.tzinfo is not None and start <= end:
            # Step timestamps are rounded to seconds, whereas log lines have fractions.
            windows.append((start, end + timedelta(seconds=1)))
    return Case(
        job_id=job_id,
        repo=job["repo"],
        run_id=job["run_id"],
        name=job["name"],
        attempt=job["run_attempt"],
        event=run["event"] if run else "",
        head_branch=run["head_branch"] if run else "",
        history=history,
        failed_steps=[step["name"] for step in steps],
        files=commit.get("files", []) if commit else [],
        log=store.read_log(job["repo"], job_id).decode("utf-8", "replace"),
        failed_step_windows=tuple(windows),
    )
