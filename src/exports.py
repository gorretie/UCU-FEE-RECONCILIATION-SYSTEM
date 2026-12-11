"""Filtered reconciliation exports for CSV-adjacent workbook and PDF reports."""

from __future__ import annotations

import html
import io
import json
from datetime import date
from typing import Any, Mapping, Sequence

import pandas as pd


def audit_events_frame(events: Sequence[Mapping[str, Any]]) -> pd.DataFrame:
    """Convert SQLite audit events to a display/export-safe frame."""
    return pd.DataFrame(
        [
            {
                "id": item.get("id"),
                "student_id": item.get("student_id") or "",
                "event_type": item.get("event_type", ""),
                "details": json.dumps(item.get("details", {}), sort_keys=True),
                "happened_at": item.get("happened_at", ""),
            }
            for item in events
        ],
        columns=["id", "student_id", "event_type", "details", "happened_at"],
    )


def excel_workbook(
    cases: pd.DataFrame,
    quality: pd.DataFrame,
    payments: pd.DataFrame,
    events: Sequence[Mapping[str, Any]],
) -> bytes:
    """Create a workbook with reconciliation, data quality, payments, and audit sheets."""
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        cases.to_excel(writer, sheet_name="Reconciliation", index=False)
        quality.to_excel(writer, sheet_name="Data quality", index=False)
        payments.to_excel(writer, sheet_name="Payment history", index=False)
        audit_events_frame(events).to_excel(writer, sheet_name="Audit history", index=False)
    return output.getvalue()


def pdf_summary(
    cases: pd.DataFrame,
    queue: pd.DataFrame,
    quality_stats: Mapping[str, int | float],
    as_of: date,
) -> bytes:
    """Build a concise PDF briefing from the currently filtered dashboard view."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    output = io.BytesIO()
    document = SimpleDocTemplate(
        output,
        pagesize=landscape(A4),
        rightMargin=15 * mm,
        leftMargin=15 * mm,
        topMargin=13 * mm,
        bottomMargin=13 * mm,
    )
    styles = getSampleStyleSheet()
    body = ParagraphStyle("ReportBody", parent=styles["BodyText"], alignment=TA_LEFT)
    story: list[Any] = [
        Paragraph("UCU tuition reconciliation · operational summary", styles["Title"]),
        Paragraph(
            f"Evaluation date: {as_of.isoformat()} &nbsp; | &nbsp; "
            f"Filtered students: {len(cases)} &nbsp; | &nbsp; "
            "Synthetic data; activation is simulation only.",
            body,
        ),
        Spacer(1, 5 * mm),
    ]
    eligible_count = int(cases["eligible"].eq(True).sum()) if not cases.empty else 0
    awaiting_count = (
        int(cases["case_status"].eq("Eligible - awaiting activation").sum())
        if not cases.empty
        else 0
    )
    summary = [
        ["Eligible", "Awaiting activation", "Completeness", "Source match", "Orphan records"],
        [
            str(eligible_count),
            str(awaiting_count),
            f'{quality_stats["completeness_percent"]:.1f}%',
            f'{quality_stats["matching_percent"]:.1f}%',
            str(quality_stats["orphan_records"]),
        ],
    ]
    summary_table = Table(summary, colWidths=[45 * mm] * len(summary[0]))
    summary_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#153A5B")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#D6DEE8")),
                ("PADDING", (0, 0), (-1, -1), 7),
            ]
        )
    )
    story.extend(
        [
            summary_table,
            Spacer(1, 6 * mm),
            Paragraph("Priority action queue", styles["Heading2"]),
        ]
    )
    if queue.empty:
        story.append(Paragraph("No cases currently require action.", body))
    else:
        queue_rows = [["Priority", "Student / record", "Reason", "Recommended action"]]
        for row in queue.head(12).to_dict(orient="records"):
            queue_rows.append(
                [
                    str(row["priority"]),
                    Paragraph(html.escape(str(row["record"])), body),
                    Paragraph(html.escape(str(row["reason"])), body),
                    Paragraph(html.escape(str(row["action"])), body),
                ]
            )
        queue_table = Table(
            queue_rows,
            colWidths=[23 * mm, 48 * mm, 112 * mm, 67 * mm],
            repeatRows=1,
        )
        queue_table.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#EAF0F6")),
                    ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#D6DEE8")),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("PADDING", (0, 0), (-1, -1), 5),
                ]
            )
        )
        story.append(queue_table)
    story.extend(
        [
            Spacer(1, 5 * mm),
            Paragraph(
                "Policy note: confirmed tuition payments only. Rules and cutoffs follow the "
                "configured UCU tuition schedule. Account changes are simulated in local SQLite "
                "only; this report does not connect to Alpha or Moodle.",
                body,
            ),
        ]
    )
    document.build(story)
    return output.getvalue()
