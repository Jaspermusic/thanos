"""Recurrence generation engine - DB-backed port of the original design.

Given a RecurringTask with its ordered RecurrenceRules and any
OccurrenceOverrides, generate concrete occurrences for a date range. Rules
take effect from their `effective_from` date forward, so cadence can be
changed mid-flight (e.g. every 2 weeks -> every 3 weeks starting a future
date) without disturbing already-generated history. The release number in
the title increments by 1 per occurrence in chronological order, unless a
rule sets `start_number`, which restarts the count at that rule's first slot
(yearly release resets such as R26.26 -> R27.01).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from app.models.recurring import RecurringTask


@dataclass
class Occurrence:
    recurring_task_id: int
    recurring_key: str
    team_id: int | None
    app_name: str
    slot_date: date
    occurrence_date: date
    rescheduled: bool
    number: int
    title: str
    status: str
    environment: str
    owner: str
    notes: str
    cr_number: str
    script_ref: str
    script_params: dict
    skipped: bool = False
    position: int | None = None


def _rule_for(rt: RecurringTask, d: date):
    active = [r for r in sorted(rt.rules, key=lambda r: r.effective_from) if r.effective_from <= d]
    return active[-1] if active else None


def generate_occurrences(rt: RecurringTask, range_start: date, range_end: date) -> list[Occurrence]:
    if not rt.rules:
        return []

    overrides_by_date = {o.occurrence_date: o for o in rt.overrides}
    first_rule = min(rt.rules, key=lambda r: r.effective_from)

    # Slots are iterated over a padded window so an occurrence rescheduled
    # a bit outside the requested range (via override_date) is still found
    # and considered - the final filter below is on the *effective* date,
    # not the slot date, so this only affects how far the cadence loop scans.
    pad = timedelta(days=60)
    scan_start = range_start - pad
    scan_end = range_end + pad

    occurrences: list[Occurrence] = []
    current_date = first_rule.effective_from
    number = rt.start_number
    rules_sorted = sorted(rt.rules, key=lambda r: r.effective_from)
    restarted: set[int] = set()

    for _ in range(4000):
        if current_date > scan_end:
            break
        if rt.end_date and current_date > rt.end_date:
            break

        rule = _rule_for(rt, current_date) or first_rule
        if rule.interval_weeks <= 0:
            break
        step = timedelta(weeks=rule.interval_weeks)

        # A rule carrying start_number restarts the sequence at the first
        # slot inside its window. Must run before the fast-forward below,
        # which counts steps from here and never jumps past a rule start.
        if rule.start_number is not None and id(rule) not in restarted:
            restarted.add(id(rule))
            number = rule.start_number

        # Fast-forward: for a recurring task whose effective_from is far in
        # the past relative to the requested range, jump straight to just
        # before scan_start instead of stepping one cadence at a time - a
        # weekly cadence starting decades ago could otherwise exhaust the
        # iteration cap below before ever reaching the requested range,
        # silently returning zero occurrences. Only jump within the current
        # rule's validity window so a cadence change (e.g. 2wk -> 3wk) still
        # takes effect exactly at its effective_from date.
        if current_date < scan_start and step.days > 0:
            next_rule_start = min(
                (r.effective_from for r in rules_sorted if r.effective_from > current_date),
                default=None,
            )
            limit = scan_start if next_rule_start is None else min(scan_start, next_rule_start)
            if rt.end_date:
                limit = min(limit, rt.end_date + timedelta(days=1))
            gap_days = (limit - current_date).days
            skip_steps = gap_days // step.days
            if skip_steps > 0:
                current_date += step * skip_steps
                number += skip_steps
                continue

        if current_date >= scan_start:
            override = overrides_by_date.get(current_date)
            # A skipped occurrence is still generated. Skipping is a
            # *presentation* state - "this train doesn't run that week, but
            # the slot is still part of the plan" - exactly like a one-off
            # task's `is_skipped`, which strikes the task through rather
            # than removing it. Dropping it here used to make "Skip this
            # occurrence" indistinguishable from a delete, with no way back
            # from the calendar because the entry the user would have to
            # click on no longer existed. Consumers that care (the daily
            # digest) filter on `occ.skipped` themselves.
            effective_date = override.override_date if override and override.override_date else current_date
            if range_start <= effective_date <= range_end:
                title = (override.title if override and override.title else None) or rt.title_template.format(n=number)
                occurrences.append(
                    Occurrence(
                        recurring_task_id=rt.id,
                        recurring_key=rt.key,
                        team_id=rt.team_id,
                        app_name=rt.app_name,
                        slot_date=current_date,
                        occurrence_date=effective_date,
                        rescheduled=effective_date != current_date,
                        number=number,
                        title=title,
                        status=(override.status if override and override.status else "pending"),
                        environment=rt.environment,
                        owner=rt.owner,
                        notes=(override.notes if override and override.notes else ""),
                        cr_number=(override.cr_number if override and override.cr_number else ""),
                        script_ref=rt.script_ref,
                        script_params=rt.script_params or {},
                        skipped=bool(override.skipped) if override else False,
                        position=override.position if override else None,
                    )
                )

        current_date = current_date + step
        number += 1

    return occurrences
