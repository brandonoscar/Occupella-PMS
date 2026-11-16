"""Property-based tests for the day a deposit is due back (migration 20261116000300; the
founder, 11/15; docs/edge-cases.md D-129; src/pms/deposit_deadline.py).

Hypothesis picks a lease's last day, what it owes, its property's use, a commercial lease's own
return days (or none), the day staff recorded its tenants left, a notice's last day and the day it
is read on. A model says:
  - a commercial lease with return days is due back exactly that many days after its last day,
    whatever day the tenants left or gave notice of;
  - any other lease is due back 14 days (10 owing nothing) after the day it counts from, which is
    the earliest of its last day, the vacate day and the notice's day once that has passed: never
    after the last day, so never later than the rule counted from the last day alone;
  - a notice whose day has not passed changes nothing;
  - the rule in words names the days and the day counted from.
Run more examples locally with HYPOTHESIS_PROFILE=nightly.
"""

from datetime import date, timedelta
from decimal import Decimal

from hypothesis import event, given
from hypothesis import strategies as st

from pms.deposit_deadline import Terms, left_on, return_by, rule_of

DAYS = st.dates(date(2024, 1, 1), date(2030, 12, 31))
OWES = st.integers(-50_000, 50_000).map(lambda c: Decimal(c) / 100)


@given(
    ends_on=DAYS,
    owes=OWES,
    use=st.sampled_from(["residential", "commercial"]),
    days=st.none() | st.integers(0, 365),
    vacated=st.none() | st.integers(-120, 30),
    notice=st.none() | st.integers(-120, 30),
    read=st.integers(-120, 120),
)
def test_a_deposit_is_due_back_by_its_own_terms_or_from_the_day_they_left(
    ends_on, owes, use, days, vacated, notice, read
):
    on = ends_on + timedelta(days=read)
    vacated_on = None if vacated is None else ends_on + timedelta(days=vacated)
    notice_on = None if notice is None else ends_on + timedelta(days=notice)
    terms = Terms(use=use, return_days=days, vacated_on=vacated_on, notice_on=notice_on)
    strict = timedelta(days=14 if owes > 0 else 10)

    due = return_by(ends_on, owes, terms, on)
    start = left_on(ends_on, terms, on)
    words = rule_of(ends_on, owes, terms, on)
    assert start is not None and due is not None and words is not None
    assert f"{start:%m/%d/%Y}" in words

    if use == "commercial" and days is not None:
        event("commercial, its own days")
        assert start == ends_on
        assert due == ends_on + timedelta(days=days)
        assert "as its terms set" in words
        return
    candidates = [ends_on]
    if vacated_on is not None:
        candidates.append(vacated_on)
    if notice_on is not None and notice_on < on and use == "residential":
        candidates.append(notice_on)
    expected = ends_on if use == "commercial" else min(candidates)
    event("left before the last day" if expected < ends_on else "counted from the last day")
    assert start == expected <= ends_on
    assert due == start + strict <= ends_on + strict
    assert words.startswith(f"{strict.days} days after")
    if notice_on is not None and notice_on >= on:
        assert due == return_by(ends_on, owes, Terms(use=use, vacated_on=vacated_on), on)


@given(owes=OWES, use=st.sampled_from(["residential", "commercial"]), on=DAYS)
def test_no_deadline_before_a_last_day(owes, use, on):
    terms = Terms(use=use, return_days=30, vacated_on=on, notice_on=on)
    assert left_on(None, terms, on) is None
    assert return_by(None, owes, terms, on) is None
    assert rule_of(None, owes, terms, on) is None
