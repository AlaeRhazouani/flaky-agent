"""Engine tests: taxonomy validation, log reducer, prompts, diagnosis, prelabel batch.

The LLM is faked at the HTTP transport layer (like the GitHub API in test_crawler.py): the
client is real, the endpoint returns canned chat-completions JSON.
"""

import csv
import json
import re
from dataclasses import replace
from datetime import UTC, datetime

import httpx
import pytest
from test_crawler import job as base_job
from test_crawler import run as base_run

from flaky_agent.data.storage import Store
from flaky_agent.engine import prelabel, reduce
from flaky_agent.engine.case import MissingEvidence, load_case
from flaky_agent.engine.diagnose import DiagnosisError, diagnose, parse_verdict
from flaky_agent.engine.llm import LLMClient
from flaky_agent.engine.prompt import SYSTEM_PROMPT, user_prompt
from flaky_agent.engine.reduce import reduce_log
from flaky_agent.engine.taxonomy import CATEGORIES, allowed_actions, check

REPO = "acme/app"
SHA = "abc123"

VERDICT = {
    "is_flaky": "flaky",
    "category": "Dependency Resolution Issue",
    "root_cause": "Network Issue",
    "action": "Rerun",
    "justification": "Maven could not transfer the artifact: Connection reset, a transient "
                     "network error while resolving dependencies.",
    "evidence": [{"line": 3, "quote": "[ERROR] Could not transfer artifact: Connection reset"}],
    "uncertain": False,
    "note": "",
}

LOG = (
    "2026-07-31T19:48:23.27Z Downloading foo.jar\n"
    "2026-07-31T19:48:23.50Z [ ERROR ] Parsing 'tests' failed\n"
    "2026-07-31T19:48:24.10Z [ERROR] Could not transfer artifact: Connection reset\n"
    "2026-07-31T19:48:24.20Z > testParseException PASSED\n"
    "2026-07-31T19:48:25.00Z Caused by: java.net.SocketException: Connection reset\n"
    "2026-07-31T19:48:26.00Z ##[error]Process completed with exit code 1.\n"
)


# --- taxonomy -------------------------------------------------------------------

def test_check_accepts_a_valid_verdict():
    assert check(VERDICT) == []


def test_check_rejects_unknown_category():
    errors = check({**VERDICT, "category": "Nope"})
    assert any("unknown category" in e for e in errors)


@pytest.mark.parametrize(
    ("change", "broken"),
    [
        ({"root_cause": "Network Issue"}, "takes no root cause"),  # Flaky Test
        ({"action": "Fix the Code"}, "does not follow"),
        ({"justification": ""}, "justification is empty"),
        ({"is_flaky": "maybe"}, "is_flaky"),
    ],
)
def test_check_rejects(change, broken):
    verdict = {
        **VERDICT,
        "category": "Flaky Test",
        "root_cause": "",
        "action": "Rerun and Report Test",
        **change,
    }
    assert any(broken in e for e in check(verdict))


@pytest.mark.parametrize(
    ("change", "broken"),
    [
        ({"evidence": []}, "must cite"),
        ({"evidence": "missing"}, "evidence must be a list"),
        ({"evidence": [{"line": True, "quote": "error"}]}, "positive line"),
        ({"category": []}, "category must be a str"),
        ({"category": "Genuine Failure", "root_cause": "", "action": "Fix the Code"},
         "cannot have a flaky verdict"),
        ({"is_flaky": "not_flaky", "category": "Compilation Error", "root_cause": ""},
         "not_flaky cannot recommend a plain Rerun"),
    ],
)
def test_check_rejects_invalid_evidence_or_schema(change, broken):
    assert any(broken in error for error in check({**VERDICT, **change}))


def test_uncertain_verdict_can_have_no_evidence():
    verdict = {**VERDICT, "is_flaky": "uncertain", "uncertain": True, "evidence": []}
    assert check(verdict) == []


def test_allowed_actions_come_from_the_guide():
    assert allowed_actions("External Environment Inconsistency", "Authentication Failure") == (
        "Refresh Token",
        "Add to Allowlist",
    )
    assert allowed_actions("Genuine Failure", "") == ("Fix the Code",)


# --- reducer --------------------------------------------------------------------

def test_reduce_keeps_error_regions_and_tail():
    fillers = [f"2026-01-01T00:00:{i:02d}Z filler line {i}" for i in range(1, 100)]
    tail = [f"2026-01-01T00:03:{i:02d}Z tail line {i}" for i in range(1, 50)]
    error_line = "2026-01-01T00:02:00Z ##[error]Process completed with exit code 1."
    log = "\n".join([*fillers, error_line, *tail])
    out = reduce_log(log)
    assert "##[error]Process completed with exit code 1." in out
    assert "(104-109 omitted)" in out  # between the error region and the kept tail
    assert re.search(r"^\s*100\s+.*##\[error\]", out, re.MULTILINE)  # real line numbers


def test_reduce_without_known_errors_keeps_the_tail():
    log = "\n".join(f"plain line {i}" for i in range(1, 301))
    out = reduce_log(log)
    assert "plain line 300" in out
    assert "plain line 100" not in out  # the tail starts at 101


def test_reduce_prefers_the_failed_step_over_earlier_errors_and_cleanup():
    early = ["2026-10-01T10:00:00Z [ERROR] expected test noise"] * 20
    cause = "2026-10-01T10:15:10.456Z [ERROR] Could not transfer demo artifact"
    cleanup = ["2026-10-01T10:21:00Z [ERROR] cleanup warning"] * 50
    log = "\n".join([*early, *(["normal progress"] * 90), cause,
                     *(["normal progress"] * 90), *cleanup])
    window = (datetime(2026, 10, 1, 10, 15, tzinfo=UTC),
              datetime(2026, 10, 1, 10, 16, tzinfo=UTC))

    extract = reduce_log(log, failed_step_windows=[window])

    assert "    111  [ERROR] Could not transfer demo artifact" in extract
    assert "expected test noise" not in extract
    assert "cleanup warning" in extract  # the final lines are still available


def test_reduce_considers_late_errors_when_step_times_are_unavailable():
    lines = ["[ERROR] expected test noise"] * 20
    lines += ["normal progress"] * 100
    lines += ["[ERROR] Could not transfer demo artifact"]
    lines += ["normal cleanup"] * 100
    assert "Could not transfer demo artifact" in reduce_log("\n".join(lines))


def test_reduce_caps_and_truncates():
    long_line = "2026-01-01T00:00:00Z ##[error] " + "x" * 500
    log = "\n".join([long_line] * 1000)
    out = reduce_log(log)
    body = [
        line for line in out.splitlines()
        if line and not line.startswith("[") and "omitted" not in line
    ]
    assert len(body) <= reduce.MAX_LINES
    assert max(len(line) for line in body) <= 7 + 2 + 300  # number, separator, content


# --- prompts --------------------------------------------------------------------

def test_system_prompt_lists_every_category():
    for name in CATEGORIES:
        assert name in SYSTEM_PROMPT
    assert "uncertain" in SYSTEM_PROMPT and "line numbers" in SYSTEM_PROMPT


def test_user_prompt_only_includes_history_available_at_failure(store_case):
    case, _ = store_case
    text = user_prompt(case, reduce_log(case.log))
    assert f"{REPO} — job 10 [build]" in text
    assert "Failed steps: Build" in text
    assert "run 2, attempt 1: success" in text
    assert "attempt 2: success" not in text
    assert "run 3," not in text
    assert "run 4," not in text
    assert "run 5," not in text
    assert "rerun(s)" not in text
    assert "src/A.java (modified, +3/-1)" in text
    assert "Could not transfer artifact" in text


# --- case loader ----------------------------------------------------------------

@pytest.fixture
def store_case(tmp_path):
    """A flaky job: attempt 1 failed, attempt 2 passed; log, commit and run are on disk."""
    store = Store(tmp_path)
    failed = base_job(10, 1, 1, "build", "failure") | {
        "head_sha": SHA,
        "steps": [
            {"name": "Build", "conclusion": "failure",
             "started_at": "2026-07-31T19:48:23Z", "completed_at": "2026-07-31T19:48:26Z"},
            {"name": "Post", "conclusion": "success"},
        ],
        "created_at": "2026-10-01T10:00:00Z",
        "completed_at": "2026-10-01T10:20:00Z",
    }
    passed = base_job(12, 1, 2, "build", "success") | {
        "head_sha": SHA,
        "created_at": "2026-10-01T10:50:00Z",
        "completed_at": "2026-10-01T11:10:00Z",
    }
    store.upsert_run(REPO, base_run(1, 2, "success", sha=SHA))
    store.upsert_job(REPO, failed, "ok")
    store.upsert_job(REPO, passed, None)
    # Same workflow and job, already completed when the target job failed.
    store.upsert_run(REPO, base_run(2, 1, "success"))
    store.upsert_job(REPO, base_job(20, 2, 1, "build", "success") | {
        "completed_at": "2026-09-30T10:00:00Z",
    }, None)
    # Same workflow and job, but a different run that finished later.
    store.upsert_run(REPO, base_run(3, 1, "success"))
    store.upsert_job(REPO, base_job(30, 3, 1, "build", "success") | {
        "completed_at": "2026-10-01T10:40:00Z",
    }, None)
    # Same name in a different workflow, and a different name in the same workflow.
    store.upsert_run(REPO, base_run(4, 1, "success") | {"workflow_id": 8})
    store.upsert_job(REPO, base_job(40, 4, 1, "build", "success") | {
        "completed_at": "2026-09-30T10:00:00Z",
    }, None)
    store.upsert_run(REPO, base_run(5, 1, "success"))
    store.upsert_job(REPO, base_job(50, 5, 1, "lint", "success") | {
        "completed_at": "2026-09-30T10:00:00Z",
    }, None)
    store.save_log(REPO, 10, LOG.encode())
    store.save_commit(REPO, SHA, {
        "sha": SHA,
        "files": [{"filename": "src/A.java", "status": "modified", "additions": 3,
                   "deletions": 1, "patch": "@@ -1,2 +1,3 @@\n context"}],
    })
    yield load_case(store, 10), store
    store.close()


def test_load_case_assembles_the_evidence(store_case):
    case, store = store_case
    assert case.repo == REPO and case.attempt == 1
    assert case.history == ["run 2, attempt 1: success (2026-09-30T10:00:00Z)"]
    assert case.failed_steps == ["Build"]
    assert case.failed_step_windows == (
        (datetime(2026, 7, 31, 19, 48, 23, tzinfo=UTC),
         datetime(2026, 7, 31, 19, 48, 27, tzinfo=UTC)),
    )
    assert [a["conclusion"] for a in store.attempts(REPO, 1, "build")] == ["failure", "success"]
    assert case.files[0]["filename"] == "src/A.java"
    assert "Could not transfer artifact" in case.log
    assert store.run(REPO, 1)["head_sha"] == SHA  # the run row is reachable for the agent


def test_load_case_reports_missing_log(tmp_path):
    store = Store(tmp_path)
    try:
        store.upsert_job(REPO, base_job(99, 1, 1, "build", "failure"), "ok")
        with pytest.raises(MissingEvidence):
            load_case(store, 99)
    finally:
        store.close()


# --- diagnosis (LLM faked at the transport layer) --------------------------------

def llm_reply(content: str) -> httpx.Response:
    return httpx.Response(200, json={
        "model": "fake/model",
        "choices": [{"message": {"content": content}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 50},
    })


def test_llm_configured_output_budget_and_single_request(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "test")
    monkeypatch.setenv("LLM_MODEL", "fake/model")
    monkeypatch.setenv("LLM_MAX_OUTPUT_TOKENS", "320")
    monkeypatch.setenv("LLM_MAX_RETRIES", "1")
    monkeypatch.setenv("LLM_TIMEOUT", "110")
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(429, headers={"retry-after": "300"})

    client = LLMClient.from_env(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(RuntimeError, match="after 1 attempts"):
            client.complete([{"role": "user", "content": "test"}])
    finally:
        client.close()
    assert len(calls) == 1
    assert calls[0]["max_tokens"] == 320


def test_parse_verdict_tolerates_fences():
    assert parse_verdict(f"Here you go:\n```json\n{json.dumps(VERDICT)}\n```\nDone.") == VERDICT


@pytest.mark.parametrize(
    ("first_reply", "violation"),
    [
        (json.dumps({**VERDICT, "category": "Nope"}), "unknown category"),
        ('{"is_flaky":broken}', "not valid JSON"),
        (json.dumps({**VERDICT, "evidence": [{"line": 3, "quote": "Invented"}]}),
         "does not match the log extract"),
        (json.dumps({**VERDICT, "evidence": [{"line": 999, "quote": "[ERROR] Missing"}]}),
         "does not match the log extract"),
        (json.dumps({**VERDICT, "evidence": [{"line": 999}]}), "each evidence item"),
    ],
)
def test_diagnose_repairs_one_invalid_round(store_case, first_reply, violation):
    case, store = store_case
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content)["messages"])
        content = first_reply if len(calls) == 1 else json.dumps(VERDICT)
        return llm_reply(content)

    client = LLMClient("fake/model", api_key="k", transport=httpx.MockTransport(handler))
    try:
        result = diagnose(store, client, case)
    finally:
        client.close()
    assert result.verdict == VERDICT
    assert len(calls) == 2  # the invalid answer was sent back once for repair
    assert violation in calls[1][-1]["content"]
    assert "attempt 2: success" not in calls[0][-1]["content"]
    assert "run 2, attempt 1: success" in calls[0][-1]["content"]
    assert result.usage.prompt_tokens == 200  # both calls counted (RQ4)
    assert result.usage.completion_tokens == 100


def test_diagnose_resolves_numbered_citations_from_the_log(store_case):
    case, store = store_case

    def handler(request: httpx.Request) -> httpx.Response:
        return llm_reply(json.dumps({**VERDICT, "evidence": [{"line": 3}]}))

    client = LLMClient("fake/model", api_key="k", transport=httpx.MockTransport(handler))
    try:
        result = diagnose(store, client, case)
    finally:
        client.close()
    assert result.verdict["evidence"] == VERDICT["evidence"]
    assert result.usage.prompt_tokens == 100


def test_aggregate_abstains_without_source_or_model(store_case):
    case, store = store_case
    summary = replace(
        case, log="##[error]Failed or cancelled jobs: test", failed_steps=["Check results"],
    )
    result = diagnose(store, None, summary)

    assert result.verdict["is_flaky"] == "uncertain"
    assert not check(result.verdict)
    assert result.verdict["evidence"] == [
        {"line": 1, "quote": "##[error]Failed or cancelled jobs: test"},
    ]
    assert result.usage.total_tokens == 0


def test_aggregate_uses_unique_earlier_failed_source(store_case):
    case, store = store_case
    summary = replace(
        case, log="##[error]Failed or cancelled jobs: test", failed_steps=["Check results"],
    )
    store.upsert_job(REPO, base_job(13, 1, 1, "test", "failure") | {
        "completed_at": "2026-10-01T10:19:00Z",
    }, "ok")
    store.upsert_job(REPO, base_job(14, 1, 2, "test", "failure") | {
        "completed_at": "2026-10-01T10:10:00Z",
    }, None)
    store.save_log(REPO, 13, LOG.encode())

    def handler(request: httpx.Request) -> httpx.Response:
        messages = json.loads(request.content)["messages"]
        assert "Could not transfer artifact" in messages[-1]["content"]
        assert "Failed or cancelled jobs" not in messages[-1]["content"]
        return llm_reply(json.dumps(VERDICT))

    client = LLMClient("fake/model", api_key="k", transport=httpx.MockTransport(handler))
    try:
        result = diagnose(store, client, summary)
        assert result.verdict["is_flaky"] == "flaky"
        assert "source job 13" in result.verdict["note"]

        store.conn.execute(
            "UPDATE jobs SET completed_at = ? WHERE job_id = ?",
            ("2026-10-01T10:21:00Z", 13),
        )
        assert diagnose(store, None, summary).verdict["is_flaky"] == "uncertain"
    finally:
        client.close()


@pytest.mark.parametrize(
    ("history_present", "filename", "expected"),
    [
        (True, "app/build.gradle", "flaky"),
        (False, "app/build.gradle", "uncertain"),
        (True, "gradle/wrapper/gradle-wrapper.properties", "uncertain"),
        (True, "missing-diff", "uncertain"),
    ],
)
def test_fatal_wrapper_timeout_uses_only_available_context(
    store_case, history_present, filename, expected,
):
    case, store = store_case
    timeout = replace(
        case,
        log=(
            '2026-07-31T19:48:24Z ##[error]Exception in thread "main" java.io.IOException: '
            'Downloading from https://example.org/gradle.zip failed: timeout (10000ms)\n'
            '2026-07-31T19:48:24Z     at org.gradle.wrapper.Install.forceFetch(Install.java:1)\n'
        ),
        files=[{"filename": filename}] if filename != "missing-diff" else [],
        history=case.history if history_present else [],
    )

    result = diagnose(store, None, timeout)

    assert result.verdict["is_flaky"] == expected
    assert result.verdict["root_cause"] == "Request Timeout"
    assert result.verdict["evidence"][0]["line"] == 1
    assert result.usage.total_tokens == 0
    assert not check(result.verdict)


@pytest.mark.parametrize(
    ("marker", "transferred", "extra_failure", "expected"),
    [
        ("ExampleTest > start failure marker", "org.example:demo:jar:1", "", True),
        ("ordinary test output", "org.example:demo:jar:1", "", False),
        ("ExampleTest > start failure marker", "org.example:other:jar:1", "", False),
        ("ExampleTest > start failure marker", "org.example:demo:jar:1",
         "AnotherTest > assertion failure marker", False),
    ],
)
def test_maven_timeout_requires_a_matching_cause_in_one_failed_test(
    store_case, marker, transferred, extra_failure, expected,
):
    case, store = store_case
    log = (
        f"2026-07-31T19:48:24Z ##[group]{marker}\n"
        "    Caused by: java.io.IOException: Error resolving artifact org.example:demo:jar:1: "
        f"[Could not transfer artifact {transferred} from/to central "
        "(https://repo.example.org/maven2/): Read timed out]\n"
        "2026-07-31T19:48:24Z ##[endgroup]\n"
    )
    if extra_failure:
        log += f"2026-07-31T19:48:25Z ##[group]{extra_failure}\n"
    client = LLMClient(
        "fake/model", api_key="k",
        transport=httpx.MockTransport(
            lambda _: llm_reply(json.dumps({**VERDICT, "evidence": [], "is_flaky": "uncertain",
                                            "uncertain": True}))
        ),
    )
    try:
        result = diagnose(store, client, replace(case, log=log, history=[]))
    finally:
        client.close()
    assert (result.usage.total_tokens == 0) is expected
    if expected:
        assert result.verdict["is_flaky"] == "uncertain"
        assert result.verdict["root_cause"] == "Network Issue"
        assert [item["line"] for item in result.verdict["evidence"]] == [1, 2]
        assert not check(result.verdict)


def test_incidental_timeout_still_uses_model(store_case):
    case, store = store_case
    incidental = replace(case, log=case.log + "A remote read timed out but was retried.\n")
    client = LLMClient(
        "fake/model", api_key="k",
        transport=httpx.MockTransport(lambda _: llm_reply(json.dumps(VERDICT))),
    )
    try:
        assert diagnose(store, client, incidental).model == "fake/model"
    finally:
        client.close()


def test_diagnose_gives_up_after_one_repair(store_case):
    case, store = store_case
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return llm_reply("not json at all")

    client = LLMClient("fake/model", api_key="k", transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(DiagnosisError, match="still invalid after repair") as failure:
            diagnose(store, client, case)
        assert failure.value.usage.total_tokens == 300
        assert failure.value.model == "fake/model"
    finally:
        client.close()
    assert len(calls) == 2


# --- prelabel batch ---------------------------------------------------------------

def make_stub_llm(handler):
    class StubLLM(LLMClient):
        @classmethod
        def from_env(cls, transport=None):
            return cls("fake/model", api_key="k", transport=httpx.MockTransport(handler))

    return StubLLM


def sample_file(tmp_path):
    path = tmp_path / "sample.csv"
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["job_id", "repo", "label", "annotators"])
        w.writerow([10, REPO, "flaky", "both"])
        w.writerow([99, REPO, "flaky", "alae"])  # not in the store: must fail soft
    return path


def test_prelabel_drafts_reviews_and_resumes(store_case, tmp_path, monkeypatch):
    case, store = store_case
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return llm_reply(json.dumps(VERDICT))

    monkeypatch.setattr(prelabel, "LLMClient", make_stub_llm(handler))
    args = ["--sample", str(sample_file(tmp_path)), "--data-dir", str(store.data_dir),
            "--draft", str(tmp_path / "draft.csv"), "--usage", str(tmp_path / "usage.csv")]
    assert prelabel.main(args) == 0
    with open(tmp_path / "draft.csv", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 1
    assert rows[0]["job_id"] == "10" and rows[0]["category"] == "Dependency Resolution Issue"
    assert rows[0]["action"] == "Rerun" and rows[0]["uncertain"] == "no"
    assert "Connection reset" in rows[0]["evidence"] and rows[0]["model"] == "fake/model"
    with open(tmp_path / "usage.csv", newline="", encoding="utf-8") as f:
        usage = list(csv.DictReader(f))
    assert [(u["job_id"], u["status"]) for u in usage] == [("10", "ok"), ("99", "missing evidence")]

    # A second run resumes: the drafted job is skipped, the failed one is retried (and
    # fails again before any LLM call, since it is not in the dataset at all).
    assert prelabel.main(args) == 0
    assert len(calls) == 1  # the LLM was only ever called for job 10
    with open(tmp_path / "draft.csv", newline="", encoding="utf-8") as f:
        assert len(list(csv.DictReader(f))) == 1  # job 99 failed again: no draft row
    with open(tmp_path / "usage.csv", newline="", encoding="utf-8") as f:
        assert len(list(csv.DictReader(f))) == 3
