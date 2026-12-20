"""Diagnose one failed job with a single LLM call.

    flaky-diagnose 116754607629          one job's verdict, for trying prompts and models

The v0 agent: reduced log + diff + history in one prompt, one strict-JSON verdict out. When
the reply fails validation, the errors are sent back for one repair round before giving up —
malformed output is common and one retry is cheap; two would hide a bad prompt.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from flaky_agent.data.show import TIMESTAMP_RE
from flaky_agent.data.storage import Store
from flaky_agent.engine.case import Case, MissingEvidence, load_case
from flaky_agent.engine.llm import LLMClient, Usage
from flaky_agent.engine.network import gradle_timeout_verdict, maven_test_timeout_verdict
from flaky_agent.engine.prompt import SYSTEM_PROMPT, user_prompt
from flaky_agent.engine.reduce import reduce_log
from flaky_agent.engine.taxonomy import check


class DiagnosisError(Exception):
    """The model's reply never became a valid verdict, even after the repair round."""

    def __init__(self, message: str, *, usage: Usage | None = None, model: str = ""):
        super().__init__(message)
        self.usage = usage
        self.model = model


@dataclass(frozen=True)
class Diagnosis:
    verdict: dict
    usage: Usage
    model: str


def parse_verdict(text: str) -> dict:
    """The JSON object in a reply, tolerating markdown fences or stray prose around it."""
    if not isinstance(text, str):
        raise DiagnosisError("reply did not contain text")
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise DiagnosisError(f"no JSON object in the reply: {text[:200]!r}")
    try:
        return json.loads(text[start : end + 1])
    except json.JSONDecodeError as exc:
        raise DiagnosisError(f"reply is not valid JSON: {exc}: {text[:200]!r}") from exc


def _validate_reply(text: str, log_lines: dict[int, str]) -> tuple[dict, list[str]]:
    try:
        verdict = parse_verdict(text)
    except DiagnosisError as exc:
        return {}, [str(exc)]
    evidence = verdict.get("evidence")
    if isinstance(evidence, list):
        for item in evidence:
            if isinstance(item, dict) and item.keys() == {"line"}:
                number = item["line"]
                if type(number) is int and number in log_lines:
                    item["quote"] = log_lines[number]
    return verdict, check(verdict, log_lines=log_lines)


SUMMARY_ERROR = re.compile(r"##\[error\]Failed or cancelled jobs:\s*(.+)")
JOB_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")


def _forwarded_failure(case: Case) -> tuple[int, str, str] | None:
    if len(case.failed_steps) != 1:
        return None
    for number, raw_line in reversed(list(enumerate(case.log.splitlines(), 1))):
        line = TIMESTAMP_RE.sub("", raw_line)
        match = SUMMARY_ERROR.fullmatch(line.strip())
        if match:
            return number, line, match[1].strip()
    return None


def diagnose(store: Store, client: LLMClient | None, case: Case) -> Diagnosis:
    source = None
    forwarded = _forwarded_failure(case)
    if forwarded:
        number, quote, name = forwarded
        source_id = store.failed_sibling(case.job_id, name) if JOB_NAME.fullmatch(name) else None
        if source_id is not None:
            try:
                source = load_case(store, source_id)
            except MissingEvidence:
                pass
        if source is None or _forwarded_failure(source):
            return Diagnosis(
                verdict={
                    "is_flaky": "uncertain",
                    "category": "Other",
                    "root_cause": "",
                    "action": "",
                    "justification": "This job reports another job's failure without its cause.",
                    "evidence": [{"line": number, "quote": quote}],
                    "uncertain": True,
                    "note": f"Inspect the log of the reported job(s): {name}.",
                },
                usage=Usage(0, 0),
                model="local-summary-check",
            )

    target = source or case
    timeout = gradle_timeout_verdict(target) or maven_test_timeout_verdict(target)
    if timeout is not None:
        result = Diagnosis(timeout, Usage(0, 0), model="local-network-check")
    elif client is None:
        owned_client = LLMClient.from_env()
        try:
            result = _diagnose_with_model(owned_client, target)
        finally:
            owned_client.close()
    else:
        result = _diagnose_with_model(client, target)

    if source is not None:
        note = f"Evidence lines refer to source job {source.job_id} ({source.name})."
        result.verdict["note"] = f"{note} {result.verdict['note']}".strip()
    return result


def _diagnose_with_model(client: LLMClient, case: Case) -> Diagnosis:
    reduced_log = reduce_log(case.log, failed_step_windows=case.failed_step_windows)
    log_lines = {}
    for row in reduced_log.splitlines():
        number, _, quote = row.lstrip().partition("  ")
        if number.isdecimal():
            log_lines[int(number)] = quote
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt(case, reduced_log)},
    ]
    reply = client.complete(messages)
    usage = reply.usage
    verdict, errors = _validate_reply(reply.text, log_lines)
    if errors:
        # A malformed reply and a broken verdict both get one repair attempt.
        messages += [
            {"role": "assistant", "content": reply.text or ""},
            {"role": "user", "content":
                f"Your answer breaks the rules: {'; '.join(errors)}. "
                "Return the corrected JSON object only."},
        ]
        reply = client.complete(messages)
        usage = Usage(usage.prompt_tokens + reply.usage.prompt_tokens,
                      usage.completion_tokens + reply.usage.completion_tokens)
        verdict, errors = _validate_reply(reply.text, log_lines)
        if errors:
            raise DiagnosisError(
                f"verdict still invalid after repair: {'; '.join(errors)}",
                usage=usage, model=reply.model,
            )
    return Diagnosis(verdict=verdict, usage=usage, model=reply.model)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Diagnose one failed job.")
    parser.add_argument("job_id", type=int)
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    args = parser.parse_args(argv)

    store = Store(args.data_dir)
    try:
        result = diagnose(store, None, load_case(store, args.job_id))
    finally:
        store.close()
    print(json.dumps(result.verdict, indent=2, ensure_ascii=False))
    print(f"{result.usage.prompt_tokens} + {result.usage.completion_tokens} tokens "
          f"({result.model})", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
