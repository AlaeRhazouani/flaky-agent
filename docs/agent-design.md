# Agent design notes

Why the engine (Block 3) is built the way it is. One numbered entry per decision: what we
chose, and why. When a decision is revisited, its entry is updated rather than deleted.
Companion to `docs/projet-expertise-flaky-agent-context.md` (project-wide context) and
`docs/labeling-guide.md` (the taxonomy the agent must speak).

## Architecture overview (v0)

```
sample.csv (197 failed jobs)
      │
      ▼
 case.py        load_case(job_id): failed step data, prior comparable outcomes,
      │         commit files and log from the crawler's Store
      ▼
 reduce.py      numbered error regions around the failed step and the end of the log
      │
      ▼
 prompt.py      system prompt (labeling rules + taxonomy) + user prompt (the case)
      │
      ▼
 llm.py         one OpenAI-compatible chat call (OpenRouter by default), temperature 0
      │         + one repair round for invalid JSON or a rejected verdict
      ▼
 diagnose.py    verdict, category, cause and action, with quotes checked against the log
      ▼
 prelabel.py    labels/draft.csv (same columns as the annotators' files) + token usage per
                job, for Alae/Omar to review and for the RQ4 cost model
```

## Decision records

### D1 — One agent, not several

The subject asks whether an LLM agent can diagnose failures better than FlakeDetector
(RQ1–RQ4); the contribution is the **rigorous evaluation**, not an architecture novelty.
One investigation with three evidence sources fits one context window once the log is
reduced. A single agent also keeps RQ4's cost accounting honest and makes the consistency
measurement (same job diagnosed 3×) meaningful. If evaluation shows a specific weakness, a
second specialization is added for that weakness only — e.g. a cheap verifier pass that must
confirm every "flaky" verdict (the dangerous error class), or a triage step choosing which
log slice to read. Not before there is evidence for it.

### D2 — No framework (no LangChain, no LangGraph)

Plain Python + `httpx` against an OpenAI-compatible REST endpoint.

- **Token accounting (RQ4):** usage is read straight from the response JSON; no framework
  layer between us and the counts we must report.
- **Provider undecided:** switching provider or model is an env-var change
  (`LLM_BASE_URL`, `LLM_MODEL`); no SDK pin, no framework model-routing.
- **Repo consistency:** `data/github.py` is already a hand-rolled `httpx` client with
  retries; the engine reads like the same codebase.
- **Scope:** v0 is one HTTP call in, one JSON out. Even the later tool-loop is ~100 lines of
  plain Python (messages → `tool_calls` → execute tool → append → repeat), and owning it
  means every step can be instrumented for the evaluation.

LangGraph (mentioned as an indicative technology in the architecture notes) stays an option
only if a later milestone — e.g. the verifier pass — is easier to present as a graph and the
team accepts its costs: hidden prompts, opaque usage reporting, version churn. FastAPI is
not needed: the GitHub Action integration calls a Python CLI from a composite action.

### D3 — Deterministic log reducer, no LLM in the reduction step

The reducer keeps windows around early and late errors in the failed step when step times
are available. Without usable step errors it samples early and late errors across the job.
The extract also includes the tail and keeps original line numbers. Limits on line count
and length bound the input size for RQ4. The same log and step metadata yield the same extract.

### D4 — Evidence = the first failed attempt only

The guide uses the first failed attempt as the diagnostic target. The agent knows the log
and commit of the job identified in `sample.csv`. The history includes up to five archived
outcomes of the same workflow and job name from other runs, strictly before the target
job finished.
The crawler may have incomplete job history. Rerun statistics from the target run are
available to the evaluator and excluded from the model input.

### D5 — Verdict schema = the annotators' CSV columns

The model returns `{is_flaky, category, root_cause, action, justification, evidence,
uncertain, note}`; `category/root_cause/action/uncertain/note` are exactly the columns of
`labels/<annotator>.csv`, validated against `taxonomy.py` (the guide's 18 categories, their
root causes and actions). Consequences: predictions and ground truth share one format, so
the metrics code is trivial, and `taxonomy.check()` catches the model's format drift before
anything is written. `is_flaky` is tri-state — `flaky / not_flaky / uncertain` — because the
errors are asymmetric: saying "flaky" wrongly is the dangerous error, so weak evidence must
lower to "uncertain" instead (context doc, section 5).

A job with one failed step can explicitly report another job's failure in its log. For the
`Failed or cancelled jobs:` annotation, the engine looks up a unique failed job with the
reported name in the same run and attempt. It uses only sources completed by the summary
job's cutoff and identifies the source of quoted lines in the verdict note. If the source
is unavailable or itself a summary, the engine returns `uncertain` locally without calling
the model.

A fatal Gradle wrapper download timeout inside the failed step can be classified locally.
The signal combines an explicit timeout for a remote distribution with a wrapper stack frame.
The engine predicts `flaky` only when a comparable job succeeded earlier and the available
diff shows no changes to the wrapper or workflows. Otherwise it reports `uncertain` with the
network cause. Incidental network messages and mixed failures continue through the model.

For a grouped test failure, the Maven check requires a causal artifact-resolution exception
and a remote timeout for the same artifact. A single corroborated failure group yields
`uncertain` with the network cause and a retry recommendation. The diagnosis cites both the
group and the exception. A standalone transfer warning remains on the model path.

### D6 — One repair round, then fail loudly

The model cites original log line numbers. The engine retrieves the corresponding quotes
from the extract and validates the output. For invalid JSON or a rejected verdict, the
client sends the violations back for one correction.
In the batch run (`prelabel.py`), a second rejection is recorded as an error row and the
run continues.

### D7 — The v0 agent doubles as the pre-labeler

The team is blocked on manual cause/action labeling, not on the agent. The single-pass
engine is run over the whole sample first (`flaky-prelabel`) to produce `labels/draft.csv`
in the annotators' own format: Alae and Omar **review and correct** proposals with quoted
evidence instead of finding the failure in a 5 MB log themselves. To keep the evaluation
honest (an LLM drafting labels for an LLM agent's benchmark is circular): the 50 jobs
assigned to both annotators stay **blind** (labeled before seeing any draft), and the
FlakeDetector paper's curated dataset serves as external ground truth for RQ2. The review
itself is measured: agreement between draft and corrected labels, and kappa on the blind set.

### D8 — Batch runs are resumable and fail-soft

`flaky-prelabel` skips jobs already present in the draft file and appends row by row, so an
interrupted 197-job run (API outage, rate limit) continues where it stopped. A per-job
exception (missing log, invalid verdict) is recorded in the usage CSV and the run goes on —
one bad job must not cost the whole batch.

*(D9+ — added as further decisions are taken: tool-loop variant, verifier pass,
evaluation harness choices.)*
