"""Pure data transformations used by the interactive dashboard."""

from __future__ import annotations

from bisect import bisect_right
from datetime import date
from typing import Any, Mapping, Sequence

import pandas as pd

from .domain import Student
from .policies import ucu_2026_rules
from .settings import MilestoneConfig, PAYMENT_COVERAGE_BANDS


def payment_coverage_band(value: object) -> str:
    """Return the configured dashboard band for a paid percentage."""
    if pd.isna(value):
        return "Missing assessment"
    percentage = float(value)
    for label, lower, upper in PAYMENT_COVERAGE_BANDS:
        if lower is None:
            return label
        if percentage >= lower and (upper is None or percentage < upper):
            return label
    return PAYMENT_COVERAGE_BANDS[-2][0]


def confirmed_paid_for_student(
    payments: pd.DataFrame,
    student_id: str,
    as_of: date,
) -> float:
    """Sum confirmed tuition payments recorded on or before a given date."""
    if payments.empty:
        return 0.0
    payment_dates = pd.to_datetime(
        payments["paid_at"],
        utc=True,
        errors="coerce",
    ).dt.date
    eligible = (
        payments["student_id"].astype(str).eq(student_id)
        & payments["status"].astype(str).str.casefold().eq("confirmed")
        & payment_dates.le(as_of)
    )
    return float(payments.loc[eligible, "amount"].sum())


def filter_reconciliation_cases(
    cases: pd.DataFrame,
    payments: pd.DataFrame,
    *,
    activity_window: tuple[date, date] | None = None,
    include_no_payment: bool = True,
    outcomes: Sequence[str] | None = None,
    coverage_bands: Sequence[str] | None = None,
    moodle_statuses: Sequence[str] | None = None,
    search: str = "",
) -> pd.DataFrame:
    """Apply shared operational filters without changing rule calculations."""
    if cases.empty:
        return cases.copy()

    filtered = cases.copy()
    if outcomes is not None:
        filtered = filtered.loc[filtered["case_status"].isin(outcomes)]

    if coverage_bands is not None:
        bands = filtered["tuition_paid_percent"].map(payment_coverage_band)
        filtered = filtered.loc[bands.isin(coverage_bands)]

    if moodle_statuses is not None:
        account_status = filtered.apply(
            lambda row: (
                "Missing"
                if not bool(row["access_exists"])
                else "Active"
                if bool(row["access_enabled"])
                else "Disabled"
            ),
            axis=1,
        )
        filtered = filtered.loc[account_status.isin(moodle_statuses)]

    if activity_window is not None:
        start, end = activity_window
        if payments.empty:
            active_ids: set[str] = set()
            all_payment_ids: set[str] = set()
        else:
            payment_dates = pd.to_datetime(
                payments["paid_at"],
                utc=True,
                errors="coerce",
            ).dt.date
            in_window = payment_dates.between(start, end)
            active_ids = set(payments.loc[in_window, "student_id"].astype(str))
            all_payment_ids = set(payments["student_id"].astype(str))
        keep_ids = active_ids
        if include_no_payment:
            keep_ids |= set(filtered["student_id"].astype(str)) - all_payment_ids
        filtered = filtered.loc[filtered["student_id"].astype(str).isin(keep_ids)]

    normalized_search = search.strip().casefold()
    if normalized_search:
        searchable = (
            filtered["student_id"].astype(str).str.casefold().str.contains(normalized_search, regex=False)
            | filtered["full_name"].astype(str).str.casefold().str.contains(normalized_search, regex=False)
        )
        filtered = filtered.loc[searchable]
    return filtered.reset_index(drop=True)


def build_priority_queue(
    cases: pd.DataFrame,
    quality: pd.DataFrame,
) -> pd.DataFrame:
    """Rank actionable account cases and high-severity unmatched source records."""
    items: list[dict[str, Any]] = []
    for row in cases.to_dict(orient="records"):
        status = str(row["case_status"])
        if status == "Eligible - awaiting activation":
            items.append(
                {
                    "rank": 0,
                    "priority": "Critical",
                    "record": f'{row["full_name"]} · {row["student_id"]}',
                    "student_id": row["student_id"],
                    "reason": row["explanation"],
                    "action": "Simulate activation",
                    "can_activate": True,
                }
            )
        elif status == "Manual review":
            items.append(
                {
                    "rank": 1,
                    "priority": "High",
                    "record": f'{row["full_name"]} · {row["student_id"]}',
                    "student_id": row["student_id"],
                    "reason": row["explanation"],
                    "action": "Review tuition assessment",
                    "can_activate": False,
                }
            )
        elif status == "Missing Moodle account":
            items.append(
                {
                    "rank": 1,
                    "priority": "High",
                    "record": f'{row["full_name"]} · {row["student_id"]}',
                    "student_id": row["student_id"],
                    "reason": row["recommended_action"],
                    "action": "Review account mapping",
                    "can_activate": False,
                }
            )
        elif status == "Access disabled - tuition below rule":
            items.append(
                {
                    "rank": 2,
                    "priority": "Medium",
                    "record": f'{row["full_name"]} · {row["student_id"]}',
                    "student_id": row["student_id"],
                    "reason": row["explanation"],
                    "action": "Follow up on tuition balance",
                    "can_activate": False,
                }
            )

    if not quality.empty:
        high_issues = quality.loc[quality["severity"].eq("High")]
        for issue in high_issues.to_dict(orient="records"):
            items.append(
                {
                    "rank": 1,
                    "priority": "High",
                    "record": f'{issue["record_type"]} · {issue["record_id"]}',
                    "student_id": "",
                    "reason": issue["issue"],
                    "action": "Resolve unmatched source record",
                    "can_activate": False,
                }
            )

    items.sort(key=lambda item: (item["rank"], item["record"].casefold()))
    columns = ["priority", "record", "student_id", "reason", "action", "can_activate"]
    return pd.DataFrame(items, columns=columns)


def data_quality_scorecard(
    cases: pd.DataFrame,
    quality: pd.DataFrame,
    *,
    payment_count: int,
    account_count: int,
) -> dict[str, int | float]:
    """Summarize assessment/account completeness and source-record matching."""
    student_count = len(cases)
    if student_count:
        assessed = int(cases["tuition_due_ugx"].gt(0).sum())
        mapped = int(cases["access_exists"].fillna(False).sum())
        completeness = (assessed + mapped) / (2 * student_count)
    else:
        assessed = 0
        mapped = 0
        completeness = 0.0

    orphan_count = 0
    if not quality.empty:
        orphan_count = int(
            (
                quality["severity"].eq("High")
                & quality["record_type"].isin(["Tuition payment", "Moodle account"])
            ).sum()
        )
    source_count = payment_count + account_count
    matching_rate = (
        (source_count - orphan_count) / source_count if source_count else 1.0
    )
    return {
        "students": student_count,
        "assessed": assessed,
        "mapped": mapped,
        "completeness_percent": completeness * 100,
        "matching_percent": max(0.0, matching_rate) * 100,
        "orphan_records": orphan_count,
    }


def rule_sensitivity(
    cases: pd.DataFrame,
    payments: pd.DataFrame,
    *,
    as_of: date,
    schedule: tuple[MilestoneConfig, ...],
    target_rule: str,
    proposed_fraction: float,
) -> dict[str, Any]:
    """Compare the configured result with a hypothetical threshold change."""
    scenario_schedule = tuple(
        MilestoneConfig(
            item.name,
            item.effective_date,
            proposed_fraction if item.name == target_rule else item.required_fraction,
        )
        for item in schedule
    )
    baseline_rules = ucu_2026_rules(schedule)
    scenario_rules = ucu_2026_rules(scenario_schedule)
    newly_eligible: list[str] = []
    no_longer_eligible: list[str] = []
    scenario_eligible = 0
    paid_by_student: dict[str, float] = {}
    if not payments.empty:
        payment_dates = pd.to_datetime(
            payments["paid_at"], utc=True, errors="coerce"
        ).dt.date
        confirmed = payments.loc[
            payments["status"].astype(str).str.casefold().eq("confirmed")
            & payment_dates.le(as_of)
        ].copy()
        if not confirmed.empty:
            paid_by_student = (
                confirmed.assign(student_id=confirmed["student_id"].astype(str))
                .groupby("student_id")["amount"]
                .sum()
                .astype(float)
                .to_dict()
            )

    for row in cases.to_dict(orient="records"):
        student = Student(str(row["student_id"]), str(row["full_name"]))
        due = None if pd.isna(row["tuition_due_ugx"]) else float(row["tuition_due_ugx"])
        paid = paid_by_student.get(student.student_id, 0.0)
        baseline = baseline_rules.assess(as_of, student, due, paid).eligible
        changed = scenario_rules.assess(as_of, student, due, paid).eligible
        if changed is True:
            scenario_eligible += 1
        if baseline is not True and changed is True:
            newly_eligible.append(student.student_id)
        elif baseline is True and changed is not True:
            no_longer_eligible.append(student.student_id)

    return {
        "scenario_eligible": scenario_eligible,
        "newly_eligible": newly_eligible,
        "no_longer_eligible": no_longer_eligible,
    }


def build_activation_timeline(
    cases: pd.DataFrame,
    payments: pd.DataFrame,
    audit_events: Sequence[Mapping[str, Any]],
    *,
    start: date,
    end: date,
    schedule: tuple[MilestoneConfig, ...],
) -> pd.DataFrame:
    """Build event-date eligibility snapshots and cumulative simulated activations."""
    columns = ["date", "measure", "students"]
    if cases.empty or start > end:
        return pd.DataFrame(columns=columns)

    points = {start, end}
    points.update(
        item.effective_date
        for item in schedule
        if start < item.effective_date <= end
    )
    if not payments.empty:
        payment_dates = pd.to_datetime(
            payments["paid_at"], utc=True, errors="coerce"
        ).dt.date
        points.update(
            event_date
            for event_date in payment_dates.dropna()
            if start < event_date <= end
        )
    activation_dates: dict[date, set[str]] = {}
    allowed_student_ids = set(cases["student_id"].astype(str))
    activations_before_start: set[str] = set()
    for event in audit_events:
        if event.get("event_type") != "account_activated":
            continue
        happened_at = pd.to_datetime(event.get("happened_at"), errors="coerce")
        student_id = event.get("student_id")
        if pd.isna(happened_at) or not student_id or str(student_id) not in allowed_student_ids:
            continue
        event_date = happened_at.date()
        if event_date <= start:
            activations_before_start.add(str(student_id))
        elif event_date <= end:
            points.add(event_date)
            activation_dates.setdefault(event_date, set()).add(str(student_id))

    payment_prefixes: dict[str, tuple[list[date], list[float]]] = {}
    if not payments.empty:
        payment_rows = payments.loc[
            payments["status"].astype(str).str.casefold().eq("confirmed")
        ].copy()
        payment_rows["payment_date"] = pd.to_datetime(
            payment_rows["paid_at"], utc=True, errors="coerce"
        ).dt.date
        payment_rows = payment_rows.dropna(subset=["payment_date"])
        for student_id, rows in payment_rows.groupby(
            payment_rows["student_id"].astype(str)
        ):
            dated_amounts = sorted(
                zip(rows["payment_date"], rows["amount"].astype(float)),
                key=lambda item: item[0],
            )
            dates: list[date] = []
            cumulative: list[float] = []
            total = 0.0
            for payment_date, amount in dated_amounts:
                dates.append(payment_date)
                total += amount
                cumulative.append(total)
            payment_prefixes[str(student_id)] = (dates, cumulative)
    rules = ucu_2026_rules(schedule)
    series: list[dict[str, object]] = []
    activated_ids = set(activations_before_start)
    case_rows = cases.to_dict(orient="records")

    for point in sorted(points):
        activated_ids.update(activation_dates.get(point, set()))
        eligible_count = 0
        for row in case_rows:
            student_id = str(row["student_id"])
            due = None if pd.isna(row["tuition_due_ugx"]) else float(row["tuition_due_ugx"])
            if student_id not in payment_prefixes:
                paid = 0.0
            else:
                dates, cumulative = payment_prefixes[student_id]
                payment_index = bisect_right(dates, point) - 1
                paid = cumulative[payment_index] if payment_index >= 0 else 0.0
            decision = rules.assess(
                point,
                Student(student_id, str(row["full_name"])),
                due,
                paid,
            )
            eligible_count += int(decision.eligible is True)

        series.extend(
            (
                {"date": point, "measure": "Eligible students", "students": eligible_count},
                {
                    "date": point,
                    "measure": "Cumulative simulated activations",
                    "students": len(activated_ids),
                },
            )
        )
    return pd.DataFrame(series, columns=columns)
