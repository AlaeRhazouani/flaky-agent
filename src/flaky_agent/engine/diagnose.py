"""Diagnose one failed job with a single LLM call.

    flaky-diagnose 116754607629          one job's verdict, for trying prompts and models

The v0 agent: reduced log + diff + history in one prompt, one strict-JSON verdict out. When
the reply fails validation, the errors are sent back for one repair round before giving up —
malformed output is common and one retry is cheap; two would hide a bad prompt.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path

from flaky_agent.data.storage import Store
from flaky_agent.engine.case import Case, load_case
from flaky_agent.engine.llm import LLMClient, Usage
from flaky_agent.engine.prompt import SYSTEM_PROMPT, user_prompt
from flaky_agent.engine.reduce import reduce_log
from flaky_agent.engine.taxonomy import check


class DiagnosisError(Exception):
    """The model's reply never became a valid verdict, even after the repair round."""


@dataclass(frozen=True)
class Diagnosis:
    verdict: dict
    usage: Usage
    model: str


def parse_verdict(text: str) -> dict:
    """The JSON object in a reply, tolerating markdown fences or stray prose around it."""
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise DiagnosisError(f"no JSON object in the reply: {text[:200]!r}")
    try:
        return json.loads(text[start : end + 1])
    except json.JSONDecodeError as exc:
        raise DiagnosisError(f"reply is not valid JSON: {exc}: {text[:200]!r}") from exc


def diagnose(store: Store, client: LLMClient, case: Case) -> Diagnosis:
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt(case, reduce_log(case.log))},
    ]
    reply = client.complete(messages)
    usage = reply.usage
    verdict = parse_verdict(reply.text)
    errors = check(verdict)
    if errors:
        # One repair round: the model sees exactly which taxonomy rules it broke.
        messages += [
            {"role": "assistant", "content": reply.text},
            {"role": "user", "content":
                f"Your answer breaks the rules: {'; '.join(errors)}. "
                "Return the corrected JSON object only."},
        ]
        reply = client.complete(messages)
        usage = Usage(usage.prompt_tokens + reply.usage.prompt_tokens,
                      usage.completion_tokens + reply.usage.completion_tokens)
        verdict = parse_verdict(reply.text)
        errors = check(verdict)
        if errors:
            raise DiagnosisError(f"verdict still invalid after repair: {'; '.join(errors)}")
    return Diagnosis(verdict=verdict, usage=usage, model=reply.model)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Diagnose one failed job.")
    parser.add_argument("job_id", type=int)
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    args = parser.parse_args(argv)

    client = LLMClient.from_env()
    store = Store(args.data_dir)
    try:
        result = diagnose(store, client, load_case(store, args.job_id))
    finally:
        store.close()
        client.close()
    print(json.dumps(result.verdict, indent=2, ensure_ascii=False))
    print(f"{result.usage.prompt_tokens} + {result.usage.completion_tokens} tokens "
          f"({result.model})", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
