"""Shared policy and presentation settings for the reconciliation workspace."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class MilestoneConfig:
    """A tuition-only threshold that becomes effective on a cutoff date."""

    name: str
    effective_date: date
    required_fraction: float


DEFAULT_MILESTONE_SCHEDULE = (
    MilestoneConfig("Prompt payment", date(2026, 8, 14), 0.45),
    MilestoneConfig("Registration", date(2026, 9, 11), 0.45),
    MilestoneConfig("Midterm", date(2026, 10, 9), 0.75),
    MilestoneConfig("Full tuition", date(2026, 10, 23), 1.0),
    MilestoneConfig("Late period - full tuition", date(2026, 10, 24), 1.0),
)

EVALUATION_DATE_MIN = date(2026, 1, 1)
EVALUATION_DATE_MAX = date(2027, 12, 31)
NEAR_MILESTONE_WINDOW_PERCENTAGE_POINTS = 5

STATUS_COLORS = {
    "Access active": "#16805D",
    "Access active - tuition below rule": "#B42318",
    "Activated automatically": "#16805D",
    "Disabled automatically": "#B42318",
    "Eligible - awaiting activation": "#B7791F",
    "Missing Moodle account": "#737B88",
    "Manual review": "#B42318",
    "Access disabled - tuition below rule": "#B7791F",
}

STATUS_BADGE_COLORS = {
    "Access active": "green",
    "Access active - tuition below rule": "red",
    "Activated automatically": "green",
    "Disabled automatically": "red",
    "Eligible - awaiting activation": "orange",
    "Missing Moodle account": "gray",
    "Manual review": "red",
    "Access disabled - tuition below rule": "yellow",
}

SEVERITY_COLORS = {
    "Critical": "red",
    "High": "orange",
    "Medium": "yellow",
    "Low": "gray",
}

CHART_COLORS = {
    "primary": "#167D8D",
    "activation": "#16805D",
    "distribution": "#6C5CE7",
}

PAYMENT_COVERAGE_BANDS = (
    ("0 to <45%", 0.0, 45.0),
    ("45 to <75%", 45.0, 75.0),
    ("75 to <100%", 75.0, 100.0),
    ("100% or more", 100.0, None),
    ("Missing assessment", None, None),
)
