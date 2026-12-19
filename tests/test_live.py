import json

import httpx

from flaky_agent.data.github import GitHubClient
from flaky_agent.data.storage import Store
from flaky_agent.engine.live import diagnose_run, main, render_summary
from flaky_agent.engine.llm import LLMClient

REPO = "acme/app"


def test_live_attempt_is_bounded_and_uses_only_earlier_history(tmp_path):
    requests = []
    run = {
        "id": 10, "workflow_id": 7, "run_attempt": 1, "status": "completed",
        "event": "push", "conclusion": "failure", "head_sha": "abc",
        "created_at": "2026-10-01T10:00:00Z",
    }
    previous = {**run, "id": 9, "created_at": "2026-09-30T10:00:00Z"}
    job = {
        "id": 101, "run_id": 10, "name": "build", "conclusion": "failure",
        "completed_at": "2026-10-01T10:10:00Z",
        "steps": [{"name": "Build", "conclusion": "failure"}],
    }

    def github_handler(request):
        path = request.url.path
        requests.append(path)
        if path.endswith("/runs/10/attempts/1"):
            return httpx.Response(200, json=run)
        if path.endswith("/runs/10/attempts/1/jobs"):
            return httpx.Response(200, json={"jobs": [job, {**job, "id": 102}]})
        if path.endswith("/runs/9/attempts/1/jobs"):
            return httpx.Response(200, json={"jobs": [
                {**job, "id": 91, "run_id": 9, "conclusion": "success",
                 "completed_at": "2026-09-30T10:10:00Z"},
                {**job, "id": 92, "run_id": 9, "conclusion": "success",
                 "completed_at": "2026-10-01T10:20:00Z"},
            ]})
        if path.endswith("/workflows/7/runs"):
            return httpx.Response(200, json={"workflow_runs": [previous, run]})
        if path.endswith("/jobs/101/logs"):
            return httpx.Response(200, content=b"##[error]Compiler error")
        if path.endswith("/commits/abc"):
            return httpx.Response(200, json={"sha": "abc", "files": []})
        raise AssertionError(path)

    def llm_handler(request):
        prompt = json.loads(request.content)["messages"][-1]["content"]
        assert "run 9, attempt 1: success (2026-09-30T10:10:00Z)" in prompt
        assert "2026-10-01T10:20:00Z" not in prompt
        assert "##[error]Compiler error" in prompt
        verdict = {
            "is_flaky": "not_flaky", "category": "Genuine Failure", "root_cause": "",
            "action": "Fix the Code", "justification": "Compiler error", "evidence": [{"line": 1}],
            "uncertain": False, "note": "",
        }
        return httpx.Response(200, json={
            "choices": [{"message": {"content": json.dumps(verdict)}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 3}, "model": "stub",
        })

    store = Store(tmp_path)
    github = GitHubClient("test", transport=httpx.MockTransport(github_handler))
    llm = LLMClient("stub", api_key="test", transport=httpx.MockTransport(llm_handler))
    try:
        results, total = diagnose_run(github, store, REPO, 10, 1, limit=1, llm=llm)
    finally:
        store.close()
        github.close()
        llm.close()
    assert total == 2 and len(results) == 1
    assert results[0].tokens == 15
    assert results[0].verdict["action"] == "Fix the Code"
    assert not any("/jobs/102/logs" in path or "/attempts/2" in path for path in requests)
    summary = render_summary(REPO, 10, 1, results, total)
    assert "Analysed 1 of 2" in summary and "Fix the Code" in summary
    assert "evidence_lines" in summary and "##[error]" not in summary



def test_cli_writes_summary_for_an_aggregate_job_without_model(tmp_path, monkeypatch):
    run = {
        "id": 10, "workflow_id": 7, "run_attempt": 1, "status": "completed",
        "event": "push", "conclusion": "failure", "created_at": "2026-10-01T10:00:00Z",
    }
    job = {
        "id": 101, "run_id": 10, "name": "Summary", "conclusion": "failure",
        "completed_at": "2026-10-01T10:10:00Z",
        "steps": [{"name": "Check results", "conclusion": "failure"}],
    }

    def handler(request):
        path = request.url.path
        if path.endswith("/runs/10/attempts/1"):
            return httpx.Response(200, json=run)
        if path.endswith("/runs/10/attempts/1/jobs"):
            return httpx.Response(200, json={"jobs": [job]})
        if path.endswith("/jobs/101/logs"):
            return httpx.Response(200, content=b"##[error]Failed or cancelled jobs: test")
        if path.endswith("/workflows/7/runs"):
            return httpx.Response(404)
        raise AssertionError(path)

    monkeypatch.setattr(
        "flaky_agent.engine.live.GitHubClient",
        lambda token: GitHubClient(token, transport=httpx.MockTransport(handler)),
    )
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_TOKEN", "test")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert main(["--repo", REPO, "--run-id", "10", "--attempt", "1"]) == 0
    output = summary.read_text(encoding="utf-8")
    assert "uncertain" in output and "local-summary-check" in output
    assert "Analysed 1 of 1 failed jobs" in output
