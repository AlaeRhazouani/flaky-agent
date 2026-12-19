"""Diagnose a completed GitHub Actions attempt using a temporary archive."""

import argparse
import json
import logging
import os
import re
from dataclasses import dataclass
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from dotenv import load_dotenv

from flaky_agent.data.collector import FAILED, Collector
from flaky_agent.data.github import GitHubClient, NotFound
from flaky_agent.data.storage import Store
from flaky_agent.engine.case import MissingEvidence, load_case
from flaky_agent.engine.diagnose import DiagnosisError, diagnose
from flaky_agent.engine.llm import LLMClient, LLMError

REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/(?!\.{1,2}$)[A-Za-z0-9_.-]+")
log = logging.getLogger(__name__)
HISTORY_RUNS = 5
DEFAULT_LIMIT = 5


@dataclass(frozen=True)
class JobResult:
    job_id: int
    name: str
    verdict: dict | None = None
    model: str = ""
    tokens: int = 0
    error: str = ""


def _jobs(client: GitHubClient, repo: str, run_id: int, attempt: int) -> list[dict]:
    return list(client.paginate(
        f"/repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs",
        {"per_page": 30}, key="jobs",
    ))


def _collect_history(client: GitHubClient, store: Store, repo: str, run: dict) -> None:
    response = client.get_json(
        f"/repos/{repo}/actions/workflows/{run['workflow_id']}/runs",
        {"status": "completed", "event": run["event"],
         "created": f"<{run['created_at']}", "per_page": HISTORY_RUNS},
    )
    for previous in response["workflow_runs"][:HISTORY_RUNS]:
        if previous["id"] == run["id"] or previous["created_at"] >= run["created_at"]:
            continue
        attempt = previous["run_attempt"]
        try:
            jobs = _jobs(client, repo, previous["id"], attempt)
        except NotFound:
            continue
        store.upsert_run(repo, previous)
        for job in jobs:
            store.upsert_job(repo, {**job, "run_attempt": attempt}, None)
    # Store.prior_job_attempts checks the completion cutoff of each diagnosis.


def diagnose_run(
    github: GitHubClient,
    store: Store,
    repo: str,
    run_id: int,
    attempt: int,
    *,
    limit: int = DEFAULT_LIMIT,
    llm: LLMClient | None = None,
) -> tuple[list[JobResult], int]:
    """Collect only this attempt's failed logs, up to the configured limit."""
    if not REPOSITORY.fullmatch(repo) or min(run_id, attempt, limit) < 1:
        raise ValueError("Expected owner/repo and positive run, attempt and limit values")
    run = github.get_json(f"/repos/{repo}/actions/runs/{run_id}/attempts/{attempt}")
    if run.get("status") != "completed":
        raise ValueError("The selected workflow attempt has not completed")
    store.upsert_run(repo, {**run, "run_attempt": attempt})
    jobs = _jobs(github, repo, run_id, attempt)
    failed = [job for job in jobs if job.get("conclusion") in FAILED]
    selected = failed[:limit]
    if not selected:
        return [], 0

    # Index siblings first for the summary-job resolver.
    for job in jobs:
        store.upsert_job(repo, {**job, "run_attempt": attempt}, None)
    collector = Collector(github, store)
    errors = {}
    for job in selected:
        try:
            status = collector.fetch_log(repo, job["id"])
            store.upsert_job(repo, {**job, "run_attempt": attempt}, status)
        except (httpx.HTTPError, RuntimeError):
            errors[job["id"]] = "Log download failed"
    for sha in {job.get("head_sha") or run.get("head_sha") for job in selected} - {None, ""}:
        try:
            collector.fetch_commit(repo, sha)
        except (httpx.HTTPError, RuntimeError):
            log.warning("Commit diff unavailable for %s", sha)
    try:
        _collect_history(github, store, repo, run)
    except (NotFound, httpx.HTTPError, RuntimeError):
        log.warning("Earlier workflow history unavailable")

    results = []
    for job in selected:
        job_id, name = job["id"], job["name"]
        if job_id in errors:
            results.append(JobResult(job_id, name, error=errors[job_id]))
            continue
        try:
            result = diagnose(store, llm, load_case(store, job_id))
            results.append(JobResult(
                job_id, name, result.verdict, result.model, result.usage.total_tokens,
            ))
        except SystemExit:
            results.append(JobResult(job_id, name, error="LLM configuration required"))
        except (MissingEvidence, DiagnosisError, LLMError, httpx.HTTPError, RuntimeError) as exc:
            results.append(JobResult(job_id, name, error=type(exc).__name__))
    return results, len(failed)


def render_summary(
    repo: str, run_id: int, attempt: int, results: list[JobResult], total_failed: int,
) -> str:
    lines = [
        "# Flaky Agent", "",
        f"[Workflow run {run_id}](https://github.com/{repo}/actions/runs/{run_id})"
        f" · Attempt {attempt}",
        "", f"Analysed {len(results)} of {total_failed} failed jobs.", "",
    ]
    for result in results:
        lines.append(f"### [Job {result.job_id}]"
                     f"(https://github.com/{repo}/actions/runs/{run_id}/job/{result.job_id})")
        data = {"job": result.name}
        if result.verdict is None:
            data["error"] = result.error
        else:
            data.update({key: value for key, value in result.verdict.items() if key != "evidence"})
            data["evidence_lines"] = [item["line"] for item in result.verdict["evidence"]]
            data.update(model=result.model, tokens=result.tokens)
        lines.extend(["", "<pre>" + escape(json.dumps(data, indent=2, ensure_ascii=False))
                      + "</pre>", ""])
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Diagnose a GitHub Actions workflow attempt.")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--attempt", type=int, required=True)
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    args = parser.parse_args(argv)
    if not REPOSITORY.fullmatch(args.repo) or min(args.run_id, args.attempt, args.limit) < 1:
        parser.error("Provide owner/repo and positive IDs and limit")
    load_dotenv()
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        parser.error("GITHUB_TOKEN is required for live log access")
    with TemporaryDirectory(prefix="flaky-agent-") as directory, GitHubClient(token) as github:
        store = Store(Path(directory))
        try:
            results, total = diagnose_run(
                github, store, args.repo, args.run_id, args.attempt, limit=args.limit,
            )
        finally:
            store.close()
    summary = render_summary(args.repo, args.run_id, args.attempt, results, total)
    destination = os.environ.get("GITHUB_STEP_SUMMARY")
    if destination:
        with Path(destination).open("a", encoding="utf-8") as stream:
            stream.write(summary)
    else:
        print(summary, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
