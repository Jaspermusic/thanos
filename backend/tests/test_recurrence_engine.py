"""Unit tests for the recurrence engine: sequential numbering, cadence
changes mid-flight without touching history, and per-occurrence overrides.
"""

from datetime import date

from app.models.recurring import OccurrenceOverride, RecurrenceRule, RecurringTask
from app.services.recurrence_engine import generate_occurrences


def _rt(**kwargs) -> RecurringTask:
    rt = RecurringTask(
        id=1,
        key="test-cycle",
        app_name="TestApp",
        title_template=kwargs.pop("title_template", "R{n}"),
        start_number=kwargs.pop("start_number", 1),
        environment=kwargs.pop("environment", "prod"),
        owner=kwargs.pop("owner", ""),
        script_ref=kwargs.pop("script_ref", ""),
        script_params=kwargs.pop("script_params", {}),
        end_date=kwargs.pop("end_date", None),
    )
    rt.rules = kwargs.pop("rules", [])
    rt.overrides = kwargs.pop("overrides", [])
    return rt


def test_simple_biweekly_sequence():
    rt = _rt(
        title_template="ATSEv2 R{n}",
        start_number=14,
        rules=[RecurrenceRule(effective_from=date(2026, 7, 6), interval_weeks=2)],
    )
    occs = generate_occurrences(rt, date(2026, 7, 1), date(2026, 8, 31))
    dates_and_titles = [(o.occurrence_date, o.title) for o in occs]
    assert dates_and_titles == [
        (date(2026, 7, 6), "ATSEv2 R14"),
        (date(2026, 7, 20), "ATSEv2 R15"),
        (date(2026, 8, 3), "ATSEv2 R16"),
        (date(2026, 8, 17), "ATSEv2 R17"),
        (date(2026, 8, 31), "ATSEv2 R18"),
    ]


def test_cadence_change_mid_flight_preserves_history_and_numbering():
    """Slowing from every-2-weeks to every-3-weeks starting 2026-10-05
    should not alter any occurrence before that date, and numbering must
    keep incrementing by 1 straight through the change."""
    rt = _rt(
        title_template="ATSEv2 R{n}",
        start_number=14,
        rules=[
            RecurrenceRule(effective_from=date(2026, 7, 6), interval_weeks=2),
            RecurrenceRule(effective_from=date(2026, 10, 5), interval_weeks=3),
        ],
    )
    occs = generate_occurrences(rt, date(2026, 7, 1), date(2026, 12, 31))
    dates_and_titles = [(o.occurrence_date, o.title) for o in occs]

    # history before the cadence change is untouched (still every 2 weeks)
    assert dates_and_titles[:6] == [
        (date(2026, 7, 6), "ATSEv2 R14"),
        (date(2026, 7, 20), "ATSEv2 R15"),
        (date(2026, 8, 3), "ATSEv2 R16"),
        (date(2026, 8, 17), "ATSEv2 R17"),
        (date(2026, 8, 31), "ATSEv2 R18"),
        (date(2026, 9, 14), "ATSEv2 R19"),
    ]
    # numbering keeps incrementing sequentially through the cadence change
    numbers = [o.number for o in occs]
    assert numbers == list(range(14, 14 + len(occs)))
    # spacing after the change reflects the new 3-week interval
    post_change = [o.occurrence_date for o in occs if o.occurrence_date >= date(2026, 10, 5)]
    for a, b in zip(post_change, post_change[1:], strict=False):
        assert (b - a).days == 21


def test_override_skip_marks_single_occurrence_without_removing_it():
    """Skipping is a presentation state, not a delete.

    The occurrence must still be generated (so the calendar can strike it
    through and offer "un-skip" on the entry itself) and must still hold
    its place in the numbering. Dropping it made "Skip this occurrence"
    behave exactly like a delete, with no way back from the calendar.
    """
    rt = _rt(
        start_number=1,
        rules=[RecurrenceRule(effective_from=date(2026, 1, 1), interval_weeks=1)],
        overrides=[OccurrenceOverride(occurrence_date=date(2026, 1, 8), skipped=True)],
    )
    occs = generate_occurrences(rt, date(2026, 1, 1), date(2026, 1, 22))
    by_date = {o.occurrence_date: o for o in occs}
    assert sorted(by_date) == [date(2026, 1, 1), date(2026, 1, 8), date(2026, 1, 15), date(2026, 1, 22)]
    assert by_date[date(2026, 1, 8)].skipped is True
    assert all(not by_date[d].skipped for d in by_date if d != date(2026, 1, 8))
    # Numbering is unaffected: the skipped slot keeps its number.
    assert [o.number for o in occs] == [1, 2, 3, 4]


def test_occurrence_position_comes_from_its_override():
    """A release train occurrence can be positioned within its day; one
    that nobody has reordered reports None so it keeps the historical
    fallback ordering."""
    rt = _rt(
        start_number=1,
        rules=[RecurrenceRule(effective_from=date(2026, 1, 1), interval_weeks=1)],
        overrides=[OccurrenceOverride(occurrence_date=date(2026, 1, 8), position=0)],
    )
    occs = generate_occurrences(rt, date(2026, 1, 1), date(2026, 1, 15))
    by_date = {o.occurrence_date: o for o in occs}
    assert by_date[date(2026, 1, 8)].position == 0
    assert by_date[date(2026, 1, 1)].position is None


def test_override_custom_title_applies_only_to_that_date():
    rt = _rt(
        title_template="R{n}",
        start_number=1,
        rules=[RecurrenceRule(effective_from=date(2026, 1, 1), interval_weeks=1)],
        overrides=[OccurrenceOverride(occurrence_date=date(2026, 1, 8), title="Special release")],
    )
    occs = generate_occurrences(rt, date(2026, 1, 1), date(2026, 1, 15))
    by_date = {o.occurrence_date: o for o in occs}
    assert by_date[date(2026, 1, 1)].title == "R1"
    assert by_date[date(2026, 1, 8)].title == "Special release"


def test_end_date_stops_generation():
    rt = _rt(
        start_number=1,
        rules=[RecurrenceRule(effective_from=date(2026, 1, 1), interval_weeks=1)],
        end_date=date(2026, 1, 15),
    )
    occs = generate_occurrences(rt, date(2026, 1, 1), date(2026, 2, 1))
    assert max(o.occurrence_date for o in occs) == date(2026, 1, 15)


def test_no_rules_yields_no_occurrences():
    rt = _rt(rules=[])
    assert generate_occurrences(rt, date(2026, 1, 1), date(2026, 12, 31)) == []


def test_override_cr_number_round_trips_to_occurrence():
    rt = _rt(
        start_number=1,
        rules=[RecurrenceRule(effective_from=date(2026, 1, 1), interval_weeks=1)],
        overrides=[OccurrenceOverride(occurrence_date=date(2026, 1, 8), cr_number="CR-9090")],
    )
    occs = generate_occurrences(rt, date(2026, 1, 1), date(2026, 1, 15))
    by_date = {o.occurrence_date: o for o in occs}
    assert by_date[date(2026, 1, 8)].cr_number == "CR-9090"
    assert by_date[date(2026, 1, 1)].cr_number == ""


def test_override_reschedule_moves_display_date_without_disturbing_numbering():
    """Moving one occurrence to a different date (override_date) must not
    change any other occurrence's date/number, and the moved occurrence
    keeps its original slot_date as its stable identity."""
    rt = _rt(
        title_template="R{n}",
        start_number=1,
        rules=[RecurrenceRule(effective_from=date(2026, 1, 1), interval_weeks=1)],
        overrides=[
            OccurrenceOverride(occurrence_date=date(2026, 1, 8), override_date=date(2026, 1, 10)),
        ],
    )
    occs = generate_occurrences(rt, date(2026, 1, 1), date(2026, 1, 22))
    by_number = {o.number: o for o in occs}

    moved = by_number[2]
    assert moved.slot_date == date(2026, 1, 8)
    assert moved.occurrence_date == date(2026, 1, 10)
    assert moved.rescheduled is True
    assert moved.title == "R2"

    # neighbors are untouched
    assert by_number[1].occurrence_date == date(2026, 1, 1) and by_number[1].rescheduled is False
    assert by_number[3].occurrence_date == date(2026, 1, 15) and by_number[3].rescheduled is False
    assert by_number[4].occurrence_date == date(2026, 1, 22) and by_number[4].rescheduled is False


def test_override_reschedule_outside_original_range_is_still_found():
    """A reschedule that pushes an occurrence's slot date near the edge of
    the requested window must still surface correctly at its new date."""
    rt = _rt(
        start_number=1,
        rules=[RecurrenceRule(effective_from=date(2026, 1, 1), interval_weeks=1)],
        overrides=[
            OccurrenceOverride(occurrence_date=date(2026, 1, 1), override_date=date(2026, 1, 20)),
        ],
    )
    occs = generate_occurrences(rt, date(2026, 1, 15), date(2026, 1, 22))
    dates = [o.occurrence_date for o in occs]
    assert date(2026, 1, 20) in dates
    # the rescheduled slot's original date (2026-01-01) must not appear
    assert date(2026, 1, 1) not in dates


def test_rule_start_number_restarts_numbering_yearly():
    # Mirrors the release calendar: 4-week train R26.12 -> R27.00, then R27.12 -> R28.00.
    rt = _rt(
        title_template="SCC R{n:02d}",
        start_number=9,
        rules=[
            RecurrenceRule(effective_from=date(2026, 7, 31), interval_weeks=4),
            RecurrenceRule(effective_from=date(2026, 11, 20), interval_weeks=4, start_number=0),
            RecurrenceRule(effective_from=date(2027, 11, 19), interval_weeks=4, start_number=0),
        ],
    )
    titles = {o.occurrence_date: o.title for o in generate_occurrences(rt, date(2026, 7, 1), date(2027, 12, 31))}
    assert titles[date(2026, 7, 31)] == "SCC R09"
    assert titles[date(2026, 10, 23)] == "SCC R12"
    assert titles[date(2026, 11, 20)] == "SCC R00"
    assert titles[date(2026, 12, 18)] == "SCC R01"
    assert titles[date(2027, 10, 22)] == "SCC R12"
    assert titles[date(2027, 11, 19)] == "SCC R00"


def test_rule_start_number_survives_fast_forward_from_old_start():
    # A range far after the restart must still count from the restart, not from start_number.
    rt = _rt(
        start_number=14,
        rules=[
            RecurrenceRule(effective_from=date(2020, 1, 6), interval_weeks=2),
            RecurrenceRule(effective_from=date(2021, 1, 4), interval_weeks=2, start_number=1),
        ],
    )
    occs = generate_occurrences(rt, date(2021, 6, 1), date(2021, 6, 30))
    assert [o.number for o in occs] == [12, 13]
