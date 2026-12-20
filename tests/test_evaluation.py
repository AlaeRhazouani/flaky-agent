import json

from flaky_agent.data.storage import Store
from flaky_agent.evaluation.agent import main, metrics


def row(reference, decision, tokens=0):
    return {
        "reference": reference,
        "verdict": {"is_flaky": decision} if decision else None,
        "prompt_tokens": tokens,
        "completion_tokens": 0 if tokens is not None else None,
        "seconds": 1,
    }


def test_metrics_keep_abstentions_and_errors_in_reference_denominators():
    result = metrics([
        row("flaky", "flaky", 15),
        row("flaky", "uncertain"),
        row("not_flaky", "flaky"),
        row("not_flaky", "not_flaky"),
        row("not_flaky", None, None),
        row("unknown", "uncertain"),
    ])
    assert result["known_reference"] == 5
    assert result["recall_flaky"] == 0.5
    assert result["precision_flaky"] == 0.5
    assert result["f1_flaky"] == 0.5
    assert result["known_coverage"] == 0.6
    assert result["accuracy_decided"] == 2 / 3
    assert result["accuracy_all_known"] == 0.4
    assert result["false_positive_rate"] == 1 / 3
    assert result["usage"]["rows_with_unknown_tokens"] == 1
    assert result["usage"]["prompt_tokens"] == 15
    assert result["unknown_reference"] == 1


def test_metrics_without_known_labels_uses_null_scores():
    result = metrics([row("unknown", "uncertain")])
    assert result["coverage"] == 0
    assert result["f1_flaky"] is None
    assert result["accuracy_all_known"] is None



def test_checkpoint_resume_does_not_diagnose_a_job_twice(tmp_path, monkeypatch):
    data = tmp_path / "data"
    Store(data).close()
    sample = tmp_path / "sample.csv"
    sample.write_text(
        "job_id,repo,label\n1,example/repo,flaky\n2,example/repo,not_flaky\n",
        encoding="utf-8",
    )
    report = tmp_path / "result.json"
    calls = []

    def fake_evaluate(store, sample_row):
        job_id = int(sample_row["job_id"])
        calls.append(job_id)
        return {**row(sample_row["label"], sample_row["label"]), "job_id": job_id}

    monkeypatch.setattr("flaky_agent.evaluation.agent.evaluate_job", fake_evaluate)
    args = ["--sample", str(sample), "--data-dir", str(data), "--output", str(report)]
    assert main(args + ["--limit", "1"]) == 0
    assert main(args) == 0
    assert calls == [1, 2]
    result = json.loads(report.read_text(encoding="utf-8"))
    assert result["sample_size"] == 2
    assert result["metrics"]["accuracy_all_known"] == 1
