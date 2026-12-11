"""Operational Streamlit workspace for synthetic UCU tuition reconciliation."""

from __future__ import annotations

import os
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Mapping, Sequence

import altair as alt
import pandas as pd
import streamlit as st

from src.analytics import ReconciliationAnalytics
from src.dashboard_logic import (
    build_activation_timeline,
    build_priority_queue,
    confirmed_paid_for_student,
    data_quality_scorecard,
    filter_reconciliation_cases,
    rule_sensitivity,
)
from src.domain import FeeAssessment, MoodleAccount, Payment, PaymentStatus, Student
from src.exports import audit_events_frame, excel_workbook, pdf_summary
from src.policies import ucu_2026_rules
from src.sample_data import add_manual_test_scenarios, load_demo_data
from src.service import FeeReconciliationService
from src.settings import (
    CHART_COLORS,
    DEFAULT_MILESTONE_SCHEDULE,
    EVALUATION_DATE_MAX,
    EVALUATION_DATE_MIN,
    NEAR_MILESTONE_WINDOW_PERCENTAGE_POINTS,
    PAYMENT_COVERAGE_BANDS,
    SEVERITY_COLORS,
    STATUS_BADGE_COLORS,
    STATUS_COLORS,
)
from src.storage import DataValidationError, SQLiteRepository


ROOT = Path(__file__).resolve().parent
DATABASE_PATH = Path(os.environ.get("UCU_DATABASE_PATH", ROOT / "database.db"))
RULES = ucu_2026_rules()
SCHEDULE = DEFAULT_MILESTONE_SCHEDULE
CASE_OUTCOMES = tuple(STATUS_COLORS)
MOODLE_STATUSES = ("Active", "Disabled", "Missing")

st.set_page_config(
    page_title="UCU tuition reconciliation",
    page_icon=":material/school:",
    layout="wide",
    initial_sidebar_state="expanded",
)


@st.cache_resource(max_entries=4)
def get_repository(database_path: str) -> SQLiteRepository:
    """Share the SQLite repository and seed only an empty demo database."""
    repository = SQLiteRepository(database_path)
    load_demo_data(repository)
    return repository


@st.cache_data(ttl="30s", max_entries=16)
def load_source_snapshot(database_path: str) -> tuple[pd.DataFrame, pd.DataFrame, list[dict[str, Any]]]:
    """Load source records and quality findings from SQLite."""
    repository = SQLiteRepository(database_path)
    service = FeeReconciliationService(repository, ucu_2026_rules())
    payments = pd.DataFrame(
        [
            {
                "reference": item.reference,
                "student_id": item.student_id,
                "amount": item.amount,
                "status": item.status.value,
                "paid_at": item.paid_at,
            }
            for item in repository.list_payments()
        ],
        columns=["reference", "student_id", "amount", "status", "paid_at"],
    )
    quality = service.data_quality()
    events = repository.list_audit_events()
    return payments, quality, events


def load_reconciliation(
    database_path: str,
    as_of: date,
    *,
    apply_deactivations: bool = False,
) -> pd.DataFrame:
    """Reconcile a date snapshot, optionally applying current-date simulated deactivations."""
    service = FeeReconciliationService(
        SQLiteRepository(database_path),
        ucu_2026_rules(),
    )
    return service.reconcile(
        as_of,
        auto_activate=False,
        auto_deactivate=apply_deactivations,
    )


@st.cache_data(ttl="1m", max_entries=32)
def cached_timeline(
    cases: pd.DataFrame,
    payments: pd.DataFrame,
    audit_events: tuple[Mapping[str, Any], ...],
    start: date,
    end: date,
) -> pd.DataFrame:
    """Cache dashboard timeline calculations for the active view."""
    return build_activation_timeline(
        cases,
        payments,
        audit_events,
        start=start,
        end=end,
        schedule=SCHEDULE,
    )


def _is_true(value: object) -> bool:
    return pd.notna(value) and bool(value)


def _display_case_table(frame: pd.DataFrame) -> pd.DataFrame:
    display = frame.copy()
    display["paid_progress"] = pd.to_numeric(
        display["tuition_paid_percent"], errors="coerce"
    ).clip(lower=0, upper=100).fillna(0)
    display["status_tags"] = display["case_status"].map(lambda status: [str(status)])
    return display


def _case_table(
    frame: pd.DataFrame,
    *,
    key: str,
    selection_mode: str = "multi-row",
) -> Any:
    """Render a compact, selectable case table with currency and coverage bars."""
    display = _display_case_table(frame)
    visible_columns = [
        "student_id",
        "full_name",
        "tuition_due_ugx",
        "tuition_paid_ugx",
        "paid_progress",
        "tuition_balance_ugx",
        "status_tags",
    ]
    return st.dataframe(
        display[visible_columns],
        hide_index=True,
        height=420,
        key=key,
        on_select="rerun",
        selection_mode=selection_mode,
        alt="Selectable tuition reconciliation cases with Moodle status and payment coverage",
        column_config={
            "student_id": st.column_config.TextColumn("Student ID", pinned=True),
            "full_name": st.column_config.TextColumn("Student name", pinned=True),
            "tuition_due_ugx": st.column_config.NumberColumn(
                "Tuition assessed",
                format="UGX %,.0f",
                help="Tuition assessment in the source snapshot.",
            ),
            "tuition_paid_ugx": st.column_config.NumberColumn(
                "Confirmed tuition paid",
                format="UGX %,.0f",
                help="Confirmed tuition paid on or before the evaluation date.",
            ),
            "paid_progress": st.column_config.ProgressColumn(
                "Paid (%)",
                format="%.1f%%",
                min_value=0,
                max_value=100,
                help="Coverage bar is capped at 100%; credits remain visible in the balance/credit detail.",
            ),
            "tuition_balance_ugx": st.column_config.NumberColumn(
                "Balance",
                format="UGX %,.0f",
            ),
            "status_tags": st.column_config.MultiselectColumn(
                "Outcome",
                options=list(STATUS_COLORS),
                color=[STATUS_COLORS[name] for name in STATUS_COLORS],
            ),
        },
    )


def _comparison_metrics(
    cases: pd.DataFrame,
    previous: pd.DataFrame,
    quality: pd.DataFrame,
) -> dict[str, tuple[str, int | float, str]]:
    """Build current values and deltas against the previous cutoff snapshot."""
    def values(frame: pd.DataFrame) -> dict[str, int | float]:
        if frame.empty:
            return {
                "students": 0,
                "eligible": 0,
                "awaiting": 0,
                "active": 0,
                "mean_paid": 0.0,
            }
        percentages = frame["tuition_paid_percent"].dropna()
        return {
            "students": len(frame),
            "eligible": int(frame["eligible"].eq(True).sum()),
            "awaiting": int(frame["case_status"].eq("Eligible - awaiting activation").sum()),
            "active": int(frame["access_enabled"].fillna(False).sum()),
            "mean_paid": float(percentages.mean()) if not percentages.empty else 0.0,
        }

    current_values = values(cases)
    previous_values = values(previous)
    high_quality_count = (
        int(quality["severity"].eq("High").sum()) if not quality.empty else 0
    )
    result: dict[str, tuple[str, int | float, str]] = {}
    metric_definitions = (
        ("Students in scope", "students", "normal", "students"),
        ("Eligible under current rule", "eligible", "normal", "students"),
        ("Eligible, awaiting action", "awaiting", "inverse", "students"),
        ("Moodle access active", "active", "normal", "accounts"),
        ("Mean tuition coverage", "mean_paid", "normal", "percentage"),
    )
    for label, key, color, unit in metric_definitions:
        result[label] = (
            str(current_values[key]) if unit != "percentage" else f'{current_values[key]:.1f}%',
            current_values[key] - previous_values[key],
            color,
        )
    result["High-severity source issues"] = (
        str(high_quality_count),
        0,
        "inverse",
    )
    return result


def _previous_cutoff(as_of: date) -> date:
    reached = [item.effective_date for item in SCHEDULE if item.effective_date <= as_of]
    if reached:
        return reached[-2] if len(reached) > 1 else reached[0] - timedelta(days=1)
    return as_of - timedelta(days=1)


def _activation_candidates(
    selected_ids: Sequence[str],
    cases: pd.DataFrame,
) -> list[dict[str, str]]:
    candidates: list[dict[str, str]] = []
    selected = set(selected_ids)
    for row in cases.to_dict(orient="records"):
        if (
            row["student_id"] in selected
            and _is_true(row["eligible"])
            and _is_true(row["access_exists"])
            and not _is_true(row["access_enabled"])
        ):
            candidates.append(
                {
                    "student_id": str(row["student_id"]),
                    "rule_name": str(row["rule_name"]),
                }
            )
    return candidates


def _simulate_activation(
    repository: SQLiteRepository,
    student_ids: Sequence[str],
    as_of: date,
) -> None:
    """Activate only selected, currently eligible disabled accounts in simulation."""
    latest_cases = FeeReconciliationService(repository, RULES).reconcile(
        as_of,
        auto_activate=False,
        auto_deactivate=as_of == date.today(),
    )
    candidates = _activation_candidates(student_ids, latest_cases)
    if not candidates:
        if latest_cases.get("deactivated_now", pd.Series(dtype=bool)).any():
            st.cache_data.clear()
            st.toast(
                "Ineligible active account(s) were simulated as disabled.",
                icon=":material/block:",
            )
            st.rerun()
        st.warning("No selected case has verified eligibility and a mapped disabled account.")
        return
    activated = sum(
        repository.activate_account(item["student_id"], item["rule_name"])
        for item in candidates
    )
    if activated:
        st.cache_data.clear()
        st.toast(
            f"Simulated activation recorded for {activated} account(s).",
            icon=":material/check_circle:",
        )
        st.rerun()
    st.info("No account changed; selected accounts may already be active.")


def _refresh_scenario_payment(
    payments: pd.DataFrame,
    student_id: str,
    date_key: str,
    amount_key: str,
) -> None:
    """Reset the hypothetical paid amount when its evaluation date changes."""
    scenario_date = st.session_state[date_key]
    st.session_state[amount_key] = confirmed_paid_for_student(
        payments,
        student_id,
        scenario_date,
    )


def _selected_values(event: Any, selection_name: str, field: str) -> list[str]:
    try:
        records = event.selection.get(selection_name, [])
    except (AttributeError, TypeError):
        return []
    return [
        str(record[field])
        for record in records
        if isinstance(record, Mapping) and record.get(field) is not None
    ]


def _render_priority_queue(
    cases: pd.DataFrame,
    quality: pd.DataFrame,
    repository: SQLiteRepository,
    as_of: date,
) -> None:
    """Keep urgent account and data-quality actions above analytical content."""
    st.subheader("Priority action queue", anchor=False)
    queue = build_priority_queue(cases, quality)
    if queue.empty:
        st.success("No filtered cases currently need attention.")
        return

    if len(queue) > 8:
        st.caption(f"Showing the eight highest-priority items of {len(queue)}.")
    for row in queue.head(8).to_dict(orient="records"):
        with st.container(border=True):
            with st.container(horizontal=True, vertical_alignment="center"):
                with st.container():
                    st.markdown(f"**{row['record']}**")
                    st.caption(str(row["reason"]))
                st.badge(
                    str(row["priority"]),
                    color=SEVERITY_COLORS.get(str(row["priority"]), "gray"),
                )
                if row["can_activate"]:
                    if st.button(
                        "Simulate activation",
                        key=f"activate-{row['student_id']}",
                        icon=":material/lock_open:",
                    ):
                        _simulate_activation(
                            repository,
                            [str(row["student_id"])],
                            as_of,
                        )
                else:
                    st.caption(str(row["action"]))

    with st.expander("Select queue items for bulk action"):
        queue_selection = st.dataframe(
            queue.drop(columns=["can_activate"]),
            hide_index=True,
            height=260,
            key="dashboard_queue_selection",
            on_select="rerun",
            selection_mode="multi-row",
            alt="Priority items with severity, reason, and recommended action",
            column_config={
                "priority": st.column_config.TextColumn("Priority"),
                "record": st.column_config.TextColumn("Student or source record"),
                "student_id": st.column_config.TextColumn("Student ID"),
            },
        )
        selected_rows = list(queue_selection.selection.rows)
        selected_queue_ids = [
            str(queue.iloc[index]["student_id"])
            for index in selected_rows
            if 0 <= index < len(queue) and queue.iloc[index]["can_activate"]
        ]
        if st.button(
            f"Simulate activation for {len(selected_queue_ids)} eligible account(s)",
            key="dashboard_bulk_activate",
            disabled=not selected_queue_ids,
            type="primary",
        ):
            _simulate_activation(repository, selected_queue_ids, as_of)


@st.fragment
def _render_dashboard_charts_and_queue(
    cases: pd.DataFrame,
    payments: pd.DataFrame,
    audit_events: Sequence[Mapping[str, Any]],
    as_of: date,
    activity_window: tuple[date, date],
) -> None:
    """Render linked charts and a chart-filtered case table."""
    st.subheader("Reconciliation patterns", anchor=False)
    if cases.empty:
        st.info("No student cases match the current filters. Adjust the sidebar filters to continue.")
        return

    if "chart_reset" not in st.session_state:
        st.session_state["chart_reset"] = 0
    if st.button("Clear chart selections", key="clear_chart_selections"):
        st.session_state["chart_reset"] += 1
        st.rerun()

    chart_columns = st.columns(2)
    status_counts = (
        cases["case_status"]
        .value_counts()
        .rename_axis("case_status")
        .reset_index(name="students")
    )
    status_order = status_counts.sort_values("students", ascending=False)["case_status"].tolist()
    outcome_selection = alt.selection_point(
        fields=["case_status"],
        name="outcome_pick",
        on="click",
        clear="dblclick",
    )
    outcome_chart = (
        alt.Chart(status_counts)
        .mark_bar(cornerRadiusEnd=4)
        .encode(
            x=alt.X("students:Q", title="Students"),
            y=alt.Y("case_status:N", sort=status_order, title=None),
            color=alt.Color(
                "case_status:N",
                scale=alt.Scale(
                    domain=list(STATUS_COLORS),
                    range=[STATUS_COLORS[name] for name in STATUS_COLORS],
                ),
                legend=None,
            ),
            tooltip=["case_status:N", "students:Q"],
            opacity=alt.condition(outcome_selection, alt.value(1), alt.value(0.55)),
        )
        .add_params(outcome_selection)
        .properties(height=220, title="Select an outcome to filter the linked view")
    )
    with chart_columns[0]:
        outcome_event = st.altair_chart(
            outcome_chart,
            on_select="rerun",
            key=f"outcome-chart-{st.session_state['chart_reset']}",
            alt="Reconciliation outcomes by student count; select a bar to filter all views",
        )

    selected_outcomes = _selected_values(outcome_event, "outcome_pick", "case_status")
    linked_cases = (
        cases.loc[cases["case_status"].isin(selected_outcomes)].copy()
        if selected_outcomes
        else cases.copy()
    )

    student_selection = alt.selection_point(
        fields=["student_id"],
        name="student_pick",
        on="click",
        clear="dblclick",
    )
    scatter_data = linked_cases.dropna(subset=["tuition_due_ugx"]).copy()
    scatter_chart = (
        alt.Chart(scatter_data)
        .mark_circle(opacity=0.78, stroke="white", strokeWidth=0.5)
        .encode(
            x=alt.X("tuition_due_ugx:Q", title="Tuition assessed (UGX)", axis=alt.Axis(format="~s")),
            y=alt.Y("tuition_paid_ugx:Q", title="Confirmed tuition paid (UGX)", axis=alt.Axis(format="~s")),
            color=alt.Color(
                "case_status:N",
                scale=alt.Scale(
                    domain=list(STATUS_COLORS),
                    range=[STATUS_COLORS[name] for name in STATUS_COLORS],
                ),
                legend=alt.Legend(title="Outcome", orient="bottom"),
            ),
            size=alt.Size(
                "tuition_balance_ugx:Q",
                title="Tuition balance",
                scale=alt.Scale(range=[45, 600]),
                legend=None,
            ),
            opacity=alt.condition(student_selection, alt.value(1), alt.value(0.7)),
            tooltip=[
                "student_id:N",
                "full_name:N",
                "case_status:N",
                alt.Tooltip("tuition_due_ugx:Q", title="Assessed (UGX)", format=",.0f"),
                alt.Tooltip("tuition_paid_ugx:Q", title="Paid (UGX)", format=",.0f"),
                alt.Tooltip("tuition_balance_ugx:Q", title="Balance (UGX)", format=",.0f"),
                alt.Tooltip("tuition_paid_percent:Q", title="Coverage (%)", format=".1f"),
            ],
        )
        .add_params(student_selection)
        .properties(height=280, title="Select a student to focus the linked view")
    )
    with chart_columns[1]:
        if scatter_data.empty:
            st.info("No assessed tuition values are available for the scatter view.")
            student_event = None
        else:
            student_event = st.altair_chart(
                scatter_chart,
                on_select="rerun",
                key=f"student-chart-{st.session_state['chart_reset']}",
                alt="Assessed versus paid tuition; color is outcome and bubble size is balance",
            )
    selected_students = (
        _selected_values(student_event, "student_pick", "student_id")
        if student_event is not None
        else []
    )
    if selected_students:
        linked_cases = linked_cases.loc[
            linked_cases["student_id"].isin(selected_students)
        ].copy()

    st.caption(
        f"Linked view: {len(linked_cases)} of {len(cases)} filtered students. "
        "Double-click a chart mark to clear that chart selection."
    )
    if linked_cases.empty:
        st.info("No records match the selected chart marks.")
        return

    distribution_columns = st.columns(2)
    coverage_data = linked_cases.dropna(subset=["tuition_paid_percent"]).copy()
    with distribution_columns[0]:
        if coverage_data.empty:
            st.info("Payment coverage is unavailable until an assessment is recorded.")
        else:
            histogram = (
                alt.Chart(coverage_data)
                .mark_bar(color=CHART_COLORS["primary"], cornerRadiusEnd=3)
                .encode(
                    x=alt.X(
                        "tuition_paid_percent:Q",
                        bin=alt.Bin(step=10),
                        title="Confirmed tuition paid (%)",
                    ),
                    y=alt.Y("count():Q", title="Students"),
                    tooltip=[alt.Tooltip("count():Q", title="Students")],
                )
                .properties(height=190, title="Payment coverage distribution")
            )
            box_data = coverage_data.assign(cohort="Filtered students")
            box = (
                alt.Chart(box_data)
                .mark_boxplot(extent="min-max", color=CHART_COLORS["distribution"])
                .encode(
                    x=alt.X("cohort:N", title=None, axis=alt.Axis(labels=False, ticks=False)),
                    y=alt.Y("tuition_paid_percent:Q", title="Coverage (%)"),
                    tooltip=[alt.Tooltip("tuition_paid_percent:Q", title="Coverage", format=".1f")],
                )
                .properties(height=140, title="Coverage spread")
            )
            st.altair_chart(
                alt.vconcat(histogram, box).resolve_scale(color="independent"),
                alt="Histogram and box plot of confirmed tuition payment coverage",
            )

    with distribution_columns[1]:
        with st.skeleton(height=350):
            timeline = cached_timeline(
                linked_cases,
                payments,
                tuple(audit_events),
                activity_window[0],
                min(activity_window[1], as_of) if activity_window[0] <= as_of else as_of,
            )
            if timeline.empty:
                st.info("No activation or eligibility history is available in this window.")
            else:
                timeline_chart = (
                    alt.Chart(timeline)
                    .mark_line(point=True, strokeWidth=2.5)
                    .encode(
                        x=alt.X("date:T", title="Date"),
                        y=alt.Y("students:Q", title="Students"),
                        color=alt.Color(
                            "measure:N",
                            scale=alt.Scale(
                                domain=[
                                    "Eligible students",
                                    "Cumulative simulated activations",
                                ],
                                range=[CHART_COLORS["primary"], CHART_COLORS["activation"]],
                            ),
                            legend=alt.Legend(title=None, orient="bottom"),
                        ),
                        tooltip=[
                            alt.Tooltip("date:T", title="Date"),
                            "measure:N",
                            "students:Q",
                        ],
                    )
                    .properties(height=350, title="Eligibility and simulated activation trend")
                )
                st.altair_chart(
                    timeline_chart,
                    alt="Eligible student snapshots and cumulative simulated activations over time",
                )

    st.subheader("Filtered reconciliation cases", anchor=False)
    table_event = _case_table(linked_cases, key="dashboard_case_table")
    selected_indices = list(table_event.selection.rows)
    selected_ids = [
        str(linked_cases.iloc[index]["student_id"])
        for index in selected_indices
        if 0 <= index < len(linked_cases)
    ]
    candidates = _activation_candidates(selected_ids, linked_cases)
    if selected_ids:
        st.caption(
            f"{len(selected_ids)} selected; {len(candidates)} are eligible with a mapped disabled account."
        )
        if st.button(
            "Simulate activation for selected eligible accounts",
            key="dashboard_table_bulk_activate",
            disabled=not candidates,
            type="primary",
        ):
            _simulate_activation(
                repository,
                [item["student_id"] for item in candidates],
                as_of,
            )


def _show_dashboard(
    cases: pd.DataFrame,
    previous_cases: pd.DataFrame,
    payments: pd.DataFrame,
    quality: pd.DataFrame,
    audit_events: Sequence[Mapping[str, Any]],
    repository: SQLiteRepository,
    as_of: date,
    activity_window: tuple[date, date],
    analytics: ReconciliationAnalytics,
) -> None:
    st.title("Fee reconciliation & learning access", icon=":material/dashboard:")
    st.caption(
        f"Operational view for {as_of.isoformat()} · Synthetic records only · "
        "Account activation is simulated; no Alpha or Moodle connection is made."
    )
    st.caption(
        "Programme and cohort fields are not present in the current source schema. "
        "The payment activity window filters records by transaction date; tuition totals "
        "and eligibility still use all confirmed payments through the evaluation date."
    )

    metrics = _comparison_metrics(cases, previous_cases, quality)
    with st.container(horizontal=True):
        for label, (value, delta, delta_color) in metrics.items():
            description = (
                "percentage points vs. prior cutoff"
                if label == "Mean tuition coverage"
                else "vs. prior cutoff snapshot"
            )
            st.metric(
                label,
                value,
                delta=delta,
                delta_color=delta_color,
                delta_description=description,
                border=True,
            )

    awaiting = (
        int(cases["case_status"].eq("Eligible - awaiting activation").sum())
        if not cases.empty
        else 0
    )
    quality_rows = quality
    if awaiting:
        st.warning(
            f"{awaiting} eligible account(s) are still disabled. Review the action queue below; "
            "each simulated activation requires an explicit action.",
            icon=":material/priority_high:",
        )
    elif quality_rows.empty:
        st.success("No high-severity matching issues or eligible-disabled accounts in this view.")

    _render_priority_queue(cases, quality, repository, as_of)

    scorecard = data_quality_scorecard(
        cases,
        quality,
        payment_count=len(payments),
        account_count=len(repository.list_accounts()),
    )
    turnaround = analytics.turnaround_summary()
    st.subheader("Data quality scorecard", anchor=False)
    score_columns = st.columns(4)
    score_columns[0].metric(
        "Assessment + account completeness",
        f'{scorecard["completeness_percent"]:.1f}%',
        help="Average coverage of a non-missing tuition assessment and a mapped Moodle account per student.",
        border=True,
    )
    score_columns[1].metric(
        "Source matching rate",
        f'{scorecard["matching_percent"]:.1f}%',
        help="Matched payment and Moodle source rows divided by all payment and account rows.",
        border=True,
    )
    score_columns[2].metric(
        "Orphan source records",
        int(scorecard["orphan_records"]),
        border=True,
    )
    score_columns[3].metric(
        "Median activation lag",
        f'{turnaround["median_hours"]:.1f} h'
        if turnaround["activations_with_payment_history"]
        else "—",
        help="Median hours from the latest prior confirmed payment to simulated activation.",
        border=True,
    )

    _render_dashboard_charts_and_queue(
        cases,
        payments,
        audit_events,
        as_of,
        activity_window,
    )

    st.subheader("Decision insights", anchor=False)
    next_milestone = next(
        (item for item in SCHEDULE if item.effective_date > as_of),
        None,
    )
    with st.expander("Milestone proximity and payment credits"):
        if cases.empty:
            st.info("No student cases are available for insight generation.")
        else:
            if next_milestone is not None:
                target_percent = next_milestone.required_fraction * 100
                near_count = int(
                    cases["tuition_paid_percent"].between(
                        target_percent - NEAR_MILESTONE_WINDOW_PERCENTAGE_POINTS,
                        target_percent,
                        inclusive="left",
                    ).sum()
                )
                st.info(
                    f"{near_count} student(s) are within "
                    f"{NEAR_MILESTONE_WINDOW_PERCENTAGE_POINTS} percentage points below the "
                    f"{next_milestone.name} milestone ({target_percent:.0f}%)."
                )
            else:
                st.info(
                    f"{int(cases['tuition_paid_percent'].ge(100).sum())} student(s) have "
                    "reached full assessed tuition coverage."
                )
            credits = int(cases["tuition_credit_ugx"].gt(0).sum())
            st.caption(
                f"{credits} student(s) have confirmed tuition payments above the assessed amount. "
                "Credits are displayed separately and are not treated as a negative balance."
            )

    with st.expander("Rule sensitivity simulator"):
        active_rules = [item for item in SCHEDULE if item.effective_date <= as_of]
        target_options = [item.name for item in active_rules] or [item.name for item in SCHEDULE]
        target = st.selectbox(
            "Milestone to vary",
            target_options,
            index=len(target_options) - 1,
            key="sensitivity_rule",
        )
        target_config = next(item for item in SCHEDULE if item.name == target)
        scenario_date = st.date_input(
            "Scenario evaluation date",
            value=as_of,
            min_value=EVALUATION_DATE_MIN,
            max_value=EVALUATION_DATE_MAX,
            key="sensitivity_date",
        )
        proposed_percent = st.slider(
            f"Hypothetical {target} threshold (%)",
            min_value=1,
            max_value=100,
            value=int(round(target_config.required_fraction * 100)),
            step=1,
            key="sensitivity_percent",
        )
        scenario = rule_sensitivity(
            cases,
            payments,
            as_of=scenario_date,
            schedule=SCHEDULE,
            target_rule=target,
            proposed_fraction=proposed_percent / 100,
        )
        st.metric("Eligible under scenario", scenario["scenario_eligible"])
        if scenario["newly_eligible"]:
            st.success(
                f"{len(scenario['newly_eligible'])} additional student(s) would become eligible: "
                + ", ".join(scenario["newly_eligible"])
            )
        elif scenario["no_longer_eligible"]:
            st.warning(
                f"{len(scenario['no_longer_eligible'])} student(s) would no longer be eligible: "
                + ", ".join(scenario["no_longer_eligible"])
            )
        else:
            st.caption("No eligibility changes in the filtered cohort under this scenario.")
        st.caption(
            "What-if analysis only. It does not update the configured rules, records, or Moodle status."
        )

    if st.toggle("Show export options", key="dashboard_export_options"):
        scoped_ids = set(cases["student_id"].astype(str)) if not cases.empty else set()
        filtered_payments = payments.loc[
            payments["student_id"].astype(str).isin(scoped_ids)
        ].copy()
        filtered_events = [
            event
            for event in audit_events
            if not event.get("student_id") or str(event["student_id"]) in scoped_ids
        ]
        pdf_queue = build_priority_queue(cases, quality)
        export_columns = st.columns(3)
        with export_columns[0]:
            st.download_button(
                "Filtered CSV",
                data=cases.to_csv(index=False).encode("utf-8"),
                file_name=f"reconciliation-{as_of.isoformat()}.csv",
                mime="text/csv",
                icon=":material/download:",
            )
        with export_columns[1]:
            st.download_button(
                "Excel workbook",
                data=excel_workbook(cases, quality, filtered_payments, filtered_events),
                file_name=f"reconciliation-{as_of.isoformat()}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                icon=":material/table_view:",
            )
        with export_columns[2]:
            st.download_button(
                "PDF summary",
                data=pdf_summary(cases, pdf_queue, scorecard, as_of),
                file_name=f"reconciliation-summary-{as_of.isoformat()}.pdf",
                mime="application/pdf",
                icon=":material/picture_as_pdf:",
            )
        st.caption(
            "The workbook includes reconciliation, data quality, filtered payment history, and audit history."
        )


def _show_reconciliation(
    cases: pd.DataFrame,
    payments: pd.DataFrame,
    repository: SQLiteRepository,
    as_of: date,
) -> None:
    st.title("Reconciliation workbench", icon=":material/table_view:")
    st.caption(
        f"Rule date: {as_of.isoformat()} · Select rows for bulk simulation; "
        "eligibility is rechecked before an account change is recorded."
    )
    if cases.empty:
        st.info("No cases match the current global filters.")
        return

    table_event = _case_table(cases, key="reconciliation_table")
    selected_indices = list(table_event.selection.rows)
    selected_ids = [
        str(cases.iloc[index]["student_id"])
        for index in selected_indices
        if 0 <= index < len(cases)
    ]
    candidates = _activation_candidates(selected_ids, cases)
    bulk_columns = st.columns([1, 2], vertical_alignment="center")
    with bulk_columns[0]:
        if st.button(
            f"Simulate activation for {len(candidates)} selected eligible account(s)",
            key="reconciliation_bulk_activate",
            disabled=not candidates,
            type="primary",
            icon=":material/lock_open:",
        ):
            _simulate_activation(
                repository,
                [item["student_id"] for item in candidates],
                as_of,
            )
    with bulk_columns[1]:
        st.caption(
            f"{len(selected_ids)} row(s) selected. Accounts that are active, ineligible, "
            "unmapped, or under manual review cannot be activated here."
        )

    case_options = cases["student_id"].astype(str).tolist()
    full_names = cases.set_index("student_id")["full_name"].to_dict()
    detail_student_id = st.selectbox(
        "Open student detail",
        case_options,
        format_func=lambda student_id: f"{full_names[student_id]} · {student_id}",
        key="reconciliation_detail_student",
    )
    selected_case = cases.loc[
        cases["student_id"].astype(str).eq(detail_student_id)
    ].iloc[0]

    st.subheader(
        f'{selected_case["full_name"]} · {selected_case["student_id"]}',
        anchor=False,
    )
    detail_tab, scenario_tab = st.tabs(["Case detail", "What-if simulator"])
    with detail_tab:
        st.badge(
            str(selected_case["case_status"]),
            color=STATUS_BADGE_COLORS.get(str(selected_case["case_status"]), "gray"),
        )
        st.write(str(selected_case["explanation"]))
        st.caption(str(selected_case["recommended_action"]))
        student_payments = payments.loc[
            payments["student_id"].astype(str).eq(str(selected_case["student_id"]))
        ].sort_values("paid_at", ascending=False)
        with st.expander("Payment history", expanded=True):
            if student_payments.empty:
                st.info("No tuition payment records are linked to this student.")
            else:
                st.dataframe(
                    student_payments,
                    hide_index=True,
                    alt="Student tuition payment history by reference, amount, status, and date",
                    column_config={
                        "amount": st.column_config.NumberColumn("Amount", format="UGX %,.0f"),
                        "paid_at": st.column_config.TextColumn("Payment date"),
                    },
                )

        with st.expander("Milestone progress", expanded=True):
            due = (
                None
                if pd.isna(selected_case["tuition_due_ugx"])
                else float(selected_case["tuition_due_ugx"])
            )
            paid = float(selected_case["tuition_paid_ugx"])
            progress_rows = []
            for milestone in SCHEDULE:
                reached = milestone.effective_date <= as_of
                required = milestone.required_fraction * 100
                meets = due is not None and due > 0 and paid / due >= milestone.required_fraction
                progress_rows.append(
                    {
                        "Deadline": milestone.effective_date.isoformat(),
                        "Milestone": milestone.name,
                        "Required tuition (%)": required,
                        "Current coverage (%)": (
                            float(selected_case["tuition_paid_percent"])
                            if pd.notna(selected_case["tuition_paid_percent"])
                            else None
                        ),
                        "Progress": (
                            "Reached"
                            if reached and meets
                            else "Not met"
                            if reached and due is not None
                            else "Manual review"
                            if reached
                            else "Upcoming"
                        ),
                    }
                )
            st.dataframe(
                pd.DataFrame(progress_rows),
                hide_index=True,
                alt="Configured tuition milestones and the selected student's current progress",
                column_config={
                    "Required tuition (%)": st.column_config.NumberColumn(format="%.0f%%"),
                    "Current coverage (%)": st.column_config.ProgressColumn(
                        min_value=0,
                        max_value=100,
                        format="%.1f%%",
                    ),
                },
            )

    with scenario_tab:
        st.caption(
            "Change the rule date and hypothetical confirmed tuition amount. "
            "No payment or account record is changed."
        )
        scenario_date = st.date_input(
            "Evaluate on",
            value=as_of,
            min_value=EVALUATION_DATE_MIN,
            max_value=EVALUATION_DATE_MAX,
            key=f"case_scenario_date_{selected_case['student_id']}",
            on_change=_refresh_scenario_payment,
            args=(
                payments,
                str(selected_case["student_id"]),
                f"case_scenario_date_{selected_case['student_id']}",
                f"case_scenario_paid_{selected_case['student_id']}",
            ),
        )
        amount_key = f"case_scenario_paid_{selected_case['student_id']}"
        if amount_key not in st.session_state:
            st.session_state[amount_key] = confirmed_paid_for_student(
                payments,
                str(selected_case["student_id"]),
                scenario_date,
            )
        hypothetical_paid = st.number_input(
            "Hypothetical confirmed tuition paid (UGX)",
            min_value=0.0,
            step=10_000.0,
            key=amount_key,
        )
        due = (
            None
            if pd.isna(selected_case["tuition_due_ugx"])
            else float(selected_case["tuition_due_ugx"])
        )
        decision = RULES.assess(
            scenario_date,
            Student(str(selected_case["student_id"]), str(selected_case["full_name"])),
            due,
            hypothetical_paid,
        )
        if decision.eligible is True:
            st.success(f"Eligible under {decision.rule_name}")
        elif decision.eligible is False:
            st.warning(f"Not eligible under {decision.rule_name}")
        else:
            st.info(f"Manual review under {decision.rule_name}")
        st.write(decision.explanation)

    if st.toggle("Show filtered exports", key="reconciliation_export_options"):
        scoped = set(cases["student_id"].astype(str))
        st.download_button(
            "Download filtered cases as CSV",
            data=cases.to_csv(index=False).encode("utf-8"),
            file_name=f"reconciliation-{as_of.isoformat()}.csv",
            mime="text/csv",
        )
        st.download_button(
            "Download cases and detail sheets as Excel",
            data=excel_workbook(
                cases,
                FeeReconciliationService(repository, RULES).data_quality(),
                payments.loc[payments["student_id"].astype(str).isin(scoped)],
                repository.list_audit_events(),
            ),
            file_name=f"reconciliation-{as_of.isoformat()}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )


def _show_manage_records(
    repository: SQLiteRepository,
    cases: pd.DataFrame,
) -> None:
    st.title("Manage synthetic records", icon=":material/edit_note:")
    st.info(
        "Use synthetic data only. Payment status must be confirmed before a payment counts "
        "toward tuition eligibility.",
        icon=":material/science:",
    )
    st.caption(
        "Add varied test cases to explore 0%, 20%, 45%, 50%, 75%, 90%, and 100% coverage."
    )
    if st.button("Add synthetic payment test cases", icon=":material/add_circle:"):
        added_count = add_manual_test_scenarios(repository)
        st.cache_data.clear()
        if added_count:
            st.toast(f"Added {added_count} synthetic test students.", icon=":material/check_circle:")
        else:
            st.info("Synthetic test students are already present; no records changed.")
        st.rerun()

    students = repository.list_students()
    with st.expander("Add or update a student", expanded=not students):
        with st.form("student_form"):
            student_id = st.text_input("Student ID")
            full_name = st.text_input("Full name")
            saved_student = st.form_submit_button("Save student")
        if saved_student:
            try:
                repository.upsert_student(Student(student_id, full_name))
            except DataValidationError as error:
                st.error(str(error))
            else:
                st.cache_data.clear()
                st.toast("Student record saved.", icon=":material/check_circle:")
                st.rerun()

    students = repository.list_students()
    if not students:
        st.warning("Add a student before adding tuition, payments, or Moodle mappings.")
        return

    student_ids = [student.student_id for student in students]
    accounts_by_id = {account.student_id: account for account in repository.list_accounts()}
    fee_tab, payment_tab, account_tab = st.tabs(
        ["Tuition assessment", "Tuition payments", "Moodle account mapping"]
    )
    with fee_tab:
        with st.form("assessment_form"):
            assessment_student = st.selectbox("Student", student_ids, key="assessment_student")
            amount_due = st.number_input("Assessed tuition (UGX)", min_value=0.0, step=10_000.0)
            save_assessment = st.form_submit_button("Save tuition assessment")
        if save_assessment:
            try:
                repository.set_assessment(FeeAssessment(assessment_student, amount_due))
            except DataValidationError as error:
                st.error(str(error))
            else:
                st.cache_data.clear()
                st.toast("Tuition assessment saved.", icon=":material/check_circle:")
                st.rerun()

    with payment_tab:
        with st.form("payment_form"):
            payment_student = st.selectbox("Student", student_ids, key="payment_student")
            payment_reference = st.text_input("Unique payment reference")
            payment_amount = st.number_input("Tuition payment (UGX)", min_value=0.0, step=10_000.0)
            payment_status = st.selectbox(
                "Payment status",
                [status.value for status in PaymentStatus],
            )
            payment_date = st.date_input("Payment date", value=date.today(), key="payment_date")
            save_payment = st.form_submit_button("Record payment")
        if save_payment:
            try:
                repository.record_payment(
                    Payment(
                        payment_reference,
                        payment_student,
                        payment_amount,
                        PaymentStatus(payment_status),
                        payment_date.isoformat(),
                    )
                )
                repository.add_audit_event(
                    "payment_recorded",
                    {"reference": payment_reference, "status": payment_status},
                    payment_student,
                )
            except (DataValidationError, ValueError) as error:
                st.error(str(error))
            else:
                st.cache_data.clear()
                st.toast("Payment record saved.", icon=":material/check_circle:")
                st.rerun()

    with account_tab:
        existing_ids = set(accounts_by_id)
        missing_ids = [item for item in student_ids if item not in existing_ids]
        if not missing_ids:
            st.info("Every student already has an account mapping.")
        else:
            with st.form("account_form"):
                account_student = st.selectbox("Student without an account", missing_ids)
                username = st.text_input("Moodle username")
                save_account = st.form_submit_button("Add disabled account mapping")
            if save_account:
                try:
                    repository.upsert_account(MoodleAccount(account_student, username, False))
                except DataValidationError as error:
                    st.error(str(error))
                else:
                    st.cache_data.clear()
                    st.toast("Disabled Moodle mapping saved.", icon=":material/check_circle:")
                    st.rerun()

    st.subheader("Current student records", anchor=False)
    cases_by_student = cases.set_index("student_id").to_dict(orient="index") if not cases.empty else {}
    current_records = []
    for student in students:
        case = cases_by_student.get(student.student_id, {})
        account = accounts_by_id.get(student.student_id)
        current_records.append(
            {
                "student_id": student.student_id,
                "full_name": student.full_name,
                "tuition_due_ugx": case.get("tuition_due_ugx"),
                "tuition_paid_ugx": case.get("tuition_paid_ugx"),
                "tuition_balance_ugx": case.get("tuition_balance_ugx"),
                "moodle_username": account.username if account else None,
                "moodle_enabled": account.enabled if account else None,
            }
        )
    st.dataframe(
        pd.DataFrame(current_records),
        hide_index=True,
        alt="Current student tuition assessments and Moodle account mappings",
        column_config={
            "tuition_due_ugx": st.column_config.NumberColumn(format="UGX %,.0f"),
            "tuition_paid_ugx": st.column_config.NumberColumn(format="UGX %,.0f"),
            "tuition_balance_ugx": st.column_config.NumberColumn(format="UGX %,.0f"),
            "moodle_enabled": st.column_config.CheckboxColumn("Moodle enabled"),
        },
    )


def _show_import_data(repository: SQLiteRepository) -> None:
    st.title("Import source snapshots", icon=":material/upload_file:")
    st.markdown(
        "Upload all four UTF-8 CSV files together. Records are validated and saved in one "
        "SQLite transaction; unmatched IDs are retained for review."
    )
    st.code(
        "students.csv: student_id, full_name\n"
        "assessments.csv: student_id, amount_due\n"
        "payments.csv: reference, student_id, amount, status, paid_at\n"
        "moodle_accounts.csv: student_id, username, enabled\n\n"
        "Payment statuses: confirmed, pending, rejected",
        language="text",
    )
    filenames = {
        "students": "students.csv",
        "assessments": "assessments.csv",
        "payments": "payments.csv",
        "accounts": "moodle_accounts.csv",
    }
    uploaded: dict[str, Any] = {}
    columns = st.columns(2)
    for index, (key, filename) in enumerate(filenames.items()):
        with columns[index % 2]:
            uploaded[key] = st.file_uploader(
                filename,
                type=["csv"],
                key=f"upload_{key}",
            )
    if st.button("Validate and import all files", type="primary", icon=":material/upload:"):
        missing = [filenames[key] for key, file in uploaded.items() if file is None]
        if missing:
            st.error(f"Select every required file: {', '.join(missing)}.")
        else:
            try:
                datasets = {
                    key: pd.read_csv(file)
                    for key, file in uploaded.items()
                }
                count = repository.import_bundle(datasets)
            except (
                DataValidationError,
                pd.errors.ParserError,
                UnicodeDecodeError,
                ValueError,
            ) as error:
                st.error(f"Import failed; no records were applied. {error}")
            else:
                st.cache_data.clear()
                st.toast(
                    f"Imported {count} records. Reconciliation refreshed.",
                    icon=":material/check_circle:",
                )
                st.rerun()


def _show_audit_log(events: Sequence[Mapping[str, Any]]) -> None:
    st.title("Audit log", icon=":material/history:")
    st.caption(
        "Simulated access activations and data-management events are retained in SQLite."
    )
    event_frame = audit_events_frame(events)
    if event_frame.empty:
        st.info("No audit events have been recorded.")
        return

    filter_columns = st.columns([1, 1, 1.4])
    event_types = sorted(event_frame["event_type"].dropna().unique().tolist())
    with filter_columns[0]:
        selected_types = st.multiselect(
            "Event type",
            event_types,
            default=event_types,
            key="audit_event_types",
        )
    event_frame["_event_date"] = pd.to_datetime(
        event_frame["happened_at"], errors="coerce"
    ).dt.date
    available_dates = event_frame["_event_date"].dropna().tolist()
    start_default = min(available_dates) if available_dates else date.today()
    end_default = max(available_dates) if available_dates else date.today()
    with filter_columns[1]:
        audit_dates = st.date_input(
            "Event date range",
            value=(start_default, end_default),
            key="audit_date_range",
        )
    with filter_columns[2]:
        audit_search = st.text_input(
            "Search student or event detail",
            type="search",
            key="audit_search",
        )

    visible_events = event_frame.loc[event_frame["event_type"].isin(selected_types)].copy()
    if isinstance(audit_dates, tuple) and len(audit_dates) == 2:
        visible_events = visible_events.loc[
            visible_events["_event_date"].between(audit_dates[0], audit_dates[1])
        ]
    if audit_search.strip():
        search_text = audit_search.casefold()
        visible_events = visible_events.loc[
            visible_events.astype(str)
            .apply(lambda column: column.str.casefold().str.contains(search_text, regex=False))
            .any(axis=1)
        ]
    visible_events = visible_events.drop(columns="_event_date")
    if visible_events.empty:
        st.info("No audit events match the current filters.")
        return

    st.dataframe(
        visible_events,
        hide_index=True,
        height=360,
        alt="Filtered audit events with student, event type, details, and timestamp",
        column_config={
            "id": st.column_config.NumberColumn("Event #", format="%d"),
            "event_type": st.column_config.TextColumn("Event type"),
            "happened_at": st.column_config.TextColumn("Recorded at"),
        },
    )
    st.subheader("Event-type badges", anchor=False)
    badge_columns = st.columns(min(len(selected_types), 4))
    for index, event_type in enumerate(selected_types):
        with badge_columns[index % len(badge_columns)]:
            color = (
                "green"
                if event_type == "account_activated"
                else "red"
                if event_type == "account_deactivated"
                else "blue"
                if event_type == "data_imported"
                else "gray"
            )
            st.badge(event_type.replace("_", " "), color=color)

    student_ids = sorted(
        item for item in event_frame["student_id"].dropna().unique().tolist() if item
    )
    if student_ids:
        student_id = st.selectbox(
            "Drill into a student's full history",
            student_ids,
            key="audit_student_history",
        )
        full_history = event_frame.loc[event_frame["student_id"].eq(student_id)].drop(
            columns="_event_date",
        )
        with st.expander(f"Full audit history · {student_id}", expanded=True):
            for event in full_history.to_dict(orient="records"):
                st.badge(
                    str(event["event_type"]).replace("_", " "),
                    color=(
                        "green"
                        if event["event_type"] == "account_activated"
                        else "red"
                        if event["event_type"] == "account_deactivated"
                        else "gray"
                    ),
                )
                st.caption(str(event["happened_at"]))
                st.code(str(event["details"]), language="json")
    st.download_button(
        "Download filtered audit log",
        data=visible_events.to_csv(index=False).encode("utf-8"),
        file_name="audit-log-filtered.csv",
        mime="text/csv",
    )


def _show_about() -> None:
    st.title("About this prototype", icon=":material/info:")
    st.markdown(
        """
        **Purpose.** Reconcile synthetic student tuition assessments and confirmed payments
        with Moodle account snapshots, highlight discrepancies, and simulate access restoration
        when the applicable tuition requirement is verified.

        **Policy boundary.** Only tuition is included. Other fees, accommodation, and late
        penalties do not affect tuition balances or eligibility. Cutoffs remain applicable
        after their due dates, and later thresholds accumulate. Dates before the first cutoff
        and incomplete assessments require manual review.

        **Integration boundary.** The app uses local SQLite data only. It does not access
        Alpha or Moodle. Today's reconciliation simulates disabling accounts when a confirmed
        tuition rule is unmet and records the action in the audit log; historical/future what-if
        dates and manual-review cases do not change account state. Any production connection or
        account change requires university authorization and approved interfaces.
        """
    )
    st.subheader("Configured tuition-only milestones", anchor=False)
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "Deadline": item.effective_date.isoformat(),
                    "Milestone": item.name,
                    "Tuition required": f"{item.required_fraction:.0%}",
                }
                for item in SCHEDULE
            ]
        ),
        hide_index=True,
        alt="Configured tuition-only milestone thresholds and deadlines",
    )
    st.caption(
        "Thresholds, cutoff dates, status colors, and coverage bands are centralized in "
        "src/settings.py. The app preserves the existing SQLite schema."
    )


repository = get_repository(str(DATABASE_PATH))
payments, data_quality, audit_events = load_source_snapshot(str(DATABASE_PATH))
service = FeeReconciliationService(repository, RULES)
analytics = ReconciliationAnalytics(repository)

with st.sidebar:
    st.title("UCU | Fee reconciliation")
    st.caption("Synthetic-data operational prototype")
    page = st.radio(
        "Workspace",
        (
            "Dashboard",
            "Reconciliation",
            "Manage records",
            "Import data",
            "Audit log",
            "About",
        ),
        key="workspace",
    )
    st.subheader("Operational filters")
    as_of = st.date_input(
        "Evaluate tuition rules as of",
        value=date.today(),
        min_value=EVALUATION_DATE_MIN,
        max_value=EVALUATION_DATE_MAX,
        key="evaluation_date",
    )
    payment_dates = (
        pd.to_datetime(payments["paid_at"], utc=True, errors="coerce").dropna().dt.date.tolist()
        if not payments.empty
        else []
    )
    default_start = (
        min(max(min(payment_dates), EVALUATION_DATE_MIN), EVALUATION_DATE_MAX)
        if payment_dates
        else EVALUATION_DATE_MIN
    )
    default_end = min(
        max([as_of, default_start, *payment_dates]),
        EVALUATION_DATE_MAX,
    )
    activity_selection = st.date_input(
        "Payment activity window",
        value=(default_start, default_end),
        min_value=EVALUATION_DATE_MIN,
        max_value=EVALUATION_DATE_MAX,
        key="payment_activity_window",
        help="Filters students with payment activity in this range. Students with no payment records can be kept separately.",
    )
    if isinstance(activity_selection, tuple) and len(activity_selection) == 2:
        activity_window = (activity_selection[0], activity_selection[1])
    else:
        activity_window = (default_start, default_end)
    selected_outcomes = st.multiselect(
        "Reconciliation outcome",
        options=list(CASE_OUTCOMES),
        default=list(CASE_OUTCOMES),
        key="filter_outcomes",
    )
    selected_bands = st.multiselect(
        "Tuition payment coverage",
        options=[item[0] for item in PAYMENT_COVERAGE_BANDS],
        default=[item[0] for item in PAYMENT_COVERAGE_BANDS],
        key="filter_payment_bands",
    )
    selected_moodle = st.multiselect(
        "Moodle status",
        options=list(MOODLE_STATUSES),
        default=list(MOODLE_STATUSES),
        key="filter_moodle_status",
    )
    include_no_payment = st.toggle(
        "Keep students with no payment record",
        value=True,
        key="filter_no_payment",
    )
    search = st.text_input(
        "Search student ID or name",
        type="search",
        key="filter_student_search",
    )
    st.caption(
        "Access changes are simulated in local SQLite only. On today's evaluation date, "
        "accounts that fail a confirmed tuition rule are automatically disabled; "
        "historical/future what-if dates do not change account state."
    )

cases = load_reconciliation(
    str(DATABASE_PATH),
    as_of,
    apply_deactivations=as_of == date.today(),
)
if not cases.empty and cases["deactivated_now"].any():
    load_source_snapshot.clear()
    payments, data_quality, audit_events = load_source_snapshot(str(DATABASE_PATH))
previous_cases = load_reconciliation(str(DATABASE_PATH), _previous_cutoff(as_of))
filtered_cases = filter_reconciliation_cases(
    cases,
    payments,
    activity_window=activity_window,
    include_no_payment=include_no_payment,
    outcomes=selected_outcomes,
    coverage_bands=selected_bands,
    moodle_statuses=selected_moodle,
    search=search,
)
previous_filtered_cases = previous_cases.loc[
    previous_cases["student_id"].isin(filtered_cases["student_id"])
].copy()

if not any(rule.applies_on(as_of) for rule in RULES.rules):
    st.warning(
        "The selected evaluation date is before the first supplied tuition cutoff. "
        "Automatic eligibility is paused and cases require manual review.",
        icon=":material/warning:",
    )

if page == "Dashboard":
    _show_dashboard(
        filtered_cases,
        previous_filtered_cases,
        payments,
        data_quality,
        audit_events,
        repository,
        as_of,
        activity_window,
        analytics,
    )
elif page == "Reconciliation":
    _show_reconciliation(filtered_cases, payments, repository, as_of)
elif page == "Manage records":
    _show_manage_records(repository, cases)
elif page == "Import data":
    _show_import_data(repository)
elif page == "Audit log":
    _show_audit_log(audit_events)
else:
    _show_about()
