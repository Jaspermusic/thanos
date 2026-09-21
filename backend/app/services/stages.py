"""Splitting a shell script into named stages, Jenkins Blue Ocean style.

A user marks up their script with comments::

    #!/bin/bash
    set -euo pipefail

    # [STAGE] Build
    make build

    # [STAGE] Deploy
    ./deploy.sh

and the run log comes back grouped, so "it failed" becomes "it failed in
Deploy, 40 seconds in". Nothing else about the script changes, and a
script with no markers at all runs exactly as it always did.

How it works
------------

The obvious implementation - split the file and run each block as its own
`bash` - is wrong, and wrong in a way that would only show up in other
people's scripts. Separate processes do not share variables, `cd`, shell
options, traps or exported state, so `export TAG=$(git rev-parse HEAD)` in
one stage would vanish before the next. Stages are a *reporting* concept
here; they must not change what the script means.

So the script runs as one process, and Thanos edits the file to announce
its own progress. Each `# [STAGE] name` comment line is rewritten to::

    printf '%s\\n' '<marker>' # [STAGE] name

one line replaced by one line, so every line number in every error message
and stack trace still points where the author expects. The marker carries
a per-run nonce so a script that happens to echo something similar cannot
forge a stage transition, and marker lines are filtered out of the visible
log.

The rewrite happens to the *checkout*, which is cloned fresh into a
disposable sandbox for every run and deleted afterwards. That matters more
than it looks: writing a transformed copy elsewhere would change `$0` and
`${BASH_SOURCE[0]}`, breaking the extremely common
`cd "$(dirname "$0")"` idiom. Editing in place keeps the file's identity,
path and line numbering all exactly as the author wrote them.

Safety
------

Two guards keep the rewrite from ever corrupting a script:

- **Heredocs are tracked.** A `# [STAGE]` line inside `<<'EOF' ... EOF` is
  data, not a comment, and rewriting it would silently change what the
  script feeds to another program.
- **The result is syntax-checked** with `bash -n`. If the rewritten script
  does not parse, Thanos discards the rewrite and runs the original
  untouched, reporting a single unstaged block. Staging is a convenience;
  it is never allowed to be the reason a run fails.
"""

from __future__ import annotations

import asyncio
import re
import secrets as _secrets
from dataclasses import dataclass, field
from datetime import datetime, timezone

import structlog

log = structlog.get_logger()

# `# [STAGE] name`, `#[stage]name`, `  # [Stage]  Deploy to prod  ` all
# work. Case-insensitive and whitespace-tolerant because this is something
# people type from memory into a comment, and a marker that silently does
# nothing because of a capital letter is a bad experience.
STAGE_PATTERN = re.compile(r"^(?P<indent>\s*)#\s*\[stage\]\s*(?P<name>.*?)\s*$", re.IGNORECASE)

MAX_STAGES = 100
"""A cap, not a target. Guards against a generated file with thousands of
markers turning one run's history into a payload nothing wants to render."""

MAX_STAGE_NAME = 80

SETUP_STAGE = "Setup"
"""Thanos's own first stage: clone, validate, virtualenv, setup command.
Always present, even for a script with no markers, because "the clone
failed" and "your script failed" are the two most common outcomes and they
should never be confused for each other."""

DEFAULT_STAGE = "Script"
"""What the body of an unmarked script is called. Also what a marker with
no name after it becomes, numbered - `# [STAGE]` on its own yields
"Stage 2", "Stage 3" and so on, counting the stage's position in the
script, so the log still reads sensibly."""

# Statuses a stage can end in. 'skipped' covers stages after a failure:
# with `set -e` the script stops, and reporting the rest as "not run" is
# more honest than leaving them looking pending forever.
STATUS_RUNNING = "running"
STATUS_SUCCESS = "success"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"


STAGE_HEADER_PREFIX = "[thanos] ▸ "
"""What a stage transition looks like in the plain-text log.

The structured timeline in `ExecutionLog.stages` is the authoritative
record; this line exists so the log still reads correctly for anyone
looking at raw text, downloading it, or grepping it - the same reason the
rest of Thanos's progress lines are readable sentences rather than codes.
"""


def header_line(name: str) -> str:
    return f"{STAGE_HEADER_PREFIX}{name}"


@dataclass
class Stage:
    """One stage's live and final state."""

    name: str
    status: str = STATUS_RUNNING
    started_at: float = 0.0
    """Seconds since the run began, so the UI can lay out a timeline
    without needing everyone's clocks to agree."""
    duration_s: float = 0.0
    line_count: int = 0

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "status": self.status,
            "started_at": round(self.started_at, 2),
            "duration_s": round(self.duration_s, 2),
            "line_count": self.line_count,
        }


@dataclass
class ParsedScript:
    """The outcome of marking up a script."""

    stages: list[str]
    """Stage names in script order, excluding Thanos's own Setup stage."""
    content: str | None
    """The rewritten script, or None when nothing needed rewriting."""
    marker_prefix: str
    warnings: list[str] = field(default_factory=list)


def _clean_name(raw: str, position: int) -> str:
    name = " ".join(raw.split())
    if not name:
        return f"Stage {position}"
    if len(name) > MAX_STAGE_NAME:
        name = name[: MAX_STAGE_NAME - 1].rstrip() + "…"
    return name


def _heredoc_delimiter(line: str) -> str | None:
    """The delimiter a line opens a heredoc with, if it opens one.

    Intentionally simple: it looks for `<<` or `<<-` followed by a word,
    quoted or not. That covers how heredocs are written in practice. It is
    not a bash parser, and does not need to be - anything it gets wrong is
    caught by the `bash -n` check before the rewrite is used.
    """
    match = re.search(r"<<-?\s*(?P<q>['\"]?)(?P<word>[A-Za-z_][A-Za-z0-9_]*)(?P=q)", line)
    if not match:
        return None
    # `a << b` is a left-shift inside (( )) or a redirect from a file
    # descriptor, neither of which starts a heredoc body.
    if "<<<" in line:
        return None
    return match.group("word")


def make_marker_prefix() -> str:
    """A per-run, unguessable marker prefix.

    Per-run so that output captured from one run can never be replayed to
    fake stage transitions in another, and unguessable so a script cannot
    move itself between stages by printing the right string - stage timings
    are used in the audit history, so they should mean something.
    """
    return f"::thanos-stage-{_secrets.token_hex(8)}::"


def parse(script_text: str, marker_prefix: str) -> ParsedScript:
    """Find the stages in a script and return it rewritten to announce them.

    Returns `content=None` when the script has no stage markers, so the
    caller can leave the file completely untouched in the common case.
    """
    lines = script_text.split("\n")
    names: list[str] = []
    warnings: list[str] = []
    out: list[str] = []
    heredoc_end: str | None = None
    truncated = False

    for line in lines:
        if heredoc_end is not None:
            # Inside a heredoc body: copy verbatim, and only leave when the
            # delimiter appears alone on a line (`<<-` allows leading tabs).
            if line.strip() == heredoc_end:
                heredoc_end = None
            out.append(line)
            continue

        match = STAGE_PATTERN.match(line)
        if match:
            if len(names) >= MAX_STAGES:
                if not truncated:
                    warnings.append(f"Only the first {MAX_STAGES} stages are tracked; the rest run as one block.")
                    truncated = True
                out.append(line)
                continue
            name = _clean_name(match.group("name"), len(names) + 2)
            names.append(name)
            # One line in, one line out - see the module docstring. The
            # original comment is kept on the end so anyone reading the
            # file inside the sandbox still sees what it was.
            # Terminated with the prefix as well as started by it, so
            # the payload can be extracted exactly even when the line
            # around it is a `set -x` trace that adds a closing quote.
            marker = f"{marker_prefix}{len(names)}:{name}{marker_prefix}"
            out.append(f"{match.group('indent')}printf '%s\\n' {_shell_single_quote(marker)} {line.strip()}")
            continue

        heredoc_end = _heredoc_delimiter(line)
        out.append(line)

    if not names:
        return ParsedScript(stages=[], content=None, marker_prefix=marker_prefix, warnings=warnings)
    return ParsedScript(stages=names, content="\n".join(out), marker_prefix=marker_prefix, warnings=warnings)


def _shell_single_quote(value: str) -> str:
    """Single-quote for bash. `shlex.quote` would leave a simple word bare,
    and the marker must always be one literal argument regardless of what
    characters a stage name happens to contain."""
    return "'" + value.replace("'", "'\\''") + "'"


async def syntax_ok(path_or_text: str, *, is_path: bool = False) -> bool:
    """Whether bash can parse this, via `bash -n`.

    Parsing only - `-n` reads and checks the script without executing a
    single command, so this is safe to run on anything.
    """
    try:
        if is_path:
            proc = await asyncio.create_subprocess_exec(
                "bash", "-n", path_or_text, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
            )
            await asyncio.wait_for(proc.wait(), timeout=15)
            return proc.returncode == 0
        proc = await asyncio.create_subprocess_exec(
            "bash",
            "-n",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.communicate(path_or_text.encode("utf-8")), timeout=15)
        return proc.returncode == 0
    except (OSError, asyncio.TimeoutError):
        # bash missing or wedged. Report "not ok" so the caller falls back
        # to the untouched script, which is always the safe direction.
        return False


class StageTracker:
    """Turns a stream of output lines into a timeline of stages.

    Fed every line the run produces. Marker lines are consumed (they never
    reach the log); everything else is attributed to whichever stage is
    currently open.
    """

    def __init__(self, marker_prefix: str, *, clock=None) -> None:
        self._prefix = marker_prefix
        self._clock = clock or (lambda: datetime.now(timezone.utc).timestamp())
        self._origin = self._clock()
        self.stages: list[Stage] = []
        self.planned: list[str] = []
        """Stage names known from parsing but not yet reached, so the UI can
        show the whole pipeline greyed out from the first second rather than
        drawing it in as it goes."""
        self._last_ordinal: str | None = None

    @property
    def marker_prefix(self) -> str:
        return self._prefix

    def plan(self, names: list[str]) -> None:
        self.planned = list(names)

    def begin(self, name: str) -> Stage:
        """Open a stage, closing the previous one as successful.

        Reaching stage N+1 is the only proof stage N finished without
        killing the script, which is exactly what success means for a
        reporting-only construct like this.
        """
        now = self._clock()
        if self.stages:
            previous = self.stages[-1]
            if previous.status == STATUS_RUNNING:
                previous.status = STATUS_SUCCESS
                previous.duration_s = now - (self._origin + previous.started_at)
        stage = Stage(name=name, started_at=now - self._origin)
        self.stages.append(stage)
        if name in self.planned:
            self.planned.remove(name)
        return stage

    def consume(self, line: str) -> Stage | None:
        """Handle one output line.

        Returns the newly opened Stage if this line was a stage marker (and
        the caller should therefore not display it), or None for ordinary
        output.
        """
        index = line.find(self._prefix)
        if index == -1:
            if self.stages:
                self.stages[-1].line_count += 1
            return None
        # Take everything after the prefix. Using find rather than
        # startswith matters under `set -x`, where bash echoes the printf
        # command itself with a `+ ` prefix - that trace line would
        # otherwise be displayed and leak the marker into the log.
        payload = line[index + len(self._prefix) :]
        # The marker is closed by the prefix as well as opened by it, so
        # anything the surrounding line adds (a trailing quote from a
        # `set -x` trace, a timestamp appended by a log wrapper) is
        # discarded rather than becoming part of the stage name.
        terminator = payload.find(self._prefix)
        if terminator != -1:
            payload = payload[:terminator]
        ordinal, _, name = payload.partition(":")
        # ...and that same `set -x` trace means each marker can be seen
        # twice: once as the traced command, once as its output. The
        # ordinal in the marker makes the second sighting recognisable, so
        # a traced run reports one stage instead of two identical ones.
        if ordinal and ordinal == self._last_ordinal:
            return None
        self._last_ordinal = ordinal
        return self.begin(name.strip() or DEFAULT_STAGE)

    def finish(self, *, success: bool) -> list[dict]:
        """Close out the timeline and return it as JSON-ready dicts."""
        now = self._clock()
        if self.stages:
            last = self.stages[-1]
            if last.status == STATUS_RUNNING:
                last.status = STATUS_SUCCESS if success else STATUS_FAILED
                last.duration_s = now - (self._origin + last.started_at)
        # Anything the script never reached did not run. That is true even
        # when the run "succeeded" - a script that exits 0 early, or that
        # returns before its last stage, genuinely never executed those
        # blocks, and reporting them as passed would be a lie the history
        # keeps forever.
        for name in self.planned:
            self.stages.append(Stage(name=name, status=STATUS_SKIPPED))
        self.planned = []
        return [stage.as_dict() for stage in self.stages]

    def fail_current(self) -> None:
        """Mark the open stage failed - used when the run is aborted from
        outside (timeout, cancellation) rather than by the script exiting."""
        if self.stages and self.stages[-1].status == STATUS_RUNNING:
            self.stages[-1].status = STATUS_FAILED
            self.stages[-1].duration_s = self._clock() - (self._origin + self.stages[-1].started_at)
