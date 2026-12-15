"""Recognize corroborated download timeouts in the failed attempt."""

import re
from datetime import datetime
from re import Match

from flaky_agent.data.show import TIMESTAMP_RE
from flaky_agent.engine.case import Case

WRAPPER_TIMEOUT = re.compile(
    r'##\[error\]Exception in thread "main" java\.io\.IOException: '
    r'Downloading from https?://(?P<host>[a-z0-9.-]+\.[a-z]{2,})(?::\d+)?/\S+ '
    r'failed: timeout(?: \(\d+ms\))?$',
    re.IGNORECASE,
)
EARLIER_SUCCESS = re.compile(r"^run \d+, attempt \d+: success \(")
WRAPPER_CONFIG = {"gradle-wrapper.properties", "gradle-wrapper.jar", "gradlew", "gradlew.bat"}


TEST_FAILURE_GROUP = re.compile(r"##\[group\](.+ > .+) failure marker")
MAVEN_TIMEOUT_CAUSE = re.compile(
    r"^\s*Caused by: [\w.]+: Error resolving artifact (?P<artifact>[\w.:+-]+):"
    r".*?Could not transfer artifact (?P=artifact) from/to \S+ "
    r"\(https?://(?P<host>[a-z0-9.-]+\.[a-z]{2,})(?::\d+)?/[^)\s]*\): "
    r"(?:Read|Connect(?:ion)?) timed out\b",
    re.IGNORECASE,
)
LOCAL_SUFFIXES = (".localhost", ".local", ".internal")


def _in_failed_step(case: Case, timestamp: Match[str]) -> bool:
    try:
        instant = datetime.fromisoformat(timestamp[0].strip().lstrip("\ufeff"))
    except ValueError:
        return False
    return any(start <= instant < end for start, end in case.failed_step_windows)


def gradle_timeout_verdict(case: Case) -> dict | None:
    """Keep predictions conservative when run history or wrapper configuration is incomplete."""
    if len(case.failed_steps) != 1 or not case.failed_step_windows:
        return None
    lines = case.log.splitlines()
    for index, raw in enumerate(lines):
        timestamp = TIMESTAMP_RE.match(raw)
        if not timestamp:
            continue
        quote = raw[timestamp.end():]
        match = WRAPPER_TIMEOUT.fullmatch(quote.strip())
        if not match or match["host"].lower().endswith(LOCAL_SUFFIXES):
            continue
        if not _in_failed_step(case, timestamp):
            continue
        if not any("at org.gradle.wrapper." in row for row in lines[index + 1:index + 6]):
            continue
        # A wrapper change or missing diff leaves open a persistent configuration problem.
        known_diff = bool(case.files)
        wrapper_changed = any(
            name.rsplit("/", 1)[-1].lower() in WRAPPER_CONFIG
            or name.startswith(".github/workflows/")
            for file in case.files
            for name in (file.get("filename", ""), file.get("previous_filename", ""))
        )
        probable = known_diff and not wrapper_changed and any(
            EARLIER_SUCCESS.match(outcome) for outcome in case.history
        )
        return {
            "is_flaky": "flaky" if probable else "uncertain",
            "category": "Network Issue",
            "root_cause": "Request Timeout",
            "action": "Rerun",
            "justification": (
                "The Gradle wrapper failed before the build could start because its remote "
                "distribution download timed out."
            ),
            "evidence": [{"line": index + 1, "quote": quote}],
            "uncertain": not probable,
            "note": (
                "A comparable job succeeded before this failure. The timeout appears transient."
                if probable else
                "The available history or diff is insufficient to establish intermittence."
            ),
        }
    return None


def maven_test_timeout_verdict(case: Case) -> dict | None:
    """Abstain when a single reported test failure traces to a Maven transfer timeout."""
    if len(case.failed_steps) != 1 or not case.failed_step_windows:
        return None
    failure_names = set()
    marker = None
    evidence = None
    for number, raw in enumerate(case.log.splitlines(), 1):
        timestamp = TIMESTAMP_RE.match(raw)
        quote = raw[timestamp.end():] if timestamp else raw
        if quote.startswith("##[group]"):
            marker = None
            match = TEST_FAILURE_GROUP.fullmatch(quote)
            if match and timestamp and _in_failed_step(case, timestamp):
                failure_names.add(match[1])
                marker = {"line": number, "quote": quote}
        elif quote.startswith("##[endgroup]"):
            marker = None
        elif marker is not None:
            cause = MAVEN_TIMEOUT_CAUSE.match(quote)
            if cause and not cause["host"].lower().endswith(LOCAL_SUFFIXES):
                if not timestamp or _in_failed_step(case, timestamp):
                    evidence = [marker, {"line": number, "quote": quote}]
    if evidence is None or len(failure_names) != 1:
        return None
    return {
        "is_flaky": "uncertain",
        "category": "Dependency Resolution Issue",
        "root_cause": "Network Issue",
        "action": "Rerun",
        "justification": (
            "The failing test reports an artifact resolution error. The same artifact's "
            "transfer from the remote Maven repository timed out."
        ),
        "evidence": evidence,
        "uncertain": True,
        "note": "A successful retry is needed to confirm intermittence.",
    }
