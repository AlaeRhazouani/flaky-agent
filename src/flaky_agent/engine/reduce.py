"""Deterministic log reducer: the error regions plus the end of the log, with line numbers.

The same log and step metadata yield the same extract and a stable input size for RQ4.
Lines retain their original 1-based numbers so the engine can verify quoted evidence.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from flaky_agent.data.show import ERROR_RE, TIMESTAMP_RE

ERROR_REGIONS = 8  # keep early and late errors around the failing area
CONTEXT = 3  # lines of context on each side of an error line
TAIL = 40  # lines kept from the end: the build summary usually names the failing step
MAX_LINES = 400  # hard cap on the extract, whatever the regions add up to
LINE_CAP = 300  # characters kept per line, as in flaky-show
FALLBACK = 200  # when no line matches a known error format: keep this many last lines


def _error_anchors(
    lines: list[str], failed_step_windows: Sequence[tuple[datetime, datetime]]
) -> list[int]:
    errors = []
    failed_step_errors = []
    for number, line in enumerate(lines, 1):
        timestamp = TIMESTAMP_RE.match(line)
        text = line[timestamp.end():] if timestamp else line
        if not ERROR_RE.search(text):
            continue
        errors.append(number)
        if not timestamp or not failed_step_windows:
            continue
        try:
            time = datetime.fromisoformat(timestamp[0].strip().lstrip("\ufeff"))
        except ValueError:
            continue
        if any(start <= time < end for start, end in failed_step_windows):
            failed_step_errors.append(number)
    relevant = failed_step_errors or errors
    half = ERROR_REGIONS // 2
    return sorted(set(relevant[:half] + relevant[-half:]))


def reduce_log(
    log: str, *, failed_step_windows: Sequence[tuple[datetime, datetime]] = ()
) -> str:
    """The extract, rendered as `{line number}  {line}` blocks with omitted ranges marked."""
    lines = log.splitlines()
    total = len(lines)
    anchors = _error_anchors(lines, failed_step_windows)
    if anchors:
        regions = []
        for n in anchors:
            start = max(n - CONTEXT, 1)
            end = min(n + CONTEXT, total)
            if regions and start <= regions[-1][1] + 1:
                regions[-1] = (regions[-1][0], end)  # merge with the previous region
            else:
                regions.append((start, end))
        regions.append((max(total - TAIL + 1, 1), total))
    else:
        # Unknown error format: like flaky-show, fall back to the end of the log.
        regions = [(max(total - FALLBACK + 1, 1), total)]

    picked = sorted({n for start, end in regions for n in range(start, end + 1)})[:MAX_LINES]
    out = [
        f"[log has {total} lines; extract keeps error regions and the end; "
        f"line numbers are the real ones]"
    ]
    previous = 0
    for n in picked:
        if previous and n > previous + 1:
            out.append(f"    ...  ({previous + 1}-{n - 1} omitted)")
        line = TIMESTAMP_RE.sub("", lines[n - 1])[:LINE_CAP]
        out.append(f"{n:>7}  {line}")
        previous = n
    return "\n".join(out)
