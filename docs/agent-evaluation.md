# Agent evaluation

Run the engine against a CSV containing `job_id,repo,label`. The labels are
`flaky`, `not_flaky` or `unknown`. Optional independent reference columns
`category`, `root_cause` and `action` enable the corresponding accuracy scores.

```bash
uv run python -m flaky_agent.evaluation.agent --sample labels/sample.csv --data-dir data --output results/agent.json
```

The report stores one result per job, its full verdict, known token counts, latency, and
aggregate metrics. Interrupting a run leaves a checkpoint. Repeat the same command to
resume it. Use a new output file for a new engine, model configuration, or sample.
Use an immutable data snapshot for each experiment. Optional environment variables
`LLM_MAX_OUTPUT_TOKENS`, `LLM_TIMEOUT` (seconds per HTTP request) and `LLM_MAX_RETRIES`
(number of HTTP attempts) bound inference resources. These settings are recorded in the
checkpoint configuration and must remain fixed for the whole evaluation.

Coverage includes abstentions and technical errors in its denominator. Recall and F1
count missed flaky references, including abstentions and errors. Accuracy on decisive
predictions is also reported. Unknown reference labels contribute to operational coverage
but are excluded from binary reference metrics. Failed calls with unavailable usage are
reported as unknown token counts. Monetary cost requires the selected model's tariff.

Development runs should use development repositories. Freeze the engine and model before
running the independent reference sample. The report does not establish actual developer
actions unless those were recorded independently as reference labels.
