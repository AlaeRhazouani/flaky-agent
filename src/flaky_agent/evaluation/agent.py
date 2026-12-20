"""Evaluate the agent on a labelled sample with resumable per-job results."""

import argparse
import csv
import hashlib
import json
import os
import time
from collections import Counter
from pathlib import Path

import httpx
from dotenv import load_dotenv

from flaky_agent.data.storage import Store
from flaky_agent.engine.case import MissingEvidence, load_case
from flaky_agent.engine.diagnose import DiagnosisError, diagnose
from flaky_agent.engine.llm import LLMError, request_limits_from_env

REFERENCE_LABELS = {"flaky", "not_flaky", "unknown"}
DECISIONS = {"flaky", "not_flaky"}


def read_sample(path: Path) -> list[dict]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    seen = set()
    for row in rows:
        job_id = int(row["job_id"])
        if job_id <= 0 or job_id in seen or row["label"] not in REFERENCE_LABELS:
            raise ValueError(f"Invalid or duplicate sample row for job {job_id}")
        seen.add(job_id)
    return rows


def _ratio(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def metrics(rows: list[dict]) -> dict:
    predictions = Counter(
        row["verdict"]["is_flaky"] if row.get("verdict") is not None else "error"
        for row in rows
    )
    known = [row for row in rows if row["reference"] in DECISIONS]
    matrix = Counter(
        (row["reference"], row["verdict"]["is_flaky"] if row.get("verdict") else "error")
        for row in known
    )
    tp = matrix["flaky", "flaky"]
    fp = matrix["not_flaky", "flaky"]
    tn = matrix["not_flaky", "not_flaky"]
    fn = matrix["flaky", "not_flaky"]
    positives = sum(row["reference"] == "flaky" for row in known)
    negatives = len(known) - positives
    decided = tp + tn + fp + fn
    token_rows = [row for row in rows if row["prompt_tokens"] is not None]
    scores = {
        "total": len(rows),
        "predictions": dict(predictions),
        "known_reference": len(known),
        "unknown_reference": len(rows) - len(known),
        "coverage": _ratio(predictions["flaky"] + predictions["not_flaky"], len(rows)),
        "known_coverage": _ratio(decided, len(known)),
        "confusion_matrix": {
            actual: {pred: matrix[actual, pred] for pred in (
                "flaky", "not_flaky", "uncertain", "error",
            )}
            for actual in ("flaky", "not_flaky")
        },
        "precision_flaky": _ratio(tp, tp + fp),
        "recall_flaky": _ratio(tp, positives),
        "f1_flaky": _ratio(2 * tp, positives + tp + fp),
        "accuracy_all_known": _ratio(tp + tn, len(known)),
        "accuracy_decided": _ratio(tp + tn, decided),
        "false_positive_rate": _ratio(fp, negatives),
        "usage": {
            "prompt_tokens": sum(row["prompt_tokens"] for row in token_rows),
            "completion_tokens": sum(row["completion_tokens"] for row in token_rows),
            "rows_with_known_tokens": len(token_rows),
            "rows_with_unknown_tokens": len(rows) - len(token_rows),
        },
        "total_seconds": sum(row["seconds"] for row in rows),
    }
    # These references can be added after independent human adjudication.
    for field in ("category", "root_cause", "action"):
        labelled = [row for row in rows if row.get("reference_" + field)]
        correct = sum(
            bool(row.get("verdict")) and row["verdict"].get(field) == row["reference_" + field]
            for row in labelled
        )
        scores[field + "_accuracy"] = _ratio(correct, len(labelled))
        scores[field + "_reference_count"] = len(labelled)
    return scores


def evaluate_job(store: Store, row: dict) -> dict:
    job_id = int(row["job_id"])
    result = {
        "job_id": job_id, "repo": row["repo"], "reference": row["label"],
        "verdict": None, "model": "", "prompt_tokens": None, "completion_tokens": None,
        "error": "",
    }
    for field in ("category", "root_cause", "action"):
        if row.get(field):
            result["reference_" + field] = row[field]
    start = time.monotonic()
    try:
        case = load_case(store, job_id)
        if case.repo != row["repo"]:
            raise ValueError("Sample repository does not match stored evidence")
        diagnosis = diagnose(store, None, case)
        result.update(
            verdict=diagnosis.verdict, model=diagnosis.model,
            prompt_tokens=diagnosis.usage.prompt_tokens,
            completion_tokens=diagnosis.usage.completion_tokens,
        )
    except MissingEvidence:
        result.update(error="MissingEvidence", prompt_tokens=0, completion_tokens=0)
    except DiagnosisError as exc:
        result["error"] = type(exc).__name__
        if exc.usage is not None:
            result.update(
                model=exc.model, prompt_tokens=exc.usage.prompt_tokens,
                completion_tokens=exc.usage.completion_tokens,
            )
    except SystemExit:
        result.update(error="LLM configuration required", prompt_tokens=0, completion_tokens=0)
    except (ValueError, LLMError, RuntimeError, httpx.HTTPError) as exc:
        result["error"] = type(exc).__name__
    result["seconds"] = round(time.monotonic() - start, 3)
    return result


def configuration(sample: Path, data_dir: Path) -> dict:
    digest = hashlib.sha256()
    package = Path(__file__).resolve().parents[1]
    for folder in ("data", "engine", "evaluation"):
        for file in sorted((package / folder).glob("*.py")):
            digest.update(file.name.encode())
            digest.update(file.read_bytes())
    return {
        "sample_sha256": hashlib.sha256(sample.read_bytes()).hexdigest(),
        "engine_sha256": digest.hexdigest(),
        "data_dir": str(data_dir.resolve()),
        "llm_model": os.environ.get("LLM_MODEL"),
        "llm_limits": request_limits_from_env(),
        "model_endpoint_sha256": hashlib.sha256(
            os.environ.get("LLM_BASE_URL", "").encode()
        ).hexdigest(),
    }


def checkpoint(path: Path, report: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix(path.suffix + ".tmp")
    pending.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    pending.replace(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate the agent on a labelled sample.")
    parser.add_argument("--sample", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("limit must be positive")
    load_dotenv()
    if not (args.data_dir / "github.sqlite").is_file():
        parser.error("The data directory must contain github.sqlite")
    sample = read_sample(args.sample)
    config = configuration(args.sample, args.data_dir)
    report = {"configuration": config, "sample_size": len(sample), "jobs": [], "metrics": {}}
    if args.output.exists():
        report = json.loads(args.output.read_text(encoding="utf-8"))
        if report["configuration"] != config:
            parser.error("Existing report uses different inputs or engine; choose a new output")
    done = {row["job_id"] for row in report["jobs"]}
    pending = [row for row in sample if int(row["job_id"]) not in done]
    store = Store(args.data_dir)
    try:
        for row in pending[:args.limit]:
            result = evaluate_job(store, row)
            report["jobs"].append(result)
            report["metrics"] = metrics(report["jobs"])
            checkpoint(args.output, report)
    finally:
        store.close()
    report["metrics"] = metrics(report["jobs"])
    checkpoint(args.output, report)
    print(json.dumps(report["metrics"], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
