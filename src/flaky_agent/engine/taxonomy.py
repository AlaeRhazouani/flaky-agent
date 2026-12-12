"""The cause taxonomy: 18 categories, their root causes and the action each one calls for.

Single source of truth for the agent's output schema and its validation, aligned with the
`category`, `root_cause` and `action` columns the annotators fill (`docs/labeling-guide.md`,
section 2 and 5). The agent's verdict must pass `check()` before it is written anywhere.
"""

from __future__ import annotations

from dataclasses import dataclass

FLAKY = "flaky"
NOT_FLAKY = "not_flaky"
UNCERTAIN = "uncertain"
DECISIONS = (FLAKY, NOT_FLAKY, UNCERTAIN)


@dataclass(frozen=True)
class Cause:
    name: str
    actions: tuple[str, ...]


@dataclass(frozen=True)
class Category:
    name: str
    causes: tuple[Cause, ...] = ()
    # Allowed when no root cause is given: most categories then mean a plain rerun.
    fallback_actions: tuple[str, ...] = ("Rerun",)
    # True when a root cause must be empty (Flaky Test is labeled at category level only).
    no_cause: bool = False


_C = Cause

# Root causes and actions, exactly as listed in the labeling guide, section 2. Root causes of
# Network Issue come from Table 1 of Ge & Zhang (2026); the guide's section 4 uses the same names.
CATEGORIES: dict[str, Category] = {
    c.name: c
    for c in [
        Category(
            "Network Issue",
            (
                _C("Request Timeout", ("Rerun",)),
                _C("Connection Reset", ("Rerun",)),
                _C("Resource Download Interruption", ("Rerun",)),
                _C("TLS Handshake Failure", ("Rerun",)),
                _C("Connection Refuse", ("Rerun",)),
            ),
        ),
        Category(
            "Dependency Resolution Issue",
            (
                _C("Network Issue", ("Rerun",)),
                _C("Missing Dependency", ("Upload Artifact",)),
            ),
        ),
        Category(
            "External Environment Inconsistency",
            (
                _C("Workflow Policy Violation", ("Add Label", "Approve Pull Request",
                                                 "Mark Pull Request as Ready")),
                _C("Authentication Failure", ("Refresh Token", "Add to Allowlist")),
                _C("Artifact Conflict", ("Delete Artifact",)),
                _C("Tool Intermittent Failure", ("Rerun",)),
                _C("Upstream Repository Issue", ("Fix Upstream Issue",)),
            ),
        ),
        Category(
            "API Service Unavailable",
            (_C("API Rate Limit", ("Rerun",)),),
        ),
        Category(
            "Concurrency Issue",
            (
                _C("Lock Contention", ("Rerun",)),
                _C("Concurrent Collection Modification", ("Rerun",)),
            ),
        ),
        Category(
            "Compilation Error",
            (
                _C("Network Issue", ("Rerun",)),
                _C("Corrupted Cache", ("Refresh Cache",)),
                _C("Dirty Cache", ("Refresh Cache",)),
                _C("Upstream Repository Issue", ("Fix Upstream Issue",)),
                _C("Runner Incompatibility", ("Update Runner",)),
                _C("Tool Intermittent Failure", ("Rerun",)),
                _C("Missing Dependency", ("Upload Artifact",)),
            ),
        ),
        Category(
            "Execution Crash",
            (
                _C("Out Of Memory", ("Rerun",)),
                _C("Unstable Runner Environment", ("Rerun",)),
            ),
        ),
        Category(
            "File System Interaction Error",
            (
                _C("Network Issue", ("Rerun",)),
                _C("API Rate Limit", ("Rerun",)),
                _C("External Resource Inconsistency", ("Update External Resource",)),
                _C("Unstable Cache Key", ("Rerun",)),
                _C("Authentication Failure", ("Update Permission",)),
            ),
        ),
        Category(
            "Static Analysis Error",
            (
                _C("Upstream Repository Issue", ("Fix Upstream Issue",)),
                _C("Network Issue", ("Rerun",)),
                _C("External Resource Inconsistency", ("Update External Resource",)),
                _C("Stale Cache", ("Refresh Cache",)),
                _C("API Rate Limit", ("Rerun",)),
            ),
        ),
        Category(
            "Memory Limit",
            (
                _C("Heap Memory Exhaustion", ("Rerun",)),
                _C("Disk Space Exhaustion", ("Clean Disk Space",)),
            ),
        ),
        Category("Code Logic Errors"),
        Category("Plugin/Tool Errors"),
        Category("Git Repository Errors"),
        Category("Cache Errors", fallback_actions=("Rerun", "Refresh Cache")),
        Category("Build Script Errors"),
        Category("Flaky Test", fallback_actions=("Rerun and Report Test",), no_cause=True),
        Category("Genuine Failure", fallback_actions=("Fix the Code",)),
        Category("Other", fallback_actions=("",)),
    ]
}

ALL_ACTIONS = sorted(
    {a for c in CATEGORIES.values() for cause in c.causes for a in cause.actions}
    | {a for c in CATEGORIES.values() for a in c.fallback_actions}
)


def allowed_actions(category: str, root_cause: str) -> tuple[str, ...]:
    """The actions a verdict may take, given its category and root cause. An unlisted root
    cause falls back to the category defaults: check() reports it separately."""
    cat = CATEGORIES[category]
    cause = next((c for c in cat.causes if c.name == root_cause), None)
    return cause.actions if cause else cat.fallback_actions


def check(verdict: dict, *, log_lines: dict[int, str] | None = None) -> list[str]:
    """Every rule a verdict violates, empty when it is valid. `verdict` is the JSON the
    model returns (see prompt.py); `root_cause` and `note` may be empty strings."""
    schema = {
        "is_flaky": str, "category": str, "root_cause": str, "action": str,
        "justification": str, "evidence": list, "uncertain": bool, "note": str,
    }
    errors = [
        f"{key} must be a {expected.__name__}"
        for key, expected in schema.items()
        if not isinstance(verdict.get(key), expected)
    ]
    extra = verdict.keys() - schema.keys()
    if extra:
        errors.append(f"unexpected fields: {', '.join(sorted(extra))}")
    if errors:
        return errors

    if verdict["is_flaky"] not in DECISIONS:
        errors.append(f"is_flaky must be one of {DECISIONS}, got {verdict.get('is_flaky')!r}")
    category = verdict.get("category")
    if category not in CATEGORIES:
        errors.append(f"unknown category {category!r}")
        return errors  # everything else depends on a known category
    root_cause = verdict.get("root_cause", "")
    cat = CATEGORIES[category]
    if cat.no_cause and root_cause:
        errors.append(f"{category} takes no root cause, got {root_cause!r}")
    if root_cause and root_cause not in {c.name for c in cat.causes}:
        errors.append(f"root cause {root_cause!r} is not listed under {category}")
    action = verdict.get("action", "")
    if action not in allowed_actions(category, root_cause):
        errors.append(
            f"action {action!r} does not follow from {category}"
            + (f" / {root_cause}" if root_cause else "")
            + f"; allowed: {list(allowed_actions(category, root_cause))}"
        )
    if not verdict["justification"].strip():
        errors.append("justification is empty")
    if category == "Genuine Failure" and verdict["is_flaky"] == FLAKY:
        errors.append("Genuine Failure cannot have a flaky verdict")
    if category == "Flaky Test" and verdict["is_flaky"] == NOT_FLAKY:
        errors.append("Flaky Test cannot have a not_flaky verdict")
    if verdict["is_flaky"] == NOT_FLAKY and action == "Rerun":
        errors.append(
            "not_flaky cannot recommend a plain Rerun. For a concrete code defect use "
            "Genuine Failure, an empty root_cause, and Fix the Code. For a persistent "
            "external cause use its specific corrective action."
        )
    if verdict["is_flaky"] == UNCERTAIN and not verdict["uncertain"]:
        errors.append("an uncertain verdict must set uncertain to true")
    if not verdict["evidence"] and verdict["is_flaky"] != UNCERTAIN:
        errors.append("a decisive verdict must cite at least one log line")
    for item in verdict["evidence"]:
        if (
            not isinstance(item, dict)
            or item.keys() != {"line", "quote"}
            or type(item["line"]) is not int
            or item["line"] < 1
            or not isinstance(item["quote"], str)
            or not item["quote"].strip()
        ):
            errors.append("each evidence item must contain a positive line and a nonempty quote")
        elif log_lines is not None and log_lines.get(item["line"]) != item["quote"]:
            errors.append(f"evidence at line {item['line']} does not match the log extract")
    return errors
