"""Load everything the agent may consult about one failed job: the case file.

Evidence follows the labeling guide: the log is the one of the **first failed attempt** —
the moment a developer (or the agent) first sees the failure — while attempts, rerun stats
and the commit diff are context. All of it comes from the crawler's Store; nothing is
fetched live, so a diagnosis is reproducible and costs nothing but tokens.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from flaky_agent.data.reruns import rerun_stats
from flaky_agent.data.show import failed_steps
from flaky_agent.data.storage import Store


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
    # "attempt 2: success", oldest first; the diagnosed attempt is included.
    attempt_lines: list[str]
    failed_steps: list[str]
    rerun: dict  # delay_seconds, total_reruns, reruns_before_success (reruns.py)
    files: list[dict]  # commit files: filename, status, additions, deletions, patch
    log: str


def load_case(store: Store, job_id: int) -> Case:
    job = store.job(job_id)
    if job is None:
        raise MissingEvidence(f"job {job_id} is not in the dataset")
    if not store.log_path(job["repo"], job_id).exists():
        raise MissingEvidence(f"log of job {job_id} expired before it was collected")

    raw = json.loads(job["raw"])
    run = store.run(job["repo"], job["run_id"])
    head_sha = raw.get("head_sha") or (run["head_sha"] if run else None)
    commit = store.read_commit(job["repo"], head_sha) if head_sha else None

    attempts = store.attempts(job["repo"], job["run_id"], job["name"])
    attempt_lines = [
        f"attempt {a.get('run_attempt', n)}: {a.get('conclusion')}"
        for n, a in enumerate(attempts, 1)
    ]
    return Case(
        job_id=job_id,
        repo=job["repo"],
        run_id=job["run_id"],
        name=job["name"],
        attempt=job["run_attempt"],
        event=run["event"] if run else "",
        head_branch=run["head_branch"] if run else "",
        attempt_lines=attempt_lines,
        failed_steps=failed_steps(job["raw"]),
        rerun=rerun_stats(attempts),
        files=commit.get("files", []) if commit else [],
        log=store.read_log(job["repo"], job_id).decode("utf-8", "replace"),
    )
