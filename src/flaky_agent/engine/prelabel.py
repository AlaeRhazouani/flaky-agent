"""Draft cause/action labels for the whole sample, for the annotators to review.

    flaky-prelabel                    the jobs of labels/sample.csv into labels/draft.csv
    flaky-prelabel --limit 5          a smoke run first; resumable, so Ctrl-C is safe

One row per job in the annotators' own format (same first columns as labels/<name>.csv),
plus the evidence a reviewer needs to check the proposal: the verdict's is_flaky,
justification and quoted log lines. Token usage is written per job for the RQ4 cost model.
See docs/agent-design.md, D7 (pre-labeling) and D8 (resume, fail-soft).
"""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

from flaky_agent.data.storage import Store
from flaky_agent.engine.case import MissingEvidence, load_case
from flaky_agent.engine.diagnose import diagnose
from flaky_agent.engine.llm import LLMClient

DRAFT_COLUMNS = [
    "job_id", "repo", "category", "root_cause", "action", "uncertain", "note",
    "is_flaky", "justification", "evidence", "model",
]
USAGE_COLUMNS = ["job_id", "status", "prompt_tokens", "completion_tokens", "total_tokens",
                 "model", "error"]
EVIDENCE_CAP = 10  # evidence lines kept per draft row
QUOTE_CAP = 200  # characters per quoted line, as in flaky-show


def evidence_text(verdict: dict) -> str:
    items = verdict.get("evidence") or []
    if not isinstance(items, list):
        return ""
    kept = [f"line {e.get('line')}: {str(e.get('quote', ''))[:QUOTE_CAP]}"
            for e in items[:EVIDENCE_CAP] if isinstance(e, dict)]
    return " | ".join(kept)


def draft_row(job_id: int, repo: str, result) -> list[str]:
    v = result.verdict
    uncertain = "yes" if v.get("uncertain") or v.get("is_flaky") == "uncertain" else "no"
    return [
        job_id, repo, v.get("category", ""), v.get("root_cause", ""), v.get("action", ""),
        uncertain, v.get("note", ""), v.get("is_flaky", ""),
        v.get("justification", ""), evidence_text(v), result.model,
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Draft labels for the sample.")
    parser.add_argument("--sample", type=Path, default=Path("labels/sample.csv"))
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--draft", type=Path, default=Path("labels/draft.csv"))
    parser.add_argument("--usage", type=Path, default=Path("labels/prelabel_usage.csv"))
    parser.add_argument("--limit", type=int, help="stop after this many new jobs")
    args = parser.parse_args(argv)

    with open(args.sample, newline="", encoding="utf-8") as f:
        sample = [(int(row["job_id"]), row["repo"]) for row in csv.DictReader(f)]

    done: set[int] = set()
    if args.draft.exists():
        with open(args.draft, newline="", encoding="utf-8") as f:
            done = {int(row["job_id"]) for row in csv.DictReader(f)}
    pending = [(jid, repo) for jid, repo in sample if jid not in done]
    if args.limit:
        pending = pending[: args.limit]

    client = LLMClient.from_env()
    store = Store(args.data_dir)
    ok = errors = 0
    fresh = not args.draft.exists()
    try:
        args.draft.parent.mkdir(parents=True, exist_ok=True)
        # Append mode: rows survive on disk as soon as they are written (D8).
        with open(args.draft, "a", newline="", encoding="utf-8") as draft_f, \
                open(args.usage, "a", newline="", encoding="utf-8") as usage_f:
            draft = csv.writer(draft_f)
            usage = csv.writer(usage_f)
            if fresh:
                draft.writerow(DRAFT_COLUMNS)
            if usage_f.tell() == 0:
                usage.writerow(USAGE_COLUMNS)
            for job_id, repo in pending:
                try:
                    result = diagnose(store, client, load_case(store, job_id))
                    draft.writerow(draft_row(job_id, repo, result))
                    usage.writerow([job_id, "ok", result.usage.prompt_tokens,
                                    result.usage.completion_tokens, result.usage.total_tokens,
                                    result.model, ""])
                    ok += 1
                except Exception as exc:  # one job must not cost the batch (D8)
                    kind = "missing evidence" if isinstance(exc, MissingEvidence) else "error"
                    usage.writerow([job_id, kind, 0, 0, 0, client.model, str(exc)[:200]])
                    errors += 1
                    print(f"job {job_id}: {exc}", file=sys.stderr)
                draft_f.flush()
                usage_f.flush()
    finally:
        store.close()
        client.close()
    print(f"{ok} drafted, {errors} failed, {len(done)} already done, "
          f"{len(sample) - ok - errors - len(done)} left", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
