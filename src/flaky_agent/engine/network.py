"""Recognize a fatal Gradle bootstrap timeout using only evidence from the failed attempt."""

import re
from datetime import datetime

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
        if not match or match["host"].lower().endswith((".localhost", ".local", ".internal")):
            continue
        try:
            instant = datetime.fromisoformat(timestamp[0].strip().lstrip("\ufeff"))
        except ValueError:
            continue
        if not any(start <= instant < end for start, end in case.failed_step_windows):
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
