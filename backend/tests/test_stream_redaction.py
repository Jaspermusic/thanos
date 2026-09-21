"""Long-line handling in the runner's output stream.

`_stream_process` reads raw chunks from the subprocess and splits lines
itself. Two things used to go wrong on a line longer than the read buffer:

1. Data loss. The old code called `StreamReader.readline()` and fell back
   to `read()` on overflow - but `readline()` *clears its internal buffer*
   before raising, so the fallback read returned only bytes that arrived
   afterwards. A single oversized line destroyed almost the whole log.
2. Redaction bypass. Redaction runs per emitted string, so a secret
   straddling the cut matched neither half and reached the database, the
   log file and the live WebSocket in the clear.

These tests pin both behaviours so they cannot regress.
"""

from __future__ import annotations

import sys

import pytest

from app.services import repo_runner
from app.services.repo_runner import _STREAM_CHUNK_BYTES, _stream_process

# Long enough to be a plausible credential and to survive MIN_REDACT_LEN.
SECRET = "SUPERSECRETTOKENVALUE1234567890"


async def _run_emitting(script: str, secrets: tuple[str, ...], tmp_path):
    """Run a Python one-liner and return (collected_lines, stored lines)."""
    streamed: list[str] = []
    outcome = await _stream_process(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
        timeout=60,
        on_line=streamed.append,
        secrets=secrets,
    )
    return streamed, outcome


@pytest.mark.asyncio
async def test_secret_split_across_a_chunk_boundary_is_redacted(tmp_path):
    """The regression: one unbroken line far longer than the read buffer,
    with the secret positioned so it spans the 256 KB cut."""
    filler = _STREAM_CHUNK_BYTES - len(SECRET) // 2
    script = (
        "import sys;"
        f"sys.stdout.write('A' * {filler});"
        f"sys.stdout.write({SECRET!r});"
        "sys.stdout.write('B' * 100);"
        "sys.stdout.write('\\n')"
    )

    streamed, outcome = await _run_emitting(script, (SECRET,), tmp_path)

    assert SECRET not in "".join(streamed), "secret leaked into the live stream"
    assert SECRET not in "\n".join(outcome.lines), "secret leaked into the stored output"


@pytest.mark.asyncio
async def test_oversized_line_is_not_discarded(tmp_path):
    """The data-loss regression: a single line several times the read
    buffer must arrive intact, not be thrown away by readline()."""
    payload = _STREAM_CHUNK_BYTES * 3 + 517
    script = f"import sys; sys.stdout.write('A' * {payload}); sys.stdout.write('\\n')"

    streamed, outcome = await _run_emitting(script, (), tmp_path)

    received = "".join(streamed)
    assert received.count("A") == payload, f"expected {payload} bytes of output, got {received.count('A')}"
    assert outcome.exit_code == 0


@pytest.mark.asyncio
async def test_oversized_line_does_not_lose_following_lines(tmp_path):
    """Output produced after an oversized line must still be captured."""
    script = (
        "import sys;"
        f"sys.stdout.write('A' * {_STREAM_CHUNK_BYTES * 2});"
        "sys.stdout.write('\\n');"
        "print('after-the-big-line')"
    )

    streamed, _ = await _run_emitting(script, (), tmp_path)

    assert streamed[-1] == "after-the-big-line"


@pytest.mark.asyncio
async def test_secret_on_a_normal_line_is_still_redacted(tmp_path):
    """The ordinary path must keep working unchanged."""
    script = f"print('token is {SECRET} ok')"
    streamed, outcome = await _run_emitting(script, (SECRET,), tmp_path)

    assert SECRET not in "".join(streamed)
    assert SECRET not in "\n".join(outcome.lines)
    assert "***redacted***" in "\n".join(outcome.lines)


@pytest.mark.asyncio
async def test_line_splitting_is_preserved(tmp_path):
    """Buffering across chunks must not merge or drop ordinary lines."""
    script = "print('alpha'); print('beta'); print('gamma')"
    streamed, outcome = await _run_emitting(script, (), tmp_path)

    assert streamed == ["alpha", "beta", "gamma"]
    assert outcome.exit_code == 0


@pytest.mark.asyncio
async def test_final_line_without_a_trailing_newline_is_not_lost(tmp_path):
    """EOF must flush whatever is still buffered."""
    script = "import sys; sys.stdout.write('no trailing newline')"
    streamed, _ = await _run_emitting(script, (), tmp_path)

    assert streamed == ["no trailing newline"]


@pytest.mark.asyncio
async def test_multiline_secret_is_redacted_line_by_line(tmp_path):
    """A PEM-style secret never matches whole, so each line must be
    redacted on its own (expand_secret_values' job) - verify end to end."""
    pem = "-----BEGIN KEY-----\nAAAABBBBCCCCDDDDEEEEFFFF\n-----END KEY-----"
    script = "print('''" + pem + "''')"

    streamed, outcome = await _run_emitting(script, (pem,), tmp_path)

    assert "AAAABBBBCCCCDDDDEEEEFFFF" not in "".join(streamed)
    assert "AAAABBBBCCCCDDDDEEEEFFFF" not in "\n".join(outcome.lines)


def test_redact_handles_a_secret_shorter_than_the_minimum(tmp_path):
    """Very short values are deliberately not redacted; confirm that does
    not raise and does not blank out ordinary text."""
    assert repo_runner.redact("hello world", ("ab",)) == "hello world"
