"""Tests for the shell stage parser.

The rewrite in `stages.parse` edits somebody's script before running it,
so the bar here is higher than "it finds the markers": it must preserve
line numbers exactly, must never touch a marker that is really data inside
a heredoc, and must produce something bash can still parse.
"""

from __future__ import annotations

import pytest

from app.services import stages


def _parse(text: str):
    return stages.parse(text, "::mark::")


def test_script_without_markers_is_left_completely_alone():
    parsed = _parse("#!/bin/bash\necho hello\n")
    assert parsed.stages == []
    # None, not a copy of the input: the caller uses this to skip writing
    # the file at all, which is what makes the no-markers path zero-risk.
    assert parsed.content is None


def test_markers_become_stages_in_script_order():
    parsed = _parse("# [STAGE] Build\nmake\n# [STAGE] Deploy\n./deploy.sh\n")
    assert parsed.stages == ["Build", "Deploy"]


@pytest.mark.parametrize(
    "line",
    [
        "# [STAGE] Build",
        "#[STAGE]Build",
        "#  [stage]   Build  ",
        "\t# [Stage] Build",
        "    # [STAGE] Build",
    ],
)
def test_marker_syntax_is_forgiving(line: str):
    assert _parse(f"{line}\nmake\n").stages == ["Build"]


def test_unnamed_stage_gets_a_positional_default():
    parsed = _parse("# [STAGE]\nmake\n# [STAGE]\nship\n")
    # Numbered from 2 because Thanos's own Setup stage is always first.
    assert parsed.stages == ["Stage 2", "Stage 3"]


def test_line_numbers_are_preserved_exactly():
    source = "#!/bin/bash\n# [STAGE] One\necho a\n# [STAGE] Two\necho b\n"
    parsed = _parse(source)
    assert parsed.content is not None
    assert len(parsed.content.split("\n")) == len(source.split("\n"))
    # And the rewritten lines are still in their original positions, so an
    # error reported at "line 5" is still `echo b`.
    assert parsed.content.split("\n")[4] == "echo b"


def test_indentation_is_preserved_so_markers_work_inside_blocks():
    parsed = _parse("if true; then\n    # [STAGE] Inner\n    echo x\nfi\n")
    assert parsed.stages == ["Inner"]
    assert parsed.content is not None
    assert parsed.content.split("\n")[1].startswith("    printf ")


def test_marker_inside_a_quoted_heredoc_is_data_and_untouched():
    source = "cat <<'EOF'\n# [STAGE] not a stage\nEOF\n# [STAGE] real\nmake\n"
    parsed = _parse(source)
    assert parsed.stages == ["real"]
    assert parsed.content is not None
    # The heredoc body must reach the downstream program byte for byte.
    assert "# [STAGE] not a stage" in parsed.content
    assert parsed.content.split("\n")[1] == "# [STAGE] not a stage"


def test_marker_inside_an_unquoted_heredoc_is_also_untouched():
    parsed = _parse("cat <<EOF\n# [STAGE] nope\nEOF\n# [STAGE] yes\nmake\n")
    assert parsed.stages == ["yes"]


def test_indented_heredoc_delimiter_still_closes_the_body():
    source = "cat <<-EOF\n# [STAGE] data\n\tEOF\n# [STAGE] code\nmake\n"
    parsed = _parse(source)
    assert parsed.stages == ["code"]


def test_herestring_does_not_open_a_heredoc():
    # `<<<` is a here-string with no body; treating it as a heredoc would
    # swallow the rest of the file and lose every later stage.
    parsed = _parse('grep x <<< "$var"\n# [STAGE] After\nmake\n')
    assert parsed.stages == ["After"]


def test_stage_name_is_length_capped():
    parsed = _parse(f"# [STAGE] {'x' * 500}\nmake\n")
    assert len(parsed.stages[0]) <= stages.MAX_STAGE_NAME


def test_stage_count_is_capped_with_a_warning():
    source = "".join(f"# [STAGE] s{i}\necho {i}\n" for i in range(stages.MAX_STAGES + 10))
    parsed = _parse(source)
    assert len(parsed.stages) == stages.MAX_STAGES
    assert parsed.warnings
    # The overflow markers stay as plain comments rather than being
    # dropped, so the script itself is unchanged in behaviour.
    assert parsed.content is not None
    assert parsed.content.count("# [STAGE] s") >= 10


def test_quotes_in_a_stage_name_cannot_break_out_of_the_marker():
    parsed = _parse('# [STAGE] it\'s "quoted" $(rm -rf /)\nmake\n')
    assert parsed.content is not None
    # The whole name has to survive as one literal argument - if quoting
    # were wrong here a stage name would be a command injection into the
    # user's own shell, and worse, a silent syntax error.
    assert "$(rm -rf /)" in parsed.content


async def test_rewritten_script_still_parses_as_bash():
    source = (
        "#!/bin/bash\n"
        "set -euo pipefail\n"
        "# [STAGE] Build\n"
        "for i in 1 2 3; do\n"
        "  echo $i\n"
        "done\n"
        "# [STAGE] Deploy\n"
        "cat <<'EOF'\n"
        "hello\n"
        "EOF\n"
    )
    parsed = _parse(source)
    assert parsed.content is not None
    assert await stages.syntax_ok(parsed.content) is True


async def test_syntax_ok_rejects_broken_bash():
    assert await stages.syntax_ok("if true; then\n") is False


def test_marker_prefix_is_unique_per_run():
    assert stages.make_marker_prefix() != stages.make_marker_prefix()


# --------------------------------------------------------------------------
# StageTracker
# --------------------------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _marker(ordinal: int, name: str) -> str:
    """The exact wire format `stages.parse` emits, built once here so the
    tracker tests break if the two ever drift apart."""
    return f"::mark::{ordinal}:{name}::mark::"


def _tracker():
    clock = _Clock()
    return stages.StageTracker("::mark::", clock=clock), clock


def test_tracker_opens_stages_and_hides_marker_lines():
    tracker, clock = _tracker()
    assert tracker.consume("ordinary output") is None
    opened = tracker.consume(_marker(1, "Build"))
    assert opened is not None and opened.name == "Build"
    clock.now += 5
    tracker.consume("compiling")
    result = tracker.finish(success=True)
    assert [s["name"] for s in result] == ["Build"]
    assert result[0]["status"] == "success"
    assert result[0]["line_count"] == 1


def test_reaching_the_next_stage_closes_the_previous_one_as_passed():
    tracker, clock = _tracker()
    tracker.consume(_marker(1, "Build"))
    clock.now += 10
    tracker.consume(_marker(2, "Deploy"))
    clock.now += 3
    result = tracker.finish(success=True)
    assert result[0]["status"] == "success"
    assert result[0]["duration_s"] == 10.0
    assert result[1]["duration_s"] == 3.0


def test_failure_is_attributed_to_the_open_stage():
    tracker, _ = _tracker()
    tracker.consume(_marker(1, "Build"))
    tracker.consume(_marker(2, "Deploy"))
    result = tracker.finish(success=False)
    assert result[0]["status"] == "success"
    assert result[1]["status"] == "failed"


def test_stages_never_reached_are_reported_as_skipped():
    tracker, _ = _tracker()
    tracker.plan(["Build", "Test", "Deploy"])
    tracker.consume(_marker(1, "Build"))
    result = tracker.finish(success=False)
    assert [(s["name"], s["status"]) for s in result] == [
        ("Build", "failed"),
        ("Test", "skipped"),
        ("Deploy", "skipped"),
    ]


def test_unreached_stages_are_skipped_even_when_the_run_exits_zero():
    # A script that returns early really did not run them; calling them
    # successful would put a false record in the permanent history.
    tracker, _ = _tracker()
    tracker.plan(["Build", "Deploy"])
    tracker.consume(_marker(1, "Build"))
    result = tracker.finish(success=True)
    assert [(s["name"], s["status"]) for s in result] == [("Build", "success"), ("Deploy", "skipped")]


def test_set_x_trace_of_the_marker_does_not_double_count_a_stage():
    tracker, _ = _tracker()
    tracker.consume("+ printf '%s\\n' '" + _marker(1, "Build") + "'")
    tracker.consume(_marker(1, "Build"))
    result = tracker.finish(success=True)
    assert [s["name"] for s in result] == ["Build"]


def test_marker_is_recognised_even_with_a_prefix_on_the_line():
    tracker, _ = _tracker()
    assert tracker.consume("+ " + _marker(1, "Build")) is not None


def test_fail_current_marks_the_open_stage_failed():
    tracker, clock = _tracker()
    tracker.consume(_marker(1, "Build"))
    clock.now += 2
    tracker.fail_current()
    assert tracker.stages[-1].status == "failed"
    assert tracker.stages[-1].duration_s == 2.0
