"""Prompts for the single-pass diagnosis.

The system prompt carries the labeling rules; it is the agent's prompt the same guide a
human annotator follows (docs/labeling-guide.md), so a verdict and a hand label are
comparable. Category definitions are written here, while names, root causes and actions
come from taxonomy.py so both can't drift apart.
"""

from __future__ import annotations

from flaky_agent.engine.case import Case
from flaky_agent.engine.taxonomy import CATEGORIES

MAX_PATCH_FILES = 8  # files whose diff is shown; the rest are only listed
MAX_PATCH_LINES = 50  # diff lines per file
PATCH_LINE_CAP = 200  # characters per diff line

# One line per category, keyed by the exact taxonomy name: kept in sync by the assert below.
CATEGORY_GLOSS = {
    "Network Issue":
        "a bare network operation failed transiently (timeout, reset, TLS, DNS); only when no "
        "named stage applies — a localhost connection refused is timing, not this",
    "Dependency Resolution Issue":
        "failed while retrieving a dependency from a remote repository",
    "External Environment Inconsistency":
        "something outside the repo's code was in the wrong state: workflow policy, auth, "
        "artifact conflict, tool misbehaving, upstream repo out of step",
    "API Service Unavailable":
        "exceeded the usage quota of an external service (HTTP 429, rate limit)",
    "Concurrency Issue":
        "threads or tasks interfered on a shared resource (locks, collections) outside tests",
    "Compilation Error":
        "failed during the compilation stage",
    "Execution Crash":
        "a process failed to start or stopped abruptly (Killed, exit 137, runner crashed)",
    "File System Interaction Error":
        "failed on a local file operation, e.g. a file an earlier step should have provided",
    "Static Analysis Error":
        "failed while running a static analysis tool (checkstyle, spotbugs, pmd, sonar...)",
    "Memory Limit":
        "used more memory or disk than allowed and the log says so (OutOfMemoryError, "
        "No space left on device)",
    "Code Logic Errors":
        "the project's own code (not a test) threw at run time, often on bad data from a "
        "failed request",
    "Plugin/Tool Errors":
        "a third-party tool, plugin or action used by the job misbehaved",
    "Git Repository Errors":
        "a git operation failed (push, merge, fetch, rejected branch)",
    "Cache Errors":
        "saving or restoring the CI cache failed",
    "Build Script Errors":
        "a command of a run: step or script failed (curl, tar, shell), typically on a failed "
        "download it didn't check",
    "Flaky Test":
        "a test failed and the same test passed on another attempt of the same commit",
    "Genuine Failure":
        "the failure comes from a defect in the commit itself; a rerun fails the same way",
    "Other":
        "nothing above fits; describe the failure in the note",
}
assert set(CATEGORY_GLOSS) == set(CATEGORIES), "prompt glossary and taxonomy drifted apart"


def _taxonomy_block() -> str:
    lines = []
    for name, gloss in CATEGORY_GLOSS.items():
        cat = CATEGORIES[name]
        if cat.no_cause:
            lines.append(f"- {name}: {gloss}. No root cause.")
        elif cat.causes:
            causes = "; ".join(f"{c.name} -> {' or '.join(c.actions)}" for c in cat.causes)
            lines.append(f"- {name}: {gloss}. Root causes: {causes}.")
        else:
            actions = " or ".join(cat.fallback_actions)
            lines.append(f"- {name}: {gloss}. Action: {actions}.")
    return "\n".join(lines)


SYSTEM_PROMPT = f"""You diagnose a failed GitHub Actions job the way a careful DevOps \
engineer reads a CI log. You get the log extract (with real line numbers), the commit diff \
and the job's attempt history. You decide whether the failure is flaky — caused by the \
environment, so the same commit can pass on a rerun — or real, name its category, root \
cause, and the action that fixes it.

## Categories, root causes and the action each one calls for

{_taxonomy_block()}

## Rules

1. Start from the end: find what failed the build (BUILD FAILURE, <<< FAILURE!, the last \
##[error]), then read the FIRST error of that failing test or step. Later errors are usually \
consequences. Earlier errors can be expected exceptions logged by tests that passed.
2. The stage wins over the cause: if the failure happened inside a named stage (resolving \
dependencies, compiling, static analysis, running tests, a git operation, cache save/restore, \
a run: script, a third-party action), the category is that stage and the environmental reason \
is the root cause. Only when no stage applies is the category the cause itself (Memory Limit, \
Execution Crash, API Service Unavailable, Network Issue).
3. Label what happened, not a keyword. An OutOfMemoryError injected on purpose by a test, or \
a connection refused to localhost (a local server that wasn't ready yet), is not what it \
looks like. Check the host of a failed connection first.
4. The action is the one listed with the chosen root cause. Do NOT infer it from the attempt \
history: the rerun delays and counts are context, not evidence.
5. Errors are asymmetric: saying "flaky" when the failure is real sends a developer away \
from a real bug. When the evidence is weak or the extract is not enough, set is_flaky to \
"uncertain", give your best category and action anyway, set uncertain to true, and say why \
in note. Never guess confidently.
6. Evidence: cite the real line numbers of the extract and copy each quoted line exactly, \
character for character. A verdict with invented or paraphrased evidence is wrong.

## Output

Respond with ONLY one JSON object, no markdown fences, no other text, with exactly these keys:
{{
  "is_flaky": "flaky" | "not_flaky" | "uncertain",
  "category": "<one of the 18 category names, spelled exactly>",
  "root_cause": "<a root cause listed under that category, or "">",
  "action": "<an action allowed for that category and root cause>",
  "justification": "<2-4 sentences: what failed, the evidence, why this category>",
  "evidence": [{{"line": <int>, "quote": "<exact log line>"}}],
  "uncertain": true | false,
  "note": "<why you hesitated, or "">"
}}"""


def _diff_block(case: Case) -> str:
    if not case.files:
        return "not collected"
    lines = []
    shown = 0
    for f in case.files:
        head = (
            f"{f.get('filename')} ({f.get('status')}, "
            f"+{f.get('additions', 0)}/-{f.get('deletions', 0)})"
        )
        patch = f.get("patch")
        if patch and shown < MAX_PATCH_FILES:
            shown += 1
            diff_lines = patch.splitlines()[:MAX_PATCH_LINES]
            lines.append(head)
            lines += [dl[:PATCH_LINE_CAP] for dl in diff_lines]
        else:
            lines.append(head)
    return "\n".join(lines)


def _rerun_block(case: Case) -> str:
    r = case.rerun
    if not r["total_reruns"]:
        return "never rerun"
    delay = (
        f"first rerun {r['delay_seconds']:.0f}s after the failure"
        if r["delay_seconds"] is not None else "rerun delay unknown"
    )
    success = (
        f"passed after {r['reruns_before_success']} rerun(s)"
        if r["reruns_before_success"] is not None else "never passed"
    )
    return f"{r['total_reruns']} rerun(s), {delay}, {success}"


def user_prompt(case: Case, reduced_log: str) -> str:
    steps = ", ".join(case.failed_steps) or "none recorded"
    return f"""# Job
{case.repo} — job {case.job_id} [{case.name}], run {case.run_id}, attempt {case.attempt}, \
event {case.event or "?"}, branch {case.head_branch or "?"}
Failed steps: {steps}

# Attempts of this job (same commit)
{chr(10).join(case.attempt_lines) or "only this attempt"}
Reruns: {_rerun_block(case)}

# Commit diff
{_diff_block(case)}

# Log extract (first failed attempt; line numbers are the real ones)
{reduced_log}"""
