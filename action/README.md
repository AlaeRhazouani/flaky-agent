# GitHub Actions integration

The workflow in `.github/workflows/flaky-agent.yml` runs the Python engine on one completed
attempt and writes diagnostics to the GitHub Actions job summary. It has read permissions
for Actions and repository contents. The first five failed jobs are analysed by default,
using a temporary archive with their logs, commit data and up to five earlier workflow runs.

The automatic trigger watches a workflow named `CI`. The trigger becomes active when the
diagnostic workflow is on the default branch. The manual trigger accepts a completed
workflow run ID and its attempt number.

Configure an optional model through the repository secret `LLM_API_KEY` and variables
`LLM_MODEL` and `LLM_BASE_URL`. Local rules can still run with no model configured,
and jobs that require one are reported as unavailable.

Local invocation (from the project environment):

```bash
uv run python -m flaky_agent.engine.live --repo owner/repo --run-id 123 --attempt 1
```

Supply a read-access `GITHUB_TOKEN` in the environment. The job summary includes the verdict,
action, justification, evidence line numbers and token count.
