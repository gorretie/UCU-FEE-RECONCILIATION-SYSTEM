from __future__ import annotations

import unittest
from datetime import date
from io import BytesIO

import pandas as pd

from src.dashboard_logic import (
    build_activation_timeline,
    data_quality_scorecard,
    filter_reconciliation_cases,
    payment_coverage_band,
    rule_sensitivity,
)
from src.exports import excel_workbook, pdf_summary
from src.settings import DEFAULT_MILESTONE_SCHEDULE


class DashboardLogicTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cases = pd.DataFrame(
            [
                {
                    "student_id": "S-1",
                    "full_name": "Eligible Student",
                    "tuition_due_ugx": 1000.0,
                    "tuition_paid_ugx": 450.0,
                    "tuition_paid_percent": 45.0,
                    "case_status": "Eligible - awaiting activation",
                    "access_exists": True,
                    "access_enabled": False,
                },
                {
                    "student_id": "S-2",
                    "full_name": "No Payment Student",
                    "tuition_due_ugx": None,
                    "tuition_paid_ugx": 0.0,
                    "tuition_paid_percent": float("nan"),
                    "case_status": "Manual review",
                    "access_exists": False,
                    "access_enabled": None,
                },
            ]
        )
        self.payments = pd.DataFrame(
            [
                {
                    "student_id": "S-1",
                    "amount": 450.0,
                    "status": "confirmed",
                    "paid_at": "2026-08-14",
                },
                {
                    "student_id": "S-3",
                    "amount": 20.0,
                    "status": "pending",
                    "paid_at": "2026-08-14",
                },
            ]
        )

    def test_coverage_bands_handle_milestone_boundaries_and_missing_assessments(self) -> None:
        self.assertEqual(payment_coverage_band(45), "45 to <75%")
        self.assertEqual(payment_coverage_band(75), "75 to <100%")
        self.assertEqual(payment_coverage_band(105), "100% or more")
        self.assertEqual(payment_coverage_band(float("nan")), "Missing assessment")

    def test_activity_window_keeps_students_with_no_payment_when_requested(self) -> None:
        filtered = filter_reconciliation_cases(
            self.cases,
            self.payments,
            activity_window=(date(2026, 8, 14), date(2026, 8, 14)),
            include_no_payment=True,
        )
        self.assertEqual(set(filtered["student_id"]), {"S-1", "S-2"})

        filtered_without_empty = filter_reconciliation_cases(
            self.cases,
            self.payments,
            activity_window=(date(2026, 8, 14), date(2026, 8, 14)),
            include_no_payment=False,
        )
        self.assertEqual(filtered_without_empty["student_id"].tolist(), ["S-1"])

    def test_sensitivity_uses_shared_rule_engine_and_reports_newly_eligible(self) -> None:
        case = self.cases.iloc[[0]].copy()
        case.loc[:, "tuition_paid_ugx"] = 720.0
        scenario_payments = pd.DataFrame(
            [
                {
                    "student_id": "S-1",
                    "amount": 720.0,
                    "status": "confirmed",
                    "paid_at": "2026-10-09",
                }
            ]
        )
        result = rule_sensitivity(
            case,
            scenario_payments,
            as_of=date(2026, 10, 9),
            schedule=DEFAULT_MILESTONE_SCHEDULE,
            target_rule="Midterm",
            proposed_fraction=0.70,
        )
        self.assertEqual(result["newly_eligible"], ["S-1"])
        self.assertEqual(result["scenario_eligible"], 1)

    def test_scorecard_reports_assessment_mapping_and_orphan_completeness(self) -> None:
        quality = pd.DataFrame(
            [
                {
                    "record_type": "Tuition payment",
                    "record_id": "ORPHAN",
                    "issue": "Unmatched",
                    "severity": "High",
                }
            ]
        )
        result = data_quality_scorecard(
            self.cases,
            quality,
            payment_count=3,
            account_count=2,
        )
        self.assertEqual(result["orphan_records"], 1)
        self.assertEqual(result["matching_percent"], 80.0)
        self.assertEqual(result["completeness_percent"], 50.0)

    def test_timeline_counts_only_confirmed_payments_at_milestones(self) -> None:
        one_case = self.cases.iloc[[0]].copy()
        one_case.loc[:, "tuition_paid_ugx"] = 0.0
        payment_rows = pd.DataFrame(
            [
                {
                    "student_id": "S-1",
                    "amount": 450.0,
                    "status": "pending",
                    "paid_at": "2026-08-14",
                }
            ]
        )
        timeline = build_activation_timeline(
            one_case,
            payment_rows,
            [],
            start=date(2026, 8, 13),
            end=date(2026, 8, 14),
            schedule=DEFAULT_MILESTONE_SCHEDULE,
        )
        eligible = timeline.loc[timeline["measure"] == "Eligible students"]
        self.assertEqual(eligible["students"].tolist(), [0, 0])

    def test_excel_and_pdf_exports_have_expected_output_shapes(self) -> None:
        cases = pd.DataFrame(
            [
                {
                    "student_id": "S-1",
                    "full_name": "Example Student",
                    "eligible": True,
                    "case_status": "Eligible - awaiting activation",
                }
            ]
        )
        quality = pd.DataFrame(columns=["record_type", "record_id", "issue", "severity"])
        payments = pd.DataFrame(columns=["reference", "student_id", "amount", "status", "paid_at"])
        workbook = excel_workbook(cases, quality, payments, [])
        with pd.ExcelFile(BytesIO(workbook)) as excel:
            self.assertEqual(
                excel.sheet_names,
                ["Reconciliation", "Data quality", "Payment history", "Audit history"],
            )

        report = pdf_summary(
            cases,
            pd.DataFrame(columns=["priority", "record", "reason", "action"]),
            {
                "completeness_percent": 100.0,
                "matching_percent": 100.0,
                "orphan_records": 0,
            },
            date(2026, 10, 9),
        )
        self.assertTrue(report.startswith(b"%PDF"))


if __name__ == "__main__":
    unittest.main()
