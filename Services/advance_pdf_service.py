
from __future__ import annotations

from io import BytesIO
import logging

from fastapi import HTTPException
from fastapi.responses import Response

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.units import mm
from reportlab.platypus import (
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from Services.advance_service import get_advance

# Reuse the existing payment receipt design and helpers.
from Services.payment_pdf_service import (
    CONTENT_WIDTH,
    LEFT_MARGIN,
    RIGHT_MARGIN,
    TOP_MARGIN,
    BOTTOM_MARGIN,
    HOSPITAL_NAME,
    BLACK,
    _money,
    _date_text,
    _calculate_age,
    _p,
    _styles,
    _make_header,
    _make_barcode,
    _amount_in_words,
    _make_footer,
)


# ============================================================
# ADVANCE RECEIPT IDENTIFIER ROW
# ============================================================

def _make_advance_identifier_row(advance, styles):

    patient_id = advance.get("patient_uhid") or "-"

    receipt_number = (
        advance.get("receipt_number")
        or f"ADV-{advance.get('id')}"
    )

    widths = [
        26 * mm,
        32 * mm,
        45 * mm,
        38 * mm,
        33 * mm,
    ]

    uhid_barcode = _make_barcode(
        patient_id,
        max_width=widths[1] - 3 * mm,
    )

    receipt_barcode = _make_barcode(
        receipt_number,
        max_width=widths[4] - 3 * mm,
    )

    identifier_row = Table(
        [[
            _p(
                f"UHID : {patient_id}",
                styles["normal"],
            ),

            uhid_barcode,

            _p(
                "ADVANCE RECEIPT",
                styles["receipt_title"],
            ),

            _p(
                f"Advance No : {receipt_number}",
                styles["right"],
            ),

            receipt_barcode,
        ]],
        colWidths=widths,
    )

    identifier_row.setStyle(
        TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),

            ("LINEABOVE", (0, 0), (-1, 0), 0.6, BLACK),
            ("LINEBELOW", (0, 0), (-1, 0), 0.6, BLACK),

            ("ALIGN", (1, 0), (1, 0), "CENTER"),
            ("ALIGN", (2, 0), (2, 0), "CENTER"),
            ("ALIGN", (4, 0), (4, 0), "RIGHT"),

            ("LEFTPADDING", (0, 0), (-1, -1), 2),
            ("RIGHTPADDING", (0, 0), (-1, -1), 2),

            ("TOPPADDING", (0, 0), (-1, -1), 2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ])
    )

    return identifier_row


# ============================================================
# PATIENT DETAILS
# ============================================================

def _make_advance_patient_table(advance, styles):

    age = _calculate_age(
        advance.get("date_of_birth")
    )

    gender = advance.get("gender")

    if age is not None and gender:
        age_gender = f"{age} Y, {gender}"
    elif age is not None:
        age_gender = f"{age} Y"
    elif gender:
        age_gender = str(gender)
    else:
        age_gender = "-"

    address = advance.get("address") or "-"

    pincode = advance.get("pincode")

    if pincode and address != "-":
        address = f"{address}, {pincode}"

    patient_rows = [
        [
            _p(
                f"Patient       : {advance.get('patient_name') or '-'}",
                styles["normal"],
            ),

            _p(
                f"Collection Date : {_date_text(advance.get('collected_at'), include_time=True)}",
                styles["normal"],
            ),
        ],

        [
            _p(
                f"Age / Gender  : {age_gender}",
                styles["normal"],
            ),

            _p(
                f"Phone          : {advance.get('patient_mobile') or '-'}",
                styles["normal"],
            ),
        ],

        [
            _p(
                f"Address       : {address}",
                styles["normal"],
            ),

            _p(
                f"Payment Mode   : {advance.get('payment_method') or '-'}",
                styles["normal"],
            ),
        ],

        [
            _p(
                f"Collected By  : {advance.get('collected_by_name') or '-'}",
                styles["normal"],
            ),

            _p(
                f"Reference No   : {advance.get('reference_number') or '-'}",
                styles["normal"],
            ),
        ],
    ]

    patient_table = Table(
        patient_rows,
        colWidths=[
            CONTENT_WIDTH * 0.70,
            CONTENT_WIDTH * 0.30,
        ],
    )

    patient_table.setStyle(
        TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),

            ("LEFTPADDING", (0, 0), (-1, -1), 2),
            ("RIGHTPADDING", (0, 0), (-1, -1), 2),

            ("TOPPADDING", (0, 0), (-1, -1), 2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ])
    )

    return patient_table


# ============================================================
# ADVANCE COLLECTION TABLE
# ============================================================

def _make_advance_receipt_table(advance, styles):

    amount = _money(
        advance.get("amount")
    )

    receipt_number = (
        advance.get("receipt_number")
        or f"ADV-{advance.get('id')}"
    )

    collection_date = _date_text(
        advance.get("collected_at"),
        include_time=True,
    )

    rows = [
        [
            _p("Rec. No", styles["table_header"]),
            _p("Date", styles["table_header"]),
            _p("Status", styles["table_header"]),
            _p("Mode of Payment", styles["table_header"]),
            _p("Amount", styles["table_header"]),
        ],

        [
            _p(receipt_number, styles["table_normal"]),
            _p(collection_date, styles["table_normal"]),
            _p("Received", styles["table_normal"]),
            _p(
                advance.get("payment_method"),
                styles["table_normal"],
            ),
            _p(
                f"{amount:,.2f}",
                styles["table_right"],
            ),
        ],

        [
            "",
            "",
            "",
            _p("Total", styles["table_bold_right"]),
            _p(
                f"{amount:,.2f}",
                styles["table_bold_right"],
            ),
        ],
    ]

    table = Table(
        rows,
        colWidths=[
            CONTENT_WIDTH * 0.19,
            CONTENT_WIDTH * 0.30,
            CONTENT_WIDTH * 0.10,
            CONTENT_WIDTH * 0.15,
            CONTENT_WIDTH * 0.26,
        ],
        rowHeights=[7 * mm] * len(rows),
    )

    table.setStyle(
        TableStyle([
            ("GRID", (0, 0), (-1, 1), 0.6, BLACK),

            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),

            ("LEFTPADDING", (0, 0), (-1, -1), 4),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4),

            ("TOPPADDING", (0, 0), (-1, -1), 2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2),

            ("ALIGN", (4, 1), (4, 2), "RIGHT"),
            ("ALIGN", (3, 2), (3, 2), "RIGHT"),

            ("SPAN", (0, 2), (2, 2)),
        ])
    )

    return table


# ============================================================
# REFERENCE NUMBER AND NOTES
# ============================================================

def _make_advance_extra_details(advance, styles):

    reference_number = advance.get("reference_number")
    notes = advance.get("notes")

    rows = []

    if reference_number:
        rows.append([
            _p(
                "Transaction / Reference Number :",
                styles["detail_label"],
            ),

            _p(
                reference_number,
                styles["detail_value"],
            ),
        ])

    if notes:
        rows.append([
            _p(
                "Notes :",
                styles["detail_label"],
            ),

            _p(
                notes,
                styles["detail_value"],
            ),
        ])

    if not rows:
        return None

    details_table = Table(
        rows,
        colWidths=[
            CONTENT_WIDTH * 0.30,
            CONTENT_WIDTH * 0.70,
        ],
    )

    details_table.setStyle(
        TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),

            ("LEFTPADDING", (0, 0), (-1, -1), 2),
            ("RIGHTPADDING", (0, 0), (-1, -1), 2),

            ("TOPPADDING", (0, 0), (-1, -1), 2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ])
    )

    return details_table


# ============================================================
# MAIN ADVANCE RECEIPT PDF GENERATOR
# ============================================================

def generate_advance_receipt_pdf(
    advance_id: int,
) -> Response:

    try:

        # ----------------------------------------------------
        # GET ADVANCE DETAILS
        # ----------------------------------------------------

        advance = get_advance(advance_id)

        receipt_number = (
            advance.get("receipt_number")
            or f"ADV-{advance_id}"
        )

        amount = _money(
            advance.get("amount")
        )

        # ----------------------------------------------------
        # STYLES
        # ----------------------------------------------------

        styles = _styles()

        # ----------------------------------------------------
        # HOSPITAL HEADER
        # ----------------------------------------------------

        header = _make_header(styles)

        # ----------------------------------------------------
        # UHID / ADVANCE RECEIPT NUMBER / BARCODE
        # ----------------------------------------------------

        identifier_row = _make_advance_identifier_row(
            advance=advance,
            styles=styles,
        )

        # ----------------------------------------------------
        # PATIENT DETAILS
        # ----------------------------------------------------

        patient_table = _make_advance_patient_table(
            advance=advance,
            styles=styles,
        )

        # ----------------------------------------------------
        # ADVANCE COLLECTION TABLE
        # ----------------------------------------------------

        advance_table = _make_advance_receipt_table(
            advance=advance,
            styles=styles,
        )

        # ----------------------------------------------------
        # REFERENCE NUMBER AND NOTES
        # ----------------------------------------------------

        advance_extra_details = _make_advance_extra_details(
            advance=advance,
            styles=styles,
        )

        # ----------------------------------------------------
        # AMOUNT IN WORDS
        # ----------------------------------------------------

        amount_words = _p(
            (
                "Received sum of rupees "
                + _amount_in_words(amount)
            ),
            styles["amount_words"],
        )

        # ----------------------------------------------------
        # FOOTER
        # ----------------------------------------------------

        footer = _make_footer(
            styles=styles,
            printed_by="System",
            prepared_by=(
                advance.get("collected_by_name")
                or "System"
            ),
        )

        # ----------------------------------------------------
        # COMPLETE RECEIPT STORY
        # ----------------------------------------------------

        story = [
            header,

            Spacer(1, 2 * mm),

            identifier_row,

            Spacer(1, 2 * mm),

            patient_table,

            Spacer(1, 9 * mm),

            advance_table,

            Spacer(1, 3 * mm),
        ]

        if advance_extra_details:
            story.extend([
                advance_extra_details,
                Spacer(1, 5 * mm),
            ])
        else:
            story.append(
                Spacer(1, 2 * mm)
            )

        story.extend([
            amount_words,

            Spacer(1, 12 * mm),

            footer,
        ])

        # ----------------------------------------------------
        # BUILD A4 PDF
        # ----------------------------------------------------

        buffer = BytesIO()

        filename = f"Advance-Receipt-{receipt_number}.pdf"

        document = SimpleDocTemplate(
            buffer,

            pagesize=__import__(
                "reportlab.lib.pagesizes",
                fromlist=["A4"],
            ).A4,

            leftMargin=LEFT_MARGIN,
            rightMargin=RIGHT_MARGIN,

            topMargin=TOP_MARGIN,
            bottomMargin=BOTTOM_MARGIN,

            title=f"Advance Receipt - {receipt_number}",
            author=HOSPITAL_NAME,

            pageCompression=1,
        )

        document.build(story)

        pdf_content = buffer.getvalue()
        buffer.close()

        # ----------------------------------------------------
        # RETURN PDF
        # ----------------------------------------------------

        return Response(
            content=pdf_content,

            media_type="application/pdf",

            headers={
                "Content-Disposition": (
                    f'inline; filename="{filename}"'
                ),

                "Cache-Control": "no-store",
            },
        )

    except HTTPException:
        raise

    except Exception as exc:

        logging.getLogger(__name__).exception(
            "Unable to generate advance receipt PDF "
            "for advance ID %s",
            advance_id,
        )

        raise HTTPException(
            status_code=500,
            detail="Unable to generate the advance receipt PDF.",
        ) from exc
