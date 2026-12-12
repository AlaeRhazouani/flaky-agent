"""Deterministic log reducer: the error regions plus the end of the log, with line numbers.

Kept deterministic on purpose: the same log always gives the same extract, so token counts
are stable across runs (RQ4) and the single-pass diagnosis is reproducible. Line numbers in
the extract are the real 1-based numbers of the full log, so the model can cite evidence and
a human can check it with `flaky-show job <id>`.
"""

from __future__ import annotations

from flaky_agent.data.show import TIMESTAMP_RE, error_lines

MAX_ERROR_LINES = 60  # error lines to search for (the first ones matter; later ones echo them)
ERROR_REGIONS = 8  # error lines around which context is kept
CONTEXT = 3  # lines of context on each side of an error line
TAIL = 40  # lines kept from the end: the build summary usually names the failing step
MAX_LINES = 400  # hard cap on the extract, whatever the regions add up to
LINE_CAP = 300  # characters kept per line, as in flaky-show
FALLBACK = 200  # when no line matches a known error format: keep this many last lines


def reduce_log(log: str) -> str:
    """The extract, rendered as `{line number}  {line}` blocks with omitted ranges marked."""
    total = len(log.splitlines())
    stripped = [
        (n, TIMESTAMP_RE.sub("", line)[:LINE_CAP]) for n, line in enumerate(log.splitlines(), 1)
    ]
    found = error_lines(log, MAX_ERROR_LINES)
    if found:
        anchors = found[:ERROR_REGIONS]
        regions = []
        for n, _ in anchors:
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
        out.append(f"{n:>7}  {stripped[n - 1][1]}")
        previous = n
    return "\n".join(out)
