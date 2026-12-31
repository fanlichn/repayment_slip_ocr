"""还款/转账凭证抽取的单元测试。

用真实样本（People's Bank / BOC / Pan Asia / Commercial Bank e-Receipt /
ATM 存款凭条）的关键文字构造 OCR 行，验证字段抽取与校验。
运行：pytest -q tests/test_repayment_extractor.py
"""
from __future__ import annotations

import pytest

from app.ocr_engine import OcrLine
from repayment_slip_ocr.extractor import extract


def test_cdm_ocr_account_label_beats_longer_numeric_narration():
    lines = [
        _lr("COMMERCIAL BANK OF CEYLON PLC", 200, 100, 1000, 150),
        _lr("TRANSACTION", 200, 500, 500, 550),
        _lr("CARDLESS DEPOSIT", 600, 500, 1050, 550),
        _lr("ACC0UNTNUMBER:1001096962", 200, 620, 1000, 675, 0.964),
        _lr("ACC0UNT NUMBER1001096962", 200, 622, 1000, 677, 0.972),
        _lr("ACC0UNT NUHBER: 1001096962", 200, 624, 1000, 679, 0.970),
        _lr("CUSTOMER NAME :LAK ARTHA SERVICES", 200, 740, 1100, 795),
        _lr("NARRAT10N: 198121601636", 200, 900, 900, 955, 0.982),
        _lr("MOBILE NO. :", 200, 1040, 500, 1095),
        _lr("DEPOSIT AMOUNT: LKR 5,000.00", 200, 1300, 1100, 1355),
    ]
    result = extract(lines)
    assert result.fields["ACCOUNT NUMBER"] == "1001096962"
    assert result.payee.account == "1001096962"
    assert result.fields["NARRATION"] == "198121601636"
    assert result.fields["Remarks"] == "198121601636"

    # A complete, explicitly labelled different account must not be replaced
    # by the commonly seen Lak Artha account or the numeric narration.
    different = [line for line in lines if "ACC0UNT" not in line.text]
    different.append(_lr("ACCOUNT NUMBER: 1234567890", 200, 620, 1000, 675))
    different.append(_lr("1001096962", 200, 1450, 500, 1500))
    assert extract(different).fields["ACCOUNT NUMBER"] == "1234567890"

    # An unreadable account row must not make the narration an account.
    missing = [line for line in lines if "ACC0UNT" not in line.text]
    result = extract(missing)
    assert "ACCOUNT NUMBER" not in result.fields
    assert result.payee.account is None
    assert result.fields["NARRATION"] == "198121601636"


def test_cdm_account_equal_to_narration_is_retained_when_account_row_supports_it():
    lines = [_lr("COMMERCIAL BANK", 100, 20, 400, 50),
             _lr("CARDLESS DEPOSIT", 100, 100, 500, 130),
             _lr("ACCOUNT NUMBER", 100, 200, 400, 230),
             _lr("198121601636", 500, 200, 800, 230),
             _lr("NARRATION: 198121601636", 100, 300, 800, 330),
             _lr("DEPOSIT AMOUNT: LKR 5,000.00", 100, 400, 800, 430)]
    result = extract(lines)
    assert result.fields["ACCOUNT NUMBER"] == "198121601636"
    assert result.payee.account == "198121601636"


def _combank_cash_deposit_cardless_lines():
    return [
        _lr("COMMERCIAL BANK", 500, 340, 900, 395),
        _lr("Date", 250, 585, 360, 620), _lr("Time", 550, 590, 650, 625),
        _lr("Seq#", 790, 585, 880, 620), _lr("13.08.2026", 285, 625, 445, 655),
        _lr("12:44", 560, 630, 665, 660), _lr("109103", 760, 625, 870, 660),
        _lr("TERMINAL ID: RMUTWAL1", 300, 690, 660, 740),
        _lr("TRANSACTION", 250, 850, 470, 890),
        _lr("CASH DEPOSIT CARDLESS", 600, 850, 1000, 890),
        _lr("ACCOUNT NUMBER", 270, 930, 500, 965), _lr("01001096962", 610, 930, 810, 965),
        _lr("ACCOUNT NAME", 270, 970, 500, 1005), _lr("LAK ARTHA SERVICES", 610, 970, 950, 1005),
        _lr("NIC NUMBER", 270, 1010, 470, 1045), _lr("198205500552", 610, 1010, 830, 1045),
        _lr("NARRATION", 270, 1090, 450, 1125), _lr("HD SURANGA", 610, 1090, 820, 1125, 0.90),
        _lr("MD SURANGA", 610, 1091, 820, 1126, 0.97),
        _lr("CASH DEPOSIT SUMMARY-", 270, 1160, 650, 1200),
        _lr("5.000.00X1", 350, 1240, 700, 1280),
        _lr("TOTAL5.00O.00LKR", 250, 1320, 684, 1377),
        _lr("BANK OF CEYLON PLC", 494, 1523, 870, 1578),
    ]


def test_combank_cash_deposit_cardless_extracts_sequence_and_receipt_fields():
    from repayment_slip_ocr.extractor import _is_combank_cash_deposit_cardless
    lines = _combank_cash_deposit_cardless_lines()
    assert _is_combank_cash_deposit_cardless(lines)
    result = extract(lines, include_lines=True)
    assert result.bank == "commercial_bank"
    assert result.fields["SEQ#"] == "109103"
    assert result.fields["ACCOUNT NUMBER"] == "01001096962"
    assert result.fields["ACCOUNT NAME"] == "LAK ARTHA SERVICES"
    assert result.fields["NIC NUMBER"] == "198205500552"
    assert result.fields["TERMINAL ID"] == "RMUTWAL1"
    assert result.fields["DEPOSIT AMOUNT"] == "5,000.00"
    assert result.fields["Date & Time"] == "2026-08-13 12:44:00"
    assert result.fields["NARRATION"] == result.fields["Remarks"] == "MD SURANGA"
    assert result.amount == 5000
    assert result.status is None
    assert extract(lines + [_lr("TRANSACTION STATUS : SUCCESSFUI", 300, 1404, 1050, 1470)]).fields["TRANSACTION STATUS"] == "SUCCESSFUL"
    assert not _is_combank_cash_deposit_cardless([line for line in lines if line.text != "COMMERCIAL BANK"])


def test_combank_cardless_status_is_rechecked_in_the_bounded_row(monkeypatch):
    import numpy as np
    from repayment_slip_ocr import main
    lines = _combank_cash_deposit_cardless_lines()
    image = np.zeros((1623, 1200, 3), dtype=np.uint8)

    class FakeEngine:
        def recognize(self, image):
            return lines

    monkeypatch.setattr(main, "_engine", FakeEngine())
    monkeypatch.setattr(main, "load_image", lambda buf: image)
    monkeypatch.setattr(main, "build_variants", lambda img, **kwargs: [{"name": "color_raw", "img": img}])
    calls = []
    def recognize_status(engine, source, windows):
        calls.append(windows)
        return [_lr("TRANSACTION STATUS : SUCCESSFUL", 300, 1404, 1050, 1470)]
    monkeypatch.setattr(main, "_run_cdm_direct_line_windows", recognize_status)
    response = main._recognize_impl(b"image", include_lines=True)
    assert calls and 1400 < calls[0][0][1] < 1420
    assert response["TRANSACTION STATUS"] == "SUCCESSFUL"
    assert response["SEQ#"] == "109103"
    assert response["bank"] == "COMMERCIAL_BANK"

def test_cdb_self_receipt_ignores_watermark_and_preserves_masked_account():
    lines = [
        _lr("Self", 100, 195, 260, 240),
        _lr(":: CDB", 125, 250, 300, 295),
        _lr("Fund Transfer Confirmation", 100, 300, 750, 340),
        _lr("Originator", 200, 400, 430, 430),
        _lr("ATHAPATHTHU ARACHCHILAGE", 700, 400, 1200, 430),
        _lr("UPAMALIKA KUMARI", 700, 435, 1050, 460),
        _lr("Reference Number", 200, 470, 550, 500),
        _lr("CEFT/6966265018151929", 700, 470, 1100, 500),
        _lr("Transfer Date and Time", 200, 515, 600, 545),
        _lr("2026-11-23 15:19:29", 700, 515, 1050, 545),
        _lr("From Account", 200, 555, 500, 585),
        _lr("**0401", 700, 555, 850, 585),
        _lr("To Account", 200, 595, 450, 625),
        _lr("1001096962", 700, 595, 900, 625),
        _lr("Beneficiary Name", 200, 635, 530, 665),
        _lr("Lak Artha", 700, 635, 850, 665, 0.95),
        _lr("R", 1500, 635, 1530, 665, 1.0),
        _lr("Beneficiary Bank Name", 200, 675, 600, 705),
        _lr("Commercial Bank Of Ceyton PLC", 700, 675, 1200, 705, 0.99),
        _lr("Commercial Bank Of Ceylon PLC", 700, 675, 1200, 705, 0.95),
        _lr("Remarks", 200, 715, 400, 745),
        _lr("865661029V", 700, 715, 900, 745),
        _lr("Amount", 200, 755, 400, 785),
        _lr("1,000.00 LKR", 700, 755, 900, 785),
        _lr("Service fee", 200, 795, 450, 825),
        _lr("Lak-M1-lffath (480)", 500, 795, 850, 825),
        _lr("CEFT fee", 200, 835, 400, 865),
        _lr("25.00 LKR", 700, 835, 900, 865),
        _lr("Status", 200, 875, 380, 905),
        _lr("Transaction Success", 700, 875, 1050, 905),
    ]
    result = extract(lines)
    assert result.bank == "cdb"
    assert result.fields["Originator"] == "ATHAPATHTHU ARACHCHILAGE UPAMALIKA KUMARI"
    assert result.fields["From Account"] == "**0401"
    assert result.fields["To Account"] == "1001096962"
    assert result.fields["Beneficiary Name"] == "Lak Artha"
    assert result.fields["Beneficiary Bank Name"] == "Commercial Bank Of Ceylon PLC"
    assert result.fields["Amount"] == "1,000.00"
    assert result.fields["CEFT fee"] == "25.00"
    assert "Service fee" not in result.fields
    assert result.fields["Date & Time"] == "2026-11-23 15:19:29"
    assert result.fields["Transaction Reference"] == "CEFT/6966265018151929"
    assert result.fee == 25.0

def test_combank_eslip_cash_deposit_extracts_each_receipt_row():
    lines = [
        _lr("e-Slip Cash Deposit", 400, 380, 875, 430),
        _lr("COMMERCIAL BANK", 925, 390, 1200, 430),
        _lr("Bank Sequence Number", 105, 560, 400, 590),
        _lr("134400244000100063", 565, 560, 850, 590),
        _lr("Depositor's Name", 105, 605, 340, 635),
        _lr("Radika Harshani", 565, 605, 800, 635),
        _lr("Deposit Amount", 105, 650, 320, 680),
        _lr("4,070.00", 565, 650, 680, 680),
        _lr("Account Currency", 105, 695, 340, 725),
        _lr("LKR", 565, 695, 625, 725),
        _lr("Account holder's Name", 105, 740, 410, 770),
        _lr("LAK ARTHA SERVICES (PVT) LTD", 565, 740, 980, 770),
        _lr("Account Number", 105, 785, 330, 815),
        _lr("1001096962", 565, 785, 725, 815),
        _lr("Account Narration/Reference", 105, 830, 470, 860),
        _lr("Cash Deposit", 565, 830, 740, 860),
        _lr("Transaction Date/Time", 105, 875, 390, 905),
        _lr("Dec 4, 2026 01:44 PM", 565, 875, 850, 905),
        _lr("Status", 105, 920, 210, 950),
        _lr("Completed", 565, 920, 710, 950),
        _lr("Cyber Receipt Reference: eSlip-BLZ57Q", 75, 1130, 450, 1155),
        _lr("Created at Dec 4, 2026 01:45 PM", 75, 1180, 440, 1205),
    ]
    result = extract(lines)
    assert result.success
    assert result.bank == "commercial_bank"
    assert result.fields["Bank Sequence Number"] == "134400244000100063"
    assert result.fields["Depositor's Name"] == "Radika Harshani"
    assert result.fields["Deposit Amount"] == "4,070.00"
    assert result.fields["Account Currency"] == "LKR"
    assert result.fields["Account holder's Name"] == "LAK ARTHA SERVICES (PVT) LTD"
    assert result.fields["Account Number"] == "1001096962"
    assert result.fields["Account Narration/Reference"] == "Cash Deposit"
    assert result.fields["Remarks"] == "Cash Deposit"
    assert result.fields["Transaction Date/Time"] == "2026-12-04 13:44:00"
    assert result.fields["Status"] == "Completed"
    assert result.amount == 4070.0
    assert result.status == "success"

    # Empty fields must stay empty rather than taking the next row or a footer.
    missing_values = {
        "Radika Harshani", "1001096962", "Cash Deposit", "Completed",
        "Dec 4, 2026 01:44 PM",
    }
    incomplete = extract([line for line in lines if line.text not in missing_values])
    for field in ("Depositor's Name", "Account Number", "Account Narration/Reference", "Remarks", "Status", "Transaction Date/Time"):
        assert not incomplete.fields.get(field)


def test_combank_qplus_date_with_joined_day_year_and_time():
    from repayment_slip_ocr.extractor import _parse_datetime

    lines = [
        _lr("ComBank Q+ Digital Receipt", 300, 380, 850, 440),
        _lr("Reference ID", 100, 480, 330, 510),
        _lr("621912006988", 680, 480, 870, 510),
        _lr("Date", 100, 515, 220, 550),
        _lr("Fri Aug7202617:35", 680, 515, 950, 550, 0.95),
        _lr("Fri Auq 7 2026 17:35", 680, 515, 950, 550, 0.94),
        _lr("Account No", 100, 595, 300, 625),
        _lr("XXXXXX6962", 680, 595, 870, 625),
        _lr("Bill Amount", 100, 675, 300, 705),
        _lr("5,000.00LKR", 680, 675, 870, 705),
        _lr("Transaction Fee", 100, 715, 350, 745),
        _lr("25.00LKR", 680, 715, 850, 745),
        _lr("Transferred From", 100, 835, 380, 865),
        _lr("421689XXXXXX6835", 680, 835, 950, 865),
    ]
    result = extract(lines)
    assert result.fields["Date & Time"] == "2026-08-07 17:35:00"
    assert result.fields["Bill Amount"] == "5,000.00"
    assert result.fields["Beneficiary Account Number"] == "XXXXXX6962"
    assert result.fields["Transferred From"] == "421689XXXXXX6835"
    assert _parse_datetime("Fri Aug 72026 17:35") == "2026-08-07T17:35:00"
    assert _parse_datetime("Fri Aug 32 2026 17:35") is None
    assert _parse_datetime("Fri Aug 7 2026 27:35") is None
    lines = [line for line in lines if "Fri Aug" not in line.text]
    assert "Date & Time" not in extract(lines).fields


def test_combank_qplus_reads_table_and_preserves_both_masked_accounts():
    lines = [
        _lr("ComBank Q+ Digital Receipt", 350, 390, 850, 440),
        _lr("Reference ID", 120, 480, 330, 510),
        _lr("632312337069", 680, 480, 850, 510),
        _lr("Date", 120, 515, 220, 545),
        _lr("1hu Nov 19 2U26 1/:43", 680, 515, 950, 545, 0.99),
        _lr("Thu Nov 19 2026 17:43", 680, 515, 950, 545, 0.95),
        _lr("Recipient's Bank", 120, 550, 370, 580),
        _lr("Commercial Bank", 680, 550, 900, 580),
        _lr("Account No", 120, 585, 300, 615),
        _lr("XXXXXX6962", 680, 585, 850, 615),
        _lr("Recipient's Name", 120, 620, 380, 650),
        _lr("LAK ARTHA SERVICES", 680, 620, 950, 650),
        _lr("Bill Amount", 120, 655, 300, 685),
        _lr("500.00LKR", 680, 655, 840, 685),
        _lr("Transaction Fee", 120, 690, 350, 720),
        _lr("25.00LKR", 680, 690, 820, 720),
        _lr("Transaction Status", 120, 725, 400, 755),
        _lr("Success", 680, 725, 800, 755),
        _lr("Purpose", 120, 760, 270, 790),
        _lr("Miscellaneous Payments", 680, 760, 1000, 790),
        _lr("Transferred From", 120, 795, 370, 825),
        _lr("421689XXXXXX2561", 680, 795, 950, 825),
    ]
    result = extract(lines)
    assert result.bank == "commercial_bank"
    assert result.fields["Date & Time"] == "2026-11-19 17:43:00"
    assert result.fields["Bill Amount"] == "500.00"
    assert result.fields["Transaction Fee"] == "25.00"
    assert result.fields["Account No"] == "XXXXXX6962"
    assert result.fields["Transferred From"] == "421689XXXXXX2561"
    assert result.fields["Transaction Reference"] == "632312337069"
    assert result.amount == 500.0 and result.fee == 25.0
    no_valid_date = [line for line in lines if line.text != "Thu Nov 19 2026 17:43"]
    assert "Date & Time" not in extract(no_valid_date).fields

def test_combank_qplus_transfered_from_variant_preserves_account_roles():
    from repayment_slip_ocr.extractor import _is_combank_qplus_receipt

    lines = [
        _lr("ComBank Q+ Digital Receipt", 240, 733, 840, 770),
        _lr("Reference ID", 152, 817, 275, 838),
        _lr("633707306647", 640, 817, 800, 838),
        _lr("Date", 152, 851, 205, 872),
        _lr("Thu Dec 3 2026 13:16", 640, 851, 870, 872),
        _lr("Recipient's Bank", 152, 885, 325, 906),
        _lr("Commercial Bank", 640, 885, 820, 906),
        _lr("Account No", 152, 919, 275, 940),
        _lr("XXXXXX6962", 640, 919, 770, 940),
        _lr("Bill Amount", 152, 953, 280, 974),
        _lr("15,800.00LKR", 640, 953, 800, 974),
        _lr("Transaction Fee", 152, 987, 315, 1008),
        _lr("25.00 LKR", 640, 987, 760, 1008),
        _lr("Transaction Status", 152, 1021, 350, 1042),
        _lr("Success", 640, 1021, 730, 1042),
        _lr("Transfered From", 152, 1055, 325, 1076),
        _lr("421689XXXXXX3365", 640, 1055, 850, 1076),
    ]
    assert _is_combank_qplus_receipt(lines)
    result = extract(lines)
    assert result.success and result.bank == "commercial_bank"
    assert result.fields["Date & Time"] == "2026-12-03 13:16:00"
    assert result.fields["Transaction Reference"] == "633707306647"
    assert result.fields["Account No"] == "XXXXXX6962"
    assert result.fields["Beneficiary Account Number"] == "XXXXXX6962"
    assert result.fields["Transferred From"] == "421689XXXXXX3365"
    assert result.payer.account == "421689XXXXXX3365"
    assert result.payee.account == "XXXXXX6962"
    assert result.amount == 15800.0 and result.fee == 25.0
    assert result.status == "success"

    # A generic digital receipt with similar labels must not be classified as Q+.
    unrelated = [_lr("Digital Payment Receipt", 240, 733, 840, 770)] + lines[1:]
    assert not _is_combank_qplus_receipt(unrelated)


def test_frimi_transaction_summary_reads_recipient_reference_and_masked_sender():
    from repayment_slip_ocr.extractor import _is_frimi_transaction_summary

    lines = [
        _lr("FriMi", 500, 624, 691, 707),
        _lr("By Nations Trust Bank", 500, 730, 695, 756),
        _lr("Transaction summary", 436, 778, 762, 820),
        _lr("Amount", 545, 847, 658, 878),
        _lr("LKR 15,500.00", 450, 883, 750, 939),
        _lr("From account", 72, 1025, 254, 1056),
        _lr("X98XXXXXXXX", 914, 1025, 1131, 1056, 0.90),
        _lr("To", 72, 1128, 104, 1156),
        _lr("1001096962", 969, 1125, 1131, 1156),
        _lr("To account name", 72, 1231, 297, 1258),
        _lr("Lak Artha PVT LTD", 862, 1231, 1131, 1258),
        _lr("Bank name", 70, 1322, 220, 1367),
        _lr("Commercial Bank PLC", 822, 1331, 1134, 1367),
        _lr("Service charge", 70, 1430, 266, 1467),
        _lr("LKR 25.00", 989, 1436, 1131, 1467),
        _lr("Date", 68, 1525, 146, 1577),
        _lr("07 Dec 2026", 966, 1539, 1131, 1570),
        _lr("Time", 66, 1632, 146, 1679),
        _lr("14:14", 1050, 1632, 1135, 1679),
        _lr("Reference", 68, 1736, 203, 1781),
        _lr("2634102120484180", 871, 1739, 1128, 1778),
        _lr("Status", 66, 1845, 159, 1884),
        _lr("Success", 1005, 1838, 1134, 1887),
        _lr("Description", 67, 1944, 228, 1990),
        _lr("Royal gem", 979, 1944, 1134, 1990),
    ]
    assert _is_frimi_transaction_summary(lines)
    result = extract(lines)
    assert result.bank == "ntb"
    assert "From account" not in result.fields
    assert result.fields["To"] == "1001096962"
    assert result.fields["Bank name"] == "Commercial Bank PLC"
    assert result.fields["Reference"] == "2634102120484180"
    assert result.fields["Payment Reference"] == "2634102120484180"
    assert result.fields["Date & Time"] == "2026-12-07 14:14:00"
    assert result.fields["Amount"] == "LKR 15,500.00"
    assert result.fields["Remarks"] == "Royal gem"
    assert result.fee == 25.0
    corrected = lines + [
        _lr("xxxxxxx8603", 914, 1025, 1131, 1056, 0.956),
        _lr("xxxxxxxx8603", 914, 1025, 1131, 1056, 0.913),
    ]
    assert extract(corrected).fields["From account"] == "XXXXXXXX8603"
    conflicting = corrected + [_lr("xxxxxxxx8608", 914, 1025, 1131, 1056, 0.95)]
    assert "From account" not in extract(conflicting).fields
    assert not _is_frimi_transaction_summary([line for line in lines if line.text != "FriMi"])


def test_nations_split_bank_logo_and_reversed_masked_account_ocr():
    lines = [
        _lr("Nations", 500, 620, 750, 675),
        _lr("TrustBank", 500, 680, 750, 715),
        _lr("Transaction summary", 400, 750, 800, 810),
        _lr("Amount", 500, 860, 700, 910),
        _lr("LKR 3,000.00", 450, 925, 750, 965),
        _lr("From account", 60, 1085, 280, 1125),
        _lr("8080XXXXXXXX", 890, 1085, 1140, 1125, 0.80),
        _lr("XXXXXXXX0808", 890, 1085, 1140, 1125, 0.76),
        _lr("To account", 60, 1150, 280, 1190),
        _lr("1001096962", 950, 1150, 1140, 1190),
        _lr("To account name", 60, 1215, 360, 1255),
        _lr("lak artha services pvt Itd", 780, 1215, 1140, 1255),
        _lr("Bank", 60, 1280, 160, 1320),
        _lr("Commercial Bank PLC", 780, 1280, 1140, 1320),
        _lr("Service charge", 60, 1345, 310, 1385),
        _lr("LKR 25.00", 980, 1345, 1140, 1385),
        _lr("Date", 60, 1410, 160, 1450),
        _lr("24-Nov-2026", 940, 1410, 1140, 1450),
        _lr("Time", 60, 1475, 160, 1515),
        _lr("12:31", 1050, 1475, 1140, 1515),
        _lr("Reference number", 60, 1540, 380, 1580),
        _lr("2632812112004990", 850, 1540, 1140, 1580),
        _lr("Status", 60, 1600, 170, 1640),
        _lr("Success", 1020, 1600, 1140, 1640),
        _lr("Description", 60, 1665, 260, 1705),
        _lr("re payment", 950, 1665, 1140, 1705),
    ]
    result = extract(lines)
    assert result.bank == "ntb"
    assert result.fields["Amount"] == "3,000.00"
    assert result.fields["From account"] == "XXXXXXXX0808"
    assert result.fields["To account"] == "1001096962"
    assert result.fields["Date & Time"] == "2026-11-24 12:31:00"
    assert result.fields["Remarks"] == "re payment"
    assert result.fields["Reference number"] == "2632812112004990"


@pytest.mark.parametrize("prefix", [
    "NationsTrustBank", "NationsTrustB", "NationsTrustBa",
    "Nations Trust Bank - ", "TrustBank", "Trust Bank - ", "",
])
def test_nations_reference_strips_watermark_from_every_output(prefix):
    reference = "2633010115302397"
    lines = [
        _lr("Nations", 500, 100, 700, 130),
        _lr("TrustBank", 500, 140, 700, 170),
        _lr("Transaction summary", 400, 200, 800, 230),
        _lr("From account", 50, 300, 250, 330),
        _lr("XXXXXXXX5707", 950, 301, 1150, 331),
        _lr("To account", 50, 340, 250, 370),
        _lr("1001096962", 950, 341, 1150, 371),
        _lr("Reference number", 50, 500, 330, 530),
        _lr(prefix + reference, 750, 501, 1150, 531),
    ]
    result = extract(lines, include_lines=True)
    for key in ("Reference number", "Payment Reference", "Transaction Reference"):
        assert result.fields[key] == reference
    assert result.references.bank_reference_number == reference
    assert any(line.text == prefix + reference for line in result.lines)


def test_nations_summary_filters_watermarks_and_keeps_same_row_values():
    lines = [
        _lr("Nations", 500, 100, 700, 130),
        _lr("TrustBank", 500, 140, 700, 170),
        _lr("Transaction summary", 400, 200, 800, 230),
        _lr("From account", 50, 300, 250, 330),
        _lr("NationsTrustBank", 750, 300, 900, 330, 0.999),
        _lr("XXXXXXXX9246", 950, 301, 1150, 331, 0.85),
        _lr("To account", 50, 340, 250, 370),
        _lr("1001096962", 950, 341, 1150, 381, 0.999),
        _lr("To account name", 50, 380, 330, 410),
        _lr("Nations", 760, 380, 900, 410, 0.999),
        _lr("Lak Artha services", 850, 381, 1150, 411, 0.85),
        _lr("Bank", 50, 420, 200, 450),
        _lr("Commercial Bank PLC", 850, 421, 1150, 461, 0.999),
        _lr("Service charge", 50, 460, 300, 490),
        _lr("LKR 25.00", 1000, 461, 1150, 491, 0.85),
        _lr("Reference number", 50, 500, 330, 530),
        _lr("2633710121232299", 850, 501, 1150, 541, 0.999),
        _lr("Status", 50, 540, 200, 570),
        _lr("Success", 1000, 541, 1150, 581, 0.95),
        _lr("Description", 50, 580, 250, 610),
        _lr("NationsTrustB4MK4T8 881310406v", 750, 581, 1150, 611, 0.85),
    ]
    result = extract(lines, include_lines=True)
    assert result.fields["From account"] == "XXXXXXXX9246"
    assert result.fields["To account"] == "1001096962"
    assert result.fields["To account name"] == "Lak Artha services"
    assert result.fields["Bank"] == "Commercial Bank PLC"
    assert result.fields["Service charge"] == "LKR 25.00"
    assert result.fields["Reference number"] == "2633710121232299"
    assert result.fields["Status"] == "Success"
    assert result.fields["Description"] == "4MK4T8 881310406v"
    assert result.fields["Remarks"] == "4MK4T8 881310406v"
    assert any(line.text == "NationsTrustBank" for line in result.lines)


@pytest.mark.parametrize("prefix", ["NationsTrust", "NationsTrustB", "NationsTrustBa", "NationsTrustBank"])
def test_ntb_truncated_watermark_prefix_keeps_description(prefix):
    from repayment_slip_ocr.extractor import _scrub_ntb_watermark_glue

    assert _scrub_ntb_watermark_glue(prefix + "4MK4T8 881310406v") == "4MK4T8 881310406v"
    assert _scrub_ntb_watermark_glue(prefix + "PU8QAW 881310406v") == "PU8QAW 881310406v"
    assert _scrub_ntb_watermark_glue(prefix) == ""


@pytest.mark.parametrize(("raw", "expected"), [
    ("02'12/2026 07:38:29", "2026-12-02T07:38:29"),
    ("01/12/2026: 11/44AM", "2026-12-01T11:44:00"),
    ("01/12/2026 - 8.01AM", "2026-12-01T08:01:00"),
    ("04-12-20260128PM", "2026-12-04T13:28:00"),
])
def test_date_time_ocr_separator_variants(raw, expected):
    from repayment_slip_ocr.extractor import _parse_datetime
    assert _parse_datetime(raw) == expected


def test_sampath_zero_total_recovers_only_from_consistent_denomination_table():
    lines = [
        _lr("Sampath Bank PLC", 300, 20, 600, 50),
        _lr("DATE", 20, 100, 100, 130), _lr("03-12-2026", 140, 100, 280, 130),
        _lr("ATM ID", 400, 100, 500, 130), _lr("A0007341", 600, 100, 740, 130),
        _lr("TIME", 20, 140, 100, 170), _lr("2:30 PM", 140, 140, 280, 170),
        _lr("TRX ID", 400, 140, 500, 170), _lr("810240", 600, 140, 740, 170),
        _lr("TRANSACTION", 20, 200, 200, 230), _lr("CARDLESS CASH DEPOSIT", 250, 200, 700, 230),
        _lr("ACCOUNT NUMBER", 20, 260, 220, 290), _lr("000911004008", 250, 260, 470, 290),
        _lr("DENOM", 20, 320, 120, 350), _lr("QTY", 320, 320, 400, 350),
        _lr("AMOUNT", 600, 320, 700, 350), _lr("1000", 20, 360, 120, 390),
        _lr("0001", 320, 360, 400, 390), _lr("1000", 600, 360, 700, 390),
        _lr("REMARK", 20, 440, 120, 470), _lr("O", 250, 440, 270, 470, 0.99),
        _lr("P3S6XV", 250, 440, 380, 470, 0.9),
        _lr("TOTAL", 20, 500, 120, 530), _lr("LKR 0.00", 250, 500, 400, 530),
        _lr("STATUS", 20, 540, 120, 570), _lr("SUCCESS", 250, 540, 400, 570),
        _lr("REFNO", 20, 580, 120, 610), _lr("A000734120261203143058-03", 250, 580, 700, 610),
    ]
    result = extract(lines)
    assert result.fields["DATE"] == "03-12-2026"
    assert result.fields["TIME"] == "2:30 PM"
    assert result.fields["Date & Time"] == "2026-12-03 14:30:00"
    assert result.fields["ATM ID"] == "A0007341"
    assert result.fields["ACCOUNT NUMBER"] == "000911004008"
    assert result.fields["REMARK"] == "P3S6XV"
    assert result.fields["REFNO"] == "A000734120261203143058-03"
    assert result.amount == 1000
    assert result.fields["TOTAL"] == "1,000.00"
    without_evidence = extract([line for line in lines if line.text != "0001"])
    assert without_evidence.amount is None
    assert "TOTAL" not in without_evidence.fields


def test_sampath_sideways_rotation_needs_vertical_atm_and_body_anchors():
    import cv2
    from repayment_slip_ocr.main import _sideways_sampath_rotation
    lines = [_lr("DATE", 100, 50, 120, 160), _lr("TIME", 130, 50, 150, 160),
             _lr("ATM ID", 150, 200, 170, 320), _lr("CARDLESS CASH DEPOSIT", 650, 50, 680, 400)]
    assert _sideways_sampath_rotation(lines, 1000) == cv2.ROTATE_90_CLOCKWISE
    assert _sideways_sampath_rotation(lines[:2] + lines[3:], 1000) is None


def test_hnb_sinhala_card_recovers_split_beneficiary_without_english_labels():
    lines = [_lr("HNB", 180, 20, 300, 50), _lr("LKR 5,500.00", 150, 100, 350, 140),
             _lr("JAYASEKARA W A T C", 100, 220, 400, 250),
             _lr("Lak Artha Pvt Ltd -", 100, 300, 380, 330),
             _lr("1001096962", 160, 335, 330, 365),
             _lr("Commercial Bank PLC", 100, 410, 400, 440)]
    result = extract(lines)
    assert result.bank == "hnb"
    assert result.amount == 5500
    assert result.payer.name == "JAYASEKARA W A T C"
    assert result.payee.name == "Lak Artha (Pvt) Ltd"
    assert result.payee.account == "1001096962"
    assert result.payee.bank == "Commercial Bank PLC"


def test_combank_reference_multiline_and_unbranded_notification():
    lines = [_lr("Transfer Successful!", 100, 40, 500, 70), _lr("LKR 5,000.00", 150, 90, 450, 120),
             _lr("To", 200, 150, 250, 180), _lr("Loan", 180, 200, 300, 230),
             _lr("1001096962", 180, 240, 350, 270), _lr("Commercial Bank PLC", 100, 300, 400, 330),
             _lr("Receiver Reference -E3VGP9", 100, 360, 400, 390),
             _lr("197785100960", 120, 395, 360, 425),
             _lr("Transaction reference", 100, 450, 400, 480),
             _lr("-1734458/163407846", 100, 485, 400, 515),
             _lr("Date/Time -01/12/2026 : 11/44AM", 100, 540, 500, 570),
             _lr("Beneficiary Notified", 120, 600, 400, 630),
             _lr("Make Another Payment", 100, 700, 500, 730)]
    result = extract(lines)
    assert result.bank == "commercial_bank"
    assert result.fields["Receiver Reference"] == "E3VGP9 197785100960"
    assert result.references.receiver_ref == "E3VGP9 197785100960"
    assert result.fields["Date/Time"] == "2026-12-01 11:44:00"


def test_boc_smartpay_column_fields_and_transaction_datetime():
    lines = [_lr("BOC SmartPay", 20, 10, 220, 35),
             _lr("Invoice Number:", 20, 100, 170, 120), _lr("3705903787704290", 20, 125, 190, 145),
             _lr("Transaction Date:", 360, 180, 520, 200), _lr("04-12-2026", 360, 205, 480, 225),
             _lr("Transaction Time:", 360, 250, 520, 270), _lr("01:19 PM", 360, 275, 480, 295),
             _lr("Receiver Account & Bank", 20, 330, 210, 350),
             _lr("1001096962", 20, 355, 160, 375), _lr("Commercial Bank", 20, 380, 180, 400),
             _lr("Service Charge:", 360, 420, 510, 440), _lr("LKR 25.00", 360, 445, 480, 465),
             _lr("Receiver Name:", 20, 450, 150, 470), _lr("Lak Artha pvt ltd", 20, 475, 180, 495),
             _lr("Description:", 20, 530, 150, 550), _lr("8S46ZA", 20, 555, 120, 575)]
    result = extract(lines)
    assert result.fields["Receiver Name"] == "Lak Artha pvt ltd"
    assert result.fields["Receiver Account & Bank"] == "1001096962 Commercial Bank"
    assert result.fields["Date & Time"] == "2026-12-04 13:19:00"
    assert result.fields["Payment Reference"] == "3705903787704290"
    assert result.fields["Transaction Reference"] == "3705903787704290"


def test_vishwa_source_account_does_not_pick_amount_and_normalizes_decimal():
    lines = [_lr("VISHWA", 20, 20, 140, 50), _lr("Source Account Number", 20, 100, 250, 130),
             _lr("*: ********0607", 350, 100, 600, 130), _lr("Amount", 20, 150, 150, 180),
             _lr("LKR 5,000.000", 350, 150, 600, 180)]
    result = extract(lines)
    assert result.fields["Source Account Number"] == "********0607"
    assert result.fields["Amount"] == "LKR 5,000.00"
    without_account = extract([line for line in lines if "0607" not in line.text])
    assert "Source Account Number" not in without_account.fields
    truncated = extract([line for line in lines if "0607" not in line.text]
                        + [_lr("*117", 350, 100, 600, 130)])
    assert "Source Account Number" not in truncated.fields


def test_ndb_pay_from_payer_name_below_masked_account():
    lines = [_lr("NDB bank", 30, 20, 160, 50), _lr("Pay To", 30, 100, 150, 130),
             _lr("Lak Artha", 400, 100, 550, 130), _lr("000911004008", 400, 140, 550, 170),
             _lr("Pay From", 30, 210, 150, 240), _lr("**** **** 8889", 400, 210, 550, 240),
             _lr("KULATHUNGA R W K S R", 330, 245, 550, 275),
             _lr("Service Charge", 30, 290, 180, 320), _lr("Receipt ID", 30, 350, 180, 380),
             _lr("627089", 400, 350, 550, 380)]
    result = extract(lines)
    assert result.fields["Payer Name"] == "KULATHUNGA R W K S R"
    assert result.payer.name == "KULATHUNGA R W K S R"


def test_receiver_reference_ignores_duplicate_ocr_lines_and_preserves_continuation():
    lines = [_lr("Transfer Successful!", 100, 40, 500, 70), _lr("To", 200, 150, 250, 180),
             _lr("Lak Artha", 180, 200, 300, 230), _lr("1001096962", 180, 240, 350, 270),
             _lr("Commercial Bank PLC", 100, 300, 400, 330),
             _lr("Receiver reference -0774539447", 100, 360, 480, 390),
             _lr("Receiver Reference-0774539447", 101, 368, 481, 398),
             _lr("0774539447", 280, 366, 480, 396),
             _lr("Transaction reference -116739/163799470", 100, 450, 500, 480),
             _lr("Beneficiary Notified", 120, 600, 400, 630)]
    result = extract(lines)
    assert result.bank == "commercial_bank"
    assert result.fields["Receiver Reference"] == "0774539447"
    assert result.references.receiver_ref == "0774539447"
    assert "Receiver reference" not in result.fields["Receiver reference"]

    standalone = [line for line in lines if "Receiver " not in line.text and line.text != "0774539447"]
    standalone += [_lr("Receiver Reference", 100, 360, 280, 390),
                   _lr("Receiver Reference 0777240951/921552092v", 100, 366, 480, 396),
                   _lr("-0777240951/921552092v", 100, 400, 480, 430)]
    assert extract(standalone).fields["Receiver Reference"] == "0777240951/921552092v"
    only_inline_variant = [line for line in standalone if line.text != "-0777240951/921552092v"]
    assert extract(only_inline_variant).fields["Receiver Reference"] == "0777240951/921552092v"


def test_combank_success_screen_classifies_bank_without_notification_text():
    lines = [_lr("Transfer Successful!", 100, 40, 500, 70), _lr("To", 200, 150, 250, 180),
             _lr("Lak Artha", 180, 200, 300, 230), _lr("1001096962", 180, 240, 350, 270),
             _lr("Commercial Bank PLC", 100, 300, 400, 330),
             _lr("Receiver Reference -198636202743", 100, 360, 450, 390),
             _lr("Transaction reference -116739/163799470", 100, 450, 500, 480)]
    assert extract(lines).bank == "commercial_bank"
    assert extract(lines + [_lr("HNB", 200, 10, 300, 30)]).bank != "commercial_bank"


def test_sampath_refno_accepts_tilt_but_not_unrelated_values():
    lines = [_lr("Sampath Bank PLC", 100, 20, 400, 50),
             _lr("CARDLESS CASH DEPOSIT", 100, 100, 450, 130),
             _lr("ATM ID", 100, 160, 200, 190), _lr("A0015581", 300, 160, 470, 190),
             _lr("REFN0", 100, 500, 200, 530),
             _lr("A001558120261203111845-03", 650, 550, 1050, 580)]
    result = extract(lines)
    assert result.fields["REFNO"] == "A001558120261203111845-03"
    far = [line for line in lines if not line.text.startswith("A001558120")]
    far.append(_lr("A001558120261203111845-03", 650, 800, 1050, 830))
    assert "REFNO" not in extract(far).fields


def test_sampath_clipped_refno_label_uses_complete_atm_reference():
    lines = [_lr("Sampath Bank PLC", 100, 20, 400, 50),
             _lr("CARDLESS CASH DEPOSIT", 100, 100, 450, 130),
             _lr("ATM ID", 100, 160, 200, 190), _lr("A0015581", 300, 160, 470, 190),
             _lr("STATUS", 0, 500, 150, 530), _lr("SUCCESS", 300, 500, 450, 530),
             _lr("A001558120261203111845-03", 300, 560, 900, 590, 0.98)]
    assert extract(lines).fields["REFNO"] == "A001558120261203111845-03"
    mismatch = [line for line in lines if line.text != "A0015581"]
    mismatch.append(_lr("A0011111", 300, 160, 470, 190))
    assert "REFNO" not in extract(mismatch).fields
    ambiguous = lines + [_lr("A001558120261203111846-03", 300, 560, 900, 590, 0.97)]
    assert "REFNO" not in extract(ambiguous).fields


@pytest.mark.parametrize("total", ["LKR 9,400.00", "9.400.00", "LKR 9, 400.00"])
def test_sampath_total_uses_amount_row_instead_of_status(total):
    lines = [_lr("Sampath Bank PLC", 100, 20, 400, 50),
             _lr("CARDLESS CASH DEPOSIT", 100, 100, 450, 130),
             _lr("TOTAL", 100, 500, 220, 550),
             _lr(total, 400, 482, 700, 532, 0.90),
             _lr("SUCCESS", 400, 520, 650, 570, 0.999),
             _lr("STATUS", 100, 555, 240, 605)]
    result = extract(lines)
    assert result.fields["TOTAL"] == "9,400.00"
    assert result.amount == 9400.0
    assert result.fields["STATUS"] == "SUCCESS"
    missing = extract([line for line in lines if line.text != total])
    assert "TOTAL" not in missing.fields
    assert missing.amount is None


def test_ndb_payer_name_recovers_even_if_mask_ocr_is_missing():
    lines = [_lr("NDB bank", 30, 20, 160, 50), _lr("Pay To", 30, 100, 150, 130),
             _lr("Lak Artha", 400, 100, 550, 130), _lr("000911004008", 400, 140, 550, 170),
             _lr("Pay From", 30, 210, 150, 240),
             _lr("KULATHUNGA R W K S R", 330, 255, 550, 285),
             _lr("Service Charge", 30, 310, 180, 340), _lr("Receipt ID", 30, 350, 180, 380)]
    result = extract(lines)
    assert result.fields["Payer Name"] == "KULATHUNGA R W K S R"
    assert result.payer.account is None


@pytest.mark.parametrize("account", ["********2040", "********4117"])
def test_vishwa_source_account_recovers_shifted_masked_value(account):
    lines = [_lr("VISHWA", 20, 20, 140, 50),
             _lr("Source Account Number", 20, 100, 250, 130),
             _lr(": " + account, 350, 121, 600, 151),
             _lr("Amount", 20, 170, 150, 200), _lr("LKR 2,000.00", 350, 170, 600, 200)]
    result = extract(lines)
    assert result.fields["Source Account Number"] == account
    assert result.payer.account == account


def test_sideways_sampath_rotation_detects_later_preprocessing_variant(monkeypatch):
    import cv2
    import numpy as np
    from repayment_slip_ocr import main

    class FakeEngine:
        calls = 0
        def recognize(self, image):
            self.calls += 1
            if self.calls == 1:
                return [_lr("Sampath Bank PLC", 100, 10, 120, 180),
                        _lr("ATM ID", 120, 200, 140, 320)]
            if self.calls == 2:
                return [_lr("REFNO", 700, 50, 720, 170)]
            return []

    image = np.zeros((500, 1000, 3), dtype=np.uint8)
    monkeypatch.setattr(main, "_engine", FakeEngine())
    monkeypatch.setattr(main, "load_image", lambda buf: image)
    monkeypatch.setattr(main, "build_variants", lambda img, **kwargs: [
        {"name": "color", "img": img}, {"name": "enhanced", "img": img}])
    rotations = []
    real_rotate = cv2.rotate
    monkeypatch.setattr(main.cv2, "rotate", lambda img, mode: (rotations.append(mode), real_rotate(img, mode))[1])
    monkeypatch.setattr(main, "_extract_timed", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("done")))
    with pytest.raises(RuntimeError, match="done"):
        main._recognize_impl(b"image")
    assert rotations == [cv2.ROTATE_90_CLOCKWISE]


def test_frimi_reader_covers_logo_but_not_receipt_fields():
    from repayment_slip_ocr.extractor import _is_frimi_transaction_summary

    lines = [
        _lr("Receipt-5 PDF", 490, 667, 710, 714),
        _lr("By Nations Trust Bank", 499, 789, 701, 817),
        _lr("Transaction summary", 436, 842, 762, 884),
        _lr("Amount", 542, 903, 661, 942),
        _lr("LKR 5,000.00", 467, 953, 727, 992),
        _lr("From account", 67, 1081, 254, 1117),
        _lr("XXXXXXXX0504", 912, 1086, 1128, 1117),
        _lr("To", 75, 1189, 107, 1217),
        _lr("000911004008", 938, 1189, 1131, 1220),
        _lr("To account name", 67, 1289, 297, 1325),
        _lr("Lak Artha PVT Itd", 888, 1289, 1134, 1325),
        _lr("Bank name", 68, 1386, 223, 1431),
        _lr("Sampath Bank PLC", 862, 1392, 1131, 1428),
        _lr("Service charge", 64, 1489, 269, 1534),
        _lr("LKR 25.00", 989, 1497, 1131, 1528),
        _lr("Date", 66, 1591, 146, 1637),
        _lr("01 Dec 2026", 961, 1600, 1131, 1631),
        _lr("Time", 69, 1703, 141, 1736),
        _lr("04:22", 1053, 1703, 1134, 1739),
        _lr("Reference", 68, 1797, 211, 1843),
        _lr("2633504121975502", 871, 1803, 1131, 1842),
        _lr("Status", 66, 1906, 159, 1945),
        _lr("Success", 1005, 1902, 1134, 1948),
        _lr("Description", 67, 2005, 228, 2051),
        _lr("FH6PP6 prabhath", 880, 2011, 1122, 2047),
        _lr("G AI Assistant", 793, 2167, 1105, 2225),
        _lr("Edit PDF", 63, 2542, 182, 2581),
    ]
    assert _is_frimi_transaction_summary(lines)
    result = extract(lines)
    assert result.fields["To"] == "000911004008"
    assert result.fields["Bank name"] == "Sampath Bank PLC"
    assert result.fields["Reference"] == "2633504121975502"
    assert result.fields["Description"] == "FH6PP6 prabhath"
    assert result.fields["Remarks"] == "FH6PP6 prabhath"
    glued = [line for line in lines if line.text != "FH6PP6 prabhath"]
    glued.append(_lr("FH6PP6 prabhath G AI Assistant", 880, 2011, 1122, 2047))
    assert extract(glued).fields["Description"] == "FH6PP6 prabhath"
    assert not _is_frimi_transaction_summary([line for line in lines if line.text == "Transaction summary"])


def test_nations_date_uses_valid_footer_when_fee_overlaps_date_row():
    lines = [
        _lr("Nations", 500, 100, 750, 140),
        _lr("TrustBank", 500, 145, 750, 185),
        _lr("Transaction summary", 400, 200, 800, 240),
        _lr("From account", 60, 300, 280, 340),
        _lr("XXXXXXXX9246", 890, 300, 1140, 340),
        _lr("To account", 60, 360, 280, 400),
        _lr("1001096962", 950, 360, 1140, 400),
        _lr("Service charge", 60, 420, 310, 460),
        # The fee box overlaps the Date label, so the old row picker selects it.
        _lr("LKR 25.00", 980, 420, 1140, 490),
        _lr("Date", 60, 470, 160, 510),
        _lr("Time", 60, 530, 160, 570),
        _lr("10:36", 1050, 530, 1140, 570),
        _lr("Reference number", 60, 590, 380, 630),
        _lr("2633710121232299", 850, 590, 1140, 630),
        _lr("Status", 60, 650, 170, 690),
        _lr("Description", 60, 710, 260, 750),
        _lr("03-Dec-2026 10:36 AM", 450, 900, 850, 940),
    ]
    result = extract(lines)
    assert result.fields["Date"] == "03-Dec-2026"
    assert result.fields["Time"] == "10:36"
    assert result.fields["Date & Time"] == "2026-12-03 10:36:00"

    # Prefer the valid Date row even if a stale footer has a different date.
    direct_date = lines[:-1] + [
        _lr("03-Dec-2026", 940, 485, 1140, 525, 0.7),
        _lr("02-Dec-2026 10:36 AM", 450, 900, 850, 940),
    ]
    direct_result = extract(direct_date)
    assert direct_result.fields["Date"] == "03-Dec-2026"
    assert direct_result.fields["Date & Time"] == "2026-12-03 10:36:00"

    # An unparseable date must not be reported when no valid footer is present.
    without_footer = extract(lines[:-1])
    assert "Date" not in without_footer.fields
    assert "Date & Time" not in without_footer.fields

    # An impossible footer date must not be accepted either.
    invalid_footer = lines[:-1] + [_lr("31-Feb-2026 10:36 AM", 450, 900, 850, 940)]
    assert "Date" not in extract(invalid_footer).fields


def test_flash_receipt_parses_redundant_pm_and_account():
    from repayment_slip_ocr.extractor import _parse_datetime

    lines = [
        _lr("flash", 480, 60, 720, 130),
        _lr("You just sent money to 1001096962", 200, 400, 1000, 445),
        _lr("LKR 5,000.00", 350, 500, 850, 550),
        _lr("Reference Number:", 80, 670, 460, 710),
        _lr("WT33848753", 820, 670, 1100, 710),
        _lr("Date:", 80, 795, 200, 835),
        _lr("25/11/2026 13:38 PM", 720, 795, 1100, 835),
        _lr("Bank Charges:", 80, 920, 380, 960),
        _lr("LKR 0.00", 920, 920, 1100, 960),
        _lr("Status:", 80, 1045, 240, 1085),
        _lr("Successful", 920, 1045, 1100, 1085),
        _lr("Type:", 80, 1170, 220, 1210),
        _lr("Account Transfer", 800, 1170, 1100, 1210),
        _lr("Description:", 80, 1295, 330, 1335),
        _lr("PQ25UC 936592490V", 750, 1295, 1100, 1335),
    ]
    result = extract(lines)
    assert result.bank == "flash"
    assert result.fields["Amount"] == "5,000.00"
    assert result.fields["Account Number"] == "1001096962"
    assert result.fields["Date & Time"] == "2026-11-25 13:38:00"
    assert result.fields["Bank Charges"] == "LKR 0.00"
    assert result.fields["Reference Number"] == "WT33848753"
    assert result.fields["Description"] == "PQ25UC 936592490V"
    assert _parse_datetime("25/11/2026 13:38 AM") is None

def test_dfcc_receipt_parses_english_month_and_section_values():
    from repayment_slip_ocr.extractor import _is_dfcc_transfer_receipt, _parse_datetime

    lines = [
        _lr("Fund Transter Receipt", 300, 130, 950, 200),
        _lr("LKR1,000.00", 400, 340, 850, 410),
        _lr("Aug12,202604:38PM", 400, 530, 850, 590),
        _lr("From", 550, 810, 680, 870),
        _lr("Amanulla Mohamed Rikas", 250, 910, 990, 980),
        _lr("**8297", 550, 1010, 750, 1080),
        _lr("To", 550, 1160, 680, 1220),
        _lr("Lak Attha Service", 350, 1260, 900, 1320),
        _lr("1001096962", 450, 1360, 800, 1420),
        _lr("COMMERCIAL BANK", 350, 1450, 900, 1510),
        _lr("Txn Ref: 3452341233313", 150, 1720, 800, 1790),
        _lr("Receiver Ref: G7QXAG", 300, 1810, 900, 1880),
        _lr("DFCC BANK", 430, 2150, 800, 2210),
        _lr("This is an auto generated receipt", 270, 2270, 980, 2330),
    ]
    result = extract(lines)
    assert result.bank == "dfcc"
    assert result.fields["Date & Time"] == "2026-08-12 16:38:00"
    assert result.fields["Sender's Name"] == "Amanulla Mohamed Rikas"
    assert result.fields["Sender's Account"] == "**8297"
    assert result.fields["Beneficiary Account Number"] == "1001096962"
    assert result.fields["Beneficiary Bank"] == "COMMERCIAL BANK"
    assert result.fields["Payment Reference"] == "3452341233313"
    assert _parse_datetime("Aug 12, 2026 04:38 PM") == "2026-08-12T16:38:00"
    assert _parse_datetime("Aug 12, 2026 04:38 AM") == "2026-08-12T04:38:00"
    # A DFCC beneficiary bank appearing before the references is not a DFCC footer.
    without_footer = [line for line in lines if line.text != "DFCC BANK"]
    assert not _is_dfcc_transfer_receipt(without_footer + [_lr("DFCC BANK", 350, 1450, 800, 1510)])


def test_dfcc_transfer_with_obscured_title_and_multiline_sender():
    from repayment_slip_ocr.extractor import _is_dfcc_transfer_receipt

    lines = [
        # A PDF viewer notification covers the receipt's title.
        _lr("This is a scanned PDF. Perform OCR to make the document searchable", 20, 250, 1030, 450),
        _lr("LKR 5,400.00", 310, 540, 780, 600),
        _lr("Dec 04, 2026 03:10 PM", 345, 710, 760, 755),
        _lr("From", 490, 950, 590, 990),
        _lr("Udaha Kapurallage Chamindu.", 170, 1030, 910, 1080),
        _lr("Ravees Bandara", 340, 1100, 740, 1145),
        _lr("********5804", 405, 1190, 675, 1235),
        _lr("To", 510, 1320, 570, 1360),
        _lr("Lak Artha Pvt Ltd", 325, 1400, 755, 1450),
        _lr("1001096962", 415, 1490, 660, 1535),
        _lr("COMMERCIAL BANK", 340, 1575, 740, 1620),
        _lr("Txn Ref: SYMF202612041510538643142", 145, 1800, 935, 1850),
        _lr("Receiver Ref: raveesh bandara", 250, 1885, 850, 1930),
        _lr("DFCC BANK", 430, 2170, 800, 2220),
    ]
    assert _is_dfcc_transfer_receipt(lines)
    result = extract(lines)
    assert result.bank == "dfcc"
    assert result.fields["Amount"] == "LKR 5,400.00"
    assert result.fields["Date & Time"] == "2026-12-04 15:10:00"
    assert result.fields["Sender's Name"] == "Udaha Kapurallage Chamindu Ravees Bandara"
    assert result.fields["Sender's Account"] == "********5804"
    assert result.fields["Beneficiary Name"] == "Lak Artha Pvt Ltd"
    assert result.fields["Beneficiary Account Number"] == "1001096962"
    assert result.fields["Beneficiary Bank"] == "COMMERCIAL BANK"
    assert result.fields["Txn Ref"] == "SYMF202612041510538643142"
    assert result.fields["Receiver Ref"] == "raveesh bandara"
    assert result.fields["Transaction Reference"] == "SYMF202612041510538643142"

    # The viewer also crops the logo, which OCR can read as "FCC B^NK".
    cropped_footer = [line for line in lines if line.text != "DFCC BANK"] + [
        _lr("FCC B^NK", 430, 2170, 800, 2220)
    ]
    assert _is_dfcc_transfer_receipt(cropped_footer)
    assert extract(cropped_footer).fields["Amount"] == "LKR 5,400.00"
    assert not _is_dfcc_transfer_receipt([
        line for line in cropped_footer if not line.text.startswith("Receiver Ref")
    ])

    # A receipt paying into DFCC does not establish that DFCC issued it.
    beneficiary_dfcc = [
        line for line in lines if line.text not in {"DFCC BANK", "COMMERCIAL BANK"}
    ] + [_lr("DFCC BANK", 340, 1575, 740, 1620)]
    assert not _is_dfcc_transfer_receipt(beneficiary_dfcc)


def test_combank_digital_receipt_keeps_masked_account_and_empty_rows():
    from repayment_slip_ocr.main import _add_cdm_explicit_nulls, _is_cdm_result

    lines = [
        _lr("COMMERCIAL BANK", 800, 60, 1050, 110),
        _lr("Digital Receipt - ATM/CRM", 350, 230, 850, 280),
        _lr("Date", 120, 340, 220, 380),
        _lr("2026-11-17", 550, 340, 720, 380),
        _lr("Time", 120, 400, 220, 440),
        _lr("13:11", 550, 400, 650, 440),
        _lr("Location", 120, 460, 250, 490),
        _lr("COLOMBO7 CRM1 BR", 550, 460, 860, 490),
        _lr("Trace", 120, 520, 220, 550),
        _lr("5109", 550, 520, 630, 550),
        _lr("Reference Number", 120, 570, 390, 605),
        _lr("32968412606", 550, 570, 730, 605),
        _lr("Transaction", 120, 630, 300, 665),
        _lr("CARDLESS DEPOSIT", 550, 630, 860, 665),
        _lr("Account Number", 115, 686, 358, 724),
        _lr("1 ******962", 553, 686, 691, 725),
        _lr("Customer Name", 120, 745, 350, 780),
        _lr("Narration", 120, 805, 270, 840),
        _lr("Transaction Status", 120, 865, 370, 900),
        _lr("Successful", 550, 865, 690, 900),
        _lr("Deposit Amount", 120, 925, 350, 960),
        _lr("LKR 5,000.00", 550, 925, 730, 960),
        _lr("Value (LKR)", 120, 1050, 320, 1080),
        _lr("1,000.00", 550, 1050, 670, 1080),
        _lr("Notes", 120, 1115, 220, 1145),
        _lr("5", 550, 1115, 580, 1145),
        _lr("Amount (LKR)", 120, 1180, 340, 1215),
        _lr("5,000.00", 550, 1180, 670, 1215),
    ]
    result = extract(lines)
    assert not _is_cdm_result(result)
    assert result.fields["ACCOUNT NUMBER"] == "1******962"
    assert result.fields["REFERENCE NUMBER"] == "32968412606"
    assert result.fields["BRANCH"] == "COLOMBO7 CRM1 BR"
    assert result.fields["Date & Time"] == "2026-11-17 13:11:00"
    assert result.fields["DEPOSIT AMOUNT"] == "5,000.00"
    assert result.fields["VALUE"] == "1,000.00"
    assert result.fields["NOTES"] == "5"
    out = dict(result.fields)
    _add_cdm_explicit_nulls(out, result, lines)
    assert out["CUSTOMER NAME"] is None
    assert out["NARRATION"] is None

def test_dialog_pay_submitted_receipt_preserves_bank_and_masked_account():
    lines = [
        _lr("Transaction Submitted", 550, 310, 950, 360),
        _lr("Total Amount", 100, 400, 310, 450),
        _lr("Rs.2,200.00", 1200, 400, 1400, 450),
        _lr("Transfer Amount", 100, 510, 320, 560),
        _lr("Rs.2,200.00", 1200, 510, 1400, 560),
        _lr("Payment Method", 100, 585, 330, 630),
        _lr("DF Savings 00** **** **88", 1030, 585, 1400, 630),
        _lr("Bank", 100, 660, 180, 700),
        _lr("SampathBank PLC", 1130, 660, 1400, 700),
        _lr("Account Number", 100, 730, 330, 770),
        _lr("********4008", 1200, 730, 1400, 770),
        _lr("Account Holder's Name", 100, 800, 430, 840),
        _lr("Wd", 1360, 800, 1400, 840),
        _lr("Date and Time", 100, 870, 300, 910),
        _lr("14/11/202608:36AM", 1090, 870, 1400, 910),
        _lr("Transaction ID", 100, 940, 310, 980),
        _lr("17946255839426457", 1080, 940, 1400, 980),
        _lr("Empower your finances with Dialog Pay", 350, 1040, 1100, 1080),
    ]
    result = extract(lines)
    assert result.bank == "dialog_pay"
    assert result.amount == 2200
    assert result.fields["Bank"] == "Sampath Bank PLC"
    assert result.fields["Account Number"] == "********4008"
    assert result.fields["Transaction Status"] == "Submitted"
    assert result.fields["Date & Time"] == "2026-11-14 08:36:00"
    assert result.fields["Transaction Reference"] == "17946255839426457"
    assert result.status is None

def test_seylan_cash_deposit_uses_total_and_masked_account():
    lines = [
        _lr("SEYLAN", 450, 410, 750, 455),
        _lr("CASH DEPOSIT", 450, 630, 700, 675),
        _lr("DATE/TIME", 230, 735, 375, 775),
        _lr("16.11.2026", 480, 730, 620, 770),
        _lr("15:19", 680, 725, 760, 765),
        _lr("SEQ#", 230, 780, 300, 810),
        _lr("290428", 475, 775, 560, 805),
        _lr("ATM", 230, 815, 300, 845),
        _lr("CRMHTN1B", 475, 810, 590, 840),
        _lr("REF#", 230, 850, 300, 880),
        _lr("RO000001666280", 475, 845, 660, 875),
        _lr("ACCOUNT DETAILS", 450, 890, 720, 930),
        _lr("ACC NO", 230, 1000, 350, 1040),
        _lr("***08001", 560, 990, 710, 1030),
        _lr("NAME", 230, 1040, 320, 1080),
        _lr("LAK ARTHA SERVI", 480, 1025, 710, 1065),
        _lr("AMOUNT DENOMINATIONS", 410, 1090, 790, 1130),
        _lr("5.000.00", 350, 1190, 475, 1220),
        _lr("TOTAL DEPOSIT", 230, 1255, 500, 1295),
        _lr("Rs.", 510, 1250, 550, 1280),
        _lr("5.000.00", 605, 1240, 720, 1270),
        _lr("TRANSACTION SUCCESSFUL", 420, 1340, 800, 1380),
    ]
    result = extract(lines)
    assert result.bank == "seylan_bank"
    assert result.fields["Date & Time"] == "2026-11-16 15:19:00"
    assert result.fields["TOTAL DEPOSIT"] == "5,000.00"
    assert result.fields["ACC NO"] == "***08001"
    assert result.fields["REF#"] == "RO000001666280"
    assert result.fields["TRANSACTION STATUS"] == "SUCCESSFUL"
    without_total = [line for line in lines if line.text != "TOTAL DEPOSIT"]
    assert extract(without_total).fields.get("TOTAL DEPOSIT") is None

def test_paymaster_transfer_receipt_retains_time_and_payment_details():
    lines = [
        _lr("PayMaster", 120, 45, 270, 80),
        _lr("Money Transfer", 60, 145, 300, 185),
        _lr("Amount Transfer", 60, 235, 230, 270),
        _lr("Rs.6600.00", 60, 280, 325, 320),
        _lr("Account No", 90, 370, 190, 400),
        _lr("1001096962", 90, 405, 260, 435),
        _lr("LAK ARTHA PVT", 90, 440, 275, 470),
        _lr("Commercial Bank", 90, 475, 280, 505),
        _lr("Receipt", 75, 580, 170, 610),
        _lr("#1794890689312", 940, 580, 1130, 610),
        _lr("Date", 75, 640, 150, 670),
        _lr("2026-11-17 10:14", 955, 640, 1140, 670),
        _lr("Reference No", 75, 695, 240, 725),
        _lr("37039428", 1050, 695, 1140, 725),
        _lr("@From", 75, 750, 150, 780),
        _lr("**3058", 1050, 750, 1140, 780),
        _lr("Relerence note", 75, 825, 260, 855),
        _lr("926724401v", 1030, 825, 1140, 855),
        _lr("TransferAmount", 75, 895, 225, 925),
        _lr("6600.00", 1040, 895, 1140, 925),
        _lr("ServiceFee", 75, 940, 190, 970),
        _lr("45.00", 1070, 940, 1140, 970),
        _lr("Total Paid", 75, 1020, 200, 1050),
        _lr("Rs.6645.00", 970, 1020, 1140, 1050),
    ]
    result = extract(lines)
    assert result.bank == "pay_master"
    assert result.amount == 6600.0
    assert result.fee == 45.0
    assert result.total_debit == 6645.0
    assert result.fields["Date & Time"] == "2026-11-17 10:14:00"
    assert result.fields["Beneficiary Account Number"] == "1001096962"
    assert result.fields["Beneficiary Name"] == "LAK ARTHA PVT"
    assert result.fields["Beneficiary Bank"] == "Commercial Bank"
    assert result.fields["Receipt"] == "#1794890689312"
    assert result.fields["Reference note"] == "926724401v"
    assert result.fields["From"] == "**3058"

def test_ndb_receipt_extracts_transfer_fields_from_two_column_layout():
    lines = [
        _lr("NDB bank", 60, 520, 290, 580),
        _lr("National Development Bank PLC", 70, 590, 460, 650),
        _lr("Amount", 540, 790, 650, 835),
        _lr("LKR 6,000.00", 425, 855, 770, 920),
        _lr("Pay To", 100, 1000, 200, 1040),
        _lr("Lak Artha Pvt Ltd", 880, 1000, 1120, 1040),
        _lr("1001096962", 970, 1050, 1120, 1090),
        _lr("Bank Name", 100, 1140, 260, 1180),
        _lr("Commercial Bank", 880, 1140, 1120, 1180),
        _lr("Pay From", 100, 1220, 230, 1270),
        _lr("**** **** 6966", 950, 1220, 1120, 1270),
        _lr("U H P UDAWATTA", 880, 1280, 1120, 1320),
        _lr("Service Charge", 100, 1360, 300, 1400),
        _lr("LKR.00", 1020, 1360, 1120, 1400),
        _lr("Date & Time", 100, 1450, 270, 1500),
        _lr("2026-11-16 09:05:22", 850, 1450, 1120, 1500),
        _lr("Receipt ID", 100, 1540, 250, 1590),
        _lr("324937", 1020, 1540, 1120, 1590),
        _lr("Beneficiary Remarks", 100, 1630, 380, 1680),
        _lr("5939PD", 1020, 1630, 1120, 1680),
        _lr("Transaction Status", 100, 1720, 350, 1770),
        _lr("Success", 1010, 1720, 1120, 1770),
    ]
    result = extract(lines)
    assert result.bank == "ndb"
    assert result.fields["Amount"] == "6,000.00"
    assert result.fields["Date & Time"] == "2026-11-16 09:05:22"
    assert result.fields["Beneficiary Account Number"] == "1001096962"
    assert result.fields["Beneficiary Name"] == "Lak Artha Pvt Ltd"
    assert result.fields["Payer Name"] == "U H P UDAWATTA"
    assert result.fields["Bank Name"] == "Commercial Bank"
    assert result.fields["Receipt ID"] == "324937"
    assert result.fields["Beneficiary Remarks"] == "5939PD"

def test_sampath_cash_deposit_fields_and_date_time():
    lines = [
        _lr("Sampath Bank PLC", 600, 1250, 1150, 1330),
        _lr("DATE", 170, 1500, 350, 1560),
        _lr("15-11-2026", 450, 1490, 820, 1550),
        _lr("TIME", 170, 1580, 350, 1640),
        _lr("9:30 PM", 560, 1570, 830, 1630),
        _lr("ATM ID", 980, 1480, 1200, 1540),
        _lr("A0013021", 1400, 1460, 1710, 1520),
        _lr("TRX ID", 980, 1560, 1200, 1620),
        _lr("292131", 1470, 1540, 1720, 1600),
        _lr("TRANSACTION", 170, 1710, 640, 1770),
        _lr("CARDLESS CASH DEPOSIT", 850, 1700, 1700, 1760),
        _lr("CUSTOMER NAME", 170, 1860, 700, 1920),
        _lr("LAK ARTHA SERVICES (P)", 860, 1850, 1690, 1910),
        _lr("ACCOUNT NUMBER", 170, 1950, 760, 2010),
        _lr("000911004008", 860, 1940, 1330, 2000),
        _lr("REMARK", 170, 2610, 470, 2670),
        _lr("MAHENDRAN", 590, 2600, 900, 2660),
        _lr("TOTAL", 170, 2760, 430, 2820),
        _lr("LKR 1,500.00", 590, 2750, 1040, 2810),
        _lr("STATUS", 170, 2830, 440, 2890),
        _lr("SUCCESS", 590, 2820, 850, 2880),
    ]
    result = extract(lines)
    assert result.bank == "sampath_bank"
    assert result.fields["ACCOUNT NUMBER"] == "000911004008"
    assert result.fields["TOTAL"] == "1,500.00"
    assert result.fields["Date & Time"] == "2026-11-15 21:30:00"
    assert result.fields["REMARK"] == "MAHENDRAN"
    assert result.fields["TRX ID"] == "292131"


def test_sampath_cardless_deposit_with_joined_id_and_missing_separators():
    lines = [
        _lr("Sampath Bank PLC", 797, 1411, 1403, 1521),
        _lr("DATE", 322, 1592, 484, 1668),
        _lr("02/12/2026", 575, 1580, 957, 1656),
        _lr("TIME", 322, 1664, 480, 1736),
        _lr("15:1856", 579, 1648, 890, 1728, 0.963),
        _lr("15:18:56", 575, 1652, 890, 1728, 0.897),
        _lr("ATM ID A0005381", 1170, 1539, 1764, 1637),
        _lr("TRX ID816503", 1174, 1615, 1700, 1709),
        _lr("TRANSACTION", 325, 1796, 743, 1876),
        _lr("CARDLESS DEPOSIT", 1178, 1759, 1780, 1849),
        _lr("CUSTOMER NAME", 321, 1935, 815, 2021),
        _lr("LAK ARTHA SERVICES P", 1174, 1895, 1974, 1997, 0.93),
        _lr("LAK ARTHA SERVICES (P", 1174, 1895, 1974, 1997, 0.927),
        _lr("LAR ARIHA SERVICLS P", 1182, 1891, 1971, 1997, 0.66),
        _lr("VT) LTD", 317, 2015, 600, 2097),
        _lr("ACCOUNT NUMBER", 313, 2075, 863, 2177),
        _lr("000911004008", 1186, 2047, 1653, 2145),
        _lr("AMOUNT", 1345, 2195, 1585, 2285),
        _lr("3.000.00", 1345, 2267, 1673, 2365),
        _lr("TOTAL", 330, 2696, 520, 2772),
        _lr("LKR 3.00000", 702, 2667, 1184, 2765),
        _lr("STATUS", 321, 2768, 564, 2848),
        _lr("SUCCESS", 718, 2755, 993, 2837),
        _lr("REFNO", 322, 2848, 536, 2932),
        _lr("A000538120261202151829-01", 710, 2811, 1704, 2921),
    ]
    result = extract(lines)
    assert result.success is True
    assert result.bank == "sampath_bank"
    assert result.fields["TRX ID"] == "816503"
    assert result.fields["CUSTOMER NAME"] == "LAK ARTHA SERVICES (PVT) LTD"
    assert result.fields["TOTAL"] == "3,000.00"
    assert result.fields["Date & Time"] == "2026-12-02 15:18:56"
    assert result.fields["REFNO"] == "A000538120261202151829-01"

    from repayment_slip_ocr.extractor import _sampath_recover_corroborated_total
    assert _sampath_recover_corroborated_total(lines, "LKR 3.00000") == 3000
    assert _sampath_recover_corroborated_total(
        [line for line in lines if line.text != "3.000.00"], "LKR 3.00000"
    ) is None
    uncertain = extract([line for line in lines if line.text != "3.000.00"])
    assert "TOTAL" not in uncertain.fields


def test_sampath_cash_deposit_picks_supported_identifier_candidates():
    lines = [
        _lr("Sampath Bank PLC", 600, 300, 1150, 350),
        _lr("CARDLESS CASH DEPOSIT", 850, 800, 1700, 860),
        _lr("ATM ID", 1059, 583, 1301, 662),
        _lr("A0010051", 1488, 597, 1790, 677, 0.98),
        _lr("TRX ID", 1062, 656, 1299, 733),
        _lr("720247", 1569, 673, 1797, 748, 0.997),
        _lr("720241", 1570, 670, 1800, 750, 0.932),
        _lr("REFNO", 205, 2033, 412, 2099),
        _lr("A001005120261202134202-03", 610, 2037, 1577, 2097, 0.994),
        _lr("8001005120261202134202-03", 610, 2035, 1577, 2097, 0.985),
    ]
    result = extract(lines)
    assert result.fields["ATM ID"] == "A0010051"
    assert result.fields["TRX ID"] == "720247"
    assert result.references.transaction_id == "720247"
    assert result.fields["REFNO"] == "A001005120261202134202-03"


def test_sampath_ambiguous_identifiers_are_not_guessed():
    lines = [
        _lr("Sampath Bank PLC", 100, 10, 300, 30),
        _lr("CARDLESS CASH DEPOSIT", 100, 50, 400, 70),
        _lr("TRX ID", 100, 100, 200, 130),
        _lr("720247", 300, 100, 400, 130, 0.99),
        _lr("720241", 300, 100, 400, 130, 0.98),
        _lr("REFNO", 100, 200, 200, 230),
        _lr("X001005120261202134202-03", 300, 200, 600, 230, 0.99),
        _lr("Y001005120261202134202-03", 300, 200, 600, 230, 0.98),
    ]
    result = extract(lines)
    assert "TRX ID" not in result.fields
    assert "REFNO" not in result.fields
    assert result.references.transaction_id is None


def test_sampath_partially_obscured_receipt_keeps_readable_fields():
    from repayment_slip_ocr.extractor import _is_sampath_cash_deposit

    lines = [
        _lr("Sampath Bank PLC", 600, 400, 1100, 460),
        _lr("DATE", 180, 540, 350, 600),
        _lr("30/11/2026", 450, 540, 820, 600),
        _lr("TIME", 180, 620, 350, 680),
        _lr("18:16:41", 450, 620, 800, 680),
        _lr("ATM ID", 980, 540, 1200, 600),
        _lr("TRX ID", 980, 620, 1200, 680),
        _lr("777?30", 1400, 620, 1650, 680),
        _lr("TRANSACTION", 180, 740, 640, 800),
        _lr("CARDLESS DEI OSIT", 850, 740, 1550, 800),
        _lr("CUSTOMER NAME", 180, 870, 700, 930),
        _lr("ACCOUNT NUMBER", 180, 990, 760, 1050),
        _lr("0009110040?", 850, 990, 1330, 1050),
        _lr("CURRENCY", 180, 1130, 500, 1190),
        _lr("DENOM", 580, 1130, 850, 1190),
        _lr("COUNT", 900, 1130, 1100, 1190),
        _lr("AMOUNT", 1200, 1130, 1500, 1190),
        _lr("REMARK", 180, 1520, 470, 1580),
        _lr("HARSHA", 590, 1520, 900, 1580),
        _lr("TOTAL", 180, 1670, 430, 1730),
        _lr("LKR 7,500.00", 590, 1670, 1040, 1730),
        _lr("STATUS", 180, 1750, 440, 1810),
        _lr("SUCCESS", 590, 1750, 850, 1810),
        _lr("REFNO", 180, 1830, 440, 1890),
        _lr("A002131120261130181620-?", 590, 1830, 1490, 1890),
    ]
    result = extract(lines)
    assert result.success
    assert result.bank == "sampath_bank"
    assert result.fields["Date & Time"] == "2026-11-30 18:16:41"
    assert result.fields["TOTAL"] == "7,500.00"
    assert result.fields["REMARK"] == "HARSHA"
    assert result.fields["STATUS"] == "SUCCESS"
    for field in ("ACCOUNT NUMBER", "TRX ID", "REFNO"):
        assert field not in result.fields

    # OCR can omit the damaged characters instead of returning a question mark.
    damaged_readings = [line for line in lines if line.text not in {
        "ATM ID", "777?30", "0009110040?", "A002131120261130181620-?"
    }] + [
        _lr("ATM ID AOC1311", 980, 540, 1650, 600),
        _lr("77730", 1400, 620, 1650, 680),
        _lr("00091100400", 850, 990, 1330, 1050),
        _lr("A002131120261130181620-C", 590, 1830, 1490, 1890),
        _lr(": LAK ARTHA S. RVICES (P)", 850, 870, 1500, 930),
    ]
    damaged_result = extract(damaged_readings)
    assert damaged_result.fields["TOTAL"] == "7,500.00"
    for field in ("ATM ID", "ACCOUNT NUMBER", "TRX ID", "REFNO"):
        assert field not in damaged_result.fields
    assert "CUSTOMER NAME" not in damaged_result.fields

    # Similar machine receipts must not be classified as Sampath by layout alone.
    without_bank = [line for line in lines if line.text != "Sampath Bank PLC"]
    assert not _is_sampath_cash_deposit(without_bank)


def test_cdm_invalid_calendar_date_is_not_returned_or_combined():
    from repayment_slip_ocr.extractor import _synthesize_cdm_datetime_fields

    for invalid in ("00/12/26", "39/12/26", "31/02/26"):
        fields = {"DATE": invalid, "TIME": "17:50", "Date & Time": f"{invalid} 17:50:00"}
        result = _synthesize_cdm_datetime_fields(fields)
        assert "DATE" not in result
        assert "Date & Time" not in result
        assert "Transaction Date/Time" not in result
        assert result["TIME"] == "17:50"


def test_cdm_merged_note_count_uses_printed_row_amount():
    from repayment_slip_ocr.extractor import _breakdown_from_columns

    lines = [
        _lr("NOTES", 274, 1456, 387, 1495),
        _lr("VALUE", 369, 1452, 512, 1507),
        _lr("AMOUNT", 781, 1474, 901, 1523),
        _lr("2LKR", 346, 1522, 490, 1572),
        _lr("500.00", 511, 1531, 626, 1572),
        _lr("5,000.00", 511, 1531, 626, 1572, 0.7),
        _lr("1.000.00", 753, 1532, 904, 1593),
        _lr("DEPOSIT AMOUNT", 262, 1605, 512, 1650),
    ]
    rows = _breakdown_from_columns(lines, 1000)
    assert len(rows) == 1
    assert (rows[0].quantity, rows[0].denomination, rows[0].amount) == (2, 500.0, 1000.0)


def test_cdm_rejects_mobile_label_noise_as_narration():
    from repayment_slip_ocr.extractor import _cdm_narration_is_mobile_label_noise

    lines = [
        _lr("NARRATION", 284, 1197, 439, 1254, 0.99),
        _lr("MOBILE NO.", 276, 1297, 433, 1342, 0.88),
        _lr("tCILe 4)", 276, 1297, 434, 1345, 0.54),
        _lr("ISHARA", 490, 1200, 620, 1250, 0.98),
    ]
    assert _cdm_narration_is_mobile_label_noise("tCILe 4)", lines)
    assert not _cdm_narration_is_mobile_label_noise("ISHARA", lines)


def test_cdm_trace_digits_do_not_override_time():
    lines = [
        _lr("COMMERCIAL BANK OF CEYLON PLC", 340, 870, 1250, 930),
        _lr("DATE", 280, 1190, 400, 1255),
        _lr("11/11/26", 280, 1260, 535, 1320),
        _lr("TIME", 650, 1180, 786, 1248),
        _lr("12:12", 659, 1248, 818, 1308, 0.98),
        _lr("TRACE", 304, 1373, 466, 1435),
        _lr("1600", 663, 1364, 794, 1424, 0.999),
        _lr("CARDLESS DEPOSIT", 726, 1533, 1268, 1575),
    ]

    result = extract(lines)

    assert result.fields["TRACE"] == "1600"
    assert result.fields["TIME"] == "12:12"
    assert result.fields["Transaction Date/Time"] == "2026-11-11 12:12:00"
    assert "TIME" not in extract([ln for ln in lines if ln.text != "12:12"]).fields


def test_cdm_tilted_trace_row_does_not_take_time_digits():
    def line(text, confidence, box):
        return OcrLine(text=text, confidence=confidence, box=box)

    lines = [
        _lr("COMMERCIAL BANK", 300, 100, 1600, 180),
        _lr("CARDLESS DEPOSIT", 850, 1200, 1650, 1280),
        _lr("DATE", 300, 719, 494, 817),
        _lr("02/12/26", 287, 789, 658, 915),
        _lr("TIME", 808, 774, 986, 874),
        line("2047", 0.946, [[815, 854], [1026, 874], [1019, 950], [808, 930]]),
        line("TRACE", 0.996, [[288, 917], [523, 942], [514, 1031], [279, 1006]]),
        line("6058", 0.914, [[809, 977], [1002, 1003], [989, 1091], [797, 1065]]),
    ]
    result = extract(lines)
    assert result.fields["TRACE"] == "6058"
    assert result.fields["TIME"] == "20:47"
    assert result.fields["Date & Time"] == "2026-12-02 20:47:00"


def test_cdm_mutwal_recovered_total_replaces_partial_row_amount():
    # Real OCR geometry: deposit/AMOUNT headers are absent; the original total
    # lost its leading digit. A tight recognition-only crop restores 5.500.00.
    rows = [
        ("CARDLESS DEPOSIT", 861, 1616, 1699, 1712),
        ("NOTES", 144, 2970, 428, 3062),
        ("VALUE", 592, 2952, 849, 3041),
        ("1", 404, 3163, 460, 3241),
        ("5", 391, 3250, 460, 3350),
        ("LKR500.00", 491, 3120, 1257, 3244),
        ("LKR1.000.00", 491, 3218, 1257, 3342),
        ("500.00", 1233, 3168, 2030, 3292),
        ("5.000.00", 1233, 3266, 2030, 3390),
        ("LKR", 1050, 3406, 1217, 3510),
        (".500.00", 782, 3476, 2031, 3614),
    ]
    lines = [_lr(*row) for row in rows]
    assert extract(lines).amount is None  # do not report a denomination as total
    result = extract(lines + [_lr("5.500.00", 1388, 3433, 2140, 3640)])
    assert result.amount == 5500.0
    assert result.total_debit == 5500.0
    assert result.fields["DEPOSIT AMOUNT"] == "5,500.00"


def _line(text: str, y: float, conf: float = 0.9, h: float = 40.0) -> OcrLine:
    box = [
        [100, y - h / 2],
        [100 + len(text) * 18, y - h / 2],
        [100 + len(text) * 18, y + h / 2],
        [100, y + h / 2],
    ]
    return OcrLine(text=text, confidence=conf, box=box)


def _make(rows):
    """rows: list of (text, y)"""
    return [_line(t, y) for t, y in rows]


def test_peoples_bank_confirmation():
    rows = [
        ("Transaction confirmation", 40),
        ("Receipt", 80),
        ("Your payment has been successfully completed", 120),
        ("Pay from", 200),
        ("Bank People's Bank", 240),
        ("Account No 138200******20", 280),
        ("Account Currency LKR", 320),
        ("Name MMDA MALLAWA", 360),
        ("Pay to", 420),
        ("Name Lak Artha (Pvt) Ltd", 460),
        ("Bank Name Commercial Bank PLC", 500),
        ("Account No 1001096962", 540),
        ("Amount (LKR) 6,900.00", 600),
        ("Fee Amount (LKR) 25.00", 640),
        ("Total debit amount (LKR) 6,925.00", 680),
        ("Date & Time 2026/10/08 08:08:32", 720),
    ]
    r = extract(_make(rows))

    assert r.doc_type == "payment_confirmation"
    assert r.status == "success"
    assert r.payer.name == "MMDA MALLAWA"
    assert r.payer.account == "138200******20"
    assert r.payer.bank == "People's Bank"
    assert r.payee.name == "Lak Artha (Pvt) Ltd"
    assert r.payee.account == "1001096962"
    assert r.payee.bank == "Commercial Bank PLC"
    assert r.amount == 6900.0
    assert r.fee == 25.0
    assert r.total_debit == 6925.0
    assert r.datetime == "2026-10-08T08:08:32"
    assert r.warnings == []
    assert r.success is True


def test_boc_sender_beneficiary_accounts():
    rows = [
        ("Fund Transfer Receipt", 40),
        ("Transaction Amount LKR 5,000.00", 80),
        ("Transaction Date & Time 08-10-2026 11:28 AM", 120),
        ("Transaction ID FX10812413500000", 160),
        ("Charges & Fee LKR 25.00", 200),
        ("Remarks 0757576687", 240),
        ("Account Number **3936", 300),
        ("Sender's Name MR A S P D M GUNASINGHA", 340),
        ("Sender's Bank Bank of Ceylon", 380),
        ("Account Number 1001096962", 440),
        ("Beneficiary Name Lak Artha service", 480),
        ("Beneficiary Bank Commercial Bank", 520),
    ]
    r = extract(_make(rows))

    assert r.doc_type == "fund_transfer_receipt"
    assert r.amount == 5000.0
    assert r.fee == 25.0
    assert r.datetime == "2026-10-08T11:28:00"
    assert r.payer.name == "MR A S P D M GUNASINGHA"
    assert r.payer.account == "**3936"
    assert r.payee.name == "Lak Artha (Pvt) Ltd"  # 归一化
    assert r.payee.account == "1001096962"
    assert r.references.transaction_id == "FX10812413500000"
    assert r.references.remarks == "0757576687"


def test_pan_asia_fund_transfer_receipt():
    rows = [
        ("Fund Transfer Receipt", 40),
        ("LKR 37,800.00", 80),
        ("08 Oct 2026 10:43 am", 120),
        ("Pay From", 200),
        ("Account Name H M D S DISSANAYAKA", 240),
        ("Account Number 2023****1513", 280),
        ("Bank Pan Asia Bank", 320),
        ("Pay To", 400),
        ("Account Name Lak Artha pvt ltd", 440),
        ("Account Number 1001096962", 480),
        ("Bank Commercial Bank Of Ceylon PLC", 520),
        ("Txn Ref 20260000000795909", 600),
        ("Retrieval Ref 628110632417", 640),
        ("My Ref NIC 871420076V", 680),
        ("Receiver Ref DIMUTHU", 720),
    ]
    r = extract(_make(rows))

    assert r.doc_type == "fund_transfer_receipt"
    assert r.amount == 37800.0
    assert r.datetime == "2026-10-08T10:43:00"
    assert r.payer.name == "H M D S DISSANAYAKA"
    assert r.payer.account == "2023****1513"
    assert r.payee.name == "Lak Artha (Pvt) Ltd"
    assert r.payee.account == "1001096962"
    assert r.references.txn_ref == "20260000000795909"
    assert r.references.retrieval_ref == "628110632417"
    assert r.references.my_ref == "NIC 871420076V"
    assert r.references.receiver_ref == "DIMUTHU"


def test_commercial_bank_e_receipt():
    rows = [
        ("Transfer within ComBank", 40),
        ("e-Receipt", 80),
        ("Bank Reference Number O600069434117", 120),
        ("Sender's Account Number 81******36", 160),
        ("Sender's Name MRS ABDUL CARDER FATHIMA SIMAYA", 200),
        ("Transfer Amount 5,000.00", 240),
        ("Transfer Currency LKR", 280),
        ("Beneficiary Name LAK ARTHA SERVICES (PVT) LTD", 320),
        ("Beneficiary Account Currency LKR", 360),
        ("Beneficiary Account Number 1001096962", 400),
        ("Beneficiary's Account Narration yhbbn", 440),
        ("Transaction Date/Time 08/10/2026 11:44 AM", 480),
        ("Status Completed", 520),
        ("e-Receipt Reference 855D-1263-8AE1-F237", 560),
    ]
    r = extract(_make(rows))

    assert r.doc_type == "e_receipt"
    assert r.status == "success"
    assert r.amount == 5000.0
    assert r.datetime == "2026-10-08T11:44:00"
    assert r.payer.name == "MRS ABDUL CARDER FATHIMA SIMAYA"
    assert r.payer.account == "81******36"
    assert r.payee.name == "Lak Artha (Pvt) Ltd"
    assert r.payee.account == "1001096962"
    assert r.references.bank_reference_number == "O600069434117"
    assert r.references.e_receipt_reference == "855D-1263-8AE1-F237"
    assert r.references.remarks == "yhbbn"


def test_atm_cardless_deposit():
    rows = [
        ("COMMERCIAL BANK OF CEYLON PLC", 40),
        ("KOHUWALA-CRM2 BR", 80),
        ("DATE 07/10/26", 120),
        ("TIME 18:12", 160),
        ("TERMINAL ID RKOHUWA2HT", 200),
        ("TRACE 5932", 240),
        ("TRANSACTION CARDLESS DEPOSIT", 280),
        ("ACCOUNT NUMBER 1001096962", 320),
        ("CUSTOMER NAME LAK ARTHA SERVICES", 360),
        ("100 1 100.00", 420),
        ("500 1 500.00", 460),
        ("1000 1 1000.00", 500),
        ("5000 4 20000.00", 540),
        ("DEPOSIT AMOUNT LKR 21,600.00", 600),
        ("TRANSACTION STATUS SUCCESSFUL", 640),
    ]
    r = extract(_make(rows))

    assert r.doc_type == "cash_deposit_slip"
    assert r.status == "success"
    assert r.amount == 21600.0
    assert r.datetime == "2026-10-07T18:12:00"
    assert r.payee.name == "Lak Artha (Pvt) Ltd"
    assert r.payee.account == "1001096962"
    assert r.payer.name is None  # 现金存款无付款方
    assert len(r.deposit_breakdown) == 4
    assert sum(d.amount for d in r.deposit_breakdown) == 21600.0
    # 纸币明细加总 == 存款总额，无警告
    assert not any("加总" in w for w in r.warnings)


def test_cdm_field_labels():
    """CDM 无卡存款凭条：单行 Label : Value 字段应完整提取，空值字段不误取下一标签。"""
    rows = [
        ("COMMERCIAL BANK", 40),
        ("COMMERCIAL BANK OF CEYLON PLC", 80),
        ("BANDARAG-CRM2 BR", 120),
        ("DATE TIME TERMINAL ID", 160),
        ("09/10/26 08:14 RBANDAR2HT", 200),
        ("TRACE 5107", 240),
        ("TRANSACTION : CARDLESS DEPOSIT", 280),
        ("ACCOUNT NUMBER: 1001096962", 320),
        ("CUSTOMER NAME :LAK ARTHA SERVICES", 360),
        ("NARRATION:", 400),
        ("MOBILE NO. :", 440),
        ("SOURCE OF FUNDS:UNKNOWN", 480),
        ("NOTES VALUE AMOUNT", 520),
        ("1 LKR 100.00 100.00", 560),
        ("1 LKR 1,000.00 1,000.00", 600),
        ("1 LKR 5,000.00 5,000.00", 640),
        ("DEPOSIT AMOUNT: LKR 6,100.00", 680),
        ("TRANSACTION STATUS : SUCCESSFUL", 720),
        ("THANK YOU FOR BANKING WITH US", 760),
    ]
    r = extract(_make(rows))

    assert r.doc_type == "cash_deposit_slip"
    assert r.fields["TRANSACTION"] == "CARDLESS DEPOSIT"
    assert r.fields["ACCOUNT NUMBER"] == "1001096962"
    assert r.fields["CUSTOMER NAME"] == "LAK ARTHA SERVICES"
    assert r.fields["SOURCE OF FUNDS"] == "UNKNOWN"
    assert r.fields["DEPOSIT AMOUNT"] == "LKR 6,100.00"
    assert r.fields["TRANSACTION STATUS"] == "SUCCESSFUL"
    assert r.fields["TRACE"] == "5107"
    # 空值字段不应误取下一标签
    assert "NARRATION" not in r.fields
    assert "MOBILE NO." not in r.fields


def test_cdm_skewed_receipt_retains_full_rows_and_empty_narration():
    """A receipt tilted across the image must use the same row geometry throughout."""
    def skewed(text, x, y, width, height=48, conf=0.98):
        slope = 0.18
        return OcrLine(text=text, confidence=conf, box=[
            [x, y + slope * x],
            [x + width, y + slope * (x + width)],
            [x + width, y + slope * (x + width) + height],
            [x, y + slope * x + height],
        ])

    lines = [
        skewed("COMMERCIAL BANK OF CEYLON PLC", 850, 1000, 800),
        skewed("NATTANDI-CRM2 BR", 1000, 1080, 450),
        skewed("DATE", 750, 1210, 100),
        skewed("TIME", 1050, 1210, 100),
        skewed("TERMINAL ID", 1340, 1210, 240),
        skewed("04/12/26", 750, 1265, 200),
        skewed("13:56", 1050, 1265, 120),
        skewed("RNATTAN2HT", 1340, 1265, 240),
        skewed("TRACE", 720, 1360, 140),
        skewed("8302", 1050, 1360, 100),
        skewed("TRANSACTION : CARDLESS DEPOSIT", 700, 1480, 800),
        skewed("ACCOUNT NUMBER: 1001096962", 694, 1616, 660),
        skewed("CUSTOMER NAME :LAK ARTHA SERVICES", 677, 1719, 831),
        skewed("NARRATION:", 650, 1840, 280),
        skewed("MOBILE NO. :", 620, 1960, 260),
        skewed("SOURCE OF FUNDS:UNKNOWN", 600, 2060, 600),
        skewed("NOTES", 560, 2180, 130),
        skewed("VALUE", 800, 2180, 140),
        skewed("AMOUNT", 1350, 2180, 160),
        skewed("3", 670, 2290, 35),
        skewed("LKR 1,000.00", 780, 2290, 330),
        skewed("3,000.00", 1280, 2290, 200),
        skewed("DEPOSIT AMOUNT:", 520, 2400, 390),
        skewed("LKR", 1000, 2400, 90),
        skewed("3.000.00", 1260, 2400, 220),
        skewed("TRANSACTION STATUS : SUCCESSFUL", 580, 2510, 850),
    ]

    result = extract(lines)
    assert result.bank == "commercial_bank"
    assert result.fields["DATE"].startswith("2026-12-04")
    assert result.fields["TIME"] == "13:56"
    assert result.fields["TRACE"] == "8302"
    assert result.fields["ACCOUNT NUMBER"] == "1001096962"
    assert result.fields["CUSTOMER NAME"] == "LAK ARTHA SERVICES"
    assert result.amount == 3000.0
    assert result.fields["DEPOSIT AMOUNT"].replace("LKR", "").strip() == "3,000.00"
    assert result.fields["TRANSACTION STATUS"] == "SUCCESSFUL"
    assert not result.fields.get("NARRATION")
    assert not result.fields.get("Remarks")

    joined_count = [line for line in lines if line.text not in {"3", "LKR 1,000.00"}] + [
        skewed("3LKR1.000.00", 670, 2290, 440)
    ]
    joined_result = extract(joined_count)
    assert joined_result.fields.get("NOTES") in (None, "3")
    assert joined_result.fields["DEPOSIT AMOUNT"].replace("LKR", "").strip() == "3,000.00"

    # Public OCR coordinates must still refer to the unmodified source image.
    with_lines = extract(lines, include_lines=True)
    original = next(line for line in lines if line.text.startswith("ACCOUNT NUMBER:"))
    returned = next(line for line in with_lines.lines if line.text == original.text)
    assert returned.box == original.box


def test_cdm_real_ocr_field_labels():
    """CDM 凭条真实 OCR：ACC0UNT(0→O)、DEPOSIT AMOUNT 拆分 LKR+金额、面额表 AMOUNT 干扰。"""
    lines = [
        _lr("TRACE", 209, 467, 323, 519),
        _lr("5107", 455, 483, 540, 527),
        _lr("TRANSACTION", 214, 593, 442, 634),
        _lr(": CARDLESS DEPOSIT", 496, 602, 832, 635),
        _lr("ACC0UNT NUMBER: 1001096962", 218, 677, 721, 710),
        _lr("CUSTOMER NAME :LAK ARTHA SERVICES", 216, 753, 854, 788),
        _lr("NARRATION:", 212, 861, 420, 912),
        _lr("MOBILE NO. :", 212, 974, 443, 1033),
        _lr("SOURCE OF FUNDS:UNKNOWN", 214, 1036, 673, 1109),
        _lr("NOTES", 206, 1177, 329, 1235),
        _lr("VALUE", 394, 1159, 508, 1213),
        _lr("AMOUNT", 821, 1146, 943, 1190),
        _lr("DEPOSIT AMOUNT:", 217, 1390, 520, 1465),
        _lr("LKR", 589, 1374, 664, 1422),
        _lr("6,100.00", 784, 1371, 948, 1415),
    ]
    r = extract(lines)

    assert r.doc_type == "cash_deposit_slip"
    assert r.fields["ACCOUNT NUMBER"] == "1001096962"
    assert r.fields["DEPOSIT AMOUNT"] == "LKR 6,100.00"
    assert r.fields["TRANSACTION"] == "CARDLESS DEPOSIT"
    assert r.fields["CUSTOMER NAME"] == "LAK ARTHA SERVICES"
    assert r.fields["SOURCE OF FUNDS"] == "UNKNOWN"
    assert r.fields["TRACE"] == "5107"
    # 空值字段不误取面额表表头 / 下一标签
    assert "MOBILE NO." not in r.fields
    assert "NARRATION" not in r.fields


def test_cdm_deposit_amount_with_space_after_comma():
    """CDM 无卡存款凭条：OCR 把 '5,000.00' 读成 '5, 000.00'（逗号后有空格）。"""
    rows = [
        ("COMMERCIAL BANK OF CEYLON PLC", 40),
        ("KATUKURU-CRM1 BR", 80),
        ("DATE 18/08/26", 120),
        ("TIME 16:14", 160),
        ("TERMINAL ID RKATUKU1HT", 200),
        ("TRACE 8495", 240),
        ("TRANSACTION CARDLESS DEPOSIT", 280),
        ("ACCOUNT NUMBER 1001096962", 320),
        ("CUSTOMER NAME LAK ARTHA SERVICES", 360),
        ("NOTES VALUE AMOUNT", 400),
        ("1 LKR 5, 000.00 5, 000.00", 440),
        ("DEPOSIT AMOUNT LKR 5, 000.00", 500),
        ("TRANSACTION STATUS SUCCESSFUL", 540),
    ]
    r = extract(_make(rows))
    assert r.bank == "commercial_bank"
    assert r.doc_type == "cash_deposit_slip"
    assert r.amount == 5000.0
    assert r.total_debit == 5000.0
    assert r.payee.name == "Lak Artha (Pvt) Ltd"
    assert r.payee.account == "1001096962"
    assert r.datetime == "2026-08-18T16:14:00"
    # 明细加总 == 总额，无警告
    assert not any("加总" in w for w in r.warnings)


def test_cdm_deposit_amount_comma_read_as_dot():
    """CDM 无卡存款凭条：OCR 把千分位逗号读成点（'5.000.00'）。"""
    rows = [
        ("COMMERCIAL BANK OF CEYLON PLC", 40),
        ("KATUKURU-CRM1 BR", 80),
        ("DATE 18/08/26", 120),
        ("TIME 16:14", 160),
        ("TRANSACTION CARDLESS DEPOSIT", 280),
        ("ACCOUNT NUMBER 1001096962", 320),
        ("CUSTOMER NAME LAK ARTHA SERVICES", 360),
        ("DEPOSIT AMOUNT LKR 5.000.00", 500),
        ("TRANSACTION STATUS SUCCESSFUL", 540),
    ]
    r = extract(_make(rows))
    assert r.amount == 5000.0
    assert r.total_debit == 5000.0


def test_cdm_date_with_moderate_skew_is_kept_in_header():
    def raw(text, box, confidence=0.99):
        return OcrLine(text=text, confidence=confidence, box=box)

    lines = [
        _lr("COMMERCIAL BANK", 250, 1100, 1000, 1160),
        raw("DATE", [[103, 1417], [233, 1440], [221, 1503], [91, 1480]]),
        raw("04/12/26", [[101, 1481], [339, 1514], [330, 1576], [92, 1544]], 0.996),
        raw("TIME", [[446, 1464], [567, 1479], [558, 1546], [437, 1531]]),
        raw("10:32", [[438, 1528], [587, 1539], [582, 1601], [434, 1590]]),
        raw("TRACE", [[91, 1584], [251, 1611], [238, 1679], [79, 1651]]),
        raw("267", [[459, 1631], [558, 1644], [549, 1711], [450, 1698]]),
        raw("TRANSACTION", [[79, 1747], [403, 1790], [394, 1853], [71, 1810]]),
        raw(":CARDLESS DEPOSIT", [[477, 1799], [979, 1835], [975, 1893], [472, 1857]]),
        raw("ACCOUNT NUMBER:1001096962", [[65, 1857], [816, 1927], [809, 1998], [58, 1927]]),
        raw("CUSTOMER NAME :LAK ARTHA SERVICES", [[55, 1978], [997, 2056], [992, 2114], [50, 2036]]),
        _lr("NARRATION:ISHARA", 40, 2150, 500, 2200),
        _lr("DEPOSIT AMOUNT LKR 17,400.00", 30, 2800, 1050, 2860),
        _lr("TRANSACTION STATUS SUCCESSFUL", 50, 2910, 950, 2970),
    ]
    result = extract(lines)
    assert result.fields["DATE"] == "2026-12-04 00:00:00"
    assert result.fields["TIME"] == "10:32"
    assert result.fields["Date & Time"] == "2026-12-04 10:32:00"
    assert result.fields["Transaction Date/Time"] == "2026-12-04 10:32:00"
    assert result.fields["ACCOUNT NUMBER"] == "1001096962"
    assert result.fields["CUSTOMER NAME"] == "LAK ARTHA SERVICES"
    assert result.fields["DEPOSIT AMOUNT"].replace("LKR", "").strip() == "17,400.00"

    # A similarly tilted date outside the header is not evidence of DATE.
    other_date = raw("04/12/26", [[1200, 2500], [1438, 2533], [1429, 2595], [1191, 2562]])
    without_date = extract([line for line in lines if line.text != "04/12/26"] + [other_date])
    assert not without_date.fields.get("DATE")
    assert not without_date.fields.get("Date & Time")
    without_label = extract([line for line in lines if line.text not in {"DATE", "04/12/26"}] + [other_date])
    assert not without_label.fields.get("DATE")
    assert not without_label.fields.get("Date & Time")
    invalid_date = raw("00/12/26", [[101, 1481], [339, 1514], [330, 1576], [92, 1544]])
    invalid_result = extract([line for line in lines if line.text != "04/12/26"] + [invalid_date])
    assert not invalid_result.fields.get("DATE")
    assert not invalid_result.fields.get("Date & Time")
    assert not invalid_result.fields.get("Transaction Date/Time")


def test_cdm_datetime_split_lines():
    """CDM 凭条：OCR 把 DATE/TIME 标签和值拆成独立行，时间仍应被提取。"""
    rows = [
        ("COMMERCIAL BANK OF CEYLON PLC", 40),
        ("NARAHENP-CRM1 BR", 80),
        ("DATE", 120),
        ("25/09/26", 125),
        ("TIME", 120),
        ("16:22", 125),
        ("TERMINAL ID", 120),
        ("RNARAHN1HT", 125),
        ("TRANSACTION CARDLESS DEPOSIT", 280),
        ("ACCOUNT NUMBER 1001096962", 320),
        ("CUSTOMER NAME LAK ARTHA SERVICES", 360),
        ("DEPOSIT AMOUNT LKR 5,000.00", 500),
        ("TRANSACTION STATUS SUCCESSFUL", 540),
    ]
    r = extract(_make(rows))
    assert r.datetime == "2026-09-25T16:22:00"
    assert r.amount == 5000.0
    assert r.payee.name == "Lak Artha (Pvt) Ltd"


def test_cdm_date_time_terminal_header_fields():
    """CDM 凭条：DATE/TIME/TERMINAL ID 为并排表头、值在各自下方，应分别提取。"""
    lines = [
        _lr("DATE", 416, 493, 521, 541),
        _lr("30/10/26", 421, 546, 612, 586),
        _lr("TIME", 702, 497, 806, 546),
        _lr("09:28", 702, 546, 828, 592),
        _lr("TERMINAL ID", 962, 499, 1221, 555),
        _lr("RAKKARA1HT", 962, 545, 1199, 602),
        _lr("TRACE", 416, 632, 543, 681),
        _lr("1480", 702, 632, 806, 683),
        _lr("TRANSACTION", 421, 774, 684, 812),
        _lr(": CARDLESS DEPOSIT", 743, 774, 1173, 817),
        _lr("ACCOUNT NUMBER: 1001096962", 414, 859, 1035, 908),
        _lr("CUSTOMER NAME :LAK ARTHA SERVICES", 414, 954, 1199, 999),
        _lr("SOURCE OF FUNDS:UNKNOWN", 408, 1331, 965, 1369),
        _lr("DEPOSIT AMOUNT:", 394, 1809, 762, 1843),
        _lr("LKR", 856, 1797, 944, 1846),
        _lr("7,900.00", 1100, 1793, 1298, 1835),
        _lr("TRANSACTION STATUS : SUCCESSFUL", 473, 1900, 1220, 1926),
    ]
    r = extract(lines)

    assert r.doc_type == "cash_deposit_slip"
    assert r.terminal_id == "RAKKARA1HT"
    assert r.trace_no == "1480"
    assert r.datetime == "2026-10-30T09:28:00"
    assert r.fields["TERMINAL ID"] == "RAKKARA1HT"
    assert r.fields["TIME"] == "09:28"
    assert r.fields["DATE"] == "2026-10-30 00:00:00"


def test_cdm_header_right_column_should_not_steal_terminal():
    """真实 WELLAWAY CDM：DATE/TIME 值略偏下且 TERMINAL 值 y 更靠近标签行，
    不能把 RWELAWA2HT 抢给 DATE/TIME。"""
    lines = [
        _lr("COMMERCIAL BANK OF CEYLON PLC", 400, 1100, 1200, 1160),
        _lr("WELLAWAY-CRM2 BR", 677, 1305, 1085, 1378),
        _lr("DATE", 442, 1486, 550, 1533),
        _lr("TIME", 729, 1462, 847, 1523),
        _lr("TERMINAL ID", 1005, 1437, 1300, 1511),
        _lr("03/11/26", 434, 1518, 649, 1593),
        _lr("10:49", 731, 1512, 868, 1572),
        _lr("RWELAWA2HT", 1005, 1495, 1273, 1558),
        _lr("TRACE", 441, 1617, 582, 1688),
        _lr("762", 763, 1615, 847, 1669),
        _lr("TRANSACTION", 452, 1764, 726, 1826),
        _lr(": CARDLESS DEPOSIT", 789, 1747, 1253, 1809),
        _lr("ACCOUNT NUMBER: 1001096962", 452, 1849, 1104, 1925),
        _lr("CUSTOMER NAME :LAK ARTHA SERVICES", 455, 1951, 1286, 2020),
        _lr("SOURCE OF FUNDS:UNKNOWN", 456, 2373, 1040, 2424),
        _lr("DEPOSIT AMOUNT", 459, 2744, 830, 2791),
        _lr("LKR", 942, 2737, 1033, 2791),
        _lr("4,000.00", 1212, 2734, 1431, 2781),
        _lr("TRANSACTION STATUS : SUCCESSFUL", 536, 2825, 1344, 2894),
    ]
    r = extract(lines)

    assert r.fields["DATE"] == "2026-11-03 00:00:00"
    assert r.fields["TIME"] == "10:49"
    assert r.fields["TERMINAL ID"] == "RWELAWA2HT"
    assert r.datetime == "2026-11-03T10:49:00"
    assert r.fields["TRACE"] == "762"
    assert r.fields["Date & Time"] == "2026-11-03 10:49:00"
    assert r.fields["Transaction Date/Time"] == "2026-11-03 10:49:00"


def test_cdm_trace_value_under_time_column_not_stolen():
    """CDM：TRACE 值印在 TIME 列正下方时，TIME 仍应取 HH:MM，不能取 TRACE 号。"""
    lines = [
        _lr("DATE", 183, 751, 262, 785),
        _lr("TIME", 399, 747, 481, 787),
        _lr("TERMINAL ID", 600, 745, 801, 785),
        _lr("02/11/26", 181, 785, 335, 822),
        _lr("19:28", 404, 785, 496, 818),
        _lr("RMATCIT2HT", 600, 785, 781, 816),
        _lr("TRACE", 181, 851, 280, 891),
        _lr("2197", 400, 849, 480, 889),
        _lr("TRANSACTION CARDLESS DEPOSIT", 180, 950, 700, 990),
        _lr("ACCOUNT NUMBER 1001096962", 180, 1020, 700, 1060),
        _lr("DEPOSIT AMOUNT LKR 4,000.00", 180, 1200, 700, 1240),
        _lr("TRANSACTION STATUS SUCCESSFUL", 180, 1300, 700, 1340),
    ]
    r = extract(lines)
    assert r.fields["DATE"] == "2026-11-02 00:00:00"
    assert r.fields["TIME"] == "19:28"
    assert r.fields["TERMINAL ID"] == "RMATCIT2HT"
    assert r.fields["TRACE"] == "2197"
    assert r.datetime == "2026-11-02T19:28:00"


def test_cdm_rotated_photo_values_left_of_tall_labels():
    """竖拍 CDM：DATE/TIME/TERMINAL 为竖排高框、值在左侧；右侧银行名不得抢占 TIME。"""
    lines = [
        _lr("3760", 2512, 961, 2584, 1128),
        _lr("02/11/26", 2640, 592, 2724, 874),
        _lr("TERMINAL ID", 2704, 1342, 2780, 1728),
        _lr("TRACE", 2516, 588, 2588, 766),
        _lr("DATE", 2716, 592, 2776, 735),
        _lr("TIME", 2712, 981, 2772, 1132),
        _lr("14:13", 2640, 985, 2712, 1159),
        _lr("COMMERCIAL BANK OF CEYLON PLC", 3024, 683, 3104, 1668),
        _lr("CUSTOMER NAME :LAK ARTHA SERVICES", 2035, 559, 2153, 1684),
        _lr(" SOURCE OF FUNDS: UNKNOWN", 1531, 539, 1633, 1331),
        _lr("SUCCESSFUL", 911, 1289, 1017, 1693),
        _lr("TRANSACTION : CARDLESS DEPOSIT", 2308, 576, 2400, 1648),
        _lr("TRANSACTION STATUS", 940, 639, 1020, 1267),
        _lr("ACCOUNT NUMBER: 1001096962", 2180, 571, 2272, 1450),
        _lr("RCINNAMTHT", 2627, 1334, 2709, 1684),
        _lr(" COLOMBO7 CRM1 BR", 2888, 901, 2976, 1469),
        _lr("CD COMMERCIAL BANK", 3188, 651, 3332, 1811),
        _lr("DEPOSIT AMOUNT:", 1067, 523, 1165, 1037),
        _lr("5, 000. 00", 1043, 1492, 1137, 1811),
        _lr("LKR 5, 000. 00", 1199, 817, 1293, 1263),
    ]
    r = extract(lines)

    assert r.fields["DATE"] == "2026-11-02 00:00:00"
    assert r.fields["TIME"] == "14:13"
    assert r.fields["TERMINAL ID"] == "RCINNAM1HT"
    assert r.fields["TRACE"] == "3760"
    assert r.fields["TRANSACTION STATUS"] == "SUCCESSFUL"
    assert r.fields["Date & Time"] == "2026-11-02 14:13:00"
    assert r.datetime == "2026-11-02T14:13:00"
    assert r.terminal_id == "RCINNAM1HT"
    assert r.trace_no == "3760"
    assert r.amount == 5000.0
    assert r.fields["ACCOUNT NUMBER"] == "1001096962"


def test_cdm_rotated_time_not_stolen_from_date_ocr():
    """竖拍 Commercial CARDLESS：TIME 同带右侧 19:11/19.11，不得被 DATE 列 01:11.26 抢走；
    TRACE 取高置信 6399 而非噪点 6359；ACCOUNT/TRANSACTION 不得绑银行名。"""
    lines = [
        _lr("6399", 2032, 1613, 2110, 1768, 0.999),
        _lr("19.11", 1915, 1600, 1976, 1751, 0.999),
        _lr("1001096962", 2339, 1273, 2417, 1625, 0.999),
        _lr("TRACE", 2045, 1977, 2110, 2158),
        _lr("DATE", 1855, 2003, 1915, 2172),
        _lr("01/11/26", 1907, 1870, 1985, 2167, 0.996),
        _lr("TIME", 1850, 1618, 1920, 1755, 0.992),
        _lr("19:11", 1911, 1609, 1976, 1751, 0.923),
        _lr("CARDLESS DEPOSIT", 2196, 1092, 2283, 1633),
        _lr("TRANSACTION", 2223, 1760, 2301, 2144),
        _lr("ORBUSNE1HT", 1893, 1065, 1954, 1395),
        _lr("TERMINAL", 1823, 1097, 1888, 1389),
        _lr("ACCOUNT NUMBER", 2339, 1646, 2426, 2165),
        _lr("COMMERCIAL BANK OF CEYLON PLC", 1512, 1104, 1599, 2078),
        _lr("(IL) COMMERCIAL BANK", 1278, 962, 1426, 2132, 0.916),
        _lr("NARRATION AWA5JG", 2669, 1601, 2743, 2161),
        _lr("01:11.26", 1911, 1870, 1985, 2167, 0.929),
        _lr("11:61", 1911, 1609, 1976, 1751, 0.794),
        _lr("6359", 2037, 1626, 2102, 1764, 0.547),
        _lr("LKR 5,000.00", 3344, 1404, 3435, 1862),
        _lr("SUCCESSFUL", 3631, 966, 3709, 1325),
    ]
    r = extract(lines)

    assert r.fields["TIME"] == "19:11"
    assert r.fields["TRACE"] == "6399"
    assert r.fields["ACCOUNT NUMBER"] == "1001096962"
    assert r.fields["TRANSACTION"] == "CARDLESS DEPOSIT"
    assert r.fields["TERMINAL ID"] == "ORBUSNE1HT"
    assert r.fields["NARRATION"] == "AWA5JG"
    assert r.fields.get("MOBILE NO.") in (None, "", "-", "–", "—")
    assert r.fields["Date & Time"] == "2026-11-01 19:11:00"
    assert r.datetime == "2026-11-01T19:11:00"
    assert r.amount == 5000.0


def test_cdm_without_cardless_keyword_still_extracts_headers():
    """OCR 漏读 CARDLESS DEPOSIT 时，凭 DATE/TIME/TERMINAL/DEPOSIT AMOUNT 仍应按 CDM 提取。"""
    lines = [
        _lr("DATE", 432, 1687, 500, 1720),
        _lr("TIME", 750, 1668, 820, 1700),
        _lr("TERMINAL ID", 1100, 1636, 1300, 1680),
        _lr("30/10/26", 430, 1740, 560, 1780),
        _lr("16:37", 760, 1723, 850, 1760),
        _lr("RVEYANG1HT", 1100, 1700, 1280, 1740),
        _lr("TRACE", 430, 1800, 520, 1840),
        _lr("1677", 760, 1800, 850, 1840),
        _lr("DEPOSIT AMOUNT", 430, 2000, 700, 2040),
        _lr("6,000.00", 900, 2000, 1100, 2040),
        _lr("TRANSACTION STATUS SUCCESSFUL", 430, 2200, 900, 2240),
    ]
    r = extract(lines)
    assert r.bank == "commercial_bank"
    assert r.fields["DATE"] == "2026-10-30 00:00:00"
    assert r.fields["TIME"] == "16:37"
    assert r.fields["TERMINAL ID"] == "RVEYANG1HT"
    assert r.fields["DEPOSIT AMOUNT"] == "6,000.00"


def test_ipay_preferred_over_peoples_bank_marker():
    """iPay 回执正文含 People's Bank 付款来源时，应识别为 ipay 并抽出 Amount。"""
    rows = [
        ("Transaction Summary", 40),
        ("iPay", 60),
        ("Type Fund Transfer", 100),
        ("Transaction Date 2026-11-03 10:42:56", 140),
        ("Transaction ID 2026110305125500001", 180),
        ("From People's Bank **0867", 220),
        ("To Commercial Bank PLC", 260),
        ("1001096962", 300),
        ("Recipient Lak Artha service", 340),
        ("Rs.17,420.00", 380),
        ("Status SUCCESS", 420),
        ("Remarks 6XT74B", 460),
        ("For more information, visit www.ipay.lk", 500),
    ]
    r = extract(_make(rows))
    assert r.bank == "ipay"
    assert r.fields["Amount"] == "Rs.17,420.00"
    assert r.fields["Payment Reference"] == "2026110305125500001"
    assert r.amount == 17420.0


def test_vishwa_beneficiary_account_without_no_suffix():
    """Vishwa：标签为 Beneficiary Account :（无 No.）也应抽出收款账号。"""
    lines = [
        _lr("Status :", 40, 100, 120, 130),
        _lr("Success", 200, 100, 300, 130),
        _lr("Transaction ID :", 40, 150, 200, 180),
        _lr("92228514", 250, 150, 400, 180),
        _lr("Date & Time :", 40, 200, 180, 230),
        _lr("02/11/2026 03:26 PM", 250, 200, 500, 230),
        _lr("Amount :", 40, 250, 140, 280),
        _lr("LKR 5,000.00", 250, 250, 420, 280),
        _lr("Beneficiary Account :", 40, 300, 240, 330),
        _lr("1001096962", 250, 300, 420, 330),
        _lr("Beneficiary Remarks :", 40, 350, 240, 380),
        _lr("AjE858", 250, 350, 360, 380),
        _lr("VISHWA", 40, 50, 140, 80),
    ]
    r = extract(lines)
    assert r.bank == "vishwa"
    assert r.fields["Beneficiary Account"] == "1001096962"
    assert r.fields.get("Payment Reference") != "e"


def test_hnb_app_transaction_reference_dash_fields():
    """HNB App：Transaction Reference -xxxx 同行写法，并补 Payment Reference 别名。"""
    rows = [
        ("Fund Transfer Receipt", 40),
        ("This is an auto generated receipt", 80),
        ("HNB", 100),
        ("Transaction Reference -1233928/158560281", 140),
        ("Date/ Time -02/11/2026 : 10.27 PM", 180),
        ("LKR 5,850.00", 220),
        ("To", 260),
        ("Lak Cash - 1001096962", 300),
        ("Commercial Bank PLC", 340),
        ("Receiver reference -G4ws43", 380),
    ]
    r = extract(_make(rows))
    assert r.bank == "hnb"
    assert r.fields["Transaction Reference"] == "1233928/158560281"
    assert r.fields["Payment Reference"] == "1233928/158560281"
    assert r.fields["Amount"] == "LKR 5,850.00"


def test_nsb_mobile_payment_colon_fields():
    """NSB Online Payment Mobile：冒号分隔字段应完整提取。"""
    rows = [
        ("NSB Online Payment - Mobile", 40),
        ("Transaction ID : 1568907733", 80),
        ("Transaction Date/Time : 31/10/2026 09:21 AM", 120),
        ("Transaction Type : Fund Transfer", 160),
        ("Transaction Amount : LKR 8,800.00", 200),
        ("Bank Charges : LKR 25.00", 240),
        ("Status : Success", 280),
        ("Sender's Name : Ruwan Nalaka", 320),
        ("Source Bank Name : National Savings Bank", 360),
        ("Source Bank Account Number : ****3075", 400),
        ("Beneficiary Name : lakartha(pvt)ltd.", 440),
        ("Destination Bank : Commercial Bank PLC", 480),
        ("Destination Account No. : 1001096962", 520),
        ("Remarks : ruwan nalaka", 560),
    ]
    r = extract(_make(rows))
    assert r.bank == "nsb"
    assert r.fields["Transaction ID"] == "1568907733"
    assert r.fields["Transaction Date/Time"] == "2026-10-31 09:21:00"
    assert r.fields["Destination Account No."] == "1001096962"
    assert r.amount == 8800.0


def test_boc_flex_ocr_typo_date_1t():
    """BOC Flex：日期 OCR 把 11 读成 1t 时应仍能解析。"""
    rows = [
        ("Flex Online Banking", 40),
        ("Fund Transfer", 60),
        ("Transaction Amount : LKR 3,000.00", 100),
        ("Transaction Date & Time : 02-1t-2026 04:41 PM", 140),
        ("Transaction ID : FX11843998900000", 180),
        ("Charges & Fee : LKR 25.00", 220),
        ("Transaction Status : SUCCESS", 260),
        ("Account Number : **6975", 300),
        ("Sender's Name : MS WM PERERA", 340),
        ("Sender's Bank : Bank of Ceylon", 380),
        ("Account No : 1001096962", 420),
        ("Beneficiary Name : lak Artha services", 460),
    ]
    r = extract(_make(rows))
    assert r.fields["Transaction Date & Time"] == "2026-11-02 16:41:00"
    assert r.datetime == "2026-11-02T16:41:00"


def test_cdm_incomplete_notes_table_should_not_invent_amount():
    """CDM：NOTES 有两行数量但 VALUE 只认出一个面额时，不能把 4×500 当成存款总额。"""
    lines = [
        _lr("DATE", 221, 1430, 421, 1524),
        _lr("03/11/26", 226, 1519, 596, 1604),
        _lr("TIME", 758, 1404, 950, 1502),
        _lr("09:30", 750, 1493, 998, 1582),
        _lr("TERMINAL ID", 1244, 1383, 1744, 1472),
        _lr("RPOLGAHIHT", 1244, 1472, 1702, 1557),
        _lr("TRACE", 235, 1680, 465, 1774),
        _lr("6157", 758, 1655, 954, 1753),
        _lr("TRANSACTION", 252, 1939, 749, 2024),
        _lr("NOTES", 290, 3197, 533, 3291),
        _lr("VALUE", 690, 3168, 932, 3275),
        _lr("AMOUNT", 1673, 3105, 1945, 3198),
        _lr("4", 532, 3366, 587, 3442),
        _lr("LKR", 695, 3358, 879, 3439),
        _lr("500.00", 973, 3334, 1254, 3423),
        _lr("3", 528, 3451, 595, 3540),
        _lr("DEPOSIT AMOUNT :", 332, 3626, 990, 3715),
        _lr("LKR", 1154, 3593, 1324, 3695),
    ]
    r = extract(lines)

    assert r.bank == "commercial_bank"
    assert r.fields["DATE"] == "2026-11-03 00:00:00"
    assert r.fields["TIME"] == "09:30"
    assert r.fields["TERMINAL ID"] == "RPOLGAH1HT"
    assert r.fields["TRACE"] == "6157"
    assert r.fields["TRANSACTION"] == "CARDLESS DEPOSIT"
    # 面额表不完整时不得捏造 2,000.00
    assert r.amount is None
    assert "DEPOSIT AMOUNT" not in r.fields or r.fields.get("DEPOSIT AMOUNT") != "2,000.00"
    assert r.deposit_breakdown == []


def test_peoples_otp_acknowledgement_status_reference():
    """People's OTP 成功回执页：Status/Reference/From/Beneficiary 标签在上值在下。"""
    lines = [
        _lr("PEOPLE'S", 525, 114, 842, 169),
        _lr("BANK", 525, 167, 684, 217),
        _lr("One Time Transfer", 271, 267, 857, 322),
        _lr("ACKNOWLEDGEMENT", 274, 481, 926, 536),
        _lr("Status", 49, 564, 228, 611),
        _lr("Successful", 55, 636, 352, 695),
        _lr("Reference Number", 58, 747, 537, 803),
        _lr("2610302087625086", 58, 831, 614, 886),
        _lr("From Account", 55, 945, 421, 1000),
        _lr("LKR 055-2-001-2-3595355", 55, 1028, 802, 1083),
        _lr("Payment Option", 58, 1142, 470, 1197),
        _lr("LANKAPAY - ONLINE", 55, 1222, 638, 1278),
        _lr("Beneficiary Account Bank", 61, 1339, 718, 1386),
        _lr("7056 - Commercial Bank PLC", 61, 1417, 860, 1472),
        _lr("Beneficiary Branch Name", 58, 1531, 710, 1586),
        _lr("00000 - Head Office", 58, 1611, 606, 1667),
        _lr("Beneficiary Account Number", 58, 1722, 793, 1781),
        _lr("1001096962", 58, 1803, 407, 1867),
        _lr("Beneficiary Name", 55, 1917, 517, 1981),
        _lr("LAK ARTHA SERVICES PVT LTD", 58, 2006, 897, 2053),
        _lr("MAKE ANOTHER TRANSFER", 214, 2409, 984, 2467),
    ]
    r = extract(lines)

    assert r.bank == "peoples_bank"
    assert r.fields["Status"] == "Successful"
    assert r.fields["Reference Number"] == "2610302087625086"
    assert r.fields["Payment Reference"] == "2610302087625086"
    assert r.fields["From Account"] == "LKR 055-2-001-2-3595355"
    assert r.fields["Payment Option"] == "LANKAPAY - ONLINE"
    assert r.fields["Beneficiary Account Bank"] == "7056 - Commercial Bank PLC"
    assert r.fields["Beneficiary Branch Name"] == "00000 - Head Office"
    assert r.fields["Beneficiary Account Number"] == "1001096962"
    assert r.fields["Beneficiary Name"] == "LAK ARTHA SERVICES PVT LTD"
    assert "Payer Bank" not in r.fields
    # 账号行不能被解析成金额
    assert r.amount is None
    assert r.payee.account == "1001096962"
    assert r.payee.bank == "Commercial Bank PLC"


def test_cdm_deposit_amcunt_ocr_typo_and_amount_backfill():
    """CDM：DEPOSIT AMCUNT 拼写损坏仍应匹配；有可靠金额时回填 DEPOSIT AMOUNT。"""
    lines = [
        _lr("COMMERCIAL BANK OF CEYLON PLC", 200, 1000, 900, 1060),
        _lr("DATE", 200, 1200, 300, 1250),
        _lr("03/11/26", 200, 1260, 400, 1310),
        _lr("TIME", 450, 1200, 550, 1250),
        _lr("09:30", 450, 1260, 560, 1310),
        _lr("TERMINAL ID", 700, 1200, 900, 1250),
        _lr("RPOLGAHIHT", 700, 1260, 950, 1310),
        _lr("TRACE", 200, 1350, 320, 1400),
        _lr("6157", 450, 1350, 550, 1400),
        _lr("TRANSACTION", 200, 1500, 500, 1550),
        _lr("CARDLESS DEPOSIT", 520, 1500, 900, 1550),
        _lr("ACCOUNT NUMBER", 200, 1600, 500, 1650),
        _lr("1001096962", 520, 1600, 800, 1650),
        _lr("CUSTOMER NAME", 200, 1700, 480, 1750),
        _lr("LAK ARTHA SERVICES", 500, 1700, 900, 1750),
        _lr("DEPOSIT AMCUNT:", 200, 2000, 520, 2050),
        _lr("LKR", 560, 2000, 640, 2050),
        _lr("5,000.00", 700, 2000, 900, 2050),
        _lr("TRANSACTION STATUS SUCCESSFUL", 200, 2200, 900, 2250),
    ]
    r = extract(lines)
    assert r.fields["DEPOSIT AMOUNT"] == "LKR 5,000.00"
    assert r.amount == 5000.0
    assert r.fields["ACCOUNT NUMBER"] == "1001096962"
    assert r.fields["CUSTOMER NAME"] == "LAK ARTHA SERVICES"


def test_cdm_amount_with_notes_header():
    """CDM 凭条：含 NOTES VALUE AMOUNT 表头行，不应取错金额。"""
    rows = [
        ("COMMERCIAL BANK OF CEYLON PLC", 40),
        ("TRANSACTION CARDLESS DEPOSIT", 280),
        ("ACCOUNT NUMBER 1001096962", 320),
        ("CUSTOMER NAME LAK ARTHA SERVICES", 360),
        ("NOTES VALUE AMOUNT", 400),
        ("1 LKR 5.000.00 5.000.00", 440),
        ("DEPOSIT AMOUNT LKR 5.000.00", 500),
        ("TRANSACTION STATUS SUCCESSFUL", 540),
    ]
    r = extract(_make(rows))
    assert r.amount == 5000.0
    assert r.total_debit == 5000.0
    assert not any("加总" in w for w in r.warnings)


def test_cdm_real_ocr_noise():
    """CDM 凭条实际 OCR 噪声：损坏标签/日期行不影响金额和时间提取。"""
    rows = [
        ("COMMERCIAL BANK OF CEYLON PLC", 590),
        ("NARAHENP-CRM1 BR", 670),
        ("DATE", 785),
        ("2509/26", 815),
        ("25/09/26", 815),
        ("TIME", 770),
        ("16:22", 805),
        ("TERMINAL ID", 755),
        ("RNARAHN1HT", 790),
        ("TRACE", 880),
        ("9122", 870),
        ("TRANSACTION CARDLESS DEPOSIT", 960),
        ("ACCOUNT NUMBER 1001096962", 1030),
        ("CUSTOMER NAME LAK ARTHA SERVICES", 1090),
        ("NARRATION TRECORY", 1200),
        ("MOBILE NO.", 1300),
        ("SOURCE OF FUNDS UNKNOWN", 1370),
        ("NOTES", 1475),
        ("VALUE", 1475),
        ("AMOUNT", 1465),
        ("LKR 5.000.00", 1540),
        ("5.000.00", 1535),
        ("DEPOSIT AMOUNT", 1620),
        ("5.000.00", 1610),
        ("JF11jS11 AMOUNT", 1615),  # OCR 损坏标签行，应产生 11.0 噪声
        ("TRANSACTION STATUS SUCCESSFUL", 1685),
    ]
    r = extract(_make(rows))
    assert r.bank == "commercial_bank"
    assert r.doc_type == "cash_deposit_slip"
    assert r.amount == 5000.0
    assert r.total_debit == 5000.0
    assert r.datetime == "2026-09-25T16:22:00"
    assert r.payee.name == "Lak Artha (Pvt) Ltd"
    assert r.payee.account == "1001096962"
    assert not any("加总" in w for w in r.warnings)


def test_cdm_transaction_type_not_amount_label():
    """CDM 凭条：'CARDLESS DEPOSIT' 是交易类型不是金额标签，其右下方的收据外噪点
    数字（如 '13'）不应被当作金额。"""
    from app.ocr_engine import OcrLine

    def _at(text: str, x: float, y: float, h: float = 60.0) -> OcrLine:
        w = len(text) * 22
        return OcrLine(text=text, confidence=0.95, box=[
            [x, y - h / 2], [x + w, y - h / 2], [x + w, y + h / 2], [x, y + h / 2],
        ])

    lines = [
        _at("COMMERCIAL BANK OF CEYLON PLC", 450, 630),
        _at("WARAKAPO-CRM1 BR", 850, 750),
        _at("DATE", 786, 931),
        _at("26/09/26", 786, 993),
        _at("TIME", 1168, 928),
        _at("11:31", 1161, 988),
        _at("TERMINAL ID", 1512, 926),
        _at("RWARAKAIHT", 1512, 988),
        _at("TRACE", 786, 1115),
        _at("3785", 1162, 1111),
        _at("TRANSACTION", 789, 1299),
        _at("CARDLESS DEPOSIT", 1289, 1292),
        _at("13", 2289, 1429),  # 收据外的噪点数字
        _at("ACCOUNT NUMBER:1001096962", 783, 1418),
        _at("CUSTOMER NAME :LAK ARTHA SERVICES", 780, 1542),
        _at("DEPOSIT AMOUNT", 767, 2569),
        _at("LKR", 1388, 2566),
        _at("5.100.00", 1719, 2561),
        _at("TRANSACTION STATUS :SUCCESSFUL", 872, 2700),
    ]
    r = extract(lines)
    assert r.doc_type == "cash_deposit_slip"
    assert r.amount == 5100.0
    assert r.total_debit == 5100.0
    assert not any("加总" in w for w in r.warnings)


def test_cdm_denom_ocr_letter_misread_and_total_noise():
    """CDM 凭条：面额行字母误读（1.000.0Q）+ 总额读成前导零串（000008）。

    真实面额：1000 x 3 + 5000 x 1 = 8000
    OCR 损坏：LKR1.000.0Q（Q 是 0 的误读）、LKR 5.00000（丢了小数点）、
    总额 8,000.00 读成 000008。
    """
    from app.ocr_engine import OcrLine

    def _at(text: str, x: float, y: float, h: float = 60.0) -> OcrLine:
        w = len(text) * 22
        return OcrLine(text=text, confidence=0.95, box=[
            [x, y - h / 2], [x + w, y - h / 2], [x + w, y + h / 2], [x, y + h / 2],
        ])

    lines = [
        _at("COMMERCIAL BANK OF CEYLON PLC", 249, 786),
        _at("MAHARAGA-CRMI BR", 416, 880),
        _at("DATE", 162, 1011),
        _at("07/10/26", 160, 1061),
        _at("TIME", 462, 1021),
        _at("17:01", 461, 1069),
        _at("TERMINAL ID", 734, 1030),
        _at("RMAHARATHT", 728, 1080),
        _at("TRACE", 162, 1156),
        _at("2519", 453, 1165),
        _at("TRANSACTION", 163, 1292),
        _at("CARDLESS DEPOSIT", 546, 1306),
        _at("ACCOUNT NUMBER1001096962", 157, 1390),
        _at("CUSTOMER NAMELAK ARTHA SERVICES", 151, 1486),
        _at("NARRATION:UDAYANGA", 145, 1623),
        _at("MOBILE NO", 137, 1764),
        _at("SOURCE OF FUNDSUNKNOWN", 136, 1860),
        _at("NOTES", 130, 1997),
        _at("VALUE", 352, 2000),
        _at("AMOUNT", 877, 1995),
        _at("3", 254, 2088),
        _at("LKR1.000.0Q", 352, 2089),
        _at("3.000.00", 825, 2079),
        _at("LKR 5.00000", 346, 2135),
        _at("5.000.00", 816, 2122),
        _at("DEPOSIT AMOUNT", 128, 2217),
        _at("LKR", 583, 2215),
        _at("000008", 809, 2195),
        _at("TRANSACTION STATUS", 210, 2298),
        _at("SUCCESSFUL", 692, 2279),
    ]
    r = extract(lines)
    assert r.doc_type == "cash_deposit_slip"
    assert r.amount == 8000.0
    assert r.total_debit == 8000.0
    denoms = {(d.denomination, d.quantity) for d in r.deposit_breakdown}
    assert (1000.0, 3) in denoms
    assert (5000.0, 1) in denoms
    assert not any("加总" in w for w in r.warnings)


def test_cdm_quantity_ocr_duplicate_variant():
    """CDM 凭条：同一数量被 OCR 识别成多个变体（"8" 和 "18"），
    应按 y 去重保留置信度最高的，避免与面额行按索引配对时错位。

    真实面额：100 x 8 + 500 x 1 + 1000 x 3 + 5000 x 1 = 9300
    OCR 损坏：数量 "8" 被同时识别为 "8"（conf 0.984）和 "18"（conf 0.574）。
    """
    from app.ocr_engine import OcrLine

    def _at(text: str, x: float, y: float, h: float = 32.0, conf: float = 0.95) -> OcrLine:
        w = len(text) * 16
        return OcrLine(text=text, confidence=conf, box=[
            [x, y - h / 2], [x + w, y - h / 2], [x + w, y + h / 2], [x, y + h / 2],
        ])

    lines = [
        _at("COMMERCIAL BANK OF CEYLON PLC", 329, 412),
        _at("RATNAPUR-CRM1 BR", 440, 476),
        _at("DATE", 278, 574),
        _at("30/06/26", 276, 606),
        _at("TIME", 474, 571),
        _at("17:30", 476, 603),
        _at("TERMINAL ID", 652, 566),
        _at("RRATNARIHT", 649, 600),
        _at("TRACE", 281, 670),
        _at("5581", 474, 667),
        _at("TRANSACTION", 283, 764),
        _at("CARDLESS DEPOSIT", 540, 761),
        _at("ACCOUNT NUMBER", 283, 827),
        _at("1001096962", 537, 824),
        _at("CUSTOMER NAME LAK ARTHA SERVICES", 281, 888),
        _at("NARRATION:NIMESH 811002542V", 281, 984),
        _at("MOBILE NO", 281, 1080),
        _at("SOURCE OF FUNDS:UNKNOWN", 285, 1144),
        _at("NOTES", 281, 1239),
        _at("VALUE", 424, 1240),
        _at("AMOUNT", 784, 1241),
        # 数量列："8" 被 OCR 识别成两个变体
        _at("8", 360, 1302, conf=0.984),
        _at("18", 358, 1302, conf=0.574),
        _at("1", 358, 1335),
        _at("3", 360, 1365),
        # 面额列
        _at("100.00", 527, 1303),
        _at("500.00", 522, 1335),
        _at("LKR 1.000.00", 423, 1366),
        _at("LKR5.000.00", 423, 1398),
        # 金额列
        _at("800.00", 784, 1304),
        _at("500.00", 786, 1337),
        _at("3.000.00", 752, 1368),
        _at("5.000.00", 750, 1400),
        _at("DEPOSIT AMOUNT", 283, 1457),
        _at("LKR", 583, 1461),
        _at("9.300.00", 750, 1463),
        _at("TRANSACTION STATUS", 333, 1520),
        _at("SUCCESSFUL", 664, 1524),
    ]
    r = extract(lines)
    assert r.doc_type == "cash_deposit_slip"
    assert r.amount == 9300.0
    assert r.total_debit == 9300.0
    denoms = {(d.denomination, d.quantity) for d in r.deposit_breakdown}
    assert (100.0, 8) in denoms
    assert (500.0, 1) in denoms
    assert (1000.0, 3) in denoms
    assert (5000.0, 1) in denoms
    assert not any("加总" in w for w in r.warnings)


def test_parse_denomination_rejects_ocr_noise():
    """面额解析：含字母的 OCR 损坏行应返回 None，避免误解析。"""
    from repayment_slip_ocr.extractor import _parse_denomination
    assert _parse_denomination("LKR 5.000.00") == 5000.0
    assert _parse_denomination("LKR5.000.00") == 5000.0
    assert _parse_denomination("LKR 5 0OU OO") is None  # OCR 把 000 读成 0OU
    assert _parse_denomination("5 000 0U") is None
    assert _parse_denomination("LKR 1,000.00") == 1000.0


def test_parse_datetime_mm_dd_fallback():
    """美式 MM/DD 日期（如 "10.27.2026"）在 DD/MM 解析失败时应兜底解析。"""
    from repayment_slip_ocr.extractor import _parse_datetime
    assert _parse_datetime("10.27.2026 , 01:38 PM") == "2026-10-27T13:38:00"
    assert _parse_datetime("10.08.2026 , 06:45 PM") == "2026-08-10T18:45:00"  # 仍按 DD/MM


def test_app_loan_page_is_rejected():
    """还款 App 的「发起还款」页面不是银行凭证，应返回 success=false。"""
    rows = [
        ("Total amount Due", 200),
        ("5000", 240),
        ("Loan amount: 5000", 300),
        ("Due Date: 2026-06-03", 340),
        ("Upload repayment screenshot", 420),
        ("Repayment screenshot", 500),
        ("Camera", 600),
        ("Album", 640),
        ("Cancel", 680),
    ]
    r = extract(_make(rows))
    assert r.doc_type == "unknown"
    assert r.success is False
    assert any("不是银行交易凭证" in w for w in r.warnings)


def test_amount_mismatch_warns():
    rows = [
        ("Amount (LKR) 6,900.00", 100),
        ("Fee Amount (LKR) 25.00", 140),
        ("Total debit amount (LKR) 6,900.00", 180),  # 少了手续费
    ]
    r = extract(_make(rows))
    assert r.amount == 6900.0
    assert r.fee == 25.0
    assert r.total_debit == 6900.0
    assert any("金额校验不一致" in w for w in r.warnings)


def _lr(text: str, x0: float, y0: float, x1: float, y1: float, conf: float = 0.9) -> OcrLine:
    return OcrLine(text=text, confidence=conf, box=[[x0, y0], [x1, y0], [x1, y1], [x0, y1]])


def test_cdm_curved_total_label_keeps_amount_and_note_rows():
    def line(text, box):
        return OcrLine(text=text, confidence=0.99, box=box)

    lines = [
        _lr("COMMERCIAL BANK", 300, 200, 1500, 270),
        _lr("CARDLESS DEPOSIT", 400, 1200, 1500, 1280),
        line("NOTES", [[456, 2392], [639, 2359], [654, 2440], [471, 2473]]),
        line("VALUE", [[753, 2347], [937, 2331], [943, 2408], [760, 2424]]),
        line("AMOUNT", [[1473, 2315], [1686, 2331], [1680, 2407], [1467, 2391]]),
        _lr("4", 637, 2499, 688, 2563),
        _lr("4", 642, 2563, 692, 2626),
        _lr("1", 654, 2635, 688, 2682),
        _lr("100.00", 957, 2457, 1163, 2517),
        _lr("500.00", 957, 2517, 1162, 2581),
        line("LKR 5,000.00", [[766, 2603], [1169, 2560], [1176, 2633], [773, 2676]]),
        _lr("400.00", 1472, 2447, 1681, 2526),
        _lr("2,000.00", 1408, 2506, 1682, 2594),
        _lr("5,000.00", 1404, 2565, 1686, 2658),
        line("DEPOSIT AMOUNT:", [[494, 2783], [968, 2694], [982, 2767], [508, 2856]]),
        _lr("LKR", 1093, 2690, 1207, 2758),
        line("7.400.00", [[1415, 2683], [1682, 2714], [1674, 2786], [1407, 2756]]),
    ]
    result = extract(lines)
    assert result.amount == 7400.0
    assert result.fields["NOTES"] == "4 | 4 | 1"
    assert result.fields["VALUE"] == "LKR 100.00 | LKR 500.00 | LKR 5,000.00"
    assert result.fields["AMOUNT"] == "400.00 | 2,000.00 | 5,000.00"


def test_cdm_tilted_deposit_total_and_overlapping_note_counts():
    def tilted(text, x0, y0, x1, y1, tilt=0, conf=0.99):
        return OcrLine(text=text, confidence=conf, box=[
            [x0, y0], [x1, y0 + tilt], [x1, y1 + tilt], [x0, y1]
        ])

    lines = [
        _lr("COMMERCIAL BANK", 500, 200, 1500, 270),
        _lr("CARDLESS DEPOSIT", 500, 1200, 1500, 1280),
        _lr("NOTES", 518, 2298, 723, 2373),
        _lr("VALUE", 854, 2297, 1058, 2376),
        _lr("AMOUNT", 1685, 2335, 1938, 2419),
        _lr("3", 690, 2442, 756, 2521),
        _lr("32", 688, 2440, 759, 2612, conf=0.923),
        _lr("2", 699, 2516, 751, 2601),
        _lr("6", 692, 2594, 748, 2669),
        _lr("100.00", 1077, 2457, 1312, 2532),
        _lr("500.00", 1069, 2535, 1309, 2610),
        tilted("LKR1,000.00", 837, 2603, 1302, 2675, 26),
        _lr("300.00", 1681, 2487, 1943, 2572),
        tilted("1.000.00", 1601, 2565, 1943, 2647, 28),
        tilted("6.000.00", 1601, 2650, 1942, 2732, 26),
        tilted("DEPOSIT AMOUNT:", 499, 2739, 1058, 2811, 30),
        _lr("LKR", 1205, 2776, 1344, 2861),
        tilted("7.300.00", 1597, 2808, 1943, 2893, 30),
    ]
    result = extract(lines)
    assert result.amount == 7300.0
    assert result.fields["NOTES"] == "3 | 2 | 6"
    assert result.fields["VALUE"] == "LKR 100.00 | LKR 500.00 | LKR 1,000.00"
    assert result.fields["AMOUNT"] == "300.00 | 1,000.00 | 6,000.00"


def test_commercial_bank_e_receipt_two_column():
    """真实 Commercial Bank e-Receipt：左列标签、右列值两栏布局。"""
    lines = [
        # 左列标签
        _lr("Sender's Name", 40, 535, 219, 566),
        _lr("Bank Reference Number", 41, 446, 326, 488),
        _lr("Sender's Account Number", 40, 496, 349, 524),
        _lr("Beneficiary Name", 41, 649, 251, 686),
        _lr("Beneficiary Account Number", 40, 730, 384, 767),
        _lr("Transfer Amount", 43, 574, 251, 605),
        _lr("Transfer Currency", 41, 610, 263, 647),
        _lr("Beneficiary's Account Currency", 41, 688, 413, 728),
        _lr("Beneficiary's Account Narration", 43, 772, 418, 800),
        _lr("Transaction Date/Time", 41, 805, 320, 839),
        _lr("Payment Date", 43, 847, 213, 878),
        _lr("Status", 43, 884, 124, 914),
        # 右列值
        _lr("MRS ABDUL CARDER FATHIMA SIMAYA", 588, 530, 1044, 566),
        _lr("0600069434117", 591, 452, 796, 482),
        _lr("81******36", 587, 484, 730, 530),
        _lr("LAK ARTHA SERVICES (PVT) LTD", 588, 655, 963, 683),
        _lr("1001096962", 588, 733, 747, 764),
        _lr("5,000.00", 588, 574, 704, 605),
        _lr("LKR", 586, 613, 640, 647),
        _lr("yhbbn", 588, 772, 672, 803),
        _lr("08/10/2026 11:44 AM", 588, 806, 865, 842),
        _lr("08-10-26", 584, 836, 708, 882),
        _lr("Completed", 591, 884, 727, 914),
        # 其它
        _lr("e-Receipt", 133, 376, 231, 407),
        _lr("[e-Receipt Reference 855D-1263-BAE1-F237]", 38, 937, 479, 964),
        _lr("Transfer within ComBank", 352, 365, 802, 404),
    ]
    r = extract(lines)

    assert r.doc_type == "e_receipt"
    assert r.status == "success"
    assert r.payer.name == "MRS ABDUL CARDER FATHIMA SIMAYA"
    assert r.payer.account == "81******36"
    assert r.payee.name == "Lak Artha (Pvt) Ltd"
    assert r.payee.account == "1001096962"
    assert r.amount == 5000.0
    assert r.datetime == "2026-10-08T11:44:00"
    # OCR 把首字母 O 读成 0 时应还原为 O6000…
    assert r.references.bank_reference_number == "O600069434117"
    assert r.references.e_receipt_reference == "855D-1263-BAE1-F237"
    assert r.references.remarks == "yhbbn"

    # 扁平字段：key 用单据原始英文字段名，value 为原文
    assert r.fields["Bank Reference Number"] == "O600069434117"
    assert r.fields["Payment Reference"] == "O600069434117"
    assert r.fields["Sender's Account Number"] == "81******36"
    assert r.fields["Sender's Name"] == "MRS ABDUL CARDER FATHIMA SIMAYA"
    assert r.fields["Transfer Amount"] == "5,000.00"
    assert r.fields["Beneficiary Account Number"] == "1001096962"
    assert r.fields["Beneficiary's Account Narration"] == "yhbbn"
    assert r.fields["Status"] == "Completed"


def test_commercial_bank_eref_leading_o_not_zero():
    """ComBank e-Receipt：Bank Reference 首字母是 O；OCR 成 0 且粘 logo「COMMERAL BANK」时应还原。"""
    L = lambda txt, x0, x1, y: _lr(txt, x0, y - 14, x1, y + 14)
    lines = [
        L("e-Receipt", 133, 231, 390),
        L("Transfer within ComBank", 352, 802, 400),
        L("COMMERAL BANK", 820, 1080, 420),
        L("Bank Reference Number", 41, 326, 446),
        L("0600069688024", 588, 800, 446),
        L("Sender's Account Number", 40, 349, 496),
        L("81******48", 587, 730, 496),
        L("Sender's Name", 40, 219, 535),
        L("MR MOHAMED NAZEER MOHAMED MURSHID", 588, 1044, 535),
        L("Transfer Amount", 43, 251, 574),
        L("5,300.00", 588, 704, 574),
        L("Transfer Currency", 41, 263, 610),
        L("LKR", 586, 640, 610),
        L("Beneficiary Name", 41, 251, 649),
        L("LAK ARTHA SERVICES (PVT) LTD", 588, 963, 649),
        L("Beneficiary Account Number", 40, 384, 730),
        L("1001096962", 588, 747, 730),
        L("Beneficiary's Account Narration", 43, 418, 772),
        L("199005101337", 588, 672, 772),
        L("Transaction Date/Time", 41, 320, 805),
        L("09/10/2026 10:36 AM", 588, 865, 805),
        L("Payment Date", 43, 213, 847),
        L("09-10-26", 584, 708, 847),
        L("Status", 43, 124, 884),
        L("Completed", 591, 727, 884),
    ]
    r = extract(lines)

    assert r.bank == "commercial_bank"
    assert r.fields["Bank Reference Number"] == "O600069688024"
    assert r.fields["Payment Reference"] == "O600069688024"
    assert r.fields["Transaction Reference"] == "O600069688024"
    assert r.references.bank_reference_number == "O600069688024"
    assert r.amount == 5300.0
    assert r.payee.account == "1001096962"


def test_commercial_bank_e_receipt_ocr_colon_amount():
    """Commercial Bank e-Receipt：金额小数点被 OCR 误读为冒号（"2,500:00"），
    且 Beneficiary's Account Currency 应纳入输出、Narration 不应串入后续字段值。"""
    L = lambda txt, x0, x1, y: _lr(txt, x0, y - 14, x1, y + 14)
    lines = [
        L("e-Receipt", 133, 231, 390),
        L("Transfer within ComBank", 352, 802, 400),
        L("Bank Reference Number", 41, 326, 446),
        L("O600072786183", 588, 800, 446),
        L("Sender's Account Number", 40, 349, 496),
        L("80******82", 587, 730, 496),
        L("Sender's Name", 40, 219, 535),
        L("MRN P C HN SANJEEWA ABERATHNE", 588, 1044, 535),
        L("Transfer Amount", 43, 251, 574),
        L("2,500:00", 588, 704, 574),
        L("Transfer Currency", 41, 263, 610),
        L("LKR", 586, 640, 610),
        L("Beneficiary Name", 41, 251, 649),
        L("LAK ARTHA SERVICES (PVT)LTD", 588, 963, 649),
        L("Beneficiary's Account Currency", 41, 413, 688),
        L("LKR", 586, 640, 688),
        L("Beneficiary Account Number", 40, 384, 730),
        L("1001096962", 588, 747, 730),
        L("Beneficiary's Account Narration", 43, 418, 772),
        L("Z5B379", 588, 672, 772),
        L("Transaction Date/Time", 41, 320, 805),
        L("21/10/202604.04AM", 588, 865, 805),
        L("Payment Date", 43, 213, 847),
        L("21-10-26", 584, 708, 847),
        L("Status", 43, 124, 884),
        L("Completed", 591, 727, 884),
    ]
    r = extract(lines)

    assert r.bank == "commercial_bank"
    assert r.doc_type == "e_receipt"
    assert r.amount == 2500.0
    assert r.fields["Bank Reference Number"] == "O600072786183"
    assert r.fields["Transfer Amount"] == "2,500.00"  # 冒号还原为小数点
    assert r.fields["Beneficiary's Account Currency"] == "LKR"
    assert r.fields["Beneficiary Account Number"] == "1001096962"
    # 不串值：Narration 只应包含 Z5B379
    assert r.fields["Beneficiary's Account Narration"] == "Z5B379"
    assert r.fields["Status"] == "Completed"


def test_commercial_bank_e_receipt_dedup_ocr_variants():
    """同一视觉行的多个 OCR 变体（0↔O、冒号↔小数点、截断掩码）应按 y 去重，只保留一个。"""
    L = lambda txt, x0, x1, y, conf=0.9: _lr(txt, x0, y - 14, x1, y + 14, conf)
    lines = [
        L("e-Receipt", 133, 231, 390),
        L("Bank Reference Number", 41, 326, 446),
        L("O600072786183", 588, 800, 446, 0.99),
        L("0600072786183", 588, 800, 447, 0.95),
        L("Sender's Account Number", 40, 349, 496),
        L("80******82", 587, 730, 496, 0.99),
        L("80****82", 587, 730, 497, 0.91),
        L("**82", 587, 730, 498, 0.89),
        L("Transfer Amount", 43, 251, 574),
        L("2,500:00", 588, 704, 574, 0.99),
        L("2,500.00", 588, 704, 575, 0.95),
        L("Status", 43, 124, 884),
        L("Completed", 591, 727, 884),
    ]
    r = extract(lines)

    assert r.fields["Bank Reference Number"] == "O600072786183"
    assert r.fields["Sender's Account Number"] == "80******82"
    assert r.fields["Transfer Amount"] == "2,500.00"
    assert r.fields["Status"] == "Completed"


def test_commercial_bank_e_receipt_apostrophe_account():
    """ComBank e-Receipt：'Beneficiary's Account Number'（带撇号 s）应识别账号。"""
    L = lambda txt, x0, x1, y: _lr(txt, x0, y - 14, x1, y + 14)
    lines = [
        L("e-Receipt", 133, 231, 390),
        L("Beneficiary's Account Number", 134, 1369, 1504),
        L("1001096962", 1986, 2490, 1504),
    ]
    r = extract(lines)
    assert r.bank == "commercial_bank"
    assert r.fields["Beneficiary's Account Number"] == "1001096962"


def test_sampath_vishwa_two_column_fields():
    """Sampath Vishwa 回执应返回图片原始字段名 -> 原文值映射。"""
    lines = [
        _lr("Sampath Vishwa Mobile - Online Transfer", 220, 150, 720, 190),
        _lr("Status", 48, 332, 168, 368),
        _lr("Success", 430, 332, 560, 368),
        _lr("Transaction ID", 48, 390, 260, 426),
        _lr("89101292", 430, 390, 570, 426),
        _lr("Date & Time", 48, 448, 246, 484),
        _lr("09/10/2026 01:19 PM", 430, 448, 720, 484),
        _lr("Source Account Number", 48, 506, 344, 542),
        _lr("*******2918", 430, 506, 620, 542),
        _lr("Amount", 48, 564, 170, 600),
        _lr("LKR 5,500.00", 430, 564, 640, 600),
        _lr("Beneficiary Name", 48, 622, 290, 658),
        _lr("Lak Artha Pvt Ltd", 430, 622, 710, 658),
        _lr("Beneficiary Account No.", 48, 680, 372, 716),
        _lr("1001096962", 430, 680, 610, 716),
        _lr("Beneficiary Remarks", 48, 738, 336, 774),
        _lr("913171047v", 430, 738, 610, 774),
        _lr("Destination Bank", 48, 796, 286, 832),
        _lr("COMMERCIAL BANK OF", 430, 796, 760, 832),
        _lr("CEYLON", 430, 840, 570, 876),
        _lr("VISHWA", 690, 140, 810, 190),
    ]
    r = extract(lines)

    assert r.bank == "vishwa"
    assert r.fields["Status"] == "Success"
    assert r.fields["Transaction ID"] == "89101292"
    assert r.fields["Date & Time"] == "2026-10-09 13:19:00"
    assert r.fields["Source Account Number"] == "*******2918"
    assert r.fields["Amount"] == "LKR 5,500.00"
    assert r.fields["Beneficiary Name"] == "Lak Artha Pvt Ltd"
    assert r.fields["Beneficiary Account No."] == "1001096962"
    assert r.fields["Beneficiary Remarks"] == "913171047v"
    assert r.fields["Destination Bank"] == "COMMERCIAL BANK OF CEYLON"


def test_sampath_vishwa_real_ocr_noise():
    """真实 Vishwa 回执 OCR 行：含重复变体（同 y 带冒号前缀）与值换行（gap 更大），
    字段应一个不漏，且不把重复变体或下一字段的值误拼进来。"""
    lines = [
        _lr("VISHWA", 1282, 226, 1404, 254),
        _lr("Status", 57, 414, 181, 462),
        _lr(": Success", 740, 422, 919, 459),
        _lr(": Success", 737, 419, 919, 460),  # 重复变体，不应重复拼接
        _lr("Transaction ID", 57, 491, 330, 532),
        _lr("89101292", 737, 494, 947, 531),
        _lr(": 89101292", 738, 494, 947, 531),  # 重复变体
        _lr("Date & Time", 56, 562, 294, 607),
        _lr(": 09/10/2026 01:19 PM", 738, 567, 1160, 602),
        _lr("Source Account Number", 60, 641, 514, 676),
        _lr("*2918", 869, 636, 986, 679),
        _lr("Amount", 56, 713, 206, 751),
        _lr(": LKR 5,500.00", 737, 711, 1015, 752),
        _lr("Beneficiary Name", 60, 786, 387, 827),
        _lr(": Lak Artha Pyt Ltd", 740, 787, 1078, 820),
        _lr("Beneficiary Account No", 62, 859, 497, 896),
        _lr(": 1001096962", 738, 859, 993, 896),
        _lr("Beneficiary Remarks", 62, 934, 443, 971),
        _lr(": 913171047v", 737, 933, 991, 969),
        _lr("Destination Bank", 62, 1006, 377, 1043),
        _lr(": COMMERCIAL BANK OF", 738, 1005, 1238, 1040),
        _lr("CEYLON", 737, 1067, 910, 1104),  # 续行，与上值 y 间距 > 55
    ]
    r = extract(lines)

    assert r.bank == "vishwa"
    assert r.fields["Status"] == "Success"
    assert r.fields["Transaction ID"] == "89101292"
    assert r.fields["Date & Time"] == "2026-10-09 13:19:00"
    assert r.fields["Source Account Number"] == "*2918"
    assert r.fields["Amount"] == "LKR 5,500.00"
    assert r.fields["Beneficiary Name"] == "Lak Artha Pyt Ltd"
    assert r.fields["Beneficiary Account No."] == "1001096962"
    assert r.fields["Beneficiary Remarks"] == "913171047v"
    assert r.fields["Destination Bank"] == "COMMERCIAL BANK OF CEYLON"


def test_peoples_bank_one_time_transfer():
    """People's Bank「One Time Transfer」确认回执：标签在上、值在下，字段应完整。"""
    L = _lr
    lines = [
        L("PEOPLE'S", 525, 164, 839, 222),
        L("BANK", 519, 219, 689, 278),
        L("One Time Transfer", 288, 331, 851, 386),
        L("ACKNOWLEDGEMENT", 291, 558, 909, 606),
        L("Beneficiary Account Number", 63, 686, 695, 733),
        L("1001096962", 61, 750, 366, 806),
        L("Beneficiary Name", 63, 858, 453, 906),
        L("LAK ARTHA PVT LTD", 61, 925, 580, 972),
        L("Transfer Amount", 61, 1361, 433, 1417),
        L("LKR 9,200.00", 58, 1428, 401, 1484),
        L("Fee & Charges", 58, 1547, 398, 1603),
        L("LKR 25.00", 58, 1631, 323, 1681),
        L("Debit Amount", 61, 1736, 372, 1784),
        L("LKR 9,200.00", 61, 1803, 395, 1850),
        L("Total Debit Amount", 63, 1906, 490, 1953),
        L("LKR 9,225.00", 58, 1967, 395, 2022),
        L("Transfer On", 61, 2075, 323, 2122),
        L("10-10-2026", 63, 2142, 335, 2189),
        L("Transfer Description", 55, 2239, 508, 2298),
        L("pay", 53, 2307, 160, 2379),
    ]
    r = extract(lines)

    assert r.bank == "peoples_bank"
    assert r.success is True
    assert r.fields["Beneficiary Account Number"] == "1001096962"
    assert r.fields["Beneficiary Name"] == "LAK ARTHA PVT LTD"
    assert r.fields["Transfer Amount"] == "LKR 9,200.00"
    assert r.fields["Fee & Charges"] == "LKR 25.00"
    assert r.fields["Debit Amount"] == "LKR 9,200.00"
    assert r.fields["Total Debit Amount"] == "LKR 9,225.00"
    assert r.fields["Transfer On"] == "10-10-2026"
    assert r.fields["Transfer Description"] == "pay"


def test_nsb_online_banking():
    """NSB Online Banking 回执：三栏（Source / Receiver / Transaction Details）。"""
    L = _lr
    lines = [
        L("NSB Online Banking", 432, 148, 762, 184),
        # Source Account Details（左栏）
        L("Source Account Details", 75, 364, 382, 387),
        L("Account No.", 68, 442, 204, 470),
        L("107******815", 332, 440, 477, 470),
        L("Account Type", 67, 488, 220, 522),
        L("Savings Account", 336, 495, 517, 518),
        L("Transfer Type", 66, 539, 220, 571),
        L("CEFT", 334, 543, 409, 568),
        # Receiver Account Details（中栏）
        L("Receiver Account Details", 73, 847, 404, 870),
        L("Account No.", 68, 915, 204, 943),
        L("1001096962", 336, 918, 473, 941),
        L("Beneficiary Name", 68, 966, 258, 990),
        L("Lak Artha (pvt). Ltd", 338, 968, 540, 991),
        L("Benefi. Bank Name", 70, 1018, 274, 1041),
        L("Commercial Bank PLC", 338, 1018, 576, 1041),
        L("Benefi. Branch Name", 70, 1068, 297, 1091),
        L("Digital Branch", 338, 1068, 488, 1091),
        L("Benefi. Account Type", 70, 1114, 300, 1144),
        L("Savings Account", 336, 1119, 517, 1142),
        # Transaction Details（右栏）
        L("Transaction Reference", 571, 443, 814, 467),
        L("IB7261584996", 872, 442, 1030, 465),
        L("Transaction Date/Time", 571, 495, 812, 516),
        L("2026-10-09 18:14:33", 872, 491, 1092, 515),
        L("Transfer Amount", 571, 543, 752, 566),
        L("Rs 10,000.00", 874, 543, 1021, 566),
        L("Fee & Charges", 568, 589, 731, 621),
        L("Rs 25.00", 874, 594, 978, 618),
        L("Total Amount", 568, 639, 719, 671),
        L("Rs 10,025.00", 874, 644, 1021, 667),
        L("Transaction Type", 568, 691, 760, 721),
        L("Thirdparty Account", 871, 691, 1078, 721),
        L("Status", 567, 738, 645, 773),
        L("Success", 871, 740, 974, 772),
        L("Payment Type", 569, 794, 726, 822),
        L("Immediate Payment", 872, 795, 1086, 819),
        L("Beneficiary Reference", 571, 845, 807, 868),
        L("20261009383976153", 874, 845, 1097, 868),
        L("Transaction Purpose", 572, 946, 796, 968),
        L("Loan Repayment", 872, 943, 1060, 971),
    ]
    r = extract(lines)

    assert r.bank == "nsb"
    assert r.success is True
    assert r.amount == 10000.0
    assert r.fields["Transaction Reference"] == "IB7261584996"
    assert r.fields["Transaction Date/Time"] == "2026-10-09 18:14:33"
    assert r.fields["Transfer Amount"] == "Rs 10,000.00"
    assert r.fields["Fee & Charges"] == "Rs 25.00"
    assert r.fields["Total Amount"] == "Rs 10,025.00"
    assert r.fields["Transaction Type"] == "Thirdparty Account"
    assert r.fields["Status"] == "Success"
    assert r.fields["Payment Type"] == "Immediate Payment"
    assert r.fields["Beneficiary Reference"] == "20261009383976153"
    assert r.fields["Transaction Purpose"] == "Loan Repayment"
    assert r.fields["Source Account No."] == "107******815"
    assert r.fields["Account Type"] == "Savings Account"
    assert r.fields["Transfer Type"] == "CEFT"
    assert r.fields["Receiver Account No."] == "1001096962"
    assert r.fields["Beneficiary Name"] == "Lak Artha (pvt). Ltd"
    assert r.fields["Benefi. Bank Name"] == "Commercial Bank PLC"
    assert r.fields["Benefi. Branch Name"] == "Digital Branch"
    assert r.fields["Benefi. Account Type"] == "Savings Account"


def test_cdm_branch_split_ekala_crm_br():
    """CDM：网点 OCR 拆成 EKALA-CRM1 + BR 时应拼回 EKALA-CRM1 BR，并写入 fields。"""
    lines = [
        _lr("COMMERCIAL BANK OF CEYLON PLC", 200, 400, 900, 460),
        _lr("EKALA-CRM1", 440, 657, 831, 754),
        _lr("BR", 988, 665, 1082, 755),
        _lr("DATE", 27, 886, 210, 968),
        _lr("30/10/26", 25, 962, 376, 1068),
        _lr("TIME", 518, 894, 700, 989),
        _lr("11:37", 518, 985, 732, 1062),
        _lr("TERMINAL ID", 954, 903, 1395, 981),
        _lr("REKALAO1HT", 949, 981, 1354, 1054),
        _lr("TRACE", 35, 1121, 260, 1227),
        _lr("9950", 526, 1140, 700, 1221),
        _lr("TRANSACTION", 58, 1376, 509, 1449),
        _lr(": CARDLESS DEPOSIT", 566, 1368, 1324, 1446),
        _lr("ACCOUNT NUMBER: 1001096962", 58, 1500, 900, 1560),
        _lr("CUSTOMER NAME :LAK ARTHA SERVICES", 58, 1600, 1000, 1660),
        _lr("SOURCE OF FUNDS:UNKNOWN", 58, 1800, 700, 1860),
        _lr("DEPOSIT AMOUNT:", 339, 2842, 683, 2915),
        _lr("LKR 5,000.00", 834, 2829, 1200, 2915),
        _lr("TRANSACTION STATUS : SUCCESSFUL", 325, 3006, 1453, 3079),
    ]
    r = extract(lines)
    assert r.branch == "EKALA-CRM1 BR"
    assert r.fields["BRANCH"] == "EKALA-CRM1 BR"
    assert r.fields["ACCOUNT NUMBER"] == "1001096962"
    assert r.fields["CUSTOMER NAME"] == "LAK ARTHA SERVICES"
    assert r.fields["TIME"] == "11:37"
    assert r.amount == 5000.0


def test_cdm_empty_narration_not_label_echo_and_midband_party():
    """EKALA CDM：空 NARRATION/MOBILE 的 OCR 残片 IARRATION/IOBILE 不得当值；
    中间带补回的 ACCOUNT/CUSTOMER 应写入 fields。"""
    lines = [
        _lr("EKALA-CRM1", 440, 657, 831, 754),
        _lr("BR", 988, 665, 1082, 755),
        _lr("DATE", 27, 886, 210, 968),
        _lr("30/10/26", 25, 962, 376, 1068),
        _lr("TIME", 518, 894, 700, 989),
        _lr("11:37", 518, 985, 732, 1062),
        _lr("TERMINAL ID", 954, 903, 1395, 981),
        _lr("REKALAO1HT", 949, 981, 1354, 1054),
        _lr("TRACE", 35, 1121, 260, 1227),
        _lr("9950", 526, 1140, 700, 1221),
        _lr("TRANSACTION", 58, 1376, 509, 1449),
        _lr(": CARDLESS DEPOSIT", 566, 1368, 1324, 1446),
        # 首轮漏读账号/户名；中间带复检补回（模拟）
        _lr("ACCOUNT NUMBER: 1001096962", 58, 1500, 900, 1560),
        _lr("CUSTOMER NAME :LAK ARTHA SERVICES", 58, 1680, 1100, 1740),
        _lr("NARRATION:", 62, 1914, 463, 1991, 0.996),
        _lr("IARRATION:", 99, 1927, 456, 1990, 0.953),
        _lr("MOBILE NO. :", 66, 2146, 507, 2224, 0.987),
        _lr("IOBILE NO.:", 100, 2157, 507, 2225, 0.899),
        _lr("SOURCE OF FUNDS:UNKNOWN", 58, 2300, 700, 2360),
        _lr("DEPOSIT AMOUNT:", 339, 2842, 683, 2915),
        _lr("LKR 5,000.00", 834, 2829, 1200, 2915),
        _lr("TRANSACTION STATUS : SUCCESSFUL", 325, 3006, 1453, 3079),
    ]
    r = extract(lines)
    assert r.fields["ACCOUNT NUMBER"] == "1001096962"
    assert r.fields["CUSTOMER NAME"] == "LAK ARTHA SERVICES"
    assert r.fields.get("NARRATION") in (None, "", "-")
    assert r.fields.get("MOBILE NO.") in (None, "", "-", "–", "—")
    assert r.fields.get("Remarks") in (None, "", "-")
    assert "IARRATION" not in str(r.fields.get("NARRATION") or "")
    assert "IOBILE" not in str(r.fields.get("MOBILE NO.") or "")
    assert "5,000.00" in str(r.fields.get("DEPOSIT AMOUNT") or "").replace(" ", "")
    assert r.amount == 5000.0


def test_cdm_recover_account_without_label_from_midband_digits():
    """EKALA：首轮完全漏掉 ACCOUNT/CUSTOMER 标签，中间带只补出纯数字与户名行。"""
    lines = [
        _lr("DATE", 27, 886, 210, 968),
        _lr("30/10/26", 25, 962, 376, 1068),
        _lr("TIME", 518, 894, 700, 989),
        _lr("11:37", 518, 985, 732, 1062),
        _lr("TERMINAL ID", 954, 903, 1395, 981),
        _lr("REKALAO1HT", 949, 981, 1354, 1054),
        _lr("TRACE", 35, 1121, 260, 1227),
        _lr("9950", 526, 1140, 700, 1221),
        _lr("TRANSACTION", 58, 1376, 509, 1449),
        _lr(": CARDLESS DEPOSIT", 566, 1368, 1324, 1446),
        # 无标签，仅中间带数字/户名
        _lr("1001096962", 400, 1520, 900, 1580, 0.99),
        _lr("LAK ARTHA SERVICES", 60, 1680, 900, 1740, 0.95),
        _lr("NARRATION:", 62, 1914, 463, 1991),
        _lr("IARRATION:", 99, 1927, 456, 1990, 0.95),
        _lr("DEPOSIT AMOUNT:", 339, 2842, 683, 2915),
        _lr("LKR 5,000.00", 834, 2829, 1200, 2915),
        _lr("TRANSACTION STATUS : SUCCESSFUL", 325, 3006, 1453, 3079),
    ]
    r = extract(lines)
    assert r.fields["ACCOUNT NUMBER"] == "1001096962"
    assert "LAK ARTHA" in r.fields["CUSTOMER NAME"].upper()
    assert r.fields.get("NARRATION") in (None, "", "-")
    assert r.amount == 5000.0


def test_kalutara_rotated_sparse_ocr_completes_account_and_scrub():
    """KALUTARA 远距竖排：账号截成 00109696、CARDLESS 串 NARRATION/MOBILE、
    日期残片不当 TRACE；户名命中时补全 1001096962；金额带补总额。"""
    lines = [
        _lr("RANSACTION", 756, 1181, 785, 1272, 0.994),
        _lr("0109696", 727, 1317, 747, 1370, 0.968),
        _lr("MOBILE NO.", 600, 1172, 629, 1256, 0.956),
        _lr("ACCOUNT NUMBER:", 721, 1170, 753, 1295, 0.955),
        _lr("KALUTARA-CRM2 BR", 894, 1236, 923, 1395, 0.954),
        _lr("MOUNT", 537, 1425, 557, 1464, 0.953),
        _lr("NOTES VALUE", 522, 1178, 554, 1292, 0.949),
        _lr("NARRATION:", 646, 1175, 675, 1261, 0.936),
        _lr("TRACE", 799, 1172, 831, 1228, 0.931),
        _lr("DEPUSIT", 415, 1183, 438, 1236, 0.928),
        _lr("CUSTOMER NAME LAK ARTHA SERVICES", 686, 1167, 730, 1436, 0.924),
        _lr("CARDLESS DEPOSIT", 744, 1276, 791, 1432, 0.917),
        _lr("KAI U1ARA CRM2 BR", 894, 1236, 926, 1384, 0.910),
        _lr("SOURCE OF FUNDS:UNKNOWN", 571, 1175, 603, 1359, 0.898),
        _lr("ACCOUNT NUMISE H", 722, 1166, 759, 1298, 0.853),
        _lr("00109696", 730, 1306, 753, 1370, 0.790),
        _lr("8888", 455, 1446, 522, 1479, 0.769),
        _lr("D0710/26ERERLYAHIO", 825, 1162, 877, 1450, 0.540),
    ]
    r = extract(lines)
    assert r.fields["ACCOUNT NUMBER"] == "1001096962"
    assert "LAK ARTHA" in r.fields["CUSTOMER NAME"].upper()
    assert r.fields["TRANSACTION"] == "CARDLESS DEPOSIT"
    assert r.fields.get("NARRATION") in (None, "", "-")
    assert r.fields.get("MOBILE NO.") in (None, "", "-", "–", "—")
    assert r.fields.get("Remarks") in (None, "", "-")
    assert r.fields.get("TRACE") not in {"0710", "8888", "660"}
    assert r.fields["BRANCH"] == "KALUTARA-CRM2 BR"
    # 金额带复检补到总额
    lines_amt = lines + [_lr("DEPOSIT AMOUNT LKR 7,600.00", 400, 1400, 560, 1480, 0.96)]
    r2 = extract(lines_amt)
    assert r2.amount == 7600.0
    assert "7,600.00" in str(r2.fields.get("DEPOSIT AMOUNT") or "").replace(" ", "")


def test_cdm_crease_sparse_ocr_not_row_amount():
    """NAWALAPI：折痕导致漏读 CARDLESS/账号/总额时，不得把行小计 400 当存款额，
    仍应识别为 CDM 并抽出 DATE/TIME/TRACE；日期不得被 02/11/20 截成 2020。"""
    lines = [
        _lr("DATE", 500, 1238, 682, 1320),
        _lr("TIME", 981, 1211, 1157, 1305),
        _lr("TRACE", 513, 1461, 734, 1554),
        _lr("3528", 999, 1429, 1183, 1523),
        _lr("0803", 984, 1282, 1194, 1376, 0.99),
        _lr("08:03", 983, 1287, 1193, 1381, 0.92),
        _lr("02/11/20", 511, 1338, 841, 1393, 0.90),
        _lr("l2 11 26", 504, 1319, 843, 1397, 0.79),
        _lr("NOTES", 604, 2874, 831, 2972),
        _lr("VALUE", 979, 2843, 1198, 2937),
        _lr("AMOUNT", 1873, 2770, 2131, 2864),
        _lr("4", 829, 3029, 881, 3098),
        _lr("100.00", 1238, 2988, 1493, 3069),
        _lr("400.00", 1888, 2933, 2156, 3022),
        _lr("1", 833, 3115, 890, 3183, 0.78),
        _lr("1.000.00", 1813, 3023, 2160, 3112),
        _lr("2", 847, 3200, 890, 3264),
        _lr("LKR", 1413, 3309, 1561, 3395),
        _lr("HOTES", 608, 2874, 831, 2968, 0.88),
    ]
    r = extract(lines)

    assert r.bank == "commercial_bank"
    assert r.doc_type == "cash_deposit_slip"
    assert r.fields.get("TRANSACTION") == "CARDLESS DEPOSIT"
    assert r.fields.get("TRACE") == "3528"
    assert r.fields.get("TIME") == "08:03"
    assert "2026-11-02" in str(r.fields.get("DATE") or "")
    assert "2020" not in str(r.fields.get("DATE") or "")
    # 不得把 4×100 的行小计当成存款总额
    assert r.amount != 400.0
    assert r.fields.get("DEPOSIT AMOUNT") != "400.00"


def test_cdm_single_row_stops_before_deposit_total_and_keeps_blank_mobile():
    """总额行不得成为第二张纸币明细；空手机号不得串入账号行。"""
    L = lambda txt, x0, x1, y, conf=0.95: _lr(
        txt, x0, y - 16, x1, y + 16, conf
    )
    lines = [
        L("COMMERCIAL BANK", 100, 500, 100),
        L("BRANCH", 100, 260, 280),
        L("MATARACIT-CRM2BR", 320, 720, 280),
        L("DATE", 100, 230, 400),
        L("02/11/26", 260, 480, 400),
        L("TIME", 520, 650, 400),
        L("19:28", 680, 820, 400),
        L("TERMINAL ID", 860, 1100, 400),
        L("RMATCIT2HT", 1130, 1400, 400),
        L("TRACE", 100, 250, 500),
        L("2197", 300, 420, 500),
        L("TRANSACTION CARDLESS DEPOSIT", 100, 900, 650),
        L("ACCOUNT NUMBER 1001096962", 100, 750, 850),
        L("CUSTOMER NAME LAK ARTHA SERVICES", 100, 950, 950),
        L("MOBILE NO.", 100, 330, 1100),
        L("ACC0UNT NUMBER1001096962", 360, 920, 1100, 0.70),
        L("SOURCE OF FUNDS UNKNONN", 100, 800, 1250),
        L("NOTES", 150, 300, 1500),
        L("VALUE", 380, 530, 1500),
        L("AMOUNT", 720, 920, 1500),
        L("4", 210, 250, 1570),
        L("LKR 1,000.00", 350, 600, 1570),
        L("4,000.00", 730, 940, 1570),
        L("DEPOSIT AMOUNT", 100, 430, 1640),
        L("LKR", 500, 580, 1640),
        L("4,000.00", 730, 940, 1640),
        # 分栏直读曾把总额带误生成为第二张纸币行。
        L("1", 210, 250, 1642, 0.70),
        L("LKR 10,000.00", 350, 640, 1642, 0.70),
        L("TRANSACTION STATUS SUCCESSFUL", 100, 900, 1720),
    ]

    r = extract(lines)

    assert r.fields["BRANCH"] == "MATARACIT-CRM2BR"
    assert r.fields["CUSTOMER NAME"] == "LAK ARTHA SERVICES"
    assert r.fields["SOURCE OF FUNDS"] == "UNKNOWN"
    assert r.fields.get("MOBILE NO.") in (None, "")
    assert r.fields["NOTES"] == "4"
    assert r.fields["VALUE"] == "LKR 1,000.00"
    assert r.fields["AMOUNT"] == "4,000.00"
    assert r.fields["DEPOSIT AMOUNT"] == "LKR 4,000.00"
    assert r.amount == 4000.0
    assert r.warnings == []


def test_cdm_recovers_narration_when_label_and_value_are_fused():
    lines = _make(
        [
            ("COMMERCIAL BANK", 100),
            ("TRANSACTION CARDLESS DEPOSIT", 200),
            ("ACCOUNT NUMBER 1001096962", 300),
            ("CUSTOMER NAME LAK ARTHA SERVICES", 400),
            ("NARRATIONBKS47D", 500),
            ("DEPOSIT AMOUNT LKR 5,000.00", 600),
            ("TRANSACTION STATUS SUCCESSFUL", 700),
        ]
    )

    r = extract(lines)

    assert r.fields["NARRATION"] == "BKS47D"


def test_cdm_keeps_total_that_is_also_a_common_denomination():
    """4×500 + 3×1000 = 5000；总额虽等于常见面额，也不能被当作 VALUE 删除。"""
    L = lambda txt, x0, x1, y: _lr(txt, x0, y - 16, x1, y + 16)
    lines = [
        L("COMMERCIAL BANK", 100, 500, 100),
        L("TRANSACTION CARDLESS DEPOSIT", 100, 900, 300),
        L("NOTES", 150, 300, 500),
        L("VALUE", 380, 530, 500),
        L("AMOUNT", 720, 920, 500),
        L("4", 210, 250, 570),
        L("LKR 500.00", 350, 600, 570),
        L("2,000.00", 730, 940, 570),
        L("3", 210, 250, 630),
        L("LKR 1,000.00", 350, 620, 630),
        L("3,000.00", 730, 940, 630),
        L("DEPOSIT AMOUNT", 100, 430, 710),
        L("LKR", 500, 580, 710),
        L("5,000.00", 730, 940, 710),
        L("TRANSACTION STATUS SUCCESSFUL", 100, 900, 800),
    ]

    r = extract(lines)

    assert r.fields["NOTES"] == "4 | 3"
    assert r.fields["VALUE"] == "LKR 500.00 | LKR 1,000.00"
    assert r.fields["AMOUNT"] == "2,000.00 | 3,000.00"
    assert r.fields["DEPOSIT AMOUNT"] == "LKR 5,000.00"
    assert r.amount == 5000.0
    assert r.warnings == []


def test_cdm_sum_amount_column_when_value_col_missing():
    """VALUE 列漏 5000 但 AMOUNT 列有 400+1000+10000 时，加总得 11400。"""
    L = lambda txt, x0, x1, y: _lr(txt, x0, y - 16, x1, y + 16)
    lines = [
        L("DATE", 500, 682, 1280),
        L("02/11/26", 500, 843, 1360),
        L("TIME", 981, 1157, 1260),
        L("08:03", 983, 1193, 1340),
        L("TRACE", 513, 734, 1500),
        L("3528", 999, 1183, 1480),
        L("TRANSACTION", 533, 997, 1720),
        L("CARDLESS DEPOSIT", 1148, 1866, 1720),
        L("NOTES", 604, 831, 2880),
        L("VALUE", 979, 1198, 2860),
        L("AMOUNT", 1873, 2131, 2800),
        L("4", 829, 881, 3040),
        L("100.00", 1238, 1493, 3020),
        L("400.00", 1888, 2156, 2980),
        L("1", 833, 890, 3130),
        L("1,000.00", 1813, 2160, 3070),
        L("2", 847, 890, 3230),
        L("10,000.00", 1813, 2160, 3170),
        L("LKR", 1413, 1561, 3350),
    ]
    r = extract(lines)
    assert r.amount == 11400.0
    assert "11,400.00" in str(r.fields.get("DEPOSIT AMOUNT") or "").replace(" ", "")


def test_cdm_sum_fused_direct_amount_rows_when_total_reads_as_400():
    """NAWALAPI 实际回传：总额 11,400 被读成 400，粘连行仍证明三行合计 11,400。"""
    L = lambda txt, x0, x1, y, conf=0.9: _lr(
        txt, x0, y - 20, x1, y + 20, conf
    )
    lines = [
        L("DATE", 500, 682, 1280),
        L("02/11/26", 500, 843, 1360),
        L("TIME", 981, 1157, 1260),
        L("08:03", 983, 1193, 1340),
        L("TRACE", 513, 734, 1500),
        L("3528", 999, 1183, 1480),
        L("NUMBER1001096962", 110, 2305, 1840, 0.81),
        L("CUSTOMFR NAME LAK ARTHA SERVICE", 110, 2305, 2000, 0.86),
        L("SOURCEFFUNDNN", 110, 2305, 2700, 0.76),
        L("UNKNOWN", 1250, 1900, 2700, 0.91),
        L("NOTES", 604, 831, 2900),
        L("VALUE", 979, 1198, 2880),
        L("AMOUNT", 1873, 2131, 2820),
        L("4", 829, 881, 3060),
        L("1", 833, 890, 3150),
        L("2", 847, 890, 3230),
        L("400.00", 1888, 2156, 2970, 0.99),
        L("0400.00", 1028, 2717, 2970, 0.83),
        L("10000400.00", 1028, 2717, 2970, 0.82),
        L("1.000.00", 1813, 2160, 3070, 0.99),
        L("KR00.001.000.00", 1028, 2717, 3070, 0.81),
        L("R500.0010.000.00", 1028, 2717, 3170, 0.86),
        L("KR5000.0010.000.00", 1028, 2717, 3170, 0.83),
        L("00.0010.000.0", 1028, 2717, 3170, 0.83),
        L("LKR", 1413, 1561, 3350, 0.99),
        L("OUNTLKR.400.", 1028, 2717, 3340, 0.84),
        L("1", 327, 367, 3400, 0.82),  # 表格下方噪声，不应导致明细行数失配
        L("TION STATUSSUCCESSFUL", 1028, 2717, 3500, 0.87),
    ]

    r = extract(lines)

    assert r.amount == 11400.0
    assert r.fields["DEPOSIT AMOUNT"] == "11,400.00"
    assert r.fields["ACCOUNT NUMBER"] == "1001096962"
    assert r.fields["SOURCE OF FUNDS"] == "UNKNOWN"
    assert "NARRATION" not in r.fields
    assert "MOBILE NO." not in r.fields


def test_cdm_nawalapi_direct_cells_build_three_breakdown_rows():
    """NAWALAPI 单元格直读：容忍 KR/TKR 币种残片、粘连 VALUE+AMOUNT 和表外数字。"""
    L = lambda txt, x0, x1, y, conf=0.95: _lr(
        txt, x0, y - 20, x1, y + 20, conf
    )
    lines = [
        L("COMMERCIAL BANK", 500, 1700, 800),
        L("CARDLESS DEPOSIT", 500, 1300, 1700),
        L("NOTES", 604, 831, 2913),
        L("VALUE", 979, 1198, 2880),
        L("AMOUNT", 1873, 2131, 2804),
        L("4", 829, 881, 3065),
        L("1", 833, 890, 3149),
        L("2", 847, 895, 3232),
        L("KR100.00", 896, 1561, 3029),
        L("KR1.000.00", 896, 1561, 3115),
        L("TKR5.000.00", 896, 1561, 3196),
        L("400.00", 1888, 2156, 2968, 0.99),
        L("1.000.00", 1813, 2160, 3068, 0.99),
        L("5000.0010.000.00", 1031, 2714, 3171, 0.89),
        L("LKR", 1413, 1561, 3343, 0.99),
        L("1", 327, 367, 3396, 0.82),
        L("TRANSACTION STATUS SUCCESSFUL", 1031, 2714, 3500),
    ]

    r = extract(lines)

    assert [(row.quantity, row.denomination, row.amount) for row in r.deposit_breakdown] == [
        (4, 100.0, 400.0),
        (1, 1000.0, 1000.0),
        (2, 5000.0, 10000.0),
    ]
    assert r.fields["NOTES"] == "4 | 1 | 2"
    assert r.fields["VALUE"] == "LKR 100.00 | LKR 1,000.00 | LKR 5,000.00"
    assert r.fields["AMOUNT"] == "400.00 | 1,000.00 | 10,000.00"
    assert r.fields["DEPOSIT AMOUNT"] == "11,400.00"


def test_madawala_cdm_typed_fields_single_row_breakdown_and_rm_branch():
    """MADAWALA：字段类型纠错、客户名防错位、RM 网点和单行纸币明细。"""
    L = lambda txt, x0, x1, y, conf=0.95: _lr(
        txt, x0, y - 10, x1, y + 10, conf
    )
    lines = [
        L("COMMERCIAL BANK OF CEYLON PLC", 295, 500, 414),
        L("MADAWALA-CRMI RM", 345, 465, 442),
        L("DATE", 274, 310, 478),
        L("02/11/26", 274, 330, 496),
        L("TIME", 357, 390, 478),
        L("16:19", 357, 395, 496),
        L("TERMINAL ID", 433, 510, 478),
        L("ORMADAWIHT", 433, 515, 496),  # 机号位 1 被 OCR 读成 I
        L("TRACE", 273, 310, 520),
        L("6084", 356, 390, 520),
        L("TRANSACTION", 270, 355, 560),
        L("CARDLESS DEPOSIT", 380, 505, 560),
        L("ACCOUNT NUMBER", 270, 370, 587),
        L("1001096962", 380, 455, 587),
        L("CUSTOMER NAME", 270, 365, 615),
        L("LAK ARTHA SERVICES", 380, 510, 615, 0.82),
        L("NARRAT ION : BK$47D", 267, 430, 653, 0.98),
        L("MOBILE NO.", 267, 340, 683),
        L("SOURCE OF FUNDS", 265, 375, 713),
        L("UNKNOWN", 380, 445, 713),
        L("NOTES", 260, 310, 755),
        L("VALUE", 325, 370, 755),
        L("AMOUNT", 485, 540, 755),
        L("1", 295, 305, 786),
        L("LKR 5,000.00", 325, 415, 786),
        L("5,000.00", 470, 535, 795),
        L("DEPOSIT AMOUNT", 258, 365, 815),
        L("LKR", 370, 392, 823),
        L("000.00", 395, 535, 823),  # 总额左侧数字被裁掉，完整明细可校验恢复
        L("TRANSACTION STATUS", 275, 410, 850),
        L("SUCCESSFUL", 430, 510, 850),
    ]

    r = extract(lines)

    assert r.fields["CUSTOMER NAME"] == "LAK ARTHA SERVICES"
    assert r.fields["NARRATION"] == "BKS47D"
    assert r.fields["TERMINAL ID"] == "ORMADAW1HT"
    assert r.fields["BRANCH"] == "MADAWALA-CRM1 RM"
    assert r.fields["NOTES"] == "1"
    assert r.fields["VALUE"] == "LKR 5,000.00"
    assert r.fields["AMOUNT"] == "5,000.00"
    assert r.fields["DEPOSIT AMOUNT"] == "LKR 5,000.00"
    assert r.fields["TRANSACTION STATUS"] == "SUCCESSFUL"
    assert len(r.deposit_breakdown) == 1
    assert r.deposit_breakdown[0].quantity == 1
    assert r.deposit_breakdown[0].denomination == 5000.0
    assert r.deposit_breakdown[0].amount == 5000.0
    assert not r.warnings


def test_cdm_customer_name_never_backfills_narration_label():
    """户名漏读时宁可缺失，也不能把下一行 NARRAT1ON 值回填为户名。"""
    rows = [
        ("COMMERCIAL BANK OF CEYLON PLC", 100),
        ("TRANSACTION CARDLESS DEPOSIT", 200),
        ("ACCOUNT NUMBER 1001096962", 260),
        ("CUSTOMER NAME", 320),
        ("NARRAT1ON:BKS47D", 380),
        ("SOURCE OF FUNDS UNKNOWN", 440),
    ]

    r = extract(_make(rows))

    assert r.fields.get("CUSTOMER NAME") != "NARRAT1ON:BKS47D"
    assert r.payee.name != "NARRAT1ON:BKS47D"


def test_cdm_breakdown_mismatch_keeps_ocr_values_and_warns():
    """明细不一致时保留 OCR 的行金额和总额，只告警，不静默改写。"""
    L = lambda txt, x0, x1, y: _lr(txt, x0, y - 10, x1, y + 10)
    lines = [
        L("CARDLESS DEPOSIT", 350, 500, 560),
        L("NOTES", 260, 310, 755),
        L("VALUE", 325, 370, 755),
        L("AMOUNT", 485, 540, 755),
        L("1", 295, 305, 786),
        L("LKR 5,000.00", 325, 415, 786),
        L("4,500.00", 470, 535, 795),
        L("DEPOSIT AMOUNT", 258, 365, 815),
        L("LKR 5,000.00", 395, 535, 823),
    ]

    r = extract(lines)

    assert r.amount == 5000.0
    assert r.deposit_breakdown[0].amount == 4500.0
    assert any("纸币明细校验不一致" in warning for warning in r.warnings)
    assert any("存款金额校验不一致" in warning for warning in r.warnings)


def test_cdm_deposit_label_must_not_take_nearest_row_amount():
    """DEPOSIT AMOUNT 标签右侧若最近是行小计 400，应改取更大的 11,400。"""
    L = lambda txt, x0, x1, y: _lr(txt, x0, y - 16, x1, y + 16)
    lines = [
        L("DATE", 500, 682, 1280),
        L("02/11/26", 500, 843, 1360),
        L("TIME", 981, 1157, 1260),
        L("08:03", 983, 1193, 1340),
        L("TERMINAL ID", 1500, 1940, 1260),
        L("RNAWLPI1HT", 1500, 1900, 1340),
        L("TRACE", 513, 734, 1500),
        L("3528", 999, 1183, 1480),
        L("TRANSACTION", 575, 1044, 1650),
        L("CARDLESS DEPOSIT", 1120, 1866, 1650),
        L("ACCOUNT NUMBER: 1001096962", 575, 1628, 1800),
        L("CUSTOMER NAME :LAK ARTHA SERVICES", 575, 1914, 1950),
        L("NOTES", 604, 831, 2900),
        L("VALUE", 979, 1198, 2880),
        L("AMOUNT", 1873, 2131, 2820),
        L("4", 829, 881, 3060),
        L("LKR 100.00", 989, 1493, 3040),
        L("400.00", 1888, 2156, 2980),
        L("1", 833, 890, 3150),
        L("LKR 1,000.00", 989, 1493, 3130),
        L("1,000.00", 1813, 2160, 3070),
        L("2", 847, 890, 3230),
        L("LKR 5,000.00", 989, 1493, 3210),
        L("10,000.00", 1813, 2160, 3150),
        L("DEPOSIT AMOUNT", 600, 1100, 3350),
        L("LKR", 1200, 1350, 3350),
        _lr("400.00", 1400, 3334, 1650, 3366, 0.95),  # 近邻误读
        _lr("11,400.00", 1700, 3344, 2100, 3376, 0.99),
        L("TRANSACTION STATUS", 600, 1100, 3500),
        L("SUCCESSFUL", 1200, 1600, 3500),
        L("NAWALAPI-CRM1 BR", 900, 1600, 900),
        L("COMMERCIAL BANK OF CEYLON PLC", 600, 1800, 750),
    ]
    r = extract(lines)

    assert r.amount == 11400.0
    assert "11,400.00" in str(r.fields.get("DEPOSIT AMOUNT") or "").replace(" ", "")
    assert r.fields.get("ACCOUNT NUMBER") == "1001096962"
    assert r.payee.account == "1001096962"


def test_cdm_missing_deposit_label_recovers_notes_band_amount():
    """MAHARAGA：OCR 漏掉 DEPOSIT AMOUNT 标签，但仍有 NOTES 表与 15.000.00。"""
    lines = [
        _lr("DATE", 549, 1103, 743, 1190),
        _lr("30/10/26", 552, 1186, 909, 1289),
        _lr("TIME", 1057, 1117, 1236, 1208),
        _lr("17:19", 1060, 1195, 1271, 1284),
        _lr("TERMINAL ID", 1500, 1125, 1943, 1200),
        _lr("RMAHARA3HT", 1499, 1205, 1906, 1288),
        _lr("TRACE", 566, 1352, 781, 1437),
        _lr("5253", 1057, 1354, 1244, 1446),
        _lr("TRANSACTION", 575, 1600, 1044, 1671),
        _lr(": CARDLESS DEPOSIT", 1120, 1604, 1866, 1675),
        _lr("ACC0UNT NUMBER: 1001096962", 575, 1763, 1628, 1834),
        _lr("CUSTOMER NAME :LAK ARTHA SERVICES", 575, 1913, 1914, 1996),
        _lr("MAHARAGA-CRM3 BR", 973, 879, 1620, 976),
        _lr("NOTES", 600, 2770, 850, 2860),
        _lr("VALUE", 964, 2777, 1192, 2869),
        _lr("AMOUNT", 1831, 2716, 2085, 2814),
        _lr("3", 810, 2967, 878, 3058),
        _lr("LKR", 1360, 3052, 1509, 3137),
        _lr("15.000.00", 1723, 2866, 2085, 2963, 0.989),
        _lr("15.000.00", 1728, 3020, 2081, 3109, 0.990),
        _lr("COMMERCIAL BANK OF CEYLON PLC", 683, 708, 1859, 813),
    ]
    r = extract(lines)
    assert r.amount == 15000.0
    assert "15,000.00" in str(r.fields.get("DEPOSIT AMOUNT") or "").replace(" ", "")
    assert r.fields["ACCOUNT NUMBER"] == "1001096962"
    assert r.fields["BRANCH"] == "MAHARAGA-CRM3 BR"


def test_cdm_rotated_deposit_amount_not_denom_face():
    """竖排 KANDANA CDM：DEPOSIT AMOUNT 总额 10,200，不得误取面额表 5,000。"""
    lines = [
        _lr("DATE", 1109, 1309, 1169, 1464),
        _lr("30/10/26", 1151, 1188, 1238, 1461),
        _lr("TIME", 1105, 947, 1169, 1084),
        _lr("18:03", 1165, 924, 1225, 1084),
        _lr("TERMINAL ID", 1087, 408, 1161, 748),
        _lr("RKANDAN2HT", 1142, 436, 1230, 762),
        _lr("TRACE", 1289, 1274, 1348, 1446),
        _lr("1731", 1280, 955, 1344, 1079),
        _lr("TRANSACTION", 1455, 1036, 1536, 1451),
        _lr("CARDLESS DEPOSIT", 1446, 465, 1528, 982),
        _lr("ACCOUNT NUMBER:1001096962", 1570, 628, 1651, 1451),
        _lr("CUSTOMER NAME :LAK ARTHA SERVICES", 1676, 425, 1775, 1456),
        _lr("NARRAT1ON:0784535930", 1873, 823, 1946, 1446),
        _lr("SOURCE OF FUNDS: UNKNOWN", 2154, 722, 2253, 1447),
        _lr("NOTES", 2364, 1274, 2428, 1446),
        _lr("VALUE", 2355, 1004, 2419, 1168),
        _lr("AMOUNT", 2334, 292, 2411, 495),
        _lr("100.00", 2475, 787, 2539, 982),
        _lr("200.00", 2463, 277, 2540, 492),
        _lr("LKR 5.000.00", 2520, 777, 2612, 1169, 0.941),
        _lr("10,000.00", 2516, 281, 2604, 572, 0.932),
        _lr("DEPOSIT AMOUNT:", 2658, 979, 2740, 1451, 0.961),
        _lr("LKR", 2658, 752, 2722, 858, 0.998),
        _lr("10.200.00", 2641, 271, 2723, 576, 0.945),
        _lr("TRANSACTION STATUS", 2773, 745, 2864, 1345),
        _lr("SUCCESSFUL", 2778, 380, 2837, 712),
        _lr("THANK YOU FOR BANKING WITH US", 2828, 386, 2928, 1328),
        _lr("KANDANA-CRM2 BR", 917, 641, 990, 1159),
        _lr("COMMERCIAL BANK OF CEYLON PLC", 789, 465, 879, 1376),
    ]
    r = extract(lines)
    assert r.amount == 10200.0
    assert "10,200.00" in str(r.fields.get("DEPOSIT AMOUNT") or "").replace(" ", "")
    assert r.fields.get("DEPOSIT AMOUNT") != "5,000.00"
    assert r.fields["ACCOUNT NUMBER"] == "1001096962"
    assert r.fields["TRANSACTION"] == "CARDLESS DEPOSIT"
    assert r.fields["TRANSACTION STATUS"] == "SUCCESSFUL"
    assert "THANK YOU" not in str(r.fields.get("TRANSACTION STATUS") or "")


def test_ntb_description_strips_watermark_junk():
    """NTB：水印把 Description 粘成 NatiPU8QAW / 3 Nat PU8QAW 时，应保留短码 PU8QAW。"""
    lines = [
        _lr("Transaction summary", 379, 196, 818, 237),
        _lr("LKR 6,600.00", 482, 364, 716, 398),
        _lr("Fund transfer", 493, 415, 709, 444),
        _lr("From account", 58, 531, 285, 560),
        _lr("XXXXXXXX9246", 902, 531, 1142, 560),
        _lr("To account", 58, 598, 242, 627),
        _lr("1001096962", 960, 596, 1142, 625),
        _lr("To account name", 58, 662, 344, 693),
        _lr("Lak Artha services", 852, 661, 1140, 690),
        _lr("Bank", 56, 724, 143, 761),
        _lr("Commercial Bank PLC", 788, 727, 1139, 756),
        _lr("Service charge", 58, 789, 298, 828),
        _lr("LKR 25.00", 992, 789, 1144, 825),
        _lr("Date", 56, 850, 139, 892),
        _lr("30-Oct-2026", 934, 855, 1142, 884),
        _lr("Time", 55, 919, 141, 956),
        _lr("18:55", 1062, 920, 1144, 953),
        _lr("Reference number.", 60, 989, 356, 1018),
        _lr("2630306102752552", 842, 989, 1140, 1012),
        _lr("Status", 56, 1048, 164, 1090),
        _lr("Success", 1009, 1053, 1144, 1084),
        _lr("Description", 58, 1117, 242, 1152),
        _lr("PU8QAW", 1002, 1118, 1144, 1149, 0.999),
        _lr("NatiPU8QAW", 919, 1113, 1146, 1154, 0.996),
        _lr("NationsTrustBank", 642, 1117, 867, 1146, 0.991),
        _lr("NationsTrustBank", 361, 1117, 588, 1146, 0.986),
    ]
    r = extract(lines)
    assert r.bank == "ntb"
    assert r.fields.get("Description") == "PU8QAW"
    assert r.fields.get("Remarks") == "PU8QAW"
    assert "Nati" not in str(r.fields.get("Description") or "")
    assert "Nat" not in str(r.fields.get("Description") or "")
    assert r.fields["To account"] == "1001096962"
    assert r.amount == 6600.0
    # 复检若读成「3 Nat PU8QAW」仍应剥成 PU8QAW
    r2 = extract(lines + [_lr("3 Nat PU8QAW", 900, 1114, 1145, 1152, 0.95)])
    assert r2.fields["Description"] == "PU8QAW"
    assert r2.fields["Remarks"] == "PU8QAW"


def test_peoples_pay_sinhala_positional_fields():
    """僧伽罗语 People's Pay：英文 Pay from/to 标签缺失，按 People's Bank/Commercial Bank 锚点提取。"""
    lines = [
        _lr("O MM CHANDIKA BANDARA WIJERATHNA", 110, 464, 1088, 509),
        _lr("People's Bank", 788, 557, 1093, 602),
        _lr("149200xxxxxxx84", 713, 638, 1093, 697),
        _lr("LKR", 996, 731, 1096, 784),
        _lr("CeG9 CGQ@9", 107, 990, 576, 1045),
        _lr("LAK ARTHA SCVICE. PVT LTD", 402, 1124, 1087, 1169),
        _lr("Commercial Bank PLC", 613, 1216, 1090, 1261),
        _lr("1001096962", 793, 1306, 1090, 1359),
        _lr("9gC(LKR)", 104, 1570, 414, 1636),
        _lr("5,050.00", 876, 1575, 1090, 1623),
        _lr("Ges", 115, 1815, 225, 1863),
        _lr("GeD (LKR)", 105, 1920, 445, 1987),
        _lr("25.00", 962, 1931, 1096, 1979),
        _lr("G3y6Osi qQ3o ge @cC(LKR) 5,075.00", 107, 2010, 1096, 2077),
        _lr("Eocs a gSea", 115, 2248, 525, 2311),
        _lr("2026-10-30 14:17:13", 646, 2256, 1090, 2301),
    ]
    r = extract(lines)

    assert r.bank == "peoples_bank"
    assert r.payer.name == "MM CHANDIKA BANDARA WIJERATHNA"
    assert r.payer.bank == "People's Bank"
    assert r.payer.account == "149200xxxxxxx84"
    assert r.payee.name == "Lak Artha (Pvt) Ltd"
    assert r.payee.bank == "Commercial Bank PLC"
    assert r.payee.account == "1001096962"
    assert r.amount == 5050.0
    assert r.fee == 25.0
    assert r.total_debit == 5075.0
    assert r.datetime == "2026-10-30T14:17:13"
    assert r.fields["Payer Bank"] == "People's Bank"
    assert r.fields["Payer Bank"] != "PLC"
    assert r.fields["Amount (LKR)"] == "5,050.00"
    assert r.fields["Fee Amount (LKR)"] == "25.00"
    assert r.fields["Total debit amount (LKR)"] == "5,075.00"
    assert r.fields["Date & Time"] == "2026-10-30 14:17:13"


def test_peoples_pay_remarks_skip_duplicate_hint_lines():
    from repayment_slip_ocr.extractor import _extract_remarks, _looks_like_remarks_hint

    assert _looks_like_remarks_hint("Remarks-Max16 characters")
    for value in ("QDDA4Y, 891032072V", "ketheswary 907313689v", "December 1"):
        lines = [
            _lr("People's Bank", 50, 100, 250, 130),
            _lr("Pay to", 50, 200, 180, 230),
            _lr("Amount (LKR)", 50, 300, 250, 330),
            _lr("1,000.00", 500, 300, 650, 330),
            _lr("Trace No", 50, 400, 200, 430),
            _lr("Remarks - Max 16 characters", 50, 500, 500, 530),
            _lr("Remarks-Max16 characters", 52, 504, 498, 534),
            _lr(value, 50, 560, 420, 590),
        ]
        assert _extract_remarks(lines) == value
        assert extract(lines).fields["Remarks"] == value
    assert _extract_remarks(lines[:-1]) is None
    assert not extract(lines[:-1]).fields.get("Remarks")


def test_peoples_pay_sinhala_name_below_currency_and_trace():
    lines = [
        _lr("rs32s86n m6 am", 100, 100, 600, 145),
        _lr("People's Bank", 700, 300, 1000, 345),
        _lr("195200*******22", 700, 370, 1000, 415),
        _lr("LKR", 900, 440, 1000, 485),
        _lr("HT NILANTHI", 700, 510, 1000, 555),
        _lr("Lak Artha Pvt Ltd", 600, 700, 1000, 745),
        _lr("Commercial Bank PLC", 600, 770, 1000, 815),
        _lr("1001096962", 700, 840, 1000, 885),
        _lr("5,050.00", 750, 1050, 1000, 1095),
        _lr("25.00", 850, 1120, 1000, 1165),
        _lr("5,075.00", 750, 1190, 1000, 1235),
        _lr("2026-12-01 10:10:00", 650, 1400, 1000, 1445),
        _lr("2026120100116914", 650, 1500, 1000, 1545),
    ]
    result = extract(lines)
    assert result.payer.name == "HT NILANTHI"
    assert result.fields["Payer Name"] == "HT NILANTHI"
    assert result.payer.account == "195200*******22"
    assert result.fields["Trace No"] == "2026120100116914"
    assert result.trace_no == "2026120100116914"
    from repayment_slip_ocr.extractor import _extract_peoples_pay_positional
    _, _, no_date_fields = _extract_peoples_pay_positional(
        [line for line in lines if line.text != "2026-12-01 10:10:00"]
    )
    assert "Trace No" not in no_date_fields


def test_peoples_pay_sinhala_prefers_uppercase_payer_over_ocr_label_noise():
    from repayment_slip_ocr.extractor import _extract_peoples_pay_positional

    lines = [
        _lr("People's Bank", 800, 871, 1108, 927),
        _lr("195200*******22", 726, 942, 1109, 1018),
        _lr("Goye ee", 108, 1042, 587, 1097, 0.54),
        _lr("LKR", 1000, 1042, 1108, 1105),
        _lr("HT NILANTHIE", 800, 1137, 1100, 1192, 0.926),
        _lr("HT NILANTHI", 808, 1141, 1108, 1196, 0.974),
        _lr("Ssy gocs", 100, 1320, 580, 1385, 0.55),
        _lr("Lak Artha", 856, 1468, 1113, 1545),
        _lr("Commercial Bank PLC", 617, 1568, 1108, 1624),
        _lr("1001096962", 792, 1651, 1100, 1707),
        _lr("1,620.00", 900, 1881, 1112, 1945),
        _lr("25.00", 971, 2238, 1100, 2281),
        _lr("2026/12/01 16:37:21", 562, 2535, 1092, 2590),
        _lr("2026120100116914", 638, 2768, 1092, 2824),
    ]
    result = extract(lines)
    assert result.fields["Payer Name"] == "HT NILANTHI"
    assert result.payer.name == "HT NILANTHI"
    assert result.fields["Payer Account No"] == "195200*******22"
    assert result.fields["Payee Account No"] == "1001096962"
    payer, _, _ = _extract_peoples_pay_positional(
        [ln for ln in lines if ln.text not in {"HT NILANTHI", "HT NILANTHIE"}]
    )
    assert payer.name is None


def test_peoples_web_interbank_transfer_fields():
    rows = [
        ("INTERBANK FUND TRANSFER", None),
        ("digital.peoplesbank.lk", None),
        ("Reference Number", "2026120100116914"),
        ("From Account", "LKR 018-2-001-1-0039684"),
        ("Payment Option", "LANKAPAY - ONLINE"),
        ("Beneficiary Account Bank", "Commercial Bank PLC"),
        ("Beneficiary Account Branch", "Colombo"),
        ("Beneficiary Account Number", "1001096962"),
        ("Beneficiary Account Name", "Lak artha"),
        ("Transfer Amount", "LKR 2,211.00"),
        ("Transaction Date &Time", "01/12/2026 10:32:00"),
        ("Debit Amount", "LKR 2,211.00"),
        ("Total Debit Amount", "LKR 2,236.00"),
        ("Remarks", "December 1"),
        ("Fee and Charges", None),
        ("Lankapay", "LKR 25.00"),
        ("Total", "LKR 25.00"),
    ]
    lines = []
    for index, (label, value) in enumerate(rows):
        y = 100 + index * 90
        lines.append(_lr(label, 50, y, 450, y + 25))
        if value:
            lines.append(_lr(value, 50, y + 35, 500, y + 60))
    result = extract(lines)
    assert result.bank == "peoples_bank"
    assert result.fields["From Account"] == "LKR 018-2-001-1-0039684"
    assert result.payer.account == "LKR 018-2-001-1-0039684"
    assert result.payee.name == "Lak artha"
    assert result.payee.account == "1001096962"
    assert result.payee.bank == "Commercial Bank PLC"
    assert (result.amount, result.fee, result.total_debit) == (2211.0, 25.0, 2236.0)
    assert result.datetime == "2026-12-01T10:32:00"
    assert result.fields["Reference Number"] == "2026120100116914"
    assert result.fields["Remarks"] == "December 1"
    incomplete = extract([line for line in lines if line.text not in {"Lak artha", "LKR 25.00"}])
    assert not incomplete.payee.name
    assert incomplete.fee is None


def test_peoples_leasing_touch_preserves_sections_and_timestamp():
    from repayment_slip_ocr.extractor import _find_datetime
    rows = [
        "PEOPLE'S LEASING", "TOUCH", "PAYMENT CONFIRMATION",
        "Reference ID: PLC123456789", "Processed On: 03/12/2026 | 13:54:26",
        "Debited From", "Account Holder: Jane Silva", "Bank: People's Bank",
        "Account No: 123456789", "Currency: LKR", "Settled To",
        "Account/Card Holder: Lak Artha", "Issuing Bank: Commercial Bank PLC",
        "Account/Card No: 1001096962", "Transaction Breakdown",
        "Transaction Amount: LKR 6,100.00", "Service Charge: LKR 25.00",
        "Total Debited: LKR 6,125.00", "Payment Note: repayment",
    ]
    lines = [_lr(text, 50, 100 + i * 70, 900, 145 + i * 70) for i, text in enumerate(rows)]
    result = extract(lines)
    assert result.bank == "peoples_leasing"
    assert result.datetime == "2026-12-03T13:54:26"
    assert result.payer.name == "Jane Silva"
    assert result.payer.account == "123456789"
    assert result.payee.account == "1001096962"
    assert result.payee.bank == "Commercial Bank PLC"
    assert (result.amount, result.fee, result.total_debit) == (6100.0, 25.0, 6125.0)
    assert result.fields["Reference ID"] == "PLC123456789"
    assert result.fields["Remarks"] == "repayment"
    assert _find_datetime([_lr("Processed On: 03/12/2026 | 13:54:26", 50, 100, 900, 145)]) == "2026-12-03T13:54:26"


def test_peoples_bank_email_keeps_reference_and_masked_account_distinct():
    rows = [
        "Greetings from People's Bank",
        "The following Interbank Transfer to your account is successful:",
        "Transfer Date : 03/12/2026",
        "Reference No. : REF123456",
        "From : Jane Silva",
        "To Account No. : 1**962",
        "Amount : LKR 5,000.00",
        "Payment Mode : LANKAPAY",
        "Bank Name : Commercial Bank PLC",
        "Remark : 198502504877",
    ]
    lines = [_lr(text, 50, 100 + i * 70, 950, 145 + i * 70) for i, text in enumerate(rows)]
    result = extract(lines)
    assert result.bank == "peoples_bank"
    assert result.payer.name == "Jane Silva"
    assert result.payee.account == "1**962"
    assert result.payee.bank == "Commercial Bank PLC"
    assert result.fields["Reference No."] == "REF123456"
    assert result.fields["Remark"] == "198502504877"
    assert result.fields["Remarks"] == "198502504877"
    assert result.amount == 5000.0


def test_peoples_bank_email_strips_colons_from_separate_value_boxes():
    lines = [_lr("Greetings from People's Bank", 50, 50, 500, 80)]
    pairs = [
        ("Transfer Date", ": 2026-12-03 09:27"),
        ("Reference No.", ": 2612032429842807"),
        ("From", ": G RAJESHKANNA"),
        ("To Account No.", ": 1**962"),
        ("Amount", ": LKR 2985.00"),
        ("Payment Mode", ": LANKAPAY - ONLINE"),
        ("Bank Name", ": Commercial Bank PLC"),
        ("Remark", ": 198502504877"),
    ]
    for index, (label, value) in enumerate(pairs):
        y = 150 + index * 60
        lines += [_lr(label, 50, y, 230, y + 30), _lr(value, 300, y, 700, y + 30)]
    result = extract(lines)
    assert result.fields["From"] == "G RAJESHKANNA"
    assert result.fields["Amount"] == "LKR 2985.00"
    assert result.fields["Bank Name"] == "Commercial Bank PLC"
    assert result.fields["Remark"] == result.fields["Remarks"] == "198502504877"
    assert result.payer.name == "G RAJESHKANNA"
    assert result.payee.account == "1**962"
    assert result.payee.bank == "Commercial Bank PLC"
    assert result.amount == 2985.0


def test_money_normalization_currency_and_peoples_pay_missing_total():
    from repayment_slip_ocr.extractor import _normalize_money_fields

    fields = _normalize_money_fields({
        "Amount": "11.225.00", "Debit Amount": "LKR6.125.00", "Account Currency": "LRR",
    })
    assert fields == {"Amount": "11,225.00", "Debit Amount": "LKR 6,125.00", "Account Currency": "LKR"}
    lines = [
        _lr("People's Bank", 50, 100, 250, 130),
        _lr("Pay to", 50, 200, 180, 230),
        _lr("Amount (LKR)", 50, 300, 250, 330),
        _lr("6,100.00", 500, 300, 650, 330),
        _lr("Fee Amount (LKR)", 50, 400, 300, 430),
        _lr("25.00", 500, 400, 650, 430),
        _lr("Trace No", 50, 500, 200, 530),
    ]
    result = extract(lines)
    assert result.fields["Total debit amount (LKR)"] == "6,125.00"
    assert result.total_debit == 6125.0
    account_lines = [
        _lr("People's Bank", 50, 100, 250, 130),
        _lr("Pay from", 50, 200, 180, 230),
        _lr("Account Currency", 50, 300, 300, 330),
        _lr("LRR", 500, 300, 650, 330),
        _lr("Pay to", 50, 400, 180, 430),
        _lr("Amount (LKR)", 50, 500, 300, 530),
        _lr("6,100.00", 500, 500, 650, 530),
    ]
    assert extract(account_lines).fields["Account Currency"] == "LKR"


def test_peoples_otp_from_account_does_not_consume_following_name():
    lines = [
        _lr("PEOPLE'S BANK", 50, 100, 400, 130),
        _lr("One Time Transfer", 50, 150, 400, 180),
        _lr("ACKNOWLEDGEMENT", 50, 200, 400, 230),
        _lr("From Account", 50, 300, 400, 330),
        _lr("LKR 228-2-001-6-0028780", 50, 340, 480, 370),
        _lr("MM GEETHANJAYA HASAN", 50, 375, 480, 405),
        _lr("Beneficiary Account Number", 50, 440, 500, 470),
        _lr("1001096962", 50, 480, 300, 510),
        _lr("Transfer Amount", 50, 550, 400, 580),
        _lr("LKR 1,000.00", 50, 590, 400, 620),
    ]
    result = extract(lines)
    assert result.fields["From Account"] == "LKR 228-2-001-6-0028780"
    assert result.payer.account == "LKR 228-2-001-6-0028780"
    assert result.payer.name == "MM GEETHANJAYA HASAN"


def test_union_ubgo_fund_transfer_receipt():
    """Union Bank UBgo FUND TRANSFER RECEIPT：冒号字段 + Amount 上下 + 收款行居中。"""
    lines = [
        _lr("UNIONBANK", 155, 65, 591, 117),
        _lr("UBgO", 931, 43, 1128, 136),
        _lr("FUND TRANSFER RECEIPT", 161, 232, 1066, 287),
        _lr("Amount", 519, 389, 674, 435),
        _lr("LKR 5,000.00", 384, 456, 800, 514),
        _lr("COMMERCIAL BANK OF CEYLON PLC", 245, 545, 945, 575),
        _lr("Transaction Status:Success", 64, 620, 473, 652),
        _lr("Paid From:", 64, 704, 230, 734),
        _lr("***6011", 353, 700, 454, 736),
        _lr("Pay To: 1001096962", 63, 765, 365, 806),
        _lr("Branch: -", 57, 832, 187, 868),
        _lr("Beneficiary Name: Lak artha.", 61, 901, 454, 931),
        _lr("Service Charge: LKR 25.00", 62, 971, 454, 1001),
        _lr("Remarks: UBGo trnx", 62, 1041, 370, 1071),
        _lr("Date & Time: 02-Nov-2026 | 02:09 PM", 59, 1100, 602, 1137),
        _lr("Reference Number: FC1250140934", 65, 1170, 575, 1205),
        _lr("Union Bank of Colombo PLC", 812, 1511, 1127, 1536),
        _lr("This is a system generated receipt", 61, 1607, 429, 1633),
    ]
    r = extract(lines)

    assert r.bank == "union_bank"
    assert r.amount == 5000.0
    assert r.fee == 25.0
    assert r.total_debit == 5025.0
    assert r.datetime == "2026-11-02T14:09:00"
    assert r.payer.account == "***6011"
    assert r.payer.bank == "Union Bank of Colombo PLC"
    assert r.payee.account == "1001096962"
    assert r.payee.name == "Lak Artha (Pvt) Ltd"
    assert "COMMERCIAL BANK" in (r.payee.bank or "").upper()
    assert r.fields["Amount"] == "LKR 5,000.00"
    assert r.fields["Pay To"] == "1001096962"
    assert r.fields["Paid From"] == "***6011"
    assert r.fields["Service Charge"] == "LKR 25.00"
    assert r.fields["Date & Time"] == "2026-11-02 14:09:00"
    assert r.fields["Reference Number"] == "FC1250140934"
    assert r.fields["Payment Reference"] == "FC1250140934"
    assert r.fields["Status"] == "Success"
    assert r.fields["Remarks"] == "UBGo trnx"
    assert "Branch" not in r.fields  # Branch: - 为空，不得串下一字段


def test_peoples_pay_without_logo_text_still_extracts():
    """People's Pay：Logo/行名 OCR 漏读、标题截成 Transaction confirmat... 时仍应识别。

    仅剩 Pay to + Amount(LKR) + Trace No + Remarks Max 16 characters 版式特征。
    """
    lines = [
        _lr("Transaction confirmat...", 228, 194, 995, 256),
        _lr("Pay to", 95, 470, 268, 539),
        _lr("Name", 98, 589, 239, 642),
        _lr("L.a.k Artha", 834, 592, 1096, 642),
        _lr("Bank Name", 99, 669, 355, 725),
        _lr("Commercial Bank PLC", 617, 678, 1093, 717),
        _lr("Account No", 104, 758, 358, 806),
        _lr("1001096962", 796, 756, 1102, 811),
        _lr("Amount (LKR)", 98, 975, 490, 1036),
        _lr("7,900.00", 897, 975, 1099, 1033),
        _lr("Fee", 96, 1191, 203, 1263),
        _lr("Fee Amount (LKR )", 101, 1308, 528, 1364),
        _lr("25.00", 969, 1311, 1102, 1361),
        _lr("Total debit amount ( LKR )", 101, 1395, 669, 1442),
        _lr("7,925.00", 909, 1392, 1099, 1442),
        _lr("Date & Time", 99, 1603, 416, 1667),
        _lr("2026/10/30 14:21:53", 632, 1614, 1093, 1653),
        _lr("Trace No", 98, 1828, 335, 1886),
        _lr("2026103000769043", 649, 1831, 1096, 1878),
        _lr("Remarks - Max 16 characters", 107, 2053, 848, 2100),
        _lr("loan", 96, 2155, 206, 2221),
    ]
    r = extract(lines)

    assert r.bank == "peoples_bank"
    assert r.doc_type == "payment_confirmation"
    assert r.payee.name == "Lak Artha (Pvt) Ltd"
    assert r.payee.account == "1001096962"
    assert r.payee.bank == "Commercial Bank PLC"
    assert r.amount == 7900.0
    assert r.fee == 25.0
    assert r.total_debit == 7925.0
    assert r.datetime == "2026-10-30T14:21:53"
    assert r.trace_no == "2026103000769043"
    assert r.fields["Amount (LKR)"] == "7,900.00"
    assert r.fields["Fee Amount (LKR)"] == "25.00"
    assert r.fields["Total debit amount (LKR)"] == "7,925.00"
    assert r.fields["Date & Time"] == "2026-10-30 14:21:53"
    assert r.fields["Trace No"] == "2026103000769043"
    assert r.fields["Payee Name"] == "Lak Artha (Pvt) Ltd"
    assert r.fields["Payee Account No"] == "1001096962"
    assert r.fields["Remarks"] == "loan"


def test_peoples_pay_two_column():
    """真实 People's Bank People's Pay 回执：左标右值两栏版式。

    含 pay to 的 Name / Account No 标签漏识别、Remarks 带 "Max 16 characters"
    占位提示且值在下一行等真实情况。
    """
    lines = [
        _lr("PEOPLE'S", 521, 157, 700, 180),
        _lr("Receipt", 506, 369, 600, 400),
        _lr("Your payment has been successfully completed", 71, 578, 700, 610),
        # Pay from
        _lr("Pay from", 86, 759, 180, 790),
        _lr("Bank", 81, 850, 130, 880),
        _lr("People's Bank", 851, 847, 1010, 880),
        _lr("Account No", 90, 922, 190, 950),
        _lr("012200******84", 798, 907, 940, 940),
        _lr("Account Currency", 86, 992, 230, 1020),
        _lr("LKR", 1016, 981, 1050, 1010),
        _lr("Name", 81, 1058, 130, 1085),
        _lr("MS VINDYA NADEESHANI DE SILVA", 491, 1052, 800, 1085),
        # Pay to（Name / Account No 标签漏识别）
        _lr("Pay to", 90, 1266, 180, 1295),
        _lr("Lak Artha (Pvt) Ltd.", 731, 1355, 950, 1385),
        _lr("Bank Name", 90, 1432, 200, 1460),
        _lr("Commercial Bank PLC", 716, 1423, 900, 1455),
        _lr("1001096962", 862, 1495, 960, 1525),
        # 金额 / 时间 / 追踪 / 备注
        _lr("Amount (LKR)", 101, 1708, 250, 1738),
        _lr("7,900.00", 941, 1697, 1020, 1728),
        _lr("Fee", 94, 1914, 130, 1940),
        _lr("Fee Amount (LKR)", 101, 2009, 280, 2039),
        _lr("25.00", 998, 2002, 1040, 2030),
        _lr("Total debit amount (LKR)", 101, 2079, 320, 2110),
        _lr("7,925.00", 952, 2070, 1030, 2100),
        _lr("Date & Time", 101, 2281, 200, 2310),
        _lr("2026/10/08 12:02:53", 739, 2276, 950, 2310),
        _lr("Trace No", 105, 2489, 180, 2515),
        _lr("2026100800600901", 758, 2476, 950, 2510),
        _lr("Remarks - Max 16 characters", 109, 2693, 340, 2720),
        _lr("loan", 109, 2793, 150, 2820),
    ]
    r = extract(lines)

    assert r.bank == "peoples_bank"
    assert r.status == "success"
    assert r.payer.name == "MS VINDYA NADEESHANI DE SILVA"
    assert r.payer.account == "012200******84"
    assert r.payer.bank == "People's Bank"
    assert r.payee.name == "Lak Artha (Pvt) Ltd"
    assert r.payee.account == "1001096962"
    assert r.payee.bank == "Commercial Bank PLC"
    assert r.amount == 7900.0
    assert r.fee == 25.0
    assert r.total_debit == 7925.0
    assert r.datetime == "2026-10-08T12:02:53"
    assert r.references.remarks == "loan"
    assert r.trace_no == "2026100800600901"
    assert r.fields["Payer Name"] == "MS VINDYA NADEESHANI DE SILVA"
    assert r.fields["Payer Bank"] == "People's Bank"
    assert r.fields["Payer Account No"] == "012200******84"
    assert r.fields["Account Currency"] == "LKR"
    assert r.fields["Payee Name"] == "Lak Artha (Pvt) Ltd"
    assert r.fields["Payee Bank"] == "Commercial Bank PLC"
    assert r.fields["Payee Account No"] == "1001096962"
    assert r.fields["Amount (LKR)"] == "7,900.00"
    assert r.fields["Fee Amount (LKR)"] == "25.00"
    assert r.fields["Total debit amount (LKR)"] == "7,925.00"
    assert r.fields["Date & Time"] == "2026-10-08 12:02:53"
    assert r.fields["Trace No"] == "2026100800600901"
    assert r.fields["Remarks"] == "loan"


def test_boc_app_rotated_watermark_filtered():
    """BOC App 回执带斜向水印（如 "-Huyanmin (324)"），不应抢占字段值。"""
    L = lambda txt, x0, x1, y0, y1: OcrLine(
        text=txt, confidence=0.9, box=[[x0, y0], [x1, y0], [x1, y1], [x0, y1]]
    )
    lines = [
        L("Transaction Successful", 502, 971, 114, 165),
        L("Account Information", 58, 402, 521, 562),
        L("Transaction Type", 53, 355, 802, 856),
        L("CASA Transfer", 849, 1111, 813, 864),
        L("Account Number", 53, 344, 876, 925),
        L("1001098982", 892, 1107, 889, 931),
        L("Transfer bank", 51, 292, 946, 993),
        L("Commercial Bank Of Ceylon", 617, 1109, 954, 1005),
        L("Reference/Remarks", 51, 396, 1074, 1126),
        L("J9V2VX", 965, 1108, 1092, 1130),
        L("Amount", 45, 190, 1258, 1310),
        L("LKR 5,000.00", 863, 1102, 1273, 1318),
        L("Other Charges", 46, 304, 1345, 1394),
        L("Fund Transfer/Card", 44, 384, 1414, 1464),
        L("LKR 20", 967, 1104, 1423, 1467),
        L("Settlement Service Charge", 46, 504, 1476, 1527),
        L("Total Amount", 42, 282, 1541, 1590),
        L("LKR 5,020.00", 857, 1100, 1556, 1603),
        # 斜向水印（旋转框）
        OcrLine(text="-Huyanmin (324)", confidence=0.9,
                box=[[368.0, 883.0], [666.0, 777.0], [681.0, 821.0], [384.0, 927.0]]),
        OcrLine(text="uyaomin (324)", confidence=0.9,
                box=[[387.0, 1421.0], [662.0, 1324.0], [677.0, 1368.0], [402.0, 1465.0]]),
    ]
    r = extract(lines)

    assert r.bank == "boc"
    assert r.fields["Transaction Type"] == "CASA Transfer"
    assert r.fields["Account Number"] == "1001098982"
    assert r.fields["Transfer bank"] == "Commercial Bank Of Ceylon"
    assert r.fields["Reference/Remarks"] == "J9V2VX"
    assert r.fields["Amount"] == "LKR 5,000.00"
    assert r.fields["Other Charges"] == "LKR 20"
    assert r.fields["Total Amount"] == "LKR 5,020.00"
    assert r.amount == 5000.0
    assert r.fee == 20.0
    assert r.total_debit == 5020.0


def test_boc_app_transaction_successful():
    """真实 BOC 手机银行 Transaction Successful 回执：Account Information 卡片两栏版式。

    收款账户在卡片内（Account Number / Transfer bank / Reference/Remarks），付款来源
    在底部 "My bank account" -> "People's Bank"；"Other Charges" 的值标签在左、值在
    下一行右列；参考号 UFT... 无标签；日期 "10.08.2026" 为 DD.MM.YYYY。
    """
    lines = [
        _lr("Transaction Successful", 519, 440, 780, 468),
        _lr("Lak chash", 620, 510, 700, 540),
        _lr("UFT7304438337322", 574, 580, 760, 605),
        _lr("10.08.2026 , 06:45 PM", 557, 650, 720, 675),
        _lr("Account Information", 92, 836, 250, 865),
        _lr("Transaction Type", 86, 900, 230, 930),
        _lr("CASA Transfer", 860, 902, 980, 930),
        _lr("Account Number", 89, 970, 230, 1000),
        _lr("1001096962", 900, 971, 980, 1000),
        _lr("Transfer bank", 92, 1040, 210, 1070),
        _lr("Commercial Bank Of Ceylon", 640, 1040, 860, 1070),
        _lr("PLC", 1033, 1095, 1070, 1120),
        _lr("Reference/Remarks", 86, 1160, 250, 1190),
        _lr("Nikesh ayeshan", 839, 1162, 940, 1192),
        _lr("Amount", 80, 1340, 145, 1370),
        _lr("LKR 6,000.00", 871, 1340, 980, 1370),
        _lr("Other Charges", 89, 1422, 220, 1452),
        _lr("LKR 40.00", 929, 1476, 980, 1506),
        _lr("Fund Transfer/Card", 89, 1490, 260, 1520),
        _lr("Settlement Service Charge", 86, 1545, 330, 1575),
        _lr("Total Amount", 89, 1612, 210, 1642),
        _lr("LKR 6,040.00", 877, 1612, 980, 1642),
        _lr("My bank account 1", 606, 1835, 760, 1865),
        _lr("PEOPLES", 95, 1876, 170, 1906),
        _lr("People's Bank", 606, 1890, 720, 1920),
    ]
    r = extract(lines)

    assert r.bank == "boc"
    assert r.doc_type == "fund_transfer_receipt"
    assert r.status == "success"
    assert r.amount == 6000.0
    assert r.fee == 40.0
    assert r.total_debit == 6040.0
    assert r.datetime == "2026-08-10T18:45:00"
    assert r.payer.bank == "People's Bank"
    assert r.payee.account == "1001096962"
    assert r.payee.bank == "Commercial Bank Of Ceylon"
    assert r.references.transaction_id == "UFT7304438337322"
    assert r.references.remarks == "Nikesh ayeshan"
    assert r.trace_no == "UFT7304438337322"
    assert r.fields["Account Number"] == "1001096962"
    assert r.fields["Transfer bank"] == "Commercial Bank Of Ceylon"
    assert r.fields["Reference/Remarks"] == "Nikesh ayeshan"
    assert r.fields["Other Charges"] == "LKR 40.00"
    assert r.fields["Total Amount"] == "LKR 6,040.00"
    assert r.fields["Date & Time"] == "2026-08-10 18:45:00"


def test_boc_mobile_txn_details_upright_hero_amount_and_kak_artha():
    """正拍 BOC Transaction Details：顶部 LKR 5,000 主金额；Kak Artha→Lak Artha；
    Sender's Name 取同行高置信全大写。"""
    lines = [
        _lr("Transaction Details", 385, 192, 856, 240, 0.999),
        _lr("LKR 5,000.00", 400, 350, 750, 450, 0.95),
        _lr("Receiver's Account No", 166, 659, 570, 696, 0.999),
        _lr("1001096962", 811, 644, 1044, 689, 0.999),
        _lr("Receiver's Bank", 161, 833, 450, 870, 0.96),
        _lr("Commercial Bank", 693, 823, 1044, 867, 0.98),
        _lr("Receiver's Name", 153, 1001, 464, 1048, 0.999),
        _lr("Kak Artha", 836, 1004, 1045, 1048, 0.977),
        _lr("Sender's Account No", 150, 1185, 528, 1222, 0.999),
        _lr("******8417", 845, 1179, 1042, 1230, 0.96),
        _lr("Sender's Name", 145, 1361, 431, 1398, 0.999),
        _lr("mR e s m h I SenevIratne", 475, 1361, 1037, 1408, 0.67),
        _lr("Sender's NameMR E S M HI SENEVIRATNE", 140, 1355, 1037, 1411, 0.927),
        _lr("Sender's Bank Name", 135, 1534, 528, 1587, 0.972),
        _lr("Bank of Ceylon", 730, 1544, 1040, 1603, 0.971),
        _lr("Remarks", 125, 1712, 301, 1769, 0.999),
        _lr("loan", 943, 1743, 1046, 1798, 0.991),
        _lr("Fees & Charges", 120, 1899, 416, 1963, 0.999),
        _lr("LKR 25.00", 826, 1933, 1040, 1989, 0.944),
    ]
    r = extract(lines)
    assert r.bank == "boc"
    assert r.fields["Transfer Amount"] == "LKR 5,000.00"
    assert r.amount == 5000.0
    assert r.fee == 25.0
    assert r.fields["Receiver's Name"] == "Lak Artha (Pvt) Ltd"
    assert "SENEVIRATNE" in r.fields["Sender's Name"].upper()
    assert r.fields["Remarks"] == "loan"
    assert r.fields["Fees & Charges"] == "LKR 25.00"


def test_boc_mobile_txn_fee_not_used_as_transfer_when_hero_missing():
    """顶部大额漏读时，不得把 Fees 25 当成 Transfer Amount；amount 应先置空。"""
    lines = [
        _lr("Transaction Details", 385, 192, 856, 240, 0.999),
        _lr("Receiver's Account No", 166, 659, 570, 696, 0.999),
        _lr("1001096962", 811, 644, 1044, 689, 0.999),
        _lr("Receiver's Bank", 161, 833, 450, 870, 0.96),
        _lr("Commercial Bank", 693, 823, 1044, 867, 0.98),
        _lr("Receiver's Name", 153, 1001, 464, 1048, 0.999),
        _lr("Kak Artha", 836, 1004, 1045, 1048, 0.977),
        _lr("Sender's Account No", 150, 1185, 528, 1222, 0.999),
        _lr("******8417", 845, 1179, 1042, 1230, 0.96),
        _lr("Sender's NameMR E S M HI SENEVIRATNE", 140, 1355, 1037, 1411, 0.927),
        _lr("Sender's Bank Name", 135, 1534, 528, 1587, 0.972),
        _lr("Bank of Ceylon", 730, 1544, 1040, 1603, 0.971),
        _lr("Remarks", 125, 1712, 301, 1769, 0.999),
        _lr("loan", 943, 1743, 1046, 1798, 0.991),
        _lr("Fees & Charges", 120, 1899, 416, 1963, 0.999),
        _lr("LKR 25.00", 826, 1933, 1040, 1989, 0.944),
    ]
    r = extract(lines)
    assert r.fee == 25.0
    assert r.fields.get("Transfer Amount") is None
    assert r.amount is None or abs(r.amount - 25.0) > 0.01
    assert r.fields["Receiver's Name"] == "Lak Artha (Pvt) Ltd"
    assert "SENEVIRATNE" in r.fields["Sender's Name"].upper()


def test_boc_mobile_txn_details_rotated_phone():
    """竖拍 BOC 手机 Transaction Details：值在标签上方同列，不得把下一标签当值。"""
    lines = [
        _lr("2026.11.01", 2967, 1369, 3157, 1414, 0.999),
        _lr("Receiver's Bank", 1000, 974, 1047, 1254, 0.999),
        _lr("Sender's Account No", 1383, 878, 1430, 1241, 0.999),
        _lr("Bank of Ceylon", 1807, 208, 1864, 508, 0.999),
        _lr("Sender's Name", 1594, 960, 1641, 1232, 0.999),
        _lr("Remarks", 1971, 1063, 2017, 1219, 0.999),
        _lr("1001096962", 763, 184, 819, 428, 0.999),
        _lr("Sender's Bank Name", 1797, 867, 1844, 1228, 0.999),
        _lr("5,000.00", 502, 441, 622, 885, 0.999),
        _lr("Fees & Charges", 2151, 947, 2197, 1219, 0.999),
        _lr("Commercial Bank", 973, 187, 1029, 550, 0.999),
        _lr("LKR 25.00", 2181, 215, 2227, 409, 0.995),
        _lr("Receiver's Account No", 789, 853, 840, 1261, 0.992),
        _lr("kumara", 1627, 209, 1673, 376, 0.991),
        _lr("Fees&Charges", 2148, 944, 2204, 1219, 0.990),
        _lr("Receiver's Name", 1193, 942, 1240, 1244, 0.985),
        _lr("bathme wadanage ruwan chamara", 1577, 206, 1624, 865, 0.981),
        _lr("deepika priyadarshani", 1994, 212, 2047, 637, 0.979),
        _lr("Lak Artha pvt Itd", 1176, 197, 1236, 534, 0.961),
        _lr("LKR", 543, 845, 607, 990, 0.960),
        _lr("90********00", 1377, 199, 1433, 431, 0.881),
        _lr("00********6", 1377, 199, 1433, 431, 0.833),
    ]
    r = extract(lines)

    assert r.bank == "boc"
    assert r.fields["Receiver's Account No"] == "1001096962"
    assert r.fields["Receiver's Bank"] == "Commercial Bank"
    assert r.fields["Receiver's Name"] == "Lak Artha (Pvt) Ltd"
    assert r.fields["Sender's Name"] == "bathme wadanage ruwan chamara kumara"
    assert r.fields["Sender's Bank Name"] == "Bank of Ceylon"
    assert r.fields["Remarks"] == "deepika priyadarshani"
    assert r.fields["Fees & Charges"] == "LKR 25.00"
    assert r.fields["Sender's Name"] != "Sender's Account No"
    assert r.fields["Remarks"] != "Fees&Charges"
    assert r.fields["Sender's Account No"] == "90********00"
    assert r.amount == 5000.0
    assert r.fee == 25.0
    assert r.payee.account == "1001096962"
    assert r.payer.name == "bathme wadanage ruwan chamara kumara"


def test_boc_flex_fund_transfer():
    """BOC Flex 网页版转账回执：Transaction Details + Sender/Beneficiary A/C Details 分区，
    单行 "Label : Value" 格式，应完整提取所有字段（含两个不同的 Account Number / Account No）。"""
    rows = [
        ("BOC", 40),
        ("Flex Online Banking", 80),
        ("Fund Transfer", 120),
        ("Transaction Details", 160),
        ("Transaction Amount : LKR 5,700.00", 200),
        ("Transaction Date & Time : 09-10-2026 01:47 PM", 240),
        ("Transaction ID : FX10858294700000", 280),
        ("Charges & Fee : LKR 25.00", 320),
        ("Remarks : sss", 360),
        ("Transaction Status : SUCCESS", 400),
        ("Sender A/C Details", 440),
        ("Account Number : **3943", 480),
        ("Sender's Name : MR A MEVIN", 520),
        ("Sender's Bank : Bank of Ceylon", 560),
        ("Beneficiary A/C Details", 600),
        ("Account No : 1001096962", 640),
        ("Beneficiary Name : Lakartha", 680),
        ("Beneficiary Bank : Commercial Bank", 720),
    ]
    r = extract(_make(rows))

    assert r.bank == "boc"
    assert r.fields["Transaction Amount"] == "LKR 5,700.00"
    assert r.fields["Transaction Date & Time"] == "2026-10-09 13:47:00"
    assert r.fields["Transaction ID"] == "FX10858294700000"
    assert r.fields["Charges & Fee"] == "LKR 25.00"
    assert r.fields["Remarks"] == "sss"
    assert r.fields["Transaction Status"] == "SUCCESS"
    assert r.fields["Account Number"] == "**3943"
    assert r.fields["Sender's Name"] == "MR A MEVIN"
    assert r.fields["Sender's Bank"] == "Bank of Ceylon"
    assert r.fields["Account No"] == "1001096962"
    assert r.fields["Beneficiary Name"] == "Lakartha"
    assert r.fields["Beneficiary Bank"] == "Commercial Bank"


def test_hnb_receipt_skips_duplicate_from_label_and_recovers_full_amount():
    lines = [
        _lr("HNB", 500, 500, 700, 545),
        _lr("Fund Transfer Receipt", 300, 650, 900, 690),
        _lr("LKR 19.392.00", 350, 860, 850, 900, 0.99),
        _lr("LKR 19,392.00", 350, 860, 850, 900, 0.97),
        _lr("From", 550, 1235, 650, 1275),
        _lr("From", 552, 1236, 652, 1276, 0.90),
        _lr("NIROSHANIKSS", 400, 1340, 800, 1390, 0.99),
        _lr("NIROSHANI K S S", 400, 1340, 800, 1390, 0.95),
        _lr("To", 550, 1455, 650, 1495),
        _lr("Lak Artha Service - 1001096962", 250, 1560, 950, 1610),
        _lr("Commercial Bank PLC", 350, 1820, 850, 1870),
        _lr("Receiver reference-0774539447", 300, 1930, 900, 1980),
        _lr("Transaction Reference-376829/162780674", 200, 2025, 1000, 2075),
        _lr("Date/Time -28/11/2026 : 9.09AM", 250, 2110, 950, 2160),
    ]
    result = extract(lines)
    assert result.fields["Amount"] == "LKR 19,392.00"
    assert result.fields["Sender's Name"] == "NIROSHANI K S S"
    assert result.fields["Date/Time"] == "2026-11-28 09:09:00"
    assert result.fields["Beneficiary Account Number"] == "1001096962"
    no_payer_name = [line for line in lines if not line.text.startswith("NIROSHANI")]
    assert extract(no_payer_name).fields.get("Sender's Name") is None


def test_commercial_bank_to_only_amount_keeps_full_ocr_number():
    for text, expected in (
        ("LKR 10.000.00", "LKR 10,000.00"),
        ("LKR 10,000.00", "LKR 10,000.00"),
        ("LKR 10.00", "LKR 10.00"),
        ("LKR 1.000.000.00", "LKR 1,000,000.00"),
    ):
        lines = [
            _lr("Transfer Successful!", 250, 840, 950, 890),
            _lr(text, 340, 960, 820, 1000),
            _lr("To", 550, 1080, 620, 1120),
            _lr("Lak Artha Pvt Ltd", 350, 1200, 820, 1250),
            _lr("1001096962", 450, 1280, 750, 1320),
            _lr("Commercial Bank PLC", 380, 1490, 820, 1530),
            _lr("Beneficiary Notified", 415, 1870, 790, 1910),
        ]
        result = extract(lines)
        assert result.fields["Amount"] == expected
        assert result.bank == "commercial_bank"


def test_hnb_notified_transfer_with_commercial_beneficiary():
    """The receiving bank must not determine the bank of this HNB screen."""
    from repayment_slip_ocr.extractor import _is_hnb_notified_transfer_receipt

    L = lambda txt, x0, x1, y: _lr(txt, x0, y - 18, x1, y + 18)
    lines = [
        L("HNB", 20, 100, 800),
        L("Transfer Successful!", 254, 946, 878),
        L("LKR 10,000.00", 340, 819, 982),
        L("To", 560, 609, 1110),
        L("lak Artha Pvt Ltd", 378, 816, 1234),
        L("1001096962", 459, 744, 1306),
        L("Commercial Bank PLC", 381, 819, 1528),
        L("Receiver Reference -Lak cash", 320, 865, 1656),
        L("Transaction reference", 384, 799, 1740),
        L("-1446132/162598837", 390, 791, 1784),
        L("Date/Time -27/11/2026 : 9.38 AM", 303, 949, 1871),
        L("Beneficiary Notified", 412, 788, 2008),
        L("Make Another Payment", 176, 638, 2278),
    ]
    result = extract(lines)

    assert result.bank == "hnb"
    assert result.fields["Beneficiary Bank"] == "Commercial Bank PLC"
    assert result.fields["Beneficiary Account Number"] == "1001096962"
    assert result.fields["Amount"] == "LKR 10,000.00"
    assert result.fields["Date/Time"] == "2026-11-27 09:38:00"
    assert result.fields["Transaction Reference"] == "1446132/162598837"
    assert result.payer.name is None
    assert result.payer.bank is None
    assert not _is_hnb_notified_transfer_receipt(lines[:-1])
    assert not _is_hnb_notified_transfer_receipt(lines + [L("UBgo", 10, 80, 40)])


def test_commercial_bank_to_only_transfer_successful():
    """Commercial Bank 手机 App「转账成功」回执：仅收款方（To）、无付款方区。

    收款方结构化堆叠：姓名 -> 账号 -> 银行；时间 "1.43PM" 点号分隔；
    参考号 "Transaction reference-416444/154352389" 用 "-" 而非冒号衔接。
    """
    lines = [
        _lr("13:44", 63, 43, 378, 43),
        _lr("Transfer Successful!", 254, 867, 946, 867),
        _lr("LKR 6,400.00", 340, 971, 819, 971),
        _lr("To", 560, 1097, 609, 1097),
        _lr("Lak Artha Services.", 378, 1223, 816, 1223),
        _lr("1001096962", 459, 1293, 744, 1293),
        _lr("Commercial Bank PLC.", 381, 1514, 819, 1514),
        _lr("Transaction reference-416444/154352389", 193, 1666, 992, 1666),
        _lr("Date/Time-09/10/2026:1.43PM", 303, 1752, 929, 1752),
        _lr("Beneficiary Notified", 415, 1886, 788, 1886),
        _lr("Make Another Payment", 176, 2161, 638, 2161),
    ]
    r = extract(lines)

    assert r.bank == "commercial_bank"
    assert r.doc_type == "fund_transfer_receipt"
    assert r.status == "success"
    assert r.amount == 6400.0
    assert r.datetime == "2026-10-09T13:43:00"
    assert r.payer.name is None
    assert r.payer.bank is None
    assert r.payee.name == "Lak Artha (Pvt) Ltd"
    assert r.payee.account == "1001096962"
    assert r.payee.bank == "Commercial Bank PLC"
    assert r.references.txn_ref == "416444/154352389"
    assert r.fields["Beneficiary Name"] == "Lak Artha (Pvt) Ltd"
    assert r.fields["Beneficiary Account Number"] == "1001096962"
    assert r.fields["Beneficiary Bank"] == "Commercial Bank PLC"
    assert r.fields["Status"] == "Beneficiary Notified"


def test_commercial_bank_to_only_lk_loan_nickname():
    """ComBank Transfer Successful：收款昵称 LK loan；Transaction reference 标签与值分行。"""
    L = lambda txt, x0, x1, y: _lr(txt, x0, y - 18, x1, y + 18)
    lines = [
        L("Transfer Successful!", 251, 946, 911),
        L("LKR 1,000.00", 334, 824, 1016),
        L("To", 554, 612, 1142),
        L("LK loan", 506, 693, 1266),
        L("1001096962", 456, 738, 1340),
        L("Commercial Bank PLC", 381, 819, 1562),
        L("Receiver Reference -lakcach", 320, 865, 1686),
        L("Transaction reference", 384, 799, 1771),
        L("-1391031/158604737", 390, 791, 1816),
        L("Date/Time -03/11/2026 : 10.07 AM", 303, 949, 1902),
        L("Beneficiary Notified", 412, 788, 2038),
    ]
    r = extract(lines)

    assert r.bank == "commercial_bank"
    assert r.amount == 1000.0
    assert r.payee.name == "LK loan"
    assert r.payee.account == "1001096962"
    assert r.payee.bank == "Commercial Bank PLC"
    assert r.fields["Beneficiary Name"] == "LK loan"
    assert r.fields["To"] == "LK loan"
    assert r.fields["Beneficiary Account Number"] == "1001096962"
    assert r.fields["Account Number"] == "1001096962"
    assert r.fields["Beneficiary Bank"] == "Commercial Bank PLC"
    assert r.fields["Amount"] == "LKR 1,000.00"
    assert r.fields["Receiver Reference"] == "lakcach"
    assert r.fields["Payment Reference"] == "1391031/158604737"
    assert r.fields["Date/Time"] == "2026-11-03 10:07:00"
    assert r.fields["Status"] == "Beneficiary Notified"


def test_lb_finance_fund_transfer_acknowledgement():
    """LB Finance「Cash In Mobile」转账确认回执：From/To 两栏，付款方账号用 X 掩码，
    付款方姓名为独立的 "From" 标签，参考号为 "Reference No."。"""
    L = lambda txt, x0, x1, y: _lr(txt, x0, y - 14, x1, y + 14)
    lines = [
        L("FUND TRANSFER", 62, 355, 532),
        L("ACKNOWLEDGEMENT", 62, 438, 577),
        L("From", 100, 190, 1018),
        L("D M P Madushanka", 510, 835, 1018),
        L("From Bank", 102, 275, 1058),
        L("LB Finance PLC", 510, 788, 1060),
        L("From Account", 103, 320, 1099),
        L("XXXX XXXX 2851", 510, 810, 1099),
        L("To Bank", 99, 238, 1138),
        L("Commercial Bank", 510, 805, 1139),
        L("To Account", 100, 283, 1176),
        L("1001096962", 510, 727, 1178),
        L("Beneficiary Name", 97, 375, 1217),
        L("Lak Artha Pvt", 510, 742, 1217),
        L("Amount", 100, 232, 1259),
        L("5,555.00 LKR", 510, 745, 1258),
        L("Remarks", 103, 245, 1298),
        L("Pradeep", 507, 665, 1298),
        L("Transaction Date & Time : 09/10/2026 09.42 AM", 103, 862, 1336),
        L("Reference No.", 100, 325, 1375),
        L("0056146132", 510, 727, 1376),
        L("Status", 99, 208, 1415),
        L("Successful", 510, 703, 1414),
    ]
    r = extract(lines)

    assert r.bank == "lb_finance"
    assert r.doc_type == "fund_transfer_receipt"
    assert r.status == "success"
    assert r.amount == 5555.0
    assert r.datetime == "2026-10-09T09:42:00"
    assert r.payer.name == "D M P Madushanka"
    assert r.payer.account == "XXXXXXXX2851"
    assert r.payer.bank == "LB Finance PLC"
    assert r.payee.name == "Lak Artha (Pvt) Ltd"
    assert r.payee.account == "1001096962"
    assert r.payee.bank == "Commercial Bank"
    assert r.references.bank_reference_number == "0056146132"
    assert r.references.remarks == "Pradeep"


def test_lb_finance_field_labels():
    """LB Finance 回执：两栏布局（label 左、value 右带冒号前缀）应完整提取所有字段。"""
    lines = [
        _lr("From", 100, 995, 191, 1042),
        _lr(": D M P Madushanka.", 510, 1001, 835, 1036),
        _lr("From Bank", 102, 1041, 275, 1076),
        _lr(": LB Finance PLC", 510, 1041, 788, 1076),
        _lr("From Account", 102, 1081, 322, 1117),
        _lr(": XXXX XXXX 2851", 510, 1081, 810, 1117),
        _lr("To Bank", 101, 1116, 238, 1160),
        _lr(": Commercial Bank.", 510, 1122, 805, 1157),
        _lr("To Account", 101, 1154, 283, 1198),
        _lr(": 1001096962", 508, 1162, 728, 1195),
        _lr("Beneficiary Name", 98, 1195, 378, 1240),
        _lr(": Lak Artha Pvt", 510, 1200, 742, 1235),
        _lr("Amount", 98, 1238, 232, 1281),
        _lr(": 5,555.00 LKR", 510, 1240, 745, 1276),
        _lr("Remarks", 100, 1281, 242, 1316),
        _lr(": Pradeep", 508, 1278, 665, 1319),
        _lr("Transaction Date & Time : 09/10/2026 09.42 AM", 102, 1318, 862, 1354),
        _lr("Reference No.", 101, 1353, 328, 1397),
        _lr(": 0056146132", 510, 1359, 728, 1394),
        _lr("Status", 102, 1393, 208, 1438),
        _lr(": Successfu!", 508, 1397, 702, 1432),
    ]
    r = extract(lines)

    assert r.bank == "lb_finance"
    assert r.fields["From"] == "D M P Madushanka"
    assert r.fields["From Bank"] == "LB Finance PLC"
    assert r.fields["From Account"] == "XXXX XXXX 2851"
    assert r.fields["To Bank"] == "Commercial Bank"
    assert r.fields["To Account"] == "1001096962"
    assert r.fields["Beneficiary Name"] == "Lak Artha Pvt"
    assert r.fields["Amount"] == "5,555.00 LKR"
    assert r.fields["Remarks"] == "Pradeep"
    assert r.fields["Reference No."] == "0056146132"
    assert r.fields["Status"] == "Successfu!"
    assert r.fields["Transaction Date & Time"] == "2026-10-09 09:42:00"


def test_commercial_bank_cash_credit_slip():
    """Commercial Bank 纸质现金存款凭条（CASH CREDIT SLIP）。

    版式特征：左上 Logo、右上标题、ACCOUNT NUMBER 右栏、中部存款人字段、
    右侧 NOTES/RS./CTS 面额表、底部机打户名/账号/金额。
    """
    L = lambda txt, x0, x1, y: _lr(txt, x0, y - 14, x1, y + 14)
    lines = [
        # 顶部
        L("COMMERCIAL BANK", 40, 280, 60),
        L("Name of Account Holder", 300, 620, 80),
        L("Lak Artha Pvt Ltd", 300, 560, 115),
        L("CASH CREDIT SLIP", 680, 940, 60),
        # 账号与日期（右栏）
        L("ACCOUNT NUMBER", 640, 820, 150),
        L("1001096962", 830, 1010, 150),
        L("DATE", 640, 700, 190),
        L("09-10-2026", 710, 870, 190),
        # 中部表单字段
        L("DEPOSIT BY - ACCOUNT HOLDER", 40, 360, 240),
        L("NAME AND ADDRESS OF THE DEPOSITOR", 40, 460, 290),
        L("John Doe Perera", 40, 260, 325),
        L("PURPOSE AND SOURCE OF FUNDS", 40, 420, 400),
        # 右侧面额表 NOTES | RS. | CTS
        L("NOTES", 640, 720, 260),
        L("RS.", 760, 820, 260),
        L("CTS", 870, 930, 260),
        L("5000 X", 640, 730, 300),
        L("5,000", 760, 820, 300),
        L("00", 870, 930, 300),
        L("2000 X", 640, 730, 335),
        L("0", 760, 800, 335),
        L("00", 870, 930, 335),
        L("1000 X", 640, 730, 370),
        L("0", 760, 800, 370),
        L("00", 870, 930, 370),
        L("500 X", 640, 720, 405),
        L("0", 760, 800, 405),
        L("00", 870, 930, 405),
        L("100 X", 640, 720, 440),
        L("300", 760, 820, 440),
        L("00", 870, 930, 440),
        L("50 X", 640, 710, 475),
        L("0", 760, 800, 475),
        L("00", 870, 930, 475),
        L("20 X", 640, 710, 510),
        L("0", 760, 800, 510),
        L("00", 870, 930, 510),
        L("COINS", 640, 720, 545),
        L("TOTAL", 640, 720, 580),
        L("5,300", 760, 820, 580),
        L("00", 870, 930, 580),
        # 底部机打区
        L("THANK YOU FOR BANKING WITH US", 40, 420, 620),
        L("29-10-26 09:24:16", 40, 260, 660),
        L("LAK ARTHA SERVICES", 420, 680, 660),
        L("09-10-26 E/D", 40, 200, 695),
        L("1001096962", 420, 580, 695),
        L("LKR", 40, 80, 730),
        L("5,300.00", 90, 210, 730),
        L("CDBS NC001", 280, 420, 730),
        L("0111 CURRENT ACCOUNT - CASH DEPOSIT", 40, 420, 770),
    ]
    r = extract(lines)

    assert r.bank == "commercial_bank"
    assert r.doc_type == "cash_deposit_slip"
    assert r.status is None  # The paper form has no explicit transaction status.
    # 收款方：账户持有人（含 Lak Artha 归一化）
    assert r.payee.name == "Lak Artha (Pvt) Ltd"
    assert r.payee.account == "1001096962"
    assert r.payee.bank == "Commercial Bank"
    # 付款方：存款人
    assert r.payer.name == "John Doe Perera"
    # 金额：TOTAL 行或 LKR 行
    assert r.amount == 5300.0
    assert r.total_debit == 5300.0
    # 日期时间
    assert r.datetime == "2026-10-29T09:24:16"
    # 纸币明细
    denoms = {(d.denomination, d.quantity) for d in r.deposit_breakdown}
    assert (5000.0, 1) in denoms
    assert (100.0, 3) in denoms
    total = sum(d.amount for d in r.deposit_breakdown)
    assert abs(total - 5300.0) < 0.05
    assert r.success is True


def test_cash_credit_slip_missing_handwriting_does_not_invent_values():
    lines = [
        _lr("CASH CREDIT SLIP", 740, 40, 1100, 70),
        _lr("ACCOUNT NUMBER 1001096962", 740, 100, 1100, 130),
        _lr("NAME AND ADORESS CFTHE DEPOSITOR", 40, 250, 600, 275),
        _lr("5.REFNUMSER", 40, 490, 260, 515),
        _lr("NOTES", 740, 260, 820, 280),
        _lr("RS.", 940, 260, 980, 280),
        _lr("CTS", 1100, 260, 1150, 280),
        _lr("TOTAL", 740, 620, 820, 650),
        _lr("65", 950, 675, 990, 700),  # Below TOTAL, not its currency cell.
    ]
    for i, denom in enumerate((5000, 2000, 1000, 500, 100, 50, 20)):
        lines.append(_lr(f"{denom} X", 740, 310 + i * 40, 825, 335 + i * 40))
    r = extract(lines, include_lines=True)
    assert r.payee.account == "1001096962"
    assert r.payee.name is None
    assert r.payer.name is None
    assert r.amount is None
    assert r.total_debit is None
    assert r.deposit_breakdown == []
    assert len(r.warnings) >= 3
    assert len(r.lines) == len(lines)


def test_cash_credit_slip_printed_fields_override_form_noise():
    lines = [
        _lr("CASH CREDIT SLIP", 740, 40, 1100, 70),
        _lr("DATE 09-10-20", 740, 140, 1100, 170),
        _lr("5.REFNUMSER", 40, 490, 260, 515),
        _lr("LAK ARTHA SERVICES", 320, 600, 580, 620),
        _lr("1001096962", 320, 635, 520, 655),
        _lr("09-10-26 09:24:16", 40, 600, 270, 620),
        _lr("LKR", 280, 665, 330, 685),
        _lr("5, 300. 00", 450, 665, 580, 685),
        _lr("TOTAL", 740, 620, 820, 650),
        _lr("65", 950, 675, 990, 700),
        _lr("CURRENT ACCOUNT - CASH DEPOSIT", 40, 720, 600, 745),
    ]
    r = extract(lines)
    assert r.payee.name == "Lak Artha (Pvt) Ltd"
    assert r.payee.account == "1001096962"
    assert r.amount == 5300
    assert r.total_debit == 5300
    assert r.datetime == "2026-10-09T09:24:16"
    assert r.deposit_breakdown == []


def test_cash_credit_slip_ocr_dot_instead_of_comma():
    """OCR 把千分位逗号识别成点：5.300.00 应解析为 5300。"""
    lines = [
        _lr("CASH CREDIT SLIP", 740, 40, 1100, 70),
        _lr("LKR", 40, 640, 100, 660),
        _lr("5.300.00", 110, 640, 260, 660),
        _lr("TOTAL", 740, 600, 820, 630),
        _lr("CURRENT ACCOUNT - CASH DEPOSIT", 40, 700, 400, 720),
    ]
    r = extract(lines)
    assert r.amount == 5300.0
    assert r.total_debit == 5300.0


def test_cash_credit_slip_uses_real_machine_print_coordinates():
    """Real OCR layout: printed holder overlaps the account below it."""
    lines = [
        _lr("C / /CASH CREDIT SLIP", 1005, 198, 1622, 239),
        _lr("CESSHC:OOL", 85, 883, 254, 922),
        _lr("LAK ARTHA SERVICES", 445, 818, 761, 859),
        _lr("1001096962", 581, 850, 761, 884),
        _lr("LKR", 382, 870, 440, 904),
        _lr("5,300.00", 616, 879, 762, 911),
        _lr("2026100909:24167", 157, 958, 451, 1010),
        _lr("2026100909:2416", 157, 981, 432, 1033),
        _lr("CURRENT ACCOUNT", 157, 937, 395, 977),
        _lr("CASH DEPOSIT", 433, 951, 639, 990),
    ]
    r = extract(lines)
    assert r.payee.name == "Lak Artha (Pvt) Ltd"
    assert r.payee.account == "1001096962"
    assert r.amount == 5300.0
    assert r.datetime == "2026-10-09T09:24:16"


def test_cash_credit_slip_title_corrupted_uses_denomination_table():
    """OCR 把 'CASH CREDIT SLIP' 标题读坏，但面额表能识别。
    应仍命中 cash_credit_slip 分支，正确提取户名/账号/金额。"""
    L = lambda txt, x0, x1, y: _lr(txt, x0, y - 14, x1, y + 14)
    lines = [
        L("COMMERCIAL BANK", 50, 290, 250),
        L(" /  /CASH CREDIT SLIP", 1005, 1620, 210),  # 标题被读坏
        L("ACCOUNT NUMBER", 1003, 1184, 300),
        L("1001096962", 1003, 1184, 340),
        L("NAME AND ADDRESS OF THE DEPOSITOR", 52, 375, 480),
        # 面额表（结构化印刷体，识别率高）
        L("5000 X", 1016, 1113, 460),
        L("2000 X", 1016, 1113, 510),
        L("1000 X", 1017, 1115, 555),
        L("500 X", 1032, 1115, 600),
        L("100 X", 1036, 1113, 645),
        L("50 X", 1045, 1113, 686),
        L("20 X", 1046, 1113, 732),
        L("TOTAL", 1023, 1090, 884),
        # 底部机打区
        L("LAK ARTHA SERVICES", 446, 761, 830),
        L("1001096962", 582, 761, 860),
        L("LKR", 382, 440, 880),
        L("5,000.00", 616, 762, 890),
        L("02-10-26 11:11:04", 80, 340, 810),
        L("CURRENT ACCOUNT", 157, 395, 940),
        L("CASH DEPOSIT", 433, 639, 960),
    ]
    r = extract(lines)
    assert r.bank == "commercial_bank"
    assert r.doc_type == "cash_deposit_slip"
    assert r.payee.name == "Lak Artha (Pvt) Ltd"
    assert r.payee.account == "1001096962"
    assert r.payee.bank == "Commercial Bank"
    assert r.amount == 5000.0
    assert r.total_debit == 5000.0


def test_hnb_fund_transfer_receipt():
    """HNB 手机 App「Fund Transfer Receipt」：From/To 居中标签、值堆叠在下方，
    收款方「姓名-账号」合并一行，底部 "Receiver reference" 与 "This is an auto generated receipt"。"""
    L = lambda txt, x0, x1, y: _lr(txt, x0, y - 14, x1, y + 14)
    lines = [
        L("HNB", 438, 684, 482),
        L("Fund Transfer Receipt", 274, 929, 625),
        L("LKR 5,050.00", 395, 805, 805),
        L("From", 553, 653, 1153),
        L("DIASWUC", 453, 750, 1251),
        L("To", 569, 631, 1343),
        L("Lak Artha Pvt Ltd-1001096962", 219, 972, 1439),
        L("COMMERCIAL BANK", 519, 675, 1570),
        L("Commercial Bank PLC", 398, 799, 1685),
        L("Receiver reference-Champika Dias 751251866V", 176, 1021, 1790),
        L("Transaction Reference-189359/154299101", 225, 972, 1864),
        L("Date/Time-09/10/2026:9.30AM", 312, 891, 1944),
        L("This is an auto generated receipt", 311, 889, 2114),
    ]
    r = extract(lines)

    assert r.bank == "hnb"
    assert r.doc_type == "fund_transfer_receipt"
    assert r.amount == 5050.0
    assert r.datetime == "2026-10-09T09:30:00"
    assert r.payer.name == "DIASWUC"
    assert r.payer.bank == "HNB"
    assert r.payee.name == "Lak Artha (Pvt) Ltd"
    assert r.payee.account == "1001096962"
    assert r.payee.bank == "Commercial Bank PLC"
    assert r.references.txn_ref == "189359/154299101"
    assert r.references.receiver_ref == "Champika Dias 751251866V"
    assert r.fields["From"] == "DIASWUC"
    assert r.fields["Sender's Name"] == "DIASWUC"
    assert r.fields["Beneficiary Name"] == "Lak Artha (Pvt) Ltd"
    assert r.fields["Beneficiary Account Number"] == "1001096962"
    assert r.fields["Beneficiary Bank"] == "Commercial Bank PLC"


def test_hnb_fund_transfer_lak_cash_nickname():
    """HNB Fund Transfer Receipt：From 姓名 + To「Lak Cash - 账号」须写入扁平字段。"""
    L = lambda txt, x0, x1, y: _lr(txt, x0, y - 14, x1, y + 14)
    lines = [
        L("HNB", 438, 684, 482),
        L("Fund Transfer Receipt", 274, 929, 625),
        L("LKR 5,850.00", 395, 805, 805),
        L("From", 553, 653, 1153),
        L("THASTHIKANTH K", 400, 850, 1251),
        L("To", 569, 631, 1343),
        L("Lak Cash - 1001096962", 219, 972, 1439),
        L("Commercial Bank PLC", 398, 799, 1685),
        L("Receiver reference-G4WS43", 176, 1021, 1790),
        L("Transaction Reference-1233928/158560281", 225, 972, 1864),
        L("Date/Time-02/11/2026 : 10.27 PM", 312, 891, 1944),
        L("This is an auto generated receipt", 311, 889, 2114),
    ]
    r = extract(lines)

    assert r.bank == "hnb"
    assert r.amount == 5850.0
    assert r.payer.name == "THASTHIKANTH K"
    assert r.payee.name == "Lak Cash"
    assert r.payee.account == "1001096962"
    assert r.payee.bank == "Commercial Bank PLC"
    assert r.fields["From"] == "THASTHIKANTH K"
    assert r.fields["Sender's Name"] == "THASTHIKANTH K"
    assert r.fields["To"] == "Lak Cash"
    assert r.fields["Beneficiary Name"] == "Lak Cash"
    assert r.fields["Beneficiary Account Number"] == "1001096962"
    assert r.fields["Account Number"] == "1001096962"
    assert r.fields["Beneficiary Bank"] == "Commercial Bank PLC"
    assert r.fields["Amount"] == "LKR 5,850.00"
    assert r.fields["Receiver Reference"] == "G4WS43"
    assert r.fields["Payment Reference"] == "1233928/158560281"


def test_ipay_skewed_screen_with_partially_read_footer_and_dotted_amount():
    from repayment_slip_ocr.extractor import _is_ipay_receipt

    lines = [
        _lr("Rs.7.900.00", 1270, 450, 1770, 580),
        _lr("Transaction Date", 160, 920, 750, 1000),
        _lr("2026-11-2315:23:14", 1500, 920, 2250, 1000),
        _lr("Transaction ID", 160, 1170, 700, 1240),
        _lr("2026112309531300001", 1500, 1180, 2300, 1250),
        _lr("Type", 160, 1390, 360, 1460),
        _lr("Fund Transier", 1500, 1390, 2000, 1460),
        _lr("From", 160, 1635, 360, 1705),
        _lr("Sudarshana", 1500, 1590, 1900, 1660),
        _lr("Commercial Bank PLC1033", 1500, 1740, 2500, 1820),
        _lr("To", 160, 1940, 300, 2010),
        _lr("Commercial Bank PLC", 1500, 1900, 2250, 1980),
        _lr("1001096962", 1500, 2040, 1910, 2130),
        _lr("Recipient", 160, 2220, 550, 2290),
        _lr("LAK ARTHA PVT LTD", 1490, 2192, 2240, 2300),
        _lr("Remarks", 160, 2470, 500, 2540),
        _lr("833134280V", 1500, 2510, 1850, 2580),
        _lr("Status", 160, 2710, 450, 2780),
        _lr("SUCCESS", 1500, 2750, 1800, 2820),
        _lr("This transaction was performed using", 845, 2955, 2100, 3045),
        _lr("For more niormation vist www pay", 220, 3380, 1150, 3460),
    ]
    # A wide line tilted by 28px must not be discarded as a watermark.
    recipient = next(line for line in lines if line.text == "LAK ARTHA PVT LTD")
    recipient.box[1][1] += 28
    recipient.box[2][1] += 28
    result = extract(lines)
    assert result.bank == "ipay"
    assert result.fields["Amount"] == "Rs.7,900.00"
    assert result.fields["Date & Time"] == "2026-11-23 15:23:14"
    assert result.payee.account == "1001096962"
    assert result.fields["Recipient"] == "LAK ARTHA PVT LTD"
    assert result.fields["Transaction Reference"] == "2026112309531300001"
    assert not _is_ipay_receipt([line for line in lines if "www pay" not in line.text])


def test_ipay_fund_transfer():
    """iPay 转账回执：左列标签 / 右列值两栏，From 下姓名+银行、To 下银行+账号，
    头部 "Rs.5,512.00" 为交易金额。"""
    L = lambda txt, x0, x1, y: _lr(txt, x0, y - 18, x1, y + 18)
    lines = [
        L("Rs.5,512.00", 509, 691, 612),
        L("Transaction Summary", 426, 772, 417),
        L("Transaction Date", 75, 297, 780),
        L("2026-10-09 14:16:09", 603, 868, 783),
        L("Transaction ID", 78, 265, 875),
        L("2026100908460800001", 600, 903, 869),
        L("Type", 75, 147, 951),
        L("Fund Transfer", 595, 785, 948),
        L("From", 72, 154, 1044),
        L("Sameera", 601, 724, 1021),
        L("Bank of Ceylon ****1089", 600, 913, 1081),
        L("To", 75, 118, 1173),
        L("Commercial Bank PLC", 600, 892, 1146),
        L("1001096962", 596, 767, 1194),
        L("Recipient", 75, 204, 1284),
        L("LAK artha pvt Ltd", 597, 825, 1270),
        L("Remarks", 74, 199, 1381),
        L("0714362384", 598, 767, 1378),
        L("Status", 74, 167, 1481),
        L("SUCCESS", 600, 745, 1484),
        L("This transaction was performed using iPay", 343, 854, 1584),
        L("www.ipay.lk", 72, 490, 1790),
    ]
    r = extract(lines)

    assert r.bank == "ipay"
    assert r.doc_type == "fund_transfer_receipt"
    assert r.status == "success"
    assert r.success is True
    assert r.amount == 5512.0
    assert r.datetime == "2026-10-09T14:16:09"
    assert r.payer.name == "Sameera"
    assert r.payer.account == "****1089"
    assert r.payer.bank == "Bank of Ceylon"
    assert r.payee.name == "Lak Artha (Pvt) Ltd"
    assert r.payee.account == "1001096962"
    assert r.payee.bank == "Commercial Bank PLC"
    assert r.references.transaction_id == "2026100908460800001"
    assert r.references.remarks == "0714362384"
    assert r.fields["Transaction Date"] == "2026-10-09 14:16:09"
    assert r.fields["Transaction ID"] == "2026100908460800001"
    assert r.fields["Type"] == "Fund Transfer"
    assert r.fields["From"] == "Sameera Bank of Ceylon ****1089"
    assert r.fields["To"] == "Commercial Bank PLC 1001096962"
    assert r.fields["Recipient"] == "LAK artha pvt Ltd"
    assert r.fields["Remarks"] == "0714362384"
    assert r.fields["Status"] == "SUCCESS"


def test_ipay_hnb_payer_not_misclassified_as_hnb_app():
    """iPay 付款行为 Hatton National 时不得误判成 HNB App，金额/收付款方应齐全。

    真实样本：logo 拆成 "pay"、Recipient 为 "lak artha pvt Itd"。
    """
    L = lambda txt, x0, x1, y: _lr(txt, x0, y - 18, x1, y + 18)
    lines = [
        L("ipay_2026103012043...", 153, 822, 190),
        L("Transaction Summary", 441, 759, 443),
        L("Rs.1,100.00", 513, 687, 620),
        L("Transaction Date", 115, 320, 774),
        L("2026-10-30 17:34:37", 600, 848, 772),
        L("Transaction ID", 115, 288, 857),
        L("2026103012043700001", 597, 883, 857),
        L("Type", 110, 186, 932),
        L("Fund Transfer", 600, 770, 932),
        L("From", 112, 186, 1025),
        L("Jayan", 600, 678, 1002),
        L("Hatton National Bank PLC ********1172", 597, 1059, 1052),
        L("To", 112, 156, 1138),
        L("Commercial Bank PLC", 603, 868, 1111),
        L("1001096962", 600, 750, 1166),
        L("Recipient", 115, 231, 1240),
        L("lak artha pvt Itd", 600, 785, 1226),
        L(" Remarks", 111, 232, 1334),
        L("N/A", 597, 658, 1336),
        L("Status", 115, 197, 1425),
        L("SUCCESS", 600, 733, 1426),
        L("This transaction was performed using", 358, 840, 1518),
        L("pay", 871, 947, 1505),
        L("For more information, visit www.ipay.lk", 112, 502, 1706),
    ]
    r = extract(lines)

    assert r.bank == "ipay"
    assert r.amount == 1100.0
    assert r.payer.name == "Jayan"
    assert r.payer.bank == "Hatton National Bank PLC"
    assert r.payer.account == "********1172"
    assert r.payee.name == "Lak Artha (Pvt) Ltd"
    assert r.payee.account == "1001096962"
    assert r.payee.bank == "Commercial Bank PLC"
    assert r.fields["Amount"] == "Rs.1,100.00"
    assert r.fields["Type"] == "Fund Transfer"
    assert r.fields["From"] == "Jayan Hatton National Bank PLC ********1172"
    assert r.fields["To"] == "Commercial Bank PLC 1001096962"
    assert r.fields["Recipient"] == "lak artha pvt Itd"
    assert r.fields["Status"] == "SUCCESS"
    assert r.fields["Transaction ID"] == "2026103012043700001"


def test_cdm_dropped_decimal_points_do_not_inflate_denominations_or_total():
    """CDM 纸币明细丢小数点（10000/50000/300000/310000）不得放大 100 倍成 610,000。"""
    lines = [
        _lr("COMMERCIAL BANK OF CEYLON PLC", 200, 917, 771, 983, 0.90),
        _lr("KOTAHENA-CRM1 BR", 369, 989, 659, 1046, 0.93),
        _lr("DATE", 180, 1100, 260, 1130, 0.99),
        _lr("30/11/26", 184, 1138, 341, 1172, 0.99),
        _lr("TIME", 400, 1100, 480, 1130, 0.99),
        _lr("16:03", 402, 1132, 492, 1168, 0.88),
        _lr("TERMINAL ID", 594, 1104, 789, 1151, 0.92),
        _lr("RKOTAHE1HT", 594, 1152, 789, 1185, 0.95),
        _lr("TRACE", 180, 1195, 290, 1230, 0.99),
        _lr("6675", 398, 1195, 475, 1232, 1.00),
        _lr("TRANSACTION", 180, 1290, 380, 1330, 0.99),
        _lr("CARDLESS DEPOSIT", 460, 1290, 732, 1330, 0.97),
        _lr("ACCOUNT NUMBER 1001096962", 180, 1350, 630, 1390, 0.95),
        _lr("CUSTOMER NAME LAK ARTHA SERVICES", 180, 1410, 700, 1450, 0.95),
        _lr("NOTES", 169, 1749, 276, 1784, 1.00),
        _lr("VALUE", 324, 1736, 424, 1771, 0.98),
        _lr("AMOUNT", 684, 1709, 786, 1753, 0.99),
        _lr("1", 268, 1815, 282, 1838, 0.55),
        _lr("10000", 429, 1791, 534, 1816, 0.99),
        _lr("10000", 685, 1772, 785, 1808, 0.99),
        _lr("100.00", 685, 1772, 785, 1808, 0.96),
        _lr("6", 262, 1845, 282, 1868, 0.70),
        _lr("50000", 424, 1821, 534, 1847, 0.99),
        _lr("500.00", 421, 1821, 531, 1849, 0.88),
        _lr("300000", 650, 1802, 782, 1838, 0.99),
        _lr("3.00000", 648, 1800, 780, 1835, 0.93),
        _lr("DEPOSIT AMOUNT", 169, 1906, 419, 1921, 0.92),
        _lr("310000", 644, 1863, 781, 1892, 0.99),
        _lr("3.100.00", 642, 1860, 781, 1892, 0.88),
        _lr("TRANSACTION STATUS SUCCESSFUL", 180, 1950, 700, 1990, 0.95),
    ]
    r = extract(lines)
    assert r.amount == 3100.0
    assert r.fields["NOTES"] == "1 | 6"
    assert r.fields["VALUE"] == "LKR 100.00 | LKR 500.00"
    assert r.fields["AMOUNT"] == "100.00 | 3,000.00"
    assert r.fields["DEPOSIT AMOUNT"].endswith("3,100.00")


def test_cdm_fused_value_and_amount_with_left_noise_digit_recovers_deposit_amount():
    """CDM 粘连行 '2LKR 1.000.002.000.00' 与 NOTES 左侧背景数字 '1' 不得把总额算成 1,002,002。"""
    lines = [
        _lr("COMMERCIAL BANK OF CEYLON PLC", 900, 900, 1900, 960, 0.98),
        _lr("KANDY CITYCRM2BR", 1207, 1140, 1690, 1189, 1.00),
        _lr("TRANSACTION", 959, 1665, 1280, 1714, 1.00),
        _lr("CARDLESS DEPOSIT", 1396, 1638, 1855, 1711, 0.98),
        _lr("ACCOUNT NUMBER: 1001096962", 963, 1767, 1685, 1813, 0.98),
        _lr("CUSTOMER NAME :LAK ARTHA SERVICES", 968, 1874, 1890, 1928, 0.99),
        _lr("NOTES", 929, 2496, 1091, 2560, 1.00),
        _lr("VALUE", 1178, 2500, 1340, 2564, 1.00),
        _lr("AMOUNT", 1833, 2487, 2020, 2547, 1.00),
        _lr("1", 716, 2551, 737, 2581, 1.00),  # 左侧背景噪点
        _lr("2", 1069, 2620, 1108, 2671, 1.00),
        _lr("LKR1.000.00", 1172, 2622, 1545, 2672, 0.97),
        _lr("2.000.00", 1772, 2607, 2029, 2667, 1.00),
        _lr("2LKR 1.000.002.000.00", 1031, 2612, 2173, 2749, 0.82),
        _lr("KR1.000.002.000.", 1031, 2612, 2173, 2749, 0.62),
        _lr("DEPOSIT AMOUNT:", 918, 2726, 1360, 2800, 0.99),
        _lr("LKR", 1475, 2726, 1580, 2795, 1.00),
        _lr("2.000.00", 1780, 2725, 2025, 2779, 0.98),
        _lr("TRANSACTION STATUS", 1003, 2846, 1562, 2914, 1.00),
        _lr("SUCCESSFUL", 1636, 2850, 1929, 2898, 0.99),
    ]
    r = extract(lines)
    assert r.amount == 2000.0
    assert r.fields["DEPOSIT AMOUNT"] == "LKR 2,000.00"
    assert r.fields["NOTES"] == "2"
    assert r.fields["VALUE"] == "LKR 1,000.00"
    assert r.fields["AMOUNT"] == "2,000.00"


def test_cdm_nonzero_cents_deposit_amount_prefers_consistent_breakdown_sum():
    """现金存款机不可能存入 .03 分，明确明细 4×1,000=4,000 一致时覆盖 4,000.03。"""
    lines = [
        _lr("COMMERCIAL BANK OF CEYLON PLC", 200, 100, 900, 150, 0.99),
        _lr("CARDLESS DEPOSIT", 400, 300, 800, 350, 0.99),
        _lr("ACCOUNT NUMBER 1001096962", 200, 400, 800, 450, 0.99),
        _lr("NOTES", 150, 700, 300, 740, 1.00),
        _lr("VALUE", 400, 700, 560, 740, 1.00),
        _lr("AMOUNT", 800, 700, 960, 740, 1.00),
        _lr("4", 210, 780, 250, 820, 1.00),
        _lr("LKR 1,000.00", 380, 780, 620, 820, 0.99),
        _lr("4,000.00", 800, 780, 980, 820, 0.99),
        _lr("DEPOSIT AMOUNT:", 150, 880, 450, 920, 0.99),
        _lr("LKR", 550, 880, 630, 920, 0.99),
        _lr("4,000.03", 800, 880, 980, 920, 0.95),
        _lr("TRANSACTION STATUS SUCCESSFUL", 150, 980, 800, 1020, 0.99),
    ]
    r = extract(lines)
    assert r.amount == 4000.0
    assert r.fields["DEPOSIT AMOUNT"] == "LKR 4,000.00"


def test_sampath_total_recovers_letter_zero_and_slight_x_overlap():
    """Sampath TOTAL 框略微覆盖右侧 LKR5.000.00 且 inline 为 LKR 5,OOO.00 时正确提取 5,000.00。"""
    lines = [
        _lr("Sampath Bank PLC", 500, 200, 950, 250, 0.99),
        _lr("DATE : 07-12-2026", 406, 878, 999, 931, 0.99),
        _lr("TIME", 406, 959, 550, 1030, 0.99),
        _lr("2:42 PM", 751, 959, 1001, 1030, 0.99),
        _lr("CARDLESS CASH DEPOSIT", 1025, 1132, 1746, 1176, 1.00),
        _lr("ACCOUNT NUMBER", 427, 1411, 950, 1458, 0.93),
        _lr("000911004008", 1025, 1398, 1440, 1452, 1.00),
        _lr("TOTAL", 476, 2329, 807, 2390, 0.99),
        _lr("LKR5.000.00", 782, 2326, 1183, 2380, 0.92),
        _lr("TOTAL : LKR 5,OOO.00", 469, 2326, 1186, 2383, 0.92),
        _lr("STATUS", 476, 2400, 680, 2460, 0.99),
        _lr("SUCCESS", 782, 2400, 1020, 2460, 0.99),
    ]
    r = extract(lines)
    assert r.bank == "sampath_bank"
    assert r.amount == 5000.0
    assert r.fields["TOTAL"] == "5,000.00"


def test_sampath_total_ignores_stray_digit_and_recovers_missing_decimal_via_denom_table():
    """Sampath TOTAL 右侧杂点 '1' 被忽略，丢小数点的 LKR200000 经 DENON/OTY 明细表校验还原为 2,000.00。"""
    lines = [
        _lr("Sampath Bank PLC", 838, 403, 1195, 450, 0.96),
        _lr("DATE", 597, 570, 693, 619, 1.00),
        _lr("04-12-2026", 749, 574, 969, 619, 0.99),
        _lr("CARDLESS CASH DEPOSIT", 984, 744, 1455, 792, 0.95),
        _lr("ACCOUNT NUMBER", 589, 906, 893, 958, 0.94),
        _lr("000911004008", 975, 915, 1245, 965, 0.98),
        _lr("DENON", 584, 959, 702, 1014, 0.91),
        _lr("OTY", 930, 969, 1007, 1020, 0.98),
        _lr("AMOUNT", 1310, 975, 1455, 1028, 0.99),
        _lr("0500", 585, 1020, 681, 1069, 0.91),
        _lr("0002", 930, 1026, 1024, 1075, 0.99),
        _lr("1000", 1357, 1037, 1455, 1086, 1.00),
        _lr("1000", 587, 1073, 685, 1129, 0.99),
        _lr("0001", 931, 1078, 1019, 1137, 0.99),
        _lr("1000", 1353, 1089, 1455, 1149, 1.00),
        _lr("TOTAL", 573, 1518, 682, 1582, 1.00),
        _lr("LKR200000", 785, 1535, 1052, 1599, 0.99),
        _lr("1", 1606, 1545, 1632, 1574, 0.91),
        _lr("STATUS", 564, 1577, 699, 1644, 0.99),
        _lr("SUCCESS", 783, 1593, 939, 1654, 0.99),
    ]
    r = extract(lines)
    assert r.bank == "sampath_bank"
    assert r.amount == 2000.0
    assert r.fields["TOTAL"] == "2,000.00"


def test_peoples_pay_wrapped_total_debit_and_polluted_fee_are_repaired():
    """People's Pay 折行导致 Total debit 截断为 25 且首行碎片 '5,0' 粘到 Fee 末尾时，应正确修复为 25.00 与 5,025.00。"""
    lines = [
        _lr("PEOPLE'S BANK", 300, 100, 700, 180, 0.99),
        _lr("Pay from", 100, 800, 350, 860, 0.99),
        _lr("Bank", 100, 900, 250, 960, 0.99),
        _lr("People's Bank", 600, 900, 1050, 960, 0.99),
        _lr("Account No", 100, 1150, 420, 1230, 0.99),
        _lr("068200*******46", 541, 1167, 1083, 1245, 1.00),
        _lr("Pay to", 100, 1800, 350, 1860, 0.99),
        _lr("Account No", 100, 2320, 420, 2400, 0.99),
        _lr("1001096962", 643, 2334, 1083, 2405, 1.00),
        _lr("Amount (LKR)", 129, 2611, 712, 2689, 0.99),
        _lr("5,000.00", 782, 2616, 1076, 2677, 1.00),
        _lr("Fee Amount (LKR )", 108, 3027, 739, 3111, 0.98),
        _lr("25.00", 900, 3033, 1083, 3111, 1.00),
        _lr("5,0", 980, 3130, 1080, 3190, 0.95),
        _lr("Total debit amount (LKR) 25.", 117, 3217, 1076, 3295, 1.00),
        _lr("Date & Time", 112, 3550, 450, 3628, 0.99),
        _lr("2026/12/04", 696, 3561, 1066, 3622, 1.00),
    ]
    r = extract(lines)
    assert r.bank == "peoples_bank"
    assert r.amount == 5000.0
    assert r.fee == 25.0
    assert r.total_debit == 5025.0
    assert r.fields["Fee Amount (LKR)"] == "25.00"
    assert r.fields["Total debit amount (LKR)"] == "5,025.00"


def test_wepay_payment_confirmation_email_extracts_all_fields():
    """WePay 邮件确认截图应提取金额、时间、卡号、Payment ID 与 bank=wepay。"""
    lines = [
        _lr("Thank you for using WePay,", 87, 1358, 943, 1435, 0.97),
        _lr("Payment Confirmation", 87, 1640, 629, 1688, 1.00),
        _lr("Paid to:", 84, 1757, 245, 1805, 1.00),
        _lr("Payment ID:", 84, 1819, 332, 1868, 1.00),
        _lr("633709864436", 513, 1819, 819, 1859, 1.00),
        _lr("Payment Date", 84, 1885, 372, 1924, 0.98),
        _lr("2026-12-03 08:00:41.0", 516, 1885, 966, 1924, 1.00),
        _lr("Account / Card", 87, 1950, 398, 1990, 0.99),
        _lr("438149XX..XX6981", 516, 1947, 903, 1987, 1.00),
        _lr("Amount:", 84, 2010, 262, 2058, 1.00),
        _lr("3030.00 LKR", 513, 2013, 773, 2053, 1.00),
        _lr("Status:", 78, 2067, 237, 2127, 1.00),
        _lr("Successful", 507, 2076, 739, 2118, 1.00),
        _lr("Reference:", 82, 2132, 305, 2187, 1.00),
        _lr("N/A", 511, 2138, 600, 2181, 1.00),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "wepay"
    assert r.amount == 3030.0
    assert r.fields["Amount"] == "LKR 3,030.00"
    assert r.fields["Payment ID"] == "633709864436"
    assert r.fields["Account / Card"] == "438149XX..XX6981"
    assert r.fields["Date & Time"] == "2026-12-03 08:00:41"
    assert r.fields["Status"] == "Successful"


def test_receipt_details_fund_transfer_successful_extracts_all_fields():
    """Fund Transfer Successful! / Receipt Details 版式应提取金额、收付款方、账号与参考号。"""
    lines = [
        _lr("Fund Transfer Successful!", 43, 592, 1160, 658, 0.98),
        _lr("Receipt Details", 435, 697, 762, 744, 1.00),
        _lr("Amount", 511, 939, 692, 989, 1.00),
        _lr("500.00 LKR", 317, 1011, 886, 1089, 0.99),
        _lr("Paid From", 76, 1364, 299, 1420, 1.00),
        _lr("P G", 1044, 1372, 1128, 1417, 0.88),
        _lr("C A SAMARASINGHE", 664, 1447, 1122, 1498, 1.00),
        _lr("0091 **** 7733", 788, 1525, 1125, 1581, 1.00),
        _lr("Beneficiary", 76, 1683, 322, 1745, 1.00),
        _lr("lak artha service pvt ltd", 606, 1689, 1111, 1736, 0.99),
        _lr("1001096962", 848, 1770, 1125, 1817, 1.00),
        _lr("Commercial Bank of Ceylon PLC", 430, 1853, 1119, 1900, 0.99),
        _lr("Transaction ID", 75, 2089, 392, 2136, 1.00),
        _lr("FT9407024", 868, 2089, 1122, 2136, 1.00),
        _lr("Receiver Reference", 78, 2170, 502, 2217, 1.00),
        _lr("asanka", 952, 2170, 1116, 2220, 1.00),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "commercial_bank"
    assert r.amount == 500.0
    assert r.fields["Amount"] == "LKR 500.00"
    assert r.fields["Beneficiary Account Number"] == "1001096962"
    assert r.fields["Beneficiary Name"] == "Lak Artha (Pvt) Ltd"
    assert r.fields["Transaction ID"] == "FT9407024"
    assert r.fields["Payer Account No"] == "0091 **** 7733"


def test_centered_fund_transfer_receipt_card_extracts_all_fields():
    """居中卡片式 Fund Transfer Receipt（LB Finance 等）应完整提取金额、时间、收付款方与参考号。"""
    lines = [
        _lr("Fund Transfer Receipt", 263, 392, 934, 453, 0.97),
        _lr("LKR 500.00", 387, 586, 811, 645, 0.99),
        _lr("Dec04, 202605:37PM", 387, 772, 813, 811, 0.96),
        _lr("From", 539, 1030, 655, 1090, 1.00),
        _lr("Welewaththe Gedara Alinda.", 216, 1139, 981, 1186, 0.99),
        _lr("Jayaruk Bandara", 369, 1206, 831, 1261, 1.00),
        _lr("********0259", 448, 1294, 749, 1354, 1.00),
        _lr("To", 568, 1447, 629, 1495, 0.99),
        _lr("Kasun", 506, 1538, 691, 1604, 1.00),
        _lr("106016534792", 441, 1647, 764, 1686, 1.00),
        _lr("LB FINANCE PLC", 424, 1739, 779, 1778, 1.00),
        _lr("Txn Ref: SYMF202612041737309895920", 167, 2000, 1036, 2039, 1.00),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "lb_finance"
    assert r.amount == 500.0
    assert r.fields["Amount"] == "LKR 500.00"
    assert r.fields["Date & Time"] == "2026-12-04 17:37:00"
    assert r.fields["Beneficiary Account Number"] == "106016534792"
    assert r.fields["Transaction Reference"] == "SYMF202612041737309895920"


def test_sinhala_centered_transfer_receipt_extracts_amount_account_and_ref():
    """僧伽罗语界面转账截图无英文标签时，仍应准确提取金额、收款账号、银行、参考号与日期。"""
    lines = [
        _lr("LKR 9,000.00", 248, 655, 907, 732, 0.98),
        _lr("Lak Artha Pvt Ltd", 328, 978, 865, 1030, 1.00),
        _lr("1001096962", 410, 1068, 790, 1128, 1.00),
        _lr("Commercial Bank PLC", 288, 1328, 912, 1378, 0.99),
        _lr("-0772216378 MMWT kumara", 193, 1632, 987, 1688, 1.00),
        _lr("-1033499/164638220", 298, 1818, 882, 1868, 1.00),
        _lr("C3cs as 6ea -08/12/2026 : 3.5", 222, 1920, 1195, 1980, 0.90),
        _lr("Back", 140, 2285, 320, 2360, 1.00),
        _lr("Recent", 852, 2288, 1092, 2358, 1.00),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "commercial_bank"
    assert r.amount == 9000.0
    assert r.fields["Amount"] == "LKR 9,000.00"
    assert r.fields["Beneficiary Account Number"] == "1001096962"
    assert r.fields["Beneficiary Name"] == "Lak Artha (Pvt) Ltd"
    assert r.fields["Transaction Reference"] == "1033499/164638220"
    assert r.fields["Date & Time"] == "2026-12-08 00:00:00"


def test_vishwa_transfered_date_layout_detected_without_logo_text():
    """Sampath Vishwa 底部 logo 仅认出 Sampath 且日期标签为 Transfered Date 时，仍识别为 vishwa 并解析时间。"""
    lines = [
        _lr("From Account", 398, 1734, 936, 1806, 0.98),
        _lr("111157413396", 1842, 1665, 2443, 1750, 1.00),
        _lr("To Account", 416, 2098, 838, 2175, 0.98),
        _lr("000911004008", 1785, 2055, 2443, 2123, 1.00),
        _lr("Bank", 421, 2305, 634, 2401, 1.00),
        _lr("SAMPATH BANK PLC", 1537, 2224, 2394, 2292, 0.95),
        _lr("Transfered Date", 434, 2683, 1025, 2755, 0.98),
        _lr("01Dec 202617:57:23", 1569, 2661, 2464, 2743, 0.96),
        _lr("Amount", 450, 3366, 760, 3472, 1.00),
        _lr("LKR5,000.00", 1533, 3367, 2486, 3519, 0.95),
        _lr("Sampath", 920, 3895, 1123, 3970, 0.99),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "vishwa"
    assert r.amount == 5000.0
    assert r.fields["To Account"] == "000911004008"
    assert r.fields["Transfered Date"] == "2026-12-01 17:57:23"


def test_sampath_upside_down_180_receipt_extracts_all_fields():
    """180° 倒置的 Sampath 小票（TOTAL/REFNO 在顶部且标签在右侧）应自动翻转坐标完整提取。"""
    lines = [
        _lr("Sampath Bank PLC", 1307, 932, 2008, 1014, 0.97),
        _lr("A000715120261130111009-01", 1067, 1101, 2150, 1178, 0.99),
        _lr("REFNO", 2325, 1093, 2567, 1173, 1.00),
        _lr(": SUCCESS", 1844, 1183, 2225, 1261, 0.95),
        _lr("STATUS", 2286, 1184, 2567, 1252, 0.99),
        _lr(": LKR 8.800.00", 1632, 1261, 2224, 1348, 0.98),
        _lr("TOTAL", 2353, 1257, 2570, 1339, 1.00),
        _lr(": 000911004008", 1093, 2220, 1721, 2283, 1.00),
        _lr("ACCOUNT NUMBER", 2006, 2190, 2643, 2248, 1.00),
        _lr(": LAK ARTHA SERVICES (P", 713, 2388, 1729, 2469, 0.99),
        _lr("CUSTOMER NAME", 2069, 2362, 2656, 2417, 1.00),
        _lr(": CARDLESS DEPOSIT", 943, 2584, 1730, 2638, 0.98),
        _lr("TRANSACTION", 2157, 2532, 2669, 2599, 1.00),
        _lr("DATE:30/11/2026", 1913, 2800, 2696, 2863, 0.98),
        _lr("ATM ID :A0007151", 951, 2862, 1664, 2910, 0.96),
        _lr("TRX ID :234208", 1027, 2762, 1655, 2819, 1.00),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "sampath_bank"
    assert r.amount == 8800.0
    assert r.fields["TOTAL"] == "8,800.00"
    assert r.fields["ACCOUNT NUMBER"] == "000911004008"
    assert r.fields["REFNO"] == "A000715120261130111009-01"


def test_seylan_cash_deposit_note_count_prefix_and_iso_datetime():
    """Seylan CDM 凭条 '5 - Rs. 9,000.00' 与 '2026/12/08 16:13:51' 应完整提取。"""
    lines = [
        _lr("SEYLAN BANK PLC", 300, 40, 700, 80, 0.99),
        _lr("CASH DEPOSIT", 350, 120, 650, 160, 0.99),
        _lr("DATE/TIME", 80, 200, 240, 240, 0.99),
        _lr(": 2026/12/08 16:13:51", 320, 200, 680, 240, 0.99),
        _lr("CDM ID", 80, 250, 220, 290, 0.99),
        _lr(": 13000001", 320, 250, 520, 290, 0.99),
        _lr("TRANSACTION NO", 80, 300, 290, 340, 0.99),
        _lr(": 202612081613760", 320, 300, 640, 340, 0.99),
        _lr("ACCOUNT DETAILS", 300, 380, 650, 420, 0.99),
        _lr("ACC NO", 80, 440, 220, 480, 0.99),
        _lr(": **********08001", 320, 440, 640, 480, 0.99),
        _lr("NAME", 80, 490, 200, 530, 0.99),
        _lr(": LAK ARTHA SERVICES (PVT) LT", 320, 490, 820, 530, 0.99),
        _lr("Total Deposit:", 80, 700, 290, 740, 0.99),
        _lr("5 - Rs. 9,000.00", 340, 700, 680, 740, 0.99),
        _lr("Transaction Successful", 250, 820, 680, 860, 0.99),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "seylan_bank"
    assert r.amount == 9000.0
    assert r.fields["TOTAL DEPOSIT"] == "9,000.00"
    assert r.fields["Date & Time"] == "2026-12-08 16:13:51"
    assert r.fields["TRANSACTION NO"] == "202612081613760"


def test_sideways_seylan_rotation_detects_orientation():
    import cv2
    from repayment_slip_ocr.main import _sideways_seylan_rotation

    lines = [
        _lr("SEYLAN", 800, 100, 840, 320),
        _lr("CASH DEPOSIT", 720, 120, 760, 360),
        _lr("Total Deposit", 220, 120, 260, 360),
    ]
    assert _sideways_seylan_rotation(lines, 1000) == cv2.ROTATE_90_COUNTERCLOCKWISE


def test_sampath_refno_repairs_misread_date_year():
    """Sampath 日期年份误读为 2020 时，与 REFNO 内嵌时间戳 20261201 校验并修正。"""
    lines = [
        _lr("Sampath Bank PLC", 300, 20, 600, 50),
        _lr("DATE", 20, 100, 100, 130), _lr("01-12-2020", 140, 100, 280, 130),
        _lr("TRANSACTION", 20, 200, 200, 230), _lr("CARDLESS CASH DEPOSIT", 250, 200, 700, 230),
        _lr("ACCOUNT NUMBER", 20, 260, 220, 290), _lr("000911004008", 250, 260, 470, 290),
        _lr("TOTAL", 20, 500, 120, 530), _lr("LKR 2,000.00", 250, 500, 450, 530),
        _lr("STATUS", 20, 540, 120, 570), _lr("SUCCESS", 250, 540, 400, 570),
        _lr("REFNO", 20, 580, 120, 610), _lr("A090026120261201132317-03", 250, 580, 700, 610),
    ]
    r = extract(lines)
    assert r.fields["Date & Time"] == "2026-12-01 13:23:17"


def test_wepay_payment_receipt_layout_extracts_all_fields():
    lines = [
        _lr("Thank you for using WePay, Rikaaz", 80, 400, 900, 460),
        _lr("Payment Receipt", 80, 520, 450, 570),
        _lr("AMOUNT :", 80, 600, 280, 640), _lr("12019.00 LKR", 500, 600, 820, 640),
        _lr("TRACE NO :", 80, 650, 280, 690), _lr("920948", 500, 650, 700, 690),
        _lr("REFERENCE NO :", 80, 700, 340, 740), _lr("233817920948", 500, 700, 820, 740),
        _lr("DATE :", 80, 750, 220, 790), _lr("04/12/2026 04:42 PM", 500, 750, 880, 790),
        _lr("TRANSACTION STATUS :", 80, 800, 420, 840), _lr("Successful", 500, 800, 740, 840),
        _lr("DEBIT INSTRUMENT :", 80, 850, 400, 890), _lr("438149XX..XX3650", 500, 850, 880, 890),
        _lr("PAYEE NAME :", 80, 900, 320, 940), _lr("1001096962", 500, 900, 760, 940),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "wepay"
    assert r.amount == 12019.0
    assert r.fields["Amount"] == "LKR 12,019.00"
    assert r.fields["Beneficiary Account Number"] == "1001096962"
    assert r.fields["Date & Time"] == "2026-12-04 16:42:00"
    assert r.fields["Transaction Reference"] == "233817920948"


def test_seylan_mobile_banking_receipt_details_extracts_all_fields():
    lines = [
        _lr("Transaction Successful", 40, 120, 420, 160),
        _lr("Receipt details", 40, 180, 260, 210),
        _lr("Paid From", 40, 260, 180, 290),
        _lr("M SALMAN FATHIMA SAFNA", 500, 290, 960, 320),
        _lr("1390 1******9 120", 650, 330, 960, 360),
        _lr("Paid To", 40, 410, 160, 440),
        _lr("lak artha pvt ltd", 700, 410, 960, 440),
        _lr("1001096962", 760, 450, 960, 480),
        _lr("COMMERCIAL BANK - CEFT", 600, 490, 960, 520),
        _lr("Date/Time", 40, 560, 180, 590), _lr("2026/12/07 10:56:49", 680, 560, 960, 590),
        _lr("Beneficiary Reference", 40, 600, 280, 630), _lr("D74GYK", 820, 600, 960, 630),
        _lr("Transaction ID", 40, 640, 220, 670), _lr("FT0029871621", 740, 640, 960, 670),
        _lr("Amount", 40, 800, 160, 840), _lr("LKR 3,000.00", 720, 800, 960, 840),
        _lr("SEYLAN MOBILE BANKING", 80, 900, 320, 950),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "seylan_bank"
    assert r.amount == 3000.0
    assert r.fields["Amount"] == "LKR 3,000.00"
    assert r.fields["Beneficiary Account Number"] == "1001096962"
    assert r.fields["Date & Time"] == "2026-12-07 10:56:49"
    assert r.fields["Transaction Reference"] == "FT0029871621"


def test_ipay_paid_card_extracts_all_fields():
    lines = [
        _lr("LKR 21,260.00", 240, 250, 760, 320),
        _lr("Monday 07 December 2026 09:27AM", 200, 340, 800, 380),
        _lr("PAID", 420, 400, 580, 440),
        _lr("Transaction ID", 80, 520, 320, 560), _lr("2026120703571500002", 500, 520, 900, 560),
        _lr("Paid by", 80, 600, 240, 640), _lr("Regional Development", 500, 600, 880, 640),
        _lr("********6471", 500, 645, 760, 680),
        _lr("Paid to", 80, 720, 240, 760), _lr("Commercial Bank PLC", 500, 720, 880, 760),
        _lr("1001096962", 500, 765, 760, 800),
        _lr("Pay Again", 350, 900, 650, 950),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "ipay"
    assert r.amount == 21260.0
    assert r.fields["Beneficiary Account Number"] == "1001096962"
    assert r.fields["Transaction Reference"] == "2026120703571500002"


def test_nsb_pay_dark_mode_receipt_extracts_all_fields():
    lines = [
        _lr("Payment Details", 100, 200, 400, 250),
        _lr("FUND TRANSFER", 300, 340, 560, 380),
        _lr("Rs. 1,000.00", 300, 400, 560, 450),
        _lr("Beneficiary Name", 100, 480, 340, 520), _lr("lak artha services(pvt)ltd", 380, 480, 760, 520),
        _lr("Fee", 100, 540, 200, 580), _lr("Rs. 25.00", 540, 540, 720, 580),
        _lr("To Account No", 100, 600, 300, 640), _lr("****6962", 540, 600, 720, 640),
        _lr("To Bank", 100, 660, 240, 700), _lr("Commercial Bank PLC", 420, 660, 740, 700),
        _lr("Description", 100, 720, 260, 760), _lr("loan", 600, 720, 720, 760),
        _lr("Paid Using", 100, 780, 260, 820), _lr("****1969 (satheeshkala)", 380, 780, 740, 820),
        _lr("Transaction ID", 100, 840, 300, 880), _lr("1623986228", 500, 840, 720, 880),
        _lr("Customer Name", 100, 900, 320, 940), _lr("muththaiya satheeskala", 380, 900, 740, 940),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "nsb"
    assert r.amount == 1000.0
    assert r.fee == 25.0
    assert r.fields["To Account No"] == "****6962"
    assert r.fields["Transaction Reference"] == "1623986228"


def test_amana_bank_transfer_confirmation_extracts_all_fields():
    lines = [
        _lr("Amana Bank Transfer Confirmation", 200, 120, 800, 170),
        _lr("XXXXXXXX002", 120, 360, 360, 400),
        _lr("1001096962", 640, 360, 860, 400),
        _lr("Amount", 220, 600, 380, 640), _lr(": LKR 13,300.00", 480, 600, 780, 640),
        _lr("Date & Time", 220, 660, 420, 700), _lr(": 04-12-2026 6:28:08 PM", 480, 660, 860, 700),
        _lr("Purpose", 220, 720, 380, 760), _lr(": safras 200010103829", 480, 720, 840, 760),
        _lr("Receipt ID", 220, 780, 400, 820), _lr(": 29011924", 480, 780, 680, 820),
        _lr("Status", 220, 840, 360, 880), _lr(": APPROVED", 480, 840, 700, 880),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "amana_bank"
    assert r.amount == 13300.0
    assert r.fields["Beneficiary Account Number"] == "1001096962"
    assert r.fields["Date & Time"] == "2026-12-04 18:28:08"
    assert r.fields["Transaction Reference"] == "29011924"


def test_bank_sms_transfer_alert_extracts_all_fields():
    lines = [
        _lr("LANKAPAY - ONLINE", 80, 200, 500, 240),
        _lr("Transfer of LKR 3000.00 to", 80, 250, 600, 290),
        _lr("your A/C 1**962 on", 80, 300, 520, 340),
        _lr("2026-12-07 11:35 Ref", 80, 350, 520, 390),
        _lr("2612072469109737 is", 80, 400, 520, 440),
        _lr("successful. CallCentre 1961", 80, 450, 600, 490),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "peoples_bank"
    assert r.amount == 3000.0
    assert r.fields["Beneficiary Account Number"] == "1**962"
    assert r.fields["Date & Time"] == "2026-12-07 11:35:00"
    assert r.fields["Transaction Reference"] == "2612072469109737"


def test_dialog_pay_transaction_submitted_total_amount_layout():
    lines = [
        _lr("Transaction Submitted", 350, 200, 650, 240),
        _lr("Total Amount", 50, 280, 240, 320), _lr("Rs. 5,050.00", 720, 280, 920, 320),
        _lr("Amount", 50, 340, 180, 380), _lr("Rs. 5,050.00", 720, 340, 920, 380),
        _lr("To", 50, 390, 120, 430), _lr("Commercial Bank of Ceylon PLC", 540, 390, 920, 430),
        _lr("Account Number", 50, 440, 260, 480), _lr("1001096962", 740, 440, 920, 480),
        _lr("Date and Time", 50, 490, 240, 530), _lr("03/12/2026 | 11:02 PM", 640, 490, 920, 530),
        _lr("Remarks", 50, 540, 180, 580), _lr("6QWNEH", 780, 540, 920, 580),
        _lr("Transaction ID", 50, 590, 240, 630), _lr("0117790", 780, 590, 920, 630),
        _lr("Empower your finances with Dialog Pay", 120, 660, 860, 700),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "dialog_pay"
    assert r.amount == 5050.0
    assert r.fields["Account Number"] == "1001096962"
    assert r.fields["Transaction Reference"] == "0117790"


def test_peoples_bank_scrolled_email_extracts_all_fields():
    lines = [
        _lr("Instruction Date", 80, 150, 260, 200), _lr(": 2026-12-08 13:54", 300, 150, 600, 200),
        _lr("Transfer Date", 80, 220, 260, 270), _lr(": 2026-12-08 13:54", 300, 220, 600, 270),
        _lr("Reference No.", 80, 290, 260, 340), _lr(": 2612082480774486", 300, 290, 640, 340),
        _lr("To Account No.", 80, 420, 260, 470), _lr(": 1**962", 300, 420, 460, 470),
        _lr("Transfer Amount", 80, 490, 260, 540), _lr(": LKR 7887.00", 300, 490, 540, 540),
        _lr("Charges", 80, 560, 220, 600), _lr(": LKR 25.00", 300, 560, 500, 600),
        _lr("Total Debit Amount", 80, 620, 260, 670), _lr(": LKR 7912.00", 300, 620, 540, 670),
        _lr("Payment Mode", 80, 760, 260, 810), _lr(": LANKAPAY - ONLINE", 300, 760, 620, 810),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "peoples_bank"
    assert r.amount == 7887.0
    assert r.fee == 25.0
    assert r.total_debit == 7912.0
    assert r.fields["Transaction Reference"] == "2612082480774486"


def test_peoples_pay_scrolled_screen_detected_without_header():
    lines = [
        _lr("Bank Name", 100, 200, 300, 240), _lr("Commercial Bank PLC", 460, 200, 900, 240),
        _lr("Account No", 100, 260, 300, 300), _lr("1001096962", 620, 260, 900, 300),
        _lr("Amount ( LKR )", 100, 360, 380, 410), _lr("9,896.00", 720, 360, 900, 410),
        _lr("Fee Amount ( LKR )", 100, 480, 420, 530), _lr("25.00", 780, 480, 900, 530),
        _lr("Total debit amount ( LKR )", 100, 550, 520, 600), _lr("9,921.00", 720, 550, 900, 600),
        _lr("Date & Time", 100, 680, 320, 730), _lr("2026/12/05 09:01:25", 500, 680, 900, 730),
        _lr("Trace No", 100, 780, 280, 830), _lr("2026120500523603", 520, 780, 900, 830),
        _lr("Remarks - Max 16 characters", 100, 880, 620, 930),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "peoples_bank"
    assert r.amount == 9896.0
    assert r.total_debit == 9921.0
    assert r.fields["Trace No"] == "2026120500523603"


def test_sampath_cardless_deposit_detected_with_blurred_header():
    lines = [
        _lr("thPC", 823, 864, 1247, 938),
        _lr("DATE", 474, 1051, 620, 1119), _lr("08-12-2026", 650, 1051, 974, 1119),
        _lr("ATM ID", 1072, 1078, 1254, 1132), _lr("A0003221", 1370, 1084, 1596, 1152),
        _lr("TRX ID", 1074, 1148, 1298, 1200), _lr("556649", 1420, 1143, 1605, 1225),
        _lr("TRANSACTION", 474, 1263, 807, 1345), _lr("CARDLESS CASH DEPOSIT", 973, 1276, 1581, 1352),
        _lr("CUSTOMER NAME", 473, 1412, 854, 1476), _lr("LAK ARTHA SERVICES (P", 977, 1428, 1580, 1484),
        _lr("ACCOUNT NUMBER", 465, 1480, 882, 1553), _lr("000911004008", 977, 1496, 1326, 1552),
        _lr("QTY", 915, 1566, 1026, 1634), _lr("AMOUNT", 1406, 1568, 1584, 1628),
        _lr("0500", 456, 1610, 601, 1694), _lr("0001", 921, 1636, 1044, 1696), _lr("500", 1481, 1640, 1588, 1712),
        _lr("TOTAL", 437, 2284, 604, 2356), _lr("LKR500.00", 727, 2288, 1044, 2356),
        _lr("STATUS", 429, 2364, 639, 2432), _lr("SUCCESS", 731, 2364, 953, 2432),
        _lr("REFNO", 429, 2448, 600, 2508), _lr("A000322120261208115311-03", 735, 2448, 1473, 2504),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "sampath_bank"
    assert r.amount == 500.0
    assert r.fields["ACCOUNT NUMBER"] == "000911004008"
    assert r.fields["ATM ID"] == "A0003221"
    assert r.fields["TRX ID"] == "556649"
    assert r.fields["REFNO"] == "A000322120261208115311-03"


def test_peoples_bank_email_wrapped_left_column_labels():
    lines = [
        _lr("Transfer", 89, 503, 260, 553), _lr("Date", 87, 556, 190, 606),
        _lr(": 2026-12-08 13:54", 312, 533, 675, 572),
        _lr("Reference :", 88, 611, 338, 670), _lr("No.", 85, 666, 160, 721),
        _lr("2612082480774486", 312, 667, 704, 717),
        _lr("From", 88, 721, 203, 785), _lr("Account", 88, 777, 263, 834), _lr("No.", 85, 830, 160, 885),
        _lr(": 2**644", 309, 786, 473, 825),
        _lr("To", 87, 895, 147, 942), _lr("Account", 87, 945, 260, 992), _lr("No.", 85, 991, 160, 1046),
        _lr(": 1**962", 306, 942, 473, 989),
        _lr("Transfer", 87, 1056, 257, 1106), _lr("Amount", 87, 1108, 251, 1156),
        _lr(": LKR 7887.00", 307, 1080, 583, 1134),
        _lr("Charges", 85, 1166, 257, 1223), _lr(": LKR 25.00", 306, 1172, 534, 1220),
        _lr("Exchange", 86, 1344, 287, 1404), _lr("Rate", 84, 1397, 185, 1447),
        _lr(" :1.0000000", 262, 1360, 543, 1426),
        _lr("Beneficiary : LAK ARTHA", 84, 1458, 563, 1509), _lr("Name", 87, 1517, 211, 1559),
        _lr("SERVICES PVT LTD", 312, 1514, 678, 1553),
        _lr("Payment", 84, 1572, 268, 1622), _lr("Mode", 84, 1622, 202, 1672),
        _lr(": LANKAPAY -", 303, 1575, 571, 1622), _lr("ONLINE", 309, 1625, 467, 1675),
        _lr("Beneficiary", 82, 1847, 303, 1901), _lr("Branch", 81, 1900, 228, 1950), _lr("Name", 80, 1947, 209, 2004),
        _lr(": Head Office", 306, 1903, 554, 1950),
        _lr("Remark", 81, 2039, 239, 2089), _lr(": NQQ9S5", 309, 2017, 499, 2064), _lr("711009121", 312, 2067, 534, 2114),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "peoples_bank"
    assert r.amount == 7887.0
    assert r.fee == 25.0
    assert r.total_debit == 7912.0
    assert r.fields["Transaction Reference"] == "2612082480774486"
    assert r.fields["Date & Time"] == "2026-12-08 13:54:00"
    assert r.fields["From Account No."] == "2**644"
    assert r.fields["To Account No."] == "1**962"
    assert r.fields["Beneficiary Name"] == "LAK ARTHA SERVICES PVT LTD"
    assert r.fields["Remarks"] == "NQQ9S5 711009121"


def test_seylan_cdm_id_ignores_adjacent_datetime():
    lines = [
        _lr("SEYLAN", 800, 915, 1541, 1049),
        _lr("CASH DEPOSIT", 820, 1243, 1204, 1333),
        _lr("DATE/TIME", 392, 1347, 696, 1437),
        _lr(": 2026/12/08 16:19:19", 875, 1379, 1549, 1469),
        _lr("CDM ID", 393, 1411, 601, 1497),
        _lr("13000001", 937, 1452, 1191, 1520),
        _lr("TRANSACTION NO:202612081619762", 388, 1475, 1419, 1609),
        _lr("ACCOUNT DETAILS", 733, 1631, 1224, 1725),
        _lr("ACC NO **********08001", 364, 1743, 1248, 1877),
        _lr("NAME", 360, 1805, 516, 1915),
        _lr(": LAK ARTHA SERVICES (PVT) LT", 650, 1831, 1677, 1957),
        _lr("Total Deposit:", 308, 2475, 831, 2581),
        _lr("4-Rs.400.00", 924, 2491, 1455, 2613),
        _lr("Transaction Successful", 558, 2851, 1307, 2961),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "seylan_bank"
    assert r.fields["CDM ID"] == "13000001"
    assert r.fields["Date & Time"] == "2026-12-08 16:19:19"
    assert r.amount == 400.0


def test_sampath_glued_total_and_noisy_bank_header_extracts_all_fields():
    lines = [
        _lr("Satath Bank PLC", 1256, 1419, 1753, 1492, 0.71),
        _lr("DATE", 906, 1628, 1040, 1696, 0.80),
        _lr("9-12-2026", 1165, 1633, 1435, 1693, 0.85),
        _lr("9-12-2020", 1165, 1634, 1435, 1694, 0.85),
        _lr("TIME", 905, 1704, 1050, 1771, 0.93),
        _lr("5:08", 1211, 1706, 1437, 1766, 0.77),
        _lr("ATM ID", 1555, 1634, 1802, 1696, 0.80),
        _lr("A0015641", 1891, 1635, 2143, 1696, 0.83),
        _lr("TRX ID", 1552, 1708, 1751, 1769, 0.81),
        _lr("992706", 1951, 1712, 2155, 1774, 0.74),
        _lr("CARDLESS CASH DEPOSIT", 1453, 1849, 2129, 1925, 0.94),
        _lr("CUSTOWER NANE", 873, 1988, 1307, 2075, 0.81),
        _lr("LAK ARTHA SERVICES", 1446, 2007, 2128, 2081, 0.90),
        _lr("AGCOUNT NUMBER", 864, 2074, 1336, 2151, 0.76),
        _lr("000911004008", 1446, 2087, 1839, 2153, 0.86),
        _lr("REMARK NA", 799, 2847, 1233, 2930, 0.94),
        _lr("TOTALLKR1.300.00", 777, 3034, 1578, 3128, 0.94),
        _lr("STATUS SUCCESS", 777, 3136, 1399, 3226, 0.95),
        _lr("REFNO", 768, 3243, 970, 3316, 0.97),
        _lr("A001564120261209170821-03", 1138, 3247, 2043, 3326, 0.99),
        _lr("4001564120261209170821-03", 1140, 3249, 2040, 3322, 0.975),
        _lr("1001504120261209170821-03", 1141, 3265, 2037, 3317, 0.92),
        _lr("A00156412026120917082103", 1031, 3244, 2522, 3381, 0.93),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "sampath_bank"
    assert r.amount == 1300.0
    assert r.fields["TOTAL"] == "1,300.00"
    assert r.fields["CUSTOMER NAME"] == "LAK ARTHA SERVICES"
    assert r.fields["ACCOUNT NUMBER"] == "000911004008"
    assert r.fields["REFNO"] == "A001564120261209170821-03"
    assert r.fields["Date & Time"] == "2026-12-09 17:08:00"


def test_sampath_glued_date_and_time_extract_datetime():
    lines = [
        _lr("Sampath Bank PLC", 1119, 1186, 1783, 1262, 0.97),
        _lr("DATE09-12-2026", 722, 990, 1340, 1062, 0.92),
        _lr("TIME4:45PM", 672, 1501, 1375, 1581, 0.88),
        _lr("ATM ID", 1524, 1415, 1793, 1504, 0.91),
        _lr("A0011721", 1979, 1408, 2321, 1487, 0.99),
        _lr("TRANSACTION", 682, 1662, 1129, 1747, 1.0),
        _lr("CARDLESS CASH DEPOSIT", 1384, 1662, 2300, 1730, 0.97),
        _lr("ACCOUNT NUMBER", 673, 1912, 1228, 1972, 0.99),
        _lr("000911004008", 1393, 1904, 1901, 1976, 1.0),
        _lr("TOTAL", 624, 2782, 835, 2887, 1.0),
        _lr("LKR 5,000.00", 1035, 2800, 1559, 2889, 0.93),
        _lr("STATUS", 611, 2863, 883, 2981, 1.0),
        _lr("SUCCESS", 1036, 2880, 1351, 2974, 1.0),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "sampath_bank"
    assert r.fields["DATE"] == "09-12-2026"
    assert r.fields["TIME"] == "4:45PM"
    assert r.fields["Date & Time"] == "2026-12-09 16:45:00"


def test_seylan_seq_ignores_adjacent_time_and_picks_digits():
    lines = [
        _lr("SEYLAN", 1406, 817, 1938, 1024, 1.0),
        _lr("CASH DEPOSIT", 1372, 1523, 1839, 1610, 0.97),
        _lr("DATE/TIME", 728, 1706, 1147, 1803, 0.99),
        _lr("09.12.2026", 1340, 1769, 1745, 1851, 1.0),
        _lr("18:07", 1830, 1813, 2029, 1899, 0.99),
        _lr("SEQ#", 733, 1802, 935, 1894, 1.0),
        _lr("150970", 1344, 1856, 1607, 1937, 1.0),
        _lr("ATM", 731, 1901, 898, 1997, 0.97),
        _lr("CRMPND1B", 1345, 1937, 1681, 2023, 0.95),
        _lr("REF#", 738, 1985, 940, 2081, 1.0),
        _lr("R0000002696421", 1304, 2024, 1852, 2106, 0.99),
        _lr("ACCOUNT DETAILS", 1366, 2202, 1945, 2284, 0.99),
        _lr("ACC NO", 746, 2462, 1051, 2563, 0.99),
        _lr("**********08001", 1335, 2467, 1920, 2544, 0.99),
        _lr("NAME", 746, 2558, 962, 2664, 1.0),
        _lr("LAK ARTHA SERVI", 1369, 2549, 1963, 2635, 0.99),
        _lr("TOTAL DEPOSIT:", 776, 3469, 1435, 3570, 1.0),
        _lr("11,200.00", 1703, 3345, 2063, 3446, 0.96),
        _lr("TRANSACTION SUCCESSFUL", 1269, 3706, 2140, 3802, 1.0),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "seylan_bank"
    assert r.fields["SEQ#"] == "150970"
    assert r.fields["Date & Time"] == "2026-12-09 18:07:00"


def test_combank_to_only_tilted_photo_and_unpunctuated_txn_ref():
    lines = [
        OcrLine(text="Transfer Successful!", confidence=0.99, box=[[799, 1321], [2188, 1331], [2187, 1458], [798, 1449]]),
        OcrLine(text="LKR 1,000.00", confidence=0.95, box=[[995, 1534], [1993, 1543], [1992, 1662], [994, 1653]]),
        OcrLine(text="to", confidence=0.96, box=[[1459, 1870], [1550, 1870], [1550, 1942], [1459, 1942]]),
        OcrLine(text="Ruk", confidence=1.00, box=[[1415, 2002], [1597, 2002], [1597, 2100], [1415, 2100]]),
        OcrLine(text="1001096962", confidence=1.00, box=[[1211, 2142], [1796, 2133], [1798, 2222], [1212, 2232]]),
        OcrLine(text="Commercial Bank PLC", confidence=0.99, box=[[1019, 2623], [1982, 2600], [1985, 2690], [1022, 2712]]),
        OcrLine(text="Receiver reference-Lak Artha", confidence=0.98, box=[[841, 2988], [2121, 2953], [2124, 3042], [844, 3078]]),
        OcrLine(text="Transaction Reference", confidence=0.99, box=[[976, 3158], [1956, 3136], [1958, 3221], [978, 3243]]),
        OcrLine(text="1691687/164820389", confidence=1.00, box=[[1041, 3265], [1947, 3238], [1950, 3327], [1044, 3354]]),
        OcrLine(text="Date/Time -09/12/2026 : 4.54 PM", confidence=0.96, box=[[785, 3439], [2203, 3395], [2206, 3484], [788, 3528]]),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "commercial_bank"
    assert r.amount == 1000.0
    assert r.fields["Beneficiary Name"] == "Ruk"
    assert r.fields["Beneficiary Account Number"] == "1001096962"
    assert r.fields["Receiver Reference"] == "Lak Artha"
    assert r.fields["Transaction Reference"] == "1691687/164820389"
    assert r.fields["Payment Reference"] == "1691687/164820389"
    assert r.fields["Date/Time"] == "2026-12-09 16:54:00"


def test_receipt_details_transfer_extracts_date_and_time():
    lines = [
        _lr("Fund Transfer Successful!", 43, 575, 1160, 642, 1.00),
        _lr("Receipt Details", 438, 681, 762, 728, 1.00),
        _lr("Amount", 511, 920, 692, 970, 1.00),
        _lr("500.00 LKR", 317, 995, 886, 1072, 1.00),
        _lr("Paid From", 78, 1350, 300, 1400, 1.00),
        _lr("P G", 1044, 1353, 1125, 1397, 0.94),
        _lr("C A SAMARASINGHE", 666, 1436, 1119, 1475, 0.99),
        _lr("0091 **** 7733", 788, 1506, 1125, 1561, 0.99),
        _lr("Beneficiary", 77, 1663, 327, 1719, 1.00),
        _lr("lak artha service pvt ltd", 609, 1672, 1111, 1720, 0.99),
        _lr("1001096962", 848, 1750, 1122, 1797, 1.00),
        _lr("Commercial Bank of Ceylon PLC", 427, 1834, 1119, 1881, 1.00),
        _lr("Transaction ID", 78, 2072, 392, 2120, 1.00),
        _lr("FT9412357", 871, 2070, 1119, 2120, 1.00),
        _lr("Receiver Reference", 78, 2153, 496, 2200, 0.98),
        _lr("asanka", 961, 2147, 1128, 2206, 1.00),
        _lr("Date and Time.", 78, 2311, 395, 2359, 0.97),
        _lr("2026/12/09 16:10:41", 669, 2311, 1119, 2359, 1.00),
        _lr("Status", 75, 2392, 225, 2442, 1.00),
        _lr("SUCCESS", 909, 2389, 1122, 2439, 1.00),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.datetime == "2026-12-09T16:10:41"
    assert r.fields["Date & Time"] == "2026-12-09 16:10:41"
    assert r.fields["Transaction Reference"] == "FT9412357"


def test_rdb_quick_transaction_receipt_extracts_all_fields():
    lines = [
        _lr("Transaction Receipt", 427, 747, 782, 792, 1.00),
        _lr("Sender's Name", 64, 820, 274, 865, 1.00),
        _lr("Susantha Rathnayake", 843, 831, 1140, 873, 1.00),
        _lr("Bank Name", 61, 907, 222, 946, 1.00),
        _lr("RDB Bank", 994, 906, 1137, 952, 1.00),
        _lr("Bank Account Number", 64, 979, 364, 1022, 1.00),
        _lr("4350****0153", 953, 982, 1149, 1028, 0.99),
        _lr("Transaction Amount", 61, 1061, 338, 1103, 1.00),
        _lr("LKR 20,100.00", 933, 1060, 1134, 1106, 1.00),
        _lr("Transaction Date/Time", 61, 1139, 369, 1181, 1.00),
        _lr("09 Dec 2026, 10:58 AM", 820, 1142, 1134, 1184, 1.00),
        _lr("Transaction Type", 58, 1217, 297, 1263, 0.97),
        _lr("Fund Transfer", 946, 1220, 1142, 1260, 1.00),
        _lr("Transaction ID", 59, 1290, 260, 1336, 1.00),
        _lr("223729", 1033, 1299, 1139, 1338, 1.00),
        _lr("Status", 58, 1377, 156, 1416, 1.00),
        _lr("SUCCESS", 987, 1377, 1125, 1416, 1.00),
        _lr("Beneficiary Name", 63, 1458, 300, 1495, 1.00),
        _lr("lakartha", 1023, 1449, 1143, 1498, 0.96),
        _lr("Destination Bank", 56, 1525, 292, 1571, 0.98),
        _lr("Commercial Bank Of Ceylon PLC", 693, 1534, 1128, 1576, 0.99),
        _lr("Destination Account No.", 58, 1606, 378, 1649, 0.98),
        _lr("1001096962", 966, 1615, 1139, 1654, 1.00),
        _lr("Reference", 58, 1691, 205, 1730, 0.96),
        _lr("transfer", 1024, 1696, 1142, 1735, 1.00),
        _lr("Convenience Fee", 61, 1766, 292, 1808, 1.00),
        _lr("25.00", 1053, 1769, 1142, 1808, 1.00),
        _lr("RDB Regional Development Bank", 398, 1981, 788, 2024, 0.98),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "rdb"
    assert r.amount == 20100.0
    assert r.fee == 25.0
    assert r.total_debit == 20125.0
    assert r.datetime == "2026-12-09T10:58:00"
    assert r.payer.name == "Susantha Rathnayake"
    assert r.payer.account == "4350****0153"
    assert r.payee.name == "Lak Artha (Pvt) Ltd"
    assert r.payee.account == "1001096962"
    assert r.fields["Transaction Reference"] == "223729"
    assert r.fields["Remarks"] == "transfer"


def test_peoples_otp_transfer_description_populates_remarks():
    lines = [
        _lr("PEOPLE'S BANK", 50, 100, 400, 130),
        _lr("One Time Transfer", 50, 150, 400, 180),
        _lr("ACKNOWLEDGEMENT", 50, 200, 400, 230),
        _lr("Beneficiary Account Number", 50, 300, 500, 330),
        _lr("175013968708001", 50, 340, 400, 370),
        _lr("Beneficiary Name", 50, 400, 400, 430),
        _lr("LAK ARTHA PVT LTD", 50, 440, 450, 470),
        _lr("Transfer Amount", 50, 500, 400, 530),
        _lr("LKR 11,800.00", 50, 540, 350, 570),
        _lr("Transfer On", 50, 600, 300, 630),
        _lr("09-12-2026", 50, 640, 300, 670),
        _lr("Transfer Description", 50, 700, 400, 730),
        _lr("E383KG", 50, 740, 250, 770),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "peoples_bank"
    assert r.references.remarks == "E383KG"
    assert r.fields["Remarks"] == "E383KG"
    assert r.fields["Date & Time"] == "2026-12-09 00:00:00"


def test_combank_cdm_noisy_commercialbank_and_caroless_not_misclassified_as_boc():
    lines = [
        _lr("COMMERCIALBANK", 1304, 1644, 1996, 1697, 0.98),
        _lr("RCIAL BANK OF CEYLONLC", 1239, 1765, 1892, 1847, 0.81),
        _lr("TIME", 1400, 2000, 1520, 2050, 0.95),
        _lr("05:05", 1400, 2060, 1540, 2110, 0.95),
        _lr("TRACE", 1560, 2000, 1720, 2050, 0.95),
        _lr("9026", 1560, 2060, 1680, 2110, 0.95),
        _lr("CAROLESS DEPOSIT", 1446, 2290, 1882, 2377, 0.95),
        _lr("ACCOUNT NUMBER", 1064, 2376, 1437, 2450, 0.90),
        _lr("1001096962", 1460, 2376, 1800, 2450, 0.95),
        _lr("CUSTOMER NAME", 1064, 2480, 1437, 2550, 0.90),
        _lr("LAK ARTHA SERVICES", 1460, 2480, 1920, 2550, 0.95),
        _lr("DEPOSIT AMOUNT", 1009, 3266, 1381, 3378, 0.94),
        _lr("2,000.00", 1767, 3314, 1990, 3374, 0.98),
        _lr("TRANSACTION STATUS", 1009, 3400, 1450, 3460, 0.95),
        _lr("SUCCESSFUL", 1500, 3400, 1800, 3460, 0.95),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "commercial_bank"
    assert r.amount == 2000.0
    assert r.fields["ACCOUNT NUMBER"] == "1001096962"
    assert r.fields["TRACE"] == "9026"


def test_combank_cdm_cash_deposit_extracts_all_fields_and_ignores_tel_ref():
    lines = [
        _lr("COMMERCIAL BANK", 690, 581, 2018, 753, 0.96),
        _lr("TEL0312233855", 1049, 1011, 1705, 1110, 0.98),
        _lr("CASH DEPOSIT", 1126, 1177, 1591, 1262, 0.97),
        _lr("DATE/TIME", 614, 1321, 983, 1416, 0.99),
        _lr("2026/12/1014:56:38", 1278, 1345, 1995, 1415, 0.98),
        _lr("BRANCH", 615, 1401, 871, 1497, 1.00),
        _lr("NEGOMBO", 1277, 1425, 1550, 1496, 1.00),
        _lr("CDM ID", 617, 1488, 869, 1577, 0.92),
        _lr("00013001", 1278, 1504, 1582, 1577, 1.00),
        _lr("TRANSACTION NO", 627, 1563, 1179, 1662, 0.98),
        _lr("202612101456544", 1283, 1586, 1842, 1654, 1.00),
        _lr("CONTACT NO", 619, 1644, 1018, 1739, 0.97),
        _lr("0765665624", 1280, 1663, 1658, 1736, 1.00),
        _lr("REFERENCE", 623, 1734, 975, 1814, 1.00),
        _lr("ACCOUNT DETAILS", 1057, 1906, 1615, 1972, 0.97),
        _lr("ACC.", 617, 2053, 826, 2146, 0.99),
        _lr("NO1001096962", 813, 2057, 1465, 2146, 1.00),
        _lr("NAME", 604, 2125, 804, 2236, 0.96),
        _lr("LAK ARTHA SERVICES", 1026, 2134, 1786, 2218, 0.96),
        _lr("Total Deposit:", 599, 2801, 1215, 2899, 0.94),
        _lr("1-Rs.50000", 1317, 2784, 1908, 2873, 0.98),
        _lr("1-Rs.500.00", 1321, 2784, 1912, 2873, 0.94),
        _lr("Transaction Successful", 921, 3945, 1771, 4034, 0.98),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "commercial_bank"
    assert r.doc_type == "cash_deposit_slip"
    assert r.amount == 500.0
    assert r.datetime == "2026-12-10T14:56:38"
    assert r.fields["BRANCH"] == "NEGOMBO"
    assert r.fields["CDM ID"] == "00013001"
    assert r.fields["TRANSACTION NO"] == "202612101456544"
    assert r.fields["CONTACT NO"] == "0765665624"
    assert r.fields["ACC NO"] == "1001096962"
    assert r.fields["NAME"] == "LAK ARTHA SERVICES"
    assert r.fields["TOTAL DEPOSIT"] == "500.00"
    assert r.fields["Payment Reference"] == "202612101456544"


def test_combank_to_only_missing_to_label_and_noisy_reference_and_time():
    lines = [
        _lr("Transfer Successful!", 812, 1334, 1910, 1436, 0.95),
        _lr("LKR 500.00", 1017, 1491, 1689, 1616, 0.96),
        _lr("Ruk", 1285, 1908, 1463, 1989, 0.99),
        _lr("1001096962", 1145, 2011, 1609, 2104, 1.00),
        _lr("Commercial Bank PLC", 1006, 2368, 1748, 2457, 0.94),
        _lr("Receiver Relerence -Lak aut", 872, 2581, 1828, 2666, 0.87),
        _lr("Transaction relerenc", 1015, 2724, 1715, 2797, 0.86),
        _lr("1691687/164985949", 1023, 2789, 1729, 2887, 0.88),
        _lr("Date/Time-10/12/2026-309 PM", 915, 2934, 1985, 3031, 0.88),
        _lr("Beneliciary Notned", 1054, 3163, 1703, 3252, 0.81),
        _lr("Make Another Payment", 611, 3609, 1542, 3698, 0.93),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "commercial_bank"
    assert r.amount == 500.0
    assert r.datetime == "2026-12-10T15:09:00"
    assert r.payee.name == "Ruk"
    assert r.payee.account == "1001096962"
    assert r.payee.bank == "Commercial Bank PLC"
    assert r.fields["Receiver Reference"] == "Lak aut"
    assert r.fields["Transaction Reference"] == "1691687/164985949"
    assert r.fields["Payment Reference"] == "1691687/164985949"
    assert r.fields["Date/Time"] == "2026-12-10 15:09:00"


def test_sampath_atm_id_prefers_code_over_overlapping_trx_id_and_dot_time():
    lines = [
        _lr("Sampath Bank PLC", 437, 896, 749, 943, 0.97),
        _lr("DATE", 251, 1020, 338, 1058, 1.00),
        _lr("10-12-2026", 368, 1012, 561, 1051, 1.00),
        _lr("ATM ID", 622, 982, 751, 1032, 0.92),
        _lr("A0017421", 832, 963, 993, 1018, 0.975),
        _lr("TIME", 254, 1058, 329, 1092, 1.00),
        _lr("2.01PM", 420, 1032, 561, 1085, 0.96),
        _lr("TRX ID", 622, 1019, 751, 1071, 0.91),
        _lr("937481", 868, 1005, 1002, 1051, 1.00),
        _lr("CARDLESS CASH DEPOSIT", 570, 1106, 985, 1145, 1.00),
        _lr("CUSTOMER NAME", 247, 1201, 488, 1240, 0.96),
        _lr("LAK ARTHA SERVICES (P", 567, 1184, 988, 1223, 0.98),
        _lr("ACCOUNT NUMBER", 247, 1237, 505, 1276, 0.98),
        _lr("000911004008", 570, 1220, 808, 1256, 1.00),
        _lr("TOTAL", 251, 1642, 346, 1684, 1.00),
        _lr("LKR 5,000.00", 433, 1642, 663, 1681, 0.91),
        _lr("STATUS", 251, 1684, 366, 1722, 1.00),
        _lr("SUCCESS", 436, 1686, 568, 1717, 1.00),
        _lr("REFNO", 251, 1722, 352, 1761, 0.99),
        _lr("A001742120261210140147-03", 430, 1711, 926, 1764, 0.994),
        _lr("A501742120261210140147-03", 427, 1711, 932, 1764, 0.982),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "sampath_bank"
    assert r.fields["ATM ID"] == "A0017421"
    assert r.fields["TRX ID"] == "937481"
    assert r.fields["TIME"] == "2:01PM"
    assert r.fields["Date & Time"] == "2026-12-10 14:01:00"
    assert r.fields["REFNO"] == "A001742120261210140147-03"


def test_seylan_ref_prefers_higher_confidence_and_name_ignores_denominations():
    lines = [
        _lr("SEYLAN", 473, 489, 802, 605, 1.00),
        _lr("CASH DEPOSIT", 468, 738, 719, 795, 1.00),
        _lr("DATE/TIME", 179, 865, 368, 914, 1.00),
        _lr("10.12.2026", 458, 855, 659, 900, 0.99),
        _lr("12:07", 710, 852, 817, 892, 1.00),
        _lr("SEQ#", 179, 910, 265, 947, 1.00),
        _lr("153477", 452, 891, 585, 937, 1.00),
        _lr("ATM", 177, 945, 249, 984, 1.00),
        _lr("CRMMOR1B", 450, 931, 622, 974, 0.97),
        _lr("REF#", 171, 984, 265, 1021, 1.00),
        _lr("R0000009830425", 428, 962, 721, 1016, 0.989),
        _lr("RO000009830425", 431, 962, 719, 1019, 0.967),
        _lr("ACCOUNT DETAILS", 450, 1039, 761, 1090, 1.00),
        _lr("ACC NO", 169, 1166, 300, 1214, 1.00),
        _lr("**********08001", 434, 1158, 737, 1201, 0.93),
        _lr("NAME", 166, 1206, 262, 1253, 1.00),
        _lr("LAK ARTHA SERVI", 444, 1192, 761, 1246, 0.993),
        _lr("DENOMINATIONS", 549, 1269, 828, 1320, 0.993),
        _lr("TOTAL DEPOSIT:", 163, 1480, 467, 1531, 1.00),
        _lr("3.000.00", 589, 1475, 766, 1517, 0.97),
        _lr("TRANSACTION SUCCESSFUL", 369, 1596, 831, 1649, 1.00),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "seylan_bank"
    assert r.fields["REF#"] == "R0000009830425"
    assert r.fields["NAME"] == "LAK ARTHA SERVI"


def test_ndb_receipt_recovers_amount_when_watermark_clips_currency_prefix():
    lines = [
        _lr("NDB bank", 8, 519, 237, 573, 1.00),
        _lr("National Development Bank PLC", 12, 606, 438, 642, 1.00),
        _lr("Amount", 519, 814, 652, 853, 1.00),
        _lr("KR 3,000.00", 392, 875, 776, 948, 1.00),
        _lr("414377", 410, 860, 750, 930, 0.90),
        _lr("Pay To", 40, 1036, 153, 1075, 1.00),
        _lr("Lak Artha", 998, 1033, 1139, 1072, 1.00),
        _lr("1001096962", 969, 1089, 1140, 1131, 1.00),
        _lr("Bank Name", 40, 1183, 217, 1228, 1.00),
        _lr("Commercial Bank", 891, 1186, 1139, 1222, 1.00),
        _lr("Pay From", 43, 1286, 190, 1317, 1.00),
        _lr("**** **** 6841", 959, 1266, 1138, 1321, 0.87),
        _lr("A ELWIN", 1009, 1330, 1140, 1379, 0.96),
        _lr("Date & Time", 37, 1525, 228, 1570, 1.00),
        _lr("2026-12-11 07:26:01", 862, 1522, 1137, 1564, 1.00),
        _lr("Receipt ID", 43, 1625, 199, 1664, 1.00),
        _lr("414377", 1032, 1616, 1140, 1665, 1.00),
        _lr("Transaction Status", 43, 1820, 326, 1856, 1.00),
        _lr("Success", 1009, 1813, 1140, 1859, 1.00),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "ndb"
    assert r.amount == 3000.0
    assert r.fields["Amount"] == "3,000.00"


def test_seylan_cdm_atm_and_ref_do_not_steal_adjacent_row():
    lines_1 = [
        _lr("SEYLAN", 428, 342, 699, 440, 1.00),
        _lr("CASH DEPOSIT", 423, 571, 631, 616, 1.00),
        _lr("DATE/TIME", 164, 648, 336, 701, 0.99),
        _lr("11.12.2026", 412, 666, 583, 709, 0.99),
        _lr("11:55", 624, 675, 715, 707, 0.99),
        _lr("SEQ#", 164, 683, 248, 727, 1.00),
        _lr("163643", 410, 699, 519, 741, 1.00),
        _lr("ATM", 170, 722, 232, 755, 0.99),
        _lr("CRMNLP1B", 410, 733, 552, 774, 0.99),
        _lr("REF#", 162, 750, 250, 796, 1.00),
        _lr("R0000001959188", 392, 764, 636, 809, 0.96),
        _lr("ACCOUNT DETAILS", 410, 831, 671, 871, 1.00),
        _lr("ACC NO", 165, 919, 285, 967, 1.00),
        _lr("**********08001", 397, 935, 651, 964, 1.00),
        _lr("NAME", 168, 962, 247, 995, 1.00),
        _lr("LAK ARTHA SERVI", 412, 967, 668, 998, 0.95),
        _lr("TOTAL DEPOSIT:", 167, 1197, 426, 1238, 1.00),
        _lr("10,000.00", 536, 1195, 695, 1233, 0.97),
        _lr("TRANSACTION SUCCESSFUL", 346, 1293, 730, 1338, 1.00),
        _lr("SEYLAN BANK", 452, 1464, 649, 1507, 1.00),
    ]
    r1 = extract(lines_1)
    assert r1.bank == "seylan_bank"
    assert r1.fields["ATM"] == "CRMNLP1B"
    assert r1.fields["REF#"] == "R0000001959188"
    assert r1.fields["Transaction Reference"] == "R0000001959188"

    lines_2 = [
        _lr("SEYLAN", 715, 910, 1166, 1066, 1.00),
        _lr("CASH DEPOSIT", 701, 1256, 1041, 1327, 1.00),
        _lr("DATE/TIME", 288, 1399, 556, 1470, 1.00),
        _lr("11.12.2026", 681, 1413, 953, 1460, 0.99),
        _lr("09:43", 1018, 1402, 1184, 1484, 1.00),
        _lr("SEQ#", 288, 1456, 418, 1517, 1.00),
        _lr("153705", 672, 1451, 854, 1522, 1.00),
        _lr("ATM", 288, 1512, 393, 1564, 1.00),
        _lr("CRMMOR1B", 664, 1503, 908, 1574, 0.98),
        _lr("REF#", 280, 1560, 414, 1621, 1.00),
        _lr("RO000008085879", 639, 1560, 1041, 1625, 0.97),
        _lr("ACCOUNT DETAILS", 669, 1668, 1091, 1725, 1.00),
        _lr("ACC NO", 272, 1816, 455, 1876, 1.00),
        _lr("**********08001", 639, 1824, 1057, 1881, 1.00),
        _lr("NAME", 262, 1857, 399, 1934, 1.00),
        _lr("LAK ARTHA SERVI", 647, 1867, 1087, 1937, 1.00),
        _lr("TOTAL DEPOSIT:", 234, 2409, 665, 2475, 0.99),
        _lr("16,300.00", 848, 2418, 1116, 2479, 0.94),
        _lr("TRANSACTION SUCCESSFUL", 522, 2582, 1162, 2652, 1.00),
        _lr("SEYLAN BANK", 685, 2886, 1015, 2947, 1.00),
    ]
    r2 = extract(lines_2)
    assert r2.bank == "seylan_bank"
    assert r2.fields["ATM"] == "CRMMOR1B"
    assert r2.fields["REF#"] == "RO000008085879"
    assert r2.fields["Transaction Reference"] == "RO000008085879"


def test_peoples_bank_email_mixed_single_and_wrapped_left_labels():
    lines = [
        _lr("PEOPLE'S BANK", 257, 520, 537, 556, 0.99),
        _lr("The following Interbank Transfer is successful:", 66, 906, 594, 942, 0.99),
        _lr("Instruction Date : 2026-12-11 15:03", 78, 1050, 467, 1078, 0.99),
        _lr("Transfer Date", 75, 1086, 231, 1117, 1.00),
        _lr("2026-12-1115:03", 268, 1086, 467, 1117, 0.99),
        _lr("Reference No.", 69, 1136, 234, 1175, 1.00),
        _lr("2612112515531692", 257, 1150, 479, 1184, 1.00),
        _lr("From Account", 75, 1192, 234, 1225, 1.00),
        _lr("No", 75, 1222, 110, 1247, 1.00),
        _lr(": 1**181", 256, 1202, 353, 1237, 0.96),
        _lr("To Account No.", 78, 1264, 245, 1292, 0.98),
        _lr(": 0**008", 260, 1264, 352, 1292, 1.00),
        _lr("Transfer", 75, 1300, 167, 1328, 1.00),
        _lr("Amount", 75, 1328, 167, 1359, 1.00),
        _lr(": LKR 7100.00", 262, 1317, 415, 1345, 0.99),
        _lr("Charges", 71, 1363, 169, 1407, 1.00),
        _lr(": LKR 25.00", 262, 1367, 387, 1397, 0.99),
        _lr("Total Debit", 75, 1406, 199, 1436, 1.00),
        _lr("Amount", 75, 1436, 167, 1464, 1.00),
        _lr(": LKR 7125.00", 262, 1422, 415, 1450, 0.98),
        _lr("Exchange Rate", 75, 1475, 242, 1506, 1.00),
        _lr(": 1.0000000", 257, 1475, 395, 1503, 0.96),
        _lr("Beneficiary", 72, 1508, 200, 1545, 1.00),
        _lr("Name", 71, 1538, 145, 1576, 1.00),
        _lr(": LAK ARTHA", 262, 1525, 407, 1559, 1.00),
        _lr("Payment Mode", 72, 1595, 245, 1625, 1.00),
        _lr(": LANKAPAY -", 265, 1581, 410, 1611, 0.99),
        _lr("ONLINE", 260, 1609, 352, 1639, 1.00),
        _lr("Beneficiary", 72, 1644, 203, 1681, 1.00),
        _lr("Bank Name", 75, 1678, 205, 1706, 0.98),
        _lr("Sampath Bank PLC", 265, 1664, 485, 1692, 1.00),
        _lr("Beneficiary", 72, 1711, 203, 1748, 1.00),
        _lr("Branch Name", 71, 1738, 229, 1779, 0.98),
        _lr(": Nawam Mawatha", 265, 1731, 467, 1759, 0.96),
        _lr("Remark", 71, 1780, 165, 1818, 1.00),
        _lr(": 851314709v", 262, 1781, 410, 1814, 1.00),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "peoples_bank"
    assert r.amount == 7100.0
    assert r.fee == 25.0
    assert r.total_debit == 7125.0
    assert r.fields["From Account No."] == "1**181"
    assert r.fields["To Account No."] == "0**008"
    assert r.fields["Transfer Amount"] == "LKR 7100.00"
    assert r.fields["Beneficiary Name"] == "LAK ARTHA"
    assert r.fields["Payment Mode"] == "LANKAPAY - ONLINE"
    assert r.fields["Beneficiary Bank Name"] == "Sampath Bank PLC"
    assert r.fields["Beneficiary Branch Name"] == "Nawam Mawatha"
    assert r.fields["Date & Time"] == "2026-12-11 15:03:00"
    assert r.fields["Remarks"] == "851314709v"


def test_receipt_details_transfer_with_occluded_fund_prefix():
    lines = [
        _lr("d Transfer Successful!", 202, 592, 1160, 658, 0.99),
        _lr("Receipt Details", 438, 695, 764, 750, 1.00),
        _lr("Amount", 511, 939, 692, 989, 1.00),
        _lr("500.00 LKR", 317, 1011, 883, 1089, 0.99),
        _lr("Paid From", 74, 1364, 301, 1420, 1.00),
        _lr("P G", 1044, 1372, 1128, 1417, 0.88),
        _lr("C A SAMARASINGHE", 663, 1447, 1122, 1498, 1.00),
        _lr("0091 **** 7733", 788, 1525, 1125, 1581, 1.00),
        _lr("Beneficiary", 72, 1683, 326, 1745, 1.00),
        _lr("Iak artha service pvt Itd.", 606, 1692, 1111, 1739, 0.97),
        _lr("1001096962", 848, 1770, 1125, 1817, 1.00),
        _lr("Commercial Bank of Ceylon PLC", 430, 1853, 1119, 1900, 0.99),
        _lr("Transaction ID", 78, 2089, 395, 2136, 1.00),
        _lr("FT9422826", 865, 2083, 1123, 2140, 1.00),
        _lr("Receiver Reference", 75, 2170, 499, 2220, 1.00),
        _lr("asanka", 952, 2170, 1116, 2220, 1.00),
        _lr("My Reference", 78, 2253, 378, 2300, 1.00),
        _lr("lakcask", 940, 2250, 1116, 2300, 0.99),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "commercial_bank"
    assert r.amount == 500.0
    assert r.fields["Amount"] == "LKR 500.00"
    assert r.fields["Paid From"] == "P G C A SAMARASINGHE"
    assert r.fields["Payer Account No"] == "0091 **** 7733"
    assert r.fields["Beneficiary Name"] == "Lak Artha (Pvt) Ltd"
    assert r.fields["Beneficiary Account Number"] == "1001096962"
    assert r.fields["Transaction Reference"] == "FT9422826"
    assert r.fields["Remarks"] == "asanka"


def test_sampath_cdm_recovers_thumb_occluded_customer_name_and_transaction():
    lines = [
        _lr("Sampath Bank PLC", 828, 1074, 1286, 1169, 0.99),
        _lr("DATE : 11-12-2026", 548, 1291, 1016, 1414, 1.00),
        _lr("TIME", 580, 1420, 684, 1470, 1.00),
        _lr("8:01 AM", 807, 1372, 1015, 1455, 0.98),
        _lr("ATM ID :", 1107, 1275, 1348, 1358, 0.93),
        _lr("A0017681", 1416, 1259, 1656, 1337, 1.00),
        _lr("TRX ID :", 1107, 1351, 1352, 1434, 1.00),
        _lr("741792", 1480, 1340, 1663, 1403, 1.00),
        _lr("SACTION", 699, 1527, 886, 1606, 0.99),
        _lr("CARDLESS CASH DEPOSIT", 1041, 1486, 1644, 1576, 0.97),
        _lr("STOMER NAME : LAK ARTHA SERVICES (P", 683, 1629, 1648, 1744, 0.99),
        _lr("ACCOUNT NUMBER : 000911004008", 633, 1721, 1389, 1807, 0.97),
        _lr("TOTAL", 586, 2489, 736, 2568, 1.00),
        _lr("LKR 10,600.00", 808, 2507, 1205, 2575, 0.94),
        _lr("STATUS :", 582, 2561, 814, 2639, 0.99),
        _lr("SUCCESS", 837, 2574, 1043, 2643, 1.00),
        _lr("REFNO", 582, 2632, 739, 2702, 1.00),
        _lr("A001768120261211080140-03", 838, 2641, 1547, 2722, 0.99),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "sampath_bank"
    assert r.fields["TRANSACTION"] == "CARDLESS CASH DEPOSIT"
    assert r.fields["CUSTOMER NAME"] == "LAK ARTHA SERVICES (P"
    assert r.fields["ACCOUNT NUMBER"] == "000911004008"
    assert r.amount == 10600.0


def test_rotated_commercial_counter_deposit_form_detected_as_unsupported():
    from repayment_slip_ocr.main import _is_unsupported_paper_deposit_form

    lines = [
        _lr("5000X", 827, 1661, 880, 1797, 0.97),
        _lr("2000X", 772, 1674, 826, 1815, 0.96),
        _lr("1000X", 729, 1692, 776, 1825, 0.98),
        _lr("500X", 678, 1729, 726, 1843, 0.96),
        _lr("100X", 625, 1746, 672, 1860, 0.98),
        _lr("50X", 573, 1779, 620, 1878, 0.96),
        _lr("20X", 519, 1796, 565, 1893, 0.96),
        _lr("EPOSITOR", 692, 723, 728, 840, 0.99),
        _lr("SECTION4", 894, 1499, 936, 1605, 0.99),
        _lr("Teller", 273, 1577, 319, 1685, 0.99),
        _lr("Officer", 152, 1610, 195, 1717, 0.99),
        _lr("3,000.00", 245, 1200, 285, 1420, 0.95),
    ]
    assert _is_unsupported_paper_deposit_form(lines) is True


def test_combank_cdm_noisy_row_cents_trace_time_terminal_and_deposit_amount():
    """真实 KEYZER CDM：同时存在 500.05/20000/170000 噪点、TRACE 低置信变体 1939、
    TIME 点号 11.28 与机号 Z 误读时，各字段与总额均应准确还原。"""
    lines = [
        _lr("COMMERCIAL BANK OF CEYLON PLC", 496, 932, 1462, 1024, 0.91),
        _lr("KEYZER S-CRM2 BR", 722, 1060, 1267, 1140, 0.88),
        _lr("DATE", 385, 1256, 528, 1316, 0.998),
        _lr("12/12/26", 385, 1312, 667, 1388, 0.997),
        _lr("TIME", 790, 1248, 937, 1324, 0.954),
        _lr("11.28", 798, 1324, 969, 1384, 0.876),
        _lr("TERMINAL ID", 1167, 1248, 1537, 1316, 0.874),
        _lr("RKEYZERZHT", 1159, 1316, 1505, 1384, 0.972),
        _lr("TRACE", 381, 1444, 564, 1516, 0.998),
        _lr("1839", 798, 1444, 941, 1520, 0.995),
        _lr("1939", 798, 1444, 941, 1516, 0.536),
        _lr("TRANSACTION", 393, 1644, 770, 1712, 0.995),
        _lr("CARDLESS DEPOSIT", 929, 1623, 1454, 1709, 0.918),
        _lr("ACCOUNT NUMBER", 385, 1772, 882, 1844, 0.980),
        _lr("1001096962", 925, 1759, 1275, 1837, 0.996),
        _lr("CUSTOMER NAME LAK ARTHA SERVICES", 381, 1892, 1541, 1972, 0.940),
        _lr("NARRATION:A", 369, 2096, 767, 2172, 0.945),
        _lr("MOBILE NO.", 369, 2227, 707, 2309, 0.920),
        _lr("NOTES", 373, 2568, 564, 2640, 0.997),
        _lr("VALUE", 687, 2564, 878, 2636, 0.996),
        _lr("AMOUNT", 1449, 2552, 1676, 2636, 0.968),
        _lr("2", 548, 2704, 600, 2776, 0.998),
        _lr("LKR", 691, 2704, 806, 2768, 0.993),
        _lr("100.00", 904, 2695, 1117, 2777, 0.992),
        _lr("20000", 1453, 2692, 1684, 2776, 0.975),
        _lr("1", 556, 2780, 592, 2832, 0.957),
        _lr("LKR", 691, 2772, 806, 2836, 0.997),
        _lr("500.00", 895, 2763, 1117, 2841, 0.984),
        _lr("500.05", 1457, 2764, 1676, 2836, 0.821),
        _lr("6", 552, 2844, 600, 2904, 0.968),
        _lr("LKR 1.000.00", 683, 2832, 1120, 2912, 0.957),
        _lr("6000.00", 1390, 2836, 1680, 2908, 0.904),
        _lr("1", 548, 2920, 596, 2976, 0.930),
        _lr("LKR5.000.00", 691, 2908, 1120, 2976, 0.973),
        _lr("5000.00", 1381, 2895, 1688, 2989, 0.899),
        _lr("500000", 1381, 2895, 1692, 2989, 0.896),
        _lr("DEPOSIT AMOUNT", 377, 3036, 878, 3108, 0.964),
        _lr("LKR", 1030, 3026, 1157, 3118, 0.995),
        _lr("170000", 1366, 3040, 1688, 3112, 0.923),
        _lr("11700.00", 1366, 3040, 1688, 3112, 0.854),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "commercial_bank"
    assert r.amount == 11700.0
    assert r.total_debit == 11700.0
    assert r.terminal_id == "RKEYZER2HT"
    assert r.trace_no == "1839"
    assert r.datetime == "2026-12-12T11:28:00"
    assert r.fields["TERMINAL ID"] == "RKEYZER2HT"
    assert r.fields["TIME"] == "11:28"
    assert r.fields["TRACE"] == "1839"
    assert r.fields["Date & Time"] == "2026-12-12 11:28:00"
    assert r.fields["Transaction Date/Time"] == "2026-12-12 11:28:00"
    assert r.fields["AMOUNT"] == "200.00 | 500.00 | 6,000.00 | 5,000.00"
    assert r.fields["DEPOSIT AMOUNT"] == "LKR 11,700.00"
    assert r.fields["ACCOUNT NUMBER"] == "1001096962"
    assert r.warnings == []


def test_cdm_curved_receipt_local_slope_extracts_deposit_amount_and_drops_bogus_ref():
    """纸张弯曲导致顶部与底部倾角相反时，DEPOSIT AMOUNT 按局部斜率外推取 12,200.00，
    且 CDM 小票不把 NER1001096962 / KR100000200 误当 Payment Reference。"""
    def _poly(text, box, conf=0.95):
        return OcrLine(text=text, confidence=conf, box=box)

    lines = [
        _poly("COMMERCIAL BANK", [[577, 594], [1021, 559], [1025, 605], [580, 641]], 0.93),
        _poly("KALAMANA-CRM1 BR", [[654, 710], [865, 686], [868, 717], [658, 741]], 0.89),
        _poly("DATE", [[521, 775], [582, 775], [582, 804], [521, 804]], 0.87),
        _poly("14/12/26", [[515, 788], [625, 796], [623, 827], [513, 819]], 0.91),
        _poly("TIME", [[673, 778], [735, 778], [735, 811], [673, 811]], 1.0),
        _poly("13.23", [[671, 800], [741, 800], [741, 831], [671, 831]], 0.96),
        _poly("TERMINAL ID", [[818, 767], [976, 755], [978, 786], [820, 798]], 0.96),
        _poly("RKALAWA1HT", [[813, 794], [963, 784], [965, 815], [815, 825]], 0.95),
        _poly("TRACE", [[503, 838], [580, 838], [580, 871], [503, 871]], 0.93),
        _poly("7594", [[660, 842], [721, 842], [721, 875], [660, 875]], 1.0),
        _poly("TRANSACTION", [[499, 913], [642, 913], [642, 944], [499, 944]], 1.0),
        _poly(": CARDLESS DEPOSIT", [[642, 915], [935, 918], [935, 949], [642, 946]], 0.96),
        _poly("NER1001096962", [[488, 953], [848, 969], [846, 1000], [487, 984]], 0.89),
        _poly("1001096962", [[689, 962], [848, 969], [846, 1000], [688, 993]], 0.99),
        _poly("NARRATION.LON", [[482, 1083], [645, 1073], [647, 1106], [484, 1116]], 0.94),
        _poly("VALUE", [[568, 1287], [641, 1298], [637, 1326], [563, 1316]], 1.0),
        _poly("AMOUNT", [[883, 1323], [985, 1334], [981, 1374], [879, 1363]], 1.0),
        _poly("LKR100.00", [[551, 1339], [726, 1364], [722, 1393], [547, 1369]], 0.99),
        _poly("200.00", [[875, 1386], [973, 1400], [969, 1428], [871, 1414]], 0.99),
        _poly("LKR1.000.00", [[544, 1367], [720, 1392], [716, 1426], [539, 1401]], 0.98),
        _poly("2.000.00", [[838, 1412], [969, 1432], [965, 1461], [833, 1441]], 0.99),
        _poly("10.000.00", [[821, 1443], [964, 1464], [960, 1491], [817, 1470]], 0.99),
        _poly("DEPOSIT AMOUNT:", [[418, 1436], [617, 1466], [612, 1504], [413, 1474]], 0.95),
        _poly("LKR", [[664, 1476], [722, 1482], [718, 1520], [660, 1514]], 1.0),
        _poly("12.200.00", [[811, 1504], [957, 1527], [952, 1557], [806, 1534]], 0.99),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "commercial_bank"
    assert r.amount == 12200.0
    assert r.fields["DEPOSIT AMOUNT"] in ("12,200.00", "LKR 12,200.00")
    assert "Payment Reference" not in r.fields
    assert "Transaction Reference" not in r.fields


def test_combank_ereceipt_beneflclary_ocr_typo_does_not_shift_rows():
    """Transfer within ComBank：小字把 Beneficiary 误识为 Beneflclary 时仍应命中原行，不串行。"""
    lines = [
        _lr("Transfer within ComBank", 373, 528, 823, 590),
        _lr("Bank Reference Number", 56, 609, 352, 654), _lr("0600087797236", 607, 620, 823, 668),
        _lr("Sender's Account Number", 53, 651, 373, 696), _lr("86******78", 605, 656, 751, 708),
        _lr("Sender's Name", 50, 692, 240, 735), _lr("MR W G CHANNAKA INDIKA KUMARA", 591, 704, 1024, 740),
        _lr("Transfer Amount", 56, 731, 272, 774), _lr("1,300.00", 605, 742, 725, 791),
        _lr("Transfer Currency", 53, 767, 283, 816), _lr("LKR", 604, 783, 659, 825),
        _lr("Beneflclary Name", 43, 826, 251, 857), _lr("LAK ARTHA SERVICES (PVT) LTD", 586, 826, 961, 854),
        _lr("Beneficiary's Account Currency", 41, 865, 416, 904), _lr("LKR", 586, 868, 643, 899),
        _lr("Beneflclary Account Number", 40, 907, 387, 943), _lr("1001096962", 591, 907, 750, 938),
        _lr("Beneficiary's Account Narration", 43, 943, 421, 979), _lr("0767706012", 591, 943, 750, 974),
        _lr("Transaction Date/Time", 40, 982, 323, 1018), _lr("13/12/2026 10:07 PM", 595, 976, 875, 1024),
        _lr("Payment Date", 43, 1024, 213, 1054), _lr("13-12-26", 596, 1015, 716, 1061),
        _lr("Status", 43, 1060, 124, 1091), _lr("Completed", 591, 1060, 727, 1091),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "commercial_bank"
    assert r.amount == 1300.0
    assert r.fields["Beneficiary Name"] == "LAK ARTHA SERVICES (PVT) LTD"
    assert r.fields["Beneficiary's Account Currency"] == "LKR"
    assert r.fields["Beneficiary Account Number"] == "1001096962"
    assert r.fields["Beneficiary's Account Narration"] == "0767706012"


def test_nsb_pay_glued_beneficiary_name_and_no_back_button_leak():
    """NSB Pay：无空格粘连的 Beneficiary Namelak artha 应正常提取，且底部 BACK 不粘入 Customer Name。"""
    lines = [
        _lr("Payment Details", 218, 420, 531, 462),
        _lr("11-12-2026 01:54 PM", 680, 336, 902, 355),
        _lr("FUND TRANSFER", 450, 705, 662, 743),
        _lr("Rs. 671.00", 459, 765, 651, 818),
        _lr("Beneficiary Namelak artha services (pvt) ltd", 278, 844, 836, 875),
        _lr("Fee", 274, 902, 329, 937), _lr("Rs. 25.00", 704, 902, 834, 939),
        _lr("To Account No", 271, 959, 470, 999), _lr("****6962", 707, 959, 837, 1002),
        _lr("To Bank", 269, 1017, 390, 1063), _lr("Commercial Bank PLC", 547, 1028, 832, 1059),
        _lr("Description", 274, 1083, 428, 1121), _lr("loan", 770, 1084, 835, 1126),
        _lr("Paid Using", 273, 1136, 420, 1183), _lr("****1969 (satheeshkala)", 515, 1140, 832, 1185),
        _lr("Transaction ID", 278, 1207, 461, 1238), _lr("1633339440", 662, 1205, 838, 1244),
        _lr("Customer Name", 276, 1264, 486, 1300), _lr("muththaiya satheeskala", 519, 1264, 832, 1304),
        _lr("BACK", 510, 1379, 596, 1421),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "nsb"
    assert r.amount == 671.0
    assert r.fields["Beneficiary Name"] == "Lak Artha (Pvt) Ltd"
    assert r.fields["Customer Name"] == "muththaiya satheeskala"
    assert r.fields["Date & Time"] == "2026-12-11 13:54:00"


def test_centered_fund_transfer_receipt_multiline_txn_ref_and_receiver_ref():
    """居中卡片式 Fund Transfer Receipt：Txn Ref 换行在下一行、且含 Receiver Ref 时应全部提取。"""
    lines = [
        _lr("Fund Transfer Receipt", 120, 100, 380, 140),
        _lr("LKR 500.00", 160, 180, 340, 220),
        _lr("Dec 22, 2026 12:06 PM", 160, 260, 340, 290),
        _lr("From", 220, 360, 280, 390),
        _lr("Wijesooriya Mudiyanselage", 100, 410, 400, 440),
        _lr("Pubudu Jayasanka Wijesooriya", 90, 445, 410, 475),
        _lr("********1986", 190, 490, 310, 515),
        _lr("To", 230, 540, 270, 565),
        _lr("Lak Cash", 200, 585, 300, 615),
        _lr("1001096962", 195, 625, 305, 650),
        _lr("COMMERCIAL BANK", 165, 665, 335, 690),
        _lr("Txn Ref:", 210, 740, 290, 765),
        _lr("SYMF202612221206227985606", 115, 770, 385, 795),
        _lr("Receiver Ref: Payment", 155, 805, 345, 830),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "dfcc"
    assert r.amount == 500.0
    assert r.fields["Txn Ref"] == "SYMF202612221206227985606"
    assert r.fields["Payment Reference"] == "SYMF202612221206227985606"
    assert r.fields["Transaction Reference"] == "SYMF202612221206227985606"
    assert r.fields["Receiver Ref"] == "Payment"
    assert r.fields["Remarks"] == "Payment"


def test_combank_cdm_nc_terminal_id_and_short_trace():
    """Commercial Bank CDM：TERMINAL ID 以 NC 结尾（如 RCHUNNA2NC）及 2 位 TRACE（如 91）应正常提取。"""
    lines = [
        _lr("COMMERCIAL BANK", 250, 200, 750, 260),
        _lr("CHUNNAKA CRM2 BR", 320, 320, 680, 360),
        _lr("DATE", 180, 420, 280, 450), _lr("TIME", 420, 420, 520, 450), _lr("TERMINAL ID", 620, 420, 820, 450),
        _lr("22/12/26", 180, 455, 310, 485), _lr("14:30", 420, 455, 520, 485), _lr("RCHUNNA2NC", 620, 455, 830, 485),
        _lr("TRACE", 180, 510, 300, 540), _lr("91", 420, 510, 470, 540),
        _lr("TRANSACTION", 180, 590, 360, 620), _lr(": CARDLESS DEPOSIT", 400, 590, 760, 620),
        _lr("ACCOUNT NUMBER: 1001096962", 180, 650, 660, 680),
        _lr("CUSTOMER NAME : LAK ARTHA SERVICES", 180, 710, 760, 740),
        _lr("NARRATION:", 180, 780, 340, 810),
        _lr("MOBILE NO.:", 180, 840, 340, 870),
        _lr("SOURCE OF FUNDS: UNKNOWN", 180, 900, 560, 930),
        _lr("DEPOSIT AMOUNT:", 180, 1080, 420, 1110), _lr("LKR", 480, 1080, 540, 1110), _lr("1,000.00", 660, 1080, 820, 1110),
        _lr("TRANSACTION STATUS : SUCCESSFUL", 180, 1150, 740, 1180),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "commercial_bank"
    assert r.amount == 1000.0
    assert r.terminal_id == "RCHUNNA2NC"
    assert r.trace_no == "91"
    assert r.fields["TERMINAL ID"] == "RCHUNNA2NC"
    assert r.fields["TRACE"] == "91"


def test_ipay_remarks_short_word_case_not_dropped_as_near_label():
    """iPay 备注为 4 字母短词（如 case）时，不得因与 date 差 2 个字母而被误判为标签丢弃。"""
    lines = [
        _lr("Transaction Summary", 453, 604, 739, 638),
        _lr("Rs.10,000.00", 516, 767, 681, 798),
        _lr("Transaction Date", 162, 901, 346, 932), _lr("2026-12-23 10:45:15", 594, 901, 828, 938),
        _lr("Transaction ID", 162, 982, 323, 1013), _lr("2026122305151400001", 594, 977, 851, 1013),
        _lr("Type", 159, 1050, 225, 1083), _lr("Fund Transfer", 595, 1038, 753, 1084),
        _lr("From", 159, 1131, 225, 1164), _lr("Sanjeewa", 596, 1102, 710, 1143),
        _lr("National Savings Bank ********3998", 591, 1150, 978, 1190),
        _lr("To", 159, 1229, 199, 1265), _lr("Commercial Bank PLC", 597, 1206, 845, 1243),
        _lr("1001096962", 595, 1245, 742, 1291),
        _lr("Recipient", 162, 1324, 271, 1355), _lr("lak avtha", 597, 1302, 701, 1332),
        _lr("+94769245807", 603, 1349, 762, 1380),
        _lr("Remarks", 158, 1401, 266, 1448), _lr("case", 597, 1408, 658, 1441),
        _lr("Status", 161, 1488, 240, 1526), _lr("SUCCESS", 597, 1492, 718, 1523),
        _lr("For more information, visit www.ipay.lk", 159, 1744, 511, 1772),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "ipay"
    assert r.amount == 10000.0
    assert r.fields["Remarks"] == "case"
    assert r.references.remarks == "case"


def test_cdm_ignores_redmi_camera_watermark_and_keeps_curved_status():
    """底部 REDMI 相机水印及同行美式时间戳不得覆盖小票真实日期或造成 MM/DD/YYYY 格式泄漏；
    底部弯曲的 TRANSACTION STATUS : SUCCESSFUL 行不得被水平度过滤丢弃。"""
    def _poly(text, box, conf=0.98):
        return OcrLine(text=text, confidence=conf, box=box)

    lines = [
        _lr("COMMERCIAL BANK OF CEYLON PLC", 350, 410, 930, 455),
        _lr("GAMPAHA-CRM3 BR", 524, 475, 851, 519),
        _lr("DATE", 309, 561, 407, 618), _lr("TIME", 559, 585, 651, 636), _lr("TERMINAL ID", 780, 590, 1011, 634),
        _lr("20/12/26", 310, 605, 485, 666), _lr("12:40", 560, 627, 668, 676), _lr("RGAMPAH3HT", 780, 622, 990, 669),
        _lr("TRACE", 310, 684, 421, 741), _lr("6628", 559, 704, 648, 750),
        _lr("TRANSACTION : CARDLESS DEPOSIT", 304, 804, 973, 873),
        _lr("ACCOUNT NUMBER: 1001096962", 305, 896, 849, 946),
        _lr("CUSTOMER NAME :LAK ARTHA SERVICES", 303, 977, 991, 1023),
        _lr("NARRATION:", 298, 1104, 516, 1146),
        _lr("MOBILE NO. :", 296, 1220, 536, 1273),
        _lr("SOURCE OF FUNDS:UNKNOWN", 296, 1300, 789, 1359),
        _lr("NOTES", 287, 1436, 413, 1495), _lr("VALUE", 485, 1429, 604, 1480), _lr("AMOUNT", 955, 1432, 1082, 1473),
        _lr("1", 399, 1525, 433, 1567), _lr("LKR 1,000.00", 483, 1508, 749, 1561), _lr("1,000.00", 910, 1508, 1086, 1561),
        _poly("DEPOSIT AMOUNT:", [[289, 1622], [616, 1595], [619, 1639], [292, 1666]]),
        _lr("LKR", 699, 1596, 770, 1638), _lr("1,000.00", 908, 1589, 1088, 1647),
        # 底部弯曲超过 0.12 斜率的状态行
        _poly("TRANSACTION STATUS : SUCCESSFUL", [[355, 1735], [1016, 1625], [1022, 1668], [361, 1778]]),
        # 照片底部手机水印（拍于 12/23/2026，与小票 20/12/26 不同）
        _lr("REDMI NOTE 10S", 64, 1910, 375, 1948),
        _lr("12/23/2026 12:40", 1087, 1906, 1439, 1950),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "commercial_bank"
    assert r.fields["DATE"] == "2026-12-20 00:00:00"
    assert r.fields["Date & Time"] == "2026-12-20 12:40:00"
    assert r.fields["Transaction Date/Time"] == "2026-12-20 12:40:00"
    assert r.fields["TRANSACTION STATUS"] == "SUCCESSFUL"






def test_seylan_cash_deposit_clipped_left_edge_tilted_and_rc_total():
    """Seylan CDM 凭条左缘裁切（E/TIME、SACTION NO、NO***、I Denosit）且倾斜、Rs 误读为 Rc 时应完整提取。"""
    def poly(text, box, conf):
        return OcrLine(text=text, confidence=conf, box=box)

    lines = [
        poly("SEYLAN", [[506, 264], [1836, 148], [1852, 323], [522, 438]], 0.84),
        poly("CASH DEPOSIT", [[538, 803], [1243, 723], [1258, 842], [552, 922]], 0.94),
        poly("E/TIME", [[0, 1086], [319, 1064], [329, 1205], [0, 1227]], 0.86),
        poly("2026/12/14 13:40:00", [[762, 1010], [1941, 932], [1950, 1060], [771, 1137]], 0.95),
        poly("10900001", [[771, 1142], [1258, 1102], [1268, 1217], [780, 1257]], 0.99),
        poly("SACTION NO :202612141340887", [[0, 1325], [1705, 1191], [1716, 1331], [8, 1465]], 0.91),
        poly("ACCOUNT DETAILS", [[419, 1549], [1341, 1485], [1350, 1604], [428, 1669]], 0.94),
        poly("NO**********08001", [[44, 1827], [1427, 1731], [1438, 1888], [55, 1984]], 0.88),
        poly("LAK ARTHA SERVICES (PVT) LT", [[263, 1949], [2181, 1846], [2189, 1991], [271, 2093]], 0.89),
        poly("AMOUNT & DENOSINATIONS", [[271, 2276], [1763, 2182], [1772, 2327], [280, 2421]], 0.93),
        poly("1-Rc.5.000.00", [[949, 3154], [1986, 3043], [2002, 3187], [965, 3298]], 0.95),
        poly("I Denosit", [[9, 3280], [723, 3209], [739, 3363], [25, 3434]], 0.78),
        poly("Traneaction Successful", [[306, 3844], [1658, 3666], [1680, 3827], [328, 4005]], 0.94),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "seylan_bank"
    assert r.amount == 5000.0
    assert r.fields["TOTAL DEPOSIT"] == "5,000.00"
    assert r.fields["Date & Time"] == "2026-12-14 13:40:00"
    assert r.fields["CDM ID"] == "10900001"
    assert r.fields["TRANSACTION NO"] == "202612141340887"
    assert r.fields["ACC NO"] == "**********08001"
    assert r.fields["NAME"] == "LAK ARTHA SERVICES (PVT) LT"
    assert r.fields["TRANSACTION STATUS"] == "SUCCESSFUL"


def test_sideways_seylan_rotation_handles_traneaction_successful_typo():
    import cv2
    from repayment_slip_ocr.main import _sideways_seylan_rotation

    lines = [
        _lr("SEYLAN", 120, 100, 180, 420),
        _lr("CASH DEPOSIT", 220, 120, 270, 360),
        _lr("Traneaction Successful", 820, 100, 880, 480),
    ]
    assert _sideways_seylan_rotation(lines, 1000) == cv2.ROTATE_90_CLOCKWISE


def test_marx_payment_result_extracts_amount_wrapped_trid_and_method():
    """Marx Payment Result 截图：提取 Amount、跨两行换行的 Marx TrId、Method 与 Status。"""
    lines = [
        _lr("Payment Result", 399, 156, 798, 206),
        _lr("Payment Successful", 260, 631, 937, 696),
        _lr("Your repayment of LKR 5,700.00 has been", 153, 749, 1047, 799),
        _lr("Amount", 118, 1029, 297, 1077), _lr("LKR 5,700.00", 798, 1029, 1079, 1074),
        _lr("CASA_7d55d6c6-c477-4b84-", 469, 1148, 1080, 1187, 0.99),
        _lr("Marx TrId", 121, 1177, 327, 1222, 0.96),
        _lr("969c-37349f163def", 662, 1208, 1079, 1245, 0.99),
        _lr("Method", 118, 1322, 287, 1369), _lr("PAY_BY_BANK_ACCOUNT", 525, 1322, 1080, 1369),
        _lr("Status", 118, 1472, 262, 1520), _lr("SUCCESS", 865, 1472, 1053, 1517),
        _lr("Back to home", 432, 1709, 769, 1771),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "marx"
    assert r.amount == 5700.0
    assert r.fields["Amount"] == "LKR 5,700.00"
    assert r.fields["Marx TrId"] == "CASA_7d55d6c6-c477-4b84-969c-37349f163def"
    assert r.fields["Transaction Reference"] == "CASA_7d55d6c6-c477-4b84-969c-37349f163def"
    assert r.fields["Method"] == "PAY_BY_BANK_ACCOUNT"
    assert r.fields["Status"] == "SUCCESS"


def test_seylan_clipped_otal_deposit_and_tilted_seq_atm():
    """Seylan 凭条倾斜且 TOTAL DEPOSIT 左裁为 OTAL DEPOSIT 时，应保留 SEQ#/ATM 各自值并提取总额。"""
    def poly(text, box, conf):
        return OcrLine(text=text, confidence=conf, box=box)

    lines = [
        poly("SEYLAN BANK", [[944, 3484], [1626, 3503], [1622, 3635], [940, 3616]], 0.98),
        poly("CASH DEPOSIT", [[962, 569], [1616, 569], [1616, 671], [962, 671]], 0.96),
        poly("DATE/TIME", [[90, 737], [627, 780], [619, 882], [82, 839]], 0.95),
        poly("15.12.2026", [[912, 814], [1467, 852], [1460, 954], [905, 916]], 0.98),
        poly("20:08", [[1612, 850], [1908, 850], [1908, 956], [1612, 956]], 0.97),
        poly("SEQ#", [[82, 839], [332, 861], [323, 958], [74, 937]], 0.83),
        poly("170949", [[913, 907], [1243, 937], [1235, 1027], [905, 997]], 1.0),
        poly("ATM", [[59, 929], [268, 941], [261, 1051], [53, 1039]], 0.98),
        poly("CRMWLWIB", [[900, 996], [1361, 1035], [1354, 1128], [893, 1090]], 0.97),
        poly("CRMLW13", [[894, 1001], [1361, 1030], [1355, 1119], [889, 1091]], 0.68),
        poly("REF#", [[48, 1026], [319, 1044], [311, 1167], [40, 1149]], 0.99),
        poly("R0000006727045", [[832, 1082], [1640, 1141], [1632, 1243], [825, 1184]], 0.98),
        poly("ACC NO", [[2, 1580], [389, 1590], [386, 1709], [0, 1699]], 0.94),
        poly("**********08001", [[817, 1605], [1706, 1642], [1702, 1744], [813, 1707]], 0.99),
        poly("NAME", [[0, 1694], [263, 1706], [258, 1833], [0, 1822]], 0.90),
        poly("LAK ARTHA SERVI", [[863, 1729], [1765, 1756], [1762, 1858], [860, 1831]], 0.96),
        poly("OTAL DEPOSIT:", [[14, 2545], [853, 2559], [851, 2670], [12, 2656]], 0.94),
        poly("Rs.", [[964, 2546], [1139, 2566], [1125, 2690], [950, 2670]], 1.0),
        poly("500.00", [[1277, 2566], [1655, 2576], [1653, 2683], [1274, 2672]], 1.0),
        poly("TRANSACT ION SUCCESSFUL", [[601, 2911], [1934, 2937], [1931, 3052], [599, 3025]], 0.95),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "seylan_bank"
    assert r.fields["SEQ#"] == "170949"
    assert r.fields["ATM"] == "CRMWLWIB"
    assert r.fields["REF#"] == "R0000006727045"
    assert r.amount == 500.0
    assert r.fields["TOTAL DEPOSIT"] == "500.00"


def test_sampath_clipped_tal_and_conflicting_qty_corroborates_total():
    """Sampath 左裁为 TAL 且 LKR50000 丢小数点、QTY 存在 1000/0001 冲突时，按面额表一致行还原 500.00。"""
    lines = [
        _lr("Sampath Bank PLC", 457, 1143, 1098, 1247, 0.96),
        _lr("DATE", 4, 1455, 182, 1536, 1.0), _lr("15-12-2026", 296, 1463, 695, 1536, 0.99),
        _lr("ATM ID :", 842, 1446, 1169, 1532, 1.0), _lr("A0007141", 1286, 1419, 1620, 1529, 1.0),
        _lr("TIME", 0, 1543, 188, 1649, 0.96), _lr("8:00PM", 397, 1552, 704, 1652, 0.93),
        _lr("TRX ID", 847, 1549, 1173, 1638, 0.92), _lr("953501", 1358, 1526, 1623, 1627, 1.0),
        _lr("TRANSACTION", 4, 1766, 457, 1852, 0.99), _lr("CARDLESS CASH DEPOSIT", 715, 1749, 1584, 1839, 1.0),
        _lr("USTOUER NAME", 8, 1975, 517, 2048, 0.88), _lr("LAK ARTHA SERVICES (P", 707, 1962, 1584, 2048, 0.99),
        _lr("ACCOUNT NUMBER", 8, 2082, 568, 2155, 0.92), _lr("000911004008", 712, 2078, 1207, 2150, 1.0),
        _lr("JENOH", 0, 2185, 203, 2266, 0.75), _lr("OTY", 627, 2172, 775, 2274, 0.98), _lr("AMOUNT", 1330, 2176, 1592, 2266, 1.0),
        _lr("500", 0, 2278, 157, 2381, 1.0), _lr("1000", 627, 2283, 805, 2377, 1.0), _lr("0001", 627, 2283, 805, 2377, 1.0), _lr("500", 1448, 2283, 1597, 2381, 1.0),
        _lr("TAL", 0, 3294, 140, 3401, 0.98), _lr("LKR50000", 334, 3267, 793, 3384, 0.97),
        _lr("ATUS", 0, 3413, 178, 3516, 0.99), _lr("SUCCESS", 333, 3386, 666, 3504, 0.98),
        _lr("NO", 4, 3537, 140, 3639, 0.96), _lr("A000714120261215200002-03", 330, 3494, 1424, 3640, 0.98),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "sampath_bank"
    assert r.amount == 500.0
    assert r.fields["TOTAL"] == "500.00"
    assert r.fields["CUSTOMER NAME"] == "LAK ARTHA SERVICES (P"


def test_commercial_cdm_dim_carless_deposit_and_lak_artna():
    """暗光/缺失银行头 Commercial CDM（CARLESS DEPISIT、OTES、LAK ARTNA、账号与 DEPOSIT AMOUNT 共存）不丢总额。"""
    lines = [
        _lr("TRACE", 13, 744, 304, 867, 0.92), _lr("8122", 620, 740, 820, 840, 0.95),
        _lr("RASACTION", 16, 989, 623, 1132, 0.50), _lr("CARLESS DEPISIT", 854, 867, 1757, 1106, 0.65),
        _lr("1001096962", 850, 1150, 1450, 1260, 0.88),
        _lr("1001096", 850, 1150, 1250, 1260, 0.60),
        _lr("NSTOMER NANE LAK ARTNA SERVICES", 3, 1258, 1865, 1577, 0.75),
        _lr("QURCE OF FUNDS:UNKNOAN", 20, 2195, 1345, 2386, 0.89),
        _lr("OTES", 2, 2599, 280, 2756, 0.99), _lr("VALUE", 475, 2560, 842, 2723, 0.99), _lr("AMOUNT", 1816, 2418, 2217, 2606, 0.96),
        _lr("6", 234, 2834, 379, 2980, 0.84), _lr("LKR100.00", 353, 2772, 1268, 2965, 0.92), _lr("600.00", 1834, 2670, 2252, 2843, 0.98),
        _lr("3", 254, 2959, 364, 3088, 0.99), _lr("LKR5.000.00", 484, 2900, 1264, 3080, 0.95), _lr("15.000.00", 1674, 2810, 2260, 2991, 0.97),
        _lr("DEPOSIT AMOUNT", 19, 3177, 880, 3343, 0.94), _lr("LKR", 1119, 3134, 1350, 3283, 1.0), _lr("15.600.00", 1687, 3069, 2277, 3250, 0.99),
        _lr("TRANSACTION STATUS : SUCCESSFUL", 176, 3351, 2032, 3581, 0.95),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "commercial_bank"
    assert r.doc_type == "cash_deposit_slip"
    assert r.amount == 15600.0
    assert r.fields["DEPOSIT AMOUNT"] == "LKR 15,600.00"
    assert r.fields["CUSTOMER NAME"] == "LAK ARTHA SERVICES"
    assert r.fields["ACCOUNT NUMBER"] == "1001096962"
    assert r.fields["TRACE"] == "8122"


def test_cdb_self_without_self_logo_and_multiline_originator():
    """CDB 回执未识出 Self 徽标且 Originator 第二行略上叠时，仍能完整识别 CDB 及多行发起人。"""
    lines = [
        _lr("CDB", 144, 450, 193, 470, 0.99),
        _lr("Fund Transfer Confirmation", 75, 481, 560, 520, 1.0),
        _lr("Originator", 179, 558, 291, 589, 1.0),
        _lr("MATHARA ARACHCHIGE BUDDHIKA", 537, 558, 961, 586, 0.99),
        _lr("GEHAN", 541, 577, 638, 615, 1.0),
        _lr("Reference Number", 176, 611, 393, 648, 1.0), _lr("CEFT/2950963690140359", 536, 611, 831, 645, 1.0),
        _lr("Transfer Date and Time", 173, 645, 438, 681, 1.0), _lr("2026-12-15 14:03:59", 539, 647, 770, 675, 1.0),
        _lr("From Account", 179, 681, 335, 708, 1.0), _lr("***0101", 645, 671, 731, 712, 0.99),
        _lr("To Account", 179, 714, 309, 742, 1.0), _lr("1001096962", 536, 708, 681, 742, 1.0),
        _lr("Beneficiary Name", 176, 742, 372, 770, 1.0), _lr("Lak Artha Private Ltd", 539, 745, 773, 772, 0.98),
        _lr("Beneficiary Bank Name", 173, 769, 439, 811, 0.99), _lr("Commercial Bank Of Ceylon PLC", 537, 772, 909, 808, 1.0),
        _lr("Remarks", 176, 808, 283, 839, 1.0), _lr("SP9ZY4", 539, 808, 638, 839, 1.0),
        _lr("Amount", 175, 836, 272, 876, 1.0), _lr("3,000.00 LKR", 537, 839, 695, 870, 1.0),
        _lr("CEFT fee", 175, 897, 295, 943, 1.0), _lr("25.00 LKR", 534, 906, 663, 936, 1.0),
        _lr("Status", 172, 930, 255, 970, 0.99), _lr("Transaction Success", 528, 933, 773, 970, 0.99),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "cdb"
    assert r.fields["Originator"] == "MATHARA ARACHCHIGE BUDDHIKA GEHAN"
    assert r.fields["To Account"] == "1001096962"
    assert r.fields["Beneficiary Bank Name"] == "Commercial Bank Of Ceylon PLC"
    assert r.amount == 3000.0
    assert r.fee == 25.0


def test_peoples_favourite_transfer_acknowledgement():
    """People's Bank Favourite Transfer Step 3 of 3 ACKNOWLEDGEMENT 未滑到底部时仍应走 OTP 回执提取。"""
    lines = [
        _lr("PEOPLE'S", 528, 169, 839, 228, 0.99),
        _lr("BANK", 519, 222, 689, 281, 1.0),
        _lr("Favourite Transfer", 286, 336, 822, 392, 1.0),
        _lr("Step 3 of 3", 283, 422, 574, 481, 1.0),
        _lr("ACKNOWLEDGEMENT", 300, 558, 900, 614, 1.0),
        _lr("Status", 54, 680, 203, 737, 1.0), _lr("Successful", 61, 753, 329, 803, 1.0),
        _lr("Reference Number", 61, 850, 438, 897, 1.0), _lr("2612152549074772", 63, 922, 542, 970, 1.0),
        _lr("From Account", 61, 1022, 355, 1070, 1.0),
        _lr("LKR 022-2-002-6-0015644 WM CHANAKA", 61, 1089, 1050, 1136, 1.0),
        _lr("UDAYA KUM", 61, 1150, 361, 1206, 1.0),
        _lr("To Favourite", 63, 1258, 314, 1297, 1.0),
        _lr("1001096962 LAK ARTHA SERVICES PVT LTD", 69, 1325, 1119, 1364, 0.98),
        _lr("Payment Option", 61, 1425, 392, 1472, 1.0), _lr("LANKAPAY - ONLINE", 61, 1489, 557, 1536, 0.97),
        _lr("Beneficiary Account Bank", 63, 1592, 571, 1631, 0.98), _lr("6056 - Commercial Bank PLC", 63, 1659, 750, 1706, 1.0),
        _lr("Beneficiary Branch Name", 63, 1764, 571, 1803, 1.0), _lr("00000 - Head Office", 60, 1822, 531, 1875, 0.96),
        _lr("Beneficiary Account Number", 61, 1928, 640, 1975, 0.99), _lr("1001096962", 66, 1995, 363, 2042, 1.0),
        _lr("Beneficiary Name", 58, 2095, 421, 2145, 1.0), _lr("LAK ARTHA SERVICES PVT LTD", 61, 2164, 808, 2211, 1.0),
        _lr("Email Address", 58, 2264, 358, 2311, 1.0),
        _lr("MAKE ANOTHER TRANSFER", 265, 2406, 935, 2445, 1.0),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "peoples_bank"
    assert r.status == "success"
    assert r.fields["Status"] == "Successful"
    assert r.fields["Reference Number"] == "2612152549074772"
    assert r.fields["From Account"] == "LKR 022-2-002-6-0015644"
    assert r.payer.name == "WM CHANAKA UDAYA KUM"
    assert r.fields["Beneficiary Name"] == "LAK ARTHA SERVICES PVT LTD"
    assert r.payee.name == "LAK ARTHA SERVICES PVT LTD"
    assert r.payee.account == "1001096962"
    assert r.payee.bank == "Commercial Bank PLC"


def test_peoples_favourite_transfer_prefers_higher_confidence_overlapping_value():
    """同框多变体重复检测中 1–2px 抖动不应让低置信噪点（如 ONLINEI）压过干净读数。"""
    lines = [
        _lr("PEOPLE'S", 528, 169, 839, 228, 0.99),
        _lr("BANK", 519, 222, 689, 281, 1.0),
        _lr("Favourite Transfer", 286, 336, 822, 392, 1.0),
        _lr("Step 3 of 3", 283, 422, 574, 481, 1.0),
        _lr("ACKNOWLEDGEMENT", 300, 558, 900, 614, 1.0),
        _lr("Status", 54, 680, 203, 737, 1.0), _lr("Successful", 61, 753, 329, 803, 1.0),
        _lr("Reference Number", 61, 853, 444, 900, 1.0), _lr("2612162565042868", 63, 922, 542, 970, 1.0),
        _lr("Payment Option", 61, 1425, 392, 1472, 1.0),
        _lr("LANKAPAY - ONLINEI", 61, 1486, 554, 1534, 0.8887),
        _lr("LANKAPAY - ONLINE", 61, 1489, 557, 1536, 0.9737),
        _lr("Beneficiary Account Number", 61, 1928, 640, 1975, 0.99), _lr("1001096962", 66, 1995, 363, 2042, 1.0),
        _lr("Beneficiary Name", 58, 2095, 421, 2145, 1.0), _lr("LAK ARTHA SERVICES PVT LTD", 61, 2164, 808, 2211, 1.0),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.fields["Payment Option"] == "LANKAPAY - ONLINE"


def test_lakcash_tamil_repayment_page_rejected_as_non_receipt():
    """泰米尔语版 LakCash App 待还款页不含英文提示词，但无银行交易特征时应拒识为非凭证。"""
    lines = [
        _lr("La LakCash", 50, 90, 420, 160, 0.97),
        _lr("LKR 4,000.00", 107, 723, 666, 791, 0.997),
        _lr("17-12-2026", 107, 840, 759, 877, 0.931),
        _lr("LKR 0.00", 848, 1180, 1080, 1220, 0.991),
        _lr("LakCash-6 snLLGb 56556h5 bG", 185, 1660, 992, 1702, 0.746),
        _lr("Commercial Bank", 109, 2019, 453, 2064, 0.999),
        _lr("Lak Artha (Pvt) Ltd", 112, 2121, 937, 2166, 0.82),
        _lr("1001096962", 112, 2243, 418, 2292, 1.0),
    ]
    r = extract(lines)
    assert r.doc_type == "unknown"
    assert r.success is False
    assert any("不是银行交易凭证" in w for w in r.warnings)


def test_real_bank_receipt_with_lakcash_remark_still_succeeds():
    """真实银行转账回执若备注写了 LakCash，因具备银行与交易特征不应被误拒。"""
    lines = [
        _lr("PEOPLE'S BANK", 300, 100, 700, 150, 0.99),
        _lr("ACKNOWLEDGEMENT", 300, 200, 700, 240, 0.99),
        _lr("Status", 60, 300, 200, 330, 0.99), _lr("Successful", 60, 350, 260, 385, 0.99),
        _lr("Reference Number", 60, 420, 360, 450, 0.99), _lr("2612162565042868", 60, 470, 420, 505, 0.99),
        _lr("Beneficiary Account Number", 60, 540, 480, 570, 0.99), _lr("1001096962", 60, 590, 300, 625, 0.99),
        _lr("Transfer Amount", 60, 660, 360, 690, 0.99), _lr("LKR 4,000.00", 60, 710, 320, 745, 0.99),
        _lr("Transfer Description", 60, 780, 400, 810, 0.99), _lr("LakCash", 60, 830, 240, 865, 0.99),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "peoples_bank"
    assert r.fields["Remarks"] == "LakCash"


def test_combank_ereceipt_left_clipped_labels_extract_all_fields():
    """Commercial Bank e-Receipt 左边缘轻微裁剪导致标签缺前 1~2 字符时，应完整抽取出全部字段。"""
    lines = [
        _lr("e-Receipt", 72, 368, 174, 398, 0.999),
        _lr("Transfer within ComBank", 327, 354, 833, 392, 1.0),
        _lr("nk Reference Number", 0, 448, 295, 484, 1.0), _lr("0600089087452", 597, 453, 833, 489, 0.979),
        _lr("nder's Account Number", 0, 500, 319, 536, 1.0), _lr("81******76", 590, 489, 753, 537, 0.972),
        _lr("nder's Name", 0, 538, 169, 584, 0.999), _lr("MR MOHAMED ANIFA KIYAS MOHAMED", 595, 542, 1128, 578, 0.996),
        _lr("ansfer Amount", 3, 594, 198, 625, 1.0), _lr("500.00", 592, 589, 696, 627, 1.0),
        _lr("ansfer Currency", 0, 636, 217, 674, 1.0), _lr("LKR", 592, 636, 648, 669, 0.999),
        _lr("neficiary Name", 0, 680, 206, 719, 0.997), _lr("LAK ARTHA SERVICES (PVT) LTD", 592, 677, 1026, 716, 0.997),
        _lr("neficiary's Account Currency", 3, 727, 386, 763, 0.998), _lr("LKR", 592, 727, 648, 760, 0.999),
        _lr("neficiary Account Number", 3, 774, 354, 810, 1.0), _lr("1001096962", 592, 771, 774, 810, 1.0),
        _lr("neficiary's Account Narration", 0, 815, 394, 851, 0.984), _lr("4B8A7R", 592, 812, 707, 851, 0.999),
        _lr("ansaction Date/Time", 0, 859, 281, 895, 0.982), _lr("18/12/2026 11:51 Am", 595, 857, 911, 895, 0.976),
        _lr("yment Date", 0, 906, 158, 937, 1.0), _lr("18-12-26", 595, 901, 726, 940, 0.998),
        _lr("atus", 0, 948, 56, 981, 0.994), _lr("Completed", 595, 945, 750, 984, 1.0),
        _lr("eceipt Reference 9985-2B1A-5053-4BDA]", 0, 1006, 469, 1042, 0.999),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.doc_type == "e_receipt"
    assert r.bank == "commercial_bank"
    assert r.status == "success"
    assert r.amount == 500.0
    assert r.datetime == "2026-12-18T11:51:00"
    assert r.payer.name == "MR MOHAMED ANIFA KIYAS MOHAMED"
    assert r.payer.account == "81******76"
    assert r.payee.name == "Lak Artha (Pvt) Ltd"
    assert r.payee.account == "1001096962"
    assert r.references.bank_reference_number == "O600089087452"
    assert r.references.e_receipt_reference == "9985-2B1A-5053-4BDA"
    assert r.references.remarks == "4B8A7R"
    assert r.fields["Transfer Amount"] == "500.00"
    assert r.fields["Beneficiary Account Number"] == "1001096962"
    assert r.fields["Status"] == "Completed"
    assert r.fields["Payment Reference"] == "O600089087452"
    assert r.fields["Remarks"] == "4B8A7R"


def test_combank_ereceipt_with_deposit_narration_stays_ereceipt():
    """Commercial Bank e-Receipt 备注为 'deposit' 时，不应被误判为 cash_deposit_slip。"""
    lines = [
        _lr("e-Receipt", 202, 82, 326, 116, 1.0),
        _lr("Transfer within ComBank", 497, 85, 1105, 126, 1.0),
        _lr("Bank Reference Number", 72, 180, 464, 228, 1.0), _lr("O600089087101", 832, 204, 1110, 249, 0.984),
        _lr("Sender's Account Number", 68, 240, 492, 285, 1.0), _lr("80******86", 828, 256, 1014, 302, 1.0),
        _lr("Sender's Name", 66, 293, 309, 338, 1.0), _lr("MR HENADEERAGE DON ASANKA KUMUDUPRIYA", 822, 311, 1601, 347, 0.997),
        _lr("Transfer Amount", 70, 347, 351, 394, 1.0), _lr("5,000.00", 819, 370, 971, 406, 0.999),
        _lr("Transfer Currency", 68, 402, 365, 450, 1.0), _lr("LKR", 822, 424, 889, 464, 0.998),
        _lr("Beneficiary Name", 70, 456, 351, 503, 1.0), _lr("LAK ARTHA SERVICES (PVT) LTD", 819, 482, 1335, 511, 0.999),
        _lr("Beneficiary's Account Currency", 66, 533, 566, 573, 1.0), _lr("LKR", 815, 535, 888, 573, 0.999),
        _lr("Beneficiary Account Number", 66, 571, 526, 617, 1.0), _lr("1001096962", 822, 593, 1029, 621, 1.0),
        _lr("Beneficiary's Account Narration", 67, 621, 573, 669, 1.0), _lr("deposit", 820, 642, 945, 677, 1.0),
        _lr("Transaction Date/Time", 66, 698, 436, 728, 1.0), _lr("18/12/2026 11:50 AM", 823, 694, 1194, 728, 0.979),
        _lr("Payment Date", 68, 750, 288, 782, 1.0), _lr("18-12-26", 821, 747, 971, 782, 0.997),
        _lr("Status", 63, 797, 168, 837, 1.0), _lr("Completed", 815, 798, 996, 841, 1.0),
        _lr("[e-Receipt Reference 75A3-5EB7-D8D7-4F91]", 55, 876, 658, 905, 0.999),
    ]
    r = extract(lines)
    assert r.doc_type == "e_receipt"
    assert r.bank == "commercial_bank"
    assert r.amount == 5000.0
    assert r.fields["Transfer Amount"] == "5,000.00"
    assert r.fields["Beneficiary Name"] == "LAK ARTHA SERVICES (PVT) LTD"
    assert r.fields["Beneficiary's Account Narration"] == "deposit"
    assert r.fields["Status"] == "Completed"
    assert r.fields["Remarks"] == "deposit"


def test_sampath_cardless_deposit_no_header_and_glued_ocr_variants():
    """Sampath 无卡存款小票缺少顶部银行名称且存在粘连/缺字（CARDLESS CASH DEPSIT、TOTALLKR2.COO.00、STATUSSUCCESS、REFN0A...）时，应正确识别。"""
    lines = [
        _lr("DAT17-12-2026", 211, 87, 603, 127, 0.967),
        _lr("ATM 10", 700, 83, 897, 139, 0.900),
        _lr("A0015511", 973, 85, 1177, 144, 0.952),
        _lr("TIME:", 206, 143, 373, 190, 0.861),
        _lr("618PM", 434, 141, 607, 194, 0.915),
        _lr("6:18PV", 438, 148, 605, 190, 0.872),
        _lr("TRA10", 698, 146, 856, 204, 0.838),
        _lr("TRAVSACTION", 203, 266, 460, 315, 0.953),
        _lr("CARDLESS CASH DEPSIT", 621, 276, 1139, 337, 0.937),
        _lr("CUSTOMER NAME", 201, 391, 507, 444, 0.971),
        _lr("LAK ARTHA SERVICES", 601, 403, 1129, 467, 0.920),
        _lr("ACCOUNT NUMBER", 201, 453, 618, 510, 0.856),
        _lr("000911004008", 605, 466, 902, 524, 0.988),
        _lr("REMARKNA", 173, 989, 451, 1056, 0.991),
        _lr("TOTALLKR2.COO.00", 160, 1110, 676, 1200, 0.915),
        _lr("STATUSSUCCESS", 151, 1176, 548, 1254, 0.976),
        _lr("REFN0A001551120261217181834-03", 131, 1235, 994, 1360, 0.963),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "sampath_bank"
    assert r.doc_type == "cash_deposit_slip"
    assert r.status == "success"
    assert r.amount == 2000.0
    assert r.datetime == "2026-12-17T18:18:00"
    assert r.fields["ATM ID"] == "A0015511"
    assert r.fields["TRANSACTION"] == "CARDLESS CASH DEPOSIT"
    assert r.fields["CUSTOMER NAME"] == "LAK ARTHA SERVICES"
    assert r.fields["ACCOUNT NUMBER"] == "000911004008"
    assert r.fields["TOTAL"] == "2,000.00"
    assert r.fields["STATUS"] == "SUCCESS"
    assert r.fields["REMARK"] == "NA"
    assert r.fields["REFNO"] == "A001551120261217181834-03"
    assert r.fields["Date & Time"] == "2026-12-17 18:18:00"


def test_sampath_cash_deposit_missing_cardless_transaction_value():
    """Sampath ATM 小票漏读右侧 CARDLESS CASH DEPOSIT 值，但保留行名与 ATM/TRX/DENOM/REFNO 时应正确识别。"""
    lines = [
        _lr("Sampath Bank PLC", 800, 540, 1300, 610, 0.97),
        _lr("DATE", 200, 820, 340, 880, 1.00),
        _lr("19-12-2026", 550, 800, 910, 870, 0.99),
        _lr("ATM ID", 1150, 770, 1440, 850, 0.90),
        _lr("TIME", 200, 910, 340, 970, 1.00),
        _lr("8:50 AM", 630, 890, 970, 960, 0.88),
        _lr("TRX ID", 1150, 870, 1440, 940, 0.95),
        _lr("TRANSACTION", 210, 1080, 640, 1140, 1.00),
        _lr("CUSTOMER NAME", 240, 1250, 690, 1320, 0.98),
        _lr("LAK ARTHA SERVICES (P", 980, 1230, 2050, 1300, 0.93),
        _lr("ACCOUNT NUMBER", 230, 1350, 740, 1410, 0.98),
        _lr("000911004008", 980, 1330, 1600, 1400, 1.00),
        _lr("DENOM", 170, 1440, 360, 1500, 0.99),
        _lr("QTY", 900, 1430, 1070, 1500, 1.00),
        _lr("AMOUNT", 1730, 1410, 2050, 1480, 1.00),
        _lr("0100", 170, 1540, 320, 1600, 1.00),
        _lr("0001", 920, 1530, 1080, 1590, 1.00),
        _lr("100", 1890, 1510, 2060, 1570, 1.00),
        _lr("0500", 170, 1630, 330, 1690, 1.00),
        _lr("0001", 920, 1620, 1080, 1680, 1.00),
        _lr("500", 1890, 1610, 2060, 1670, 1.00),
        _lr("REMARK", 150, 2170, 350, 2240, 1.00),
        _lr("NA", 580, 2180, 700, 2250, 1.00),
        _lr("TOTAL", 100, 2360, 300, 2440, 1.00),
        _lr("LKR 600.00", 570, 2370, 1100, 2450, 0.95),
        _lr("STATUS", 110, 2460, 340, 2540, 1.00),
        _lr("SUCCESS", 570, 2470, 950, 2550, 1.00),
        _lr("REFNO", 100, 2570, 280, 2640, 1.00),
        _lr("A090026120261219085048-03", 570, 2570, 1880, 2650, 1.00),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "sampath_bank"
    assert r.doc_type == "cash_deposit_slip"
    assert r.amount == 600.0
    assert r.datetime == "2026-12-19T08:50:00"
    assert r.fields["ACCOUNT NUMBER"] == "000911004008"
    assert r.fields["CUSTOMER NAME"] == "LAK ARTHA SERVICES (P"
    assert r.fields["TOTAL"] == "600.00"
    assert r.fields["STATUS"] == "SUCCESS"
    assert r.fields["REMARK"] == "NA"
    assert r.fields["REFNO"] == "A090026120261219085048-03"


def test_nsb_pay_sideways_rotation_detection():
    """横拍的 NSB Pay 手机屏幕应根据竖排表头与主体相对 X 坐标正确纠偏 90°。"""
    import cv2
    from repayment_slip_ocr.main import _sideways_nsb_pay_rotation

    cw_lines = [
        _lr("Payment Details", 1560, 220, 1630, 560, 0.98),
        _lr("NSB Pay", 1750, 220, 1820, 390, 0.90),
        _lr("FUND TRANSFER", 1310, 400, 1370, 690, 0.94),
        _lr("To Account No", 1070, 250, 1140, 490, 0.96),
        _lr("Paid Using", 900, 250, 965, 440, 0.99),
        _lr("Customer Name", 785, 250, 845, 500, 0.98),
        _lr("BACK", 670, 460, 730, 610, 1.00),
    ]
    assert _sideways_nsb_pay_rotation(cw_lines, 2122) == cv2.ROTATE_90_COUNTERCLOCKWISE

    ccw_lines = [
        _lr("Payment Details", 220, 220, 290, 560, 0.98),
        _lr("FUND TRANSFER", 520, 400, 580, 690, 0.94),
        _lr("Paid Using", 900, 250, 965, 440, 0.99),
        _lr("BACK", 1200, 460, 1260, 610, 1.00),
    ]
    assert _sideways_nsb_pay_rotation(ccw_lines, 2122) == cv2.ROTATE_90_CLOCKWISE

    upright = [_lr("Payment Details", 220, 420, 530, 460, 0.98), _lr("FUND TRANSFER", 450, 705, 662, 743, 0.94)]
    assert _sideways_nsb_pay_rotation(upright, 1080) is None


def test_nsb_pay_prefers_higher_confidence_overlapping_right_values():
    """同一右栏值存在高重合多变体时，应优先选用置信度更高的读数。"""
    lines = [
        _lr("Payment Details", 220, 500, 530, 550, 0.99),
        _lr("19-12-2026 03:32 PM", 640, 420, 900, 460, 0.94),
        _lr("FUND TRANSFER", 450, 760, 660, 800, 1.00),
        _lr("Rs. 500.00", 455, 820, 650, 865, 1.00),
        _lr("Beneficiary Name lak artha services(pvt)ltd", 280, 885, 835, 920, 0.97),
        _lr("Fee", 275, 940, 335, 975, 1.00),
        _lr("Rs. 25.00", 700, 940, 835, 975, 0.99),
        _lr("To Account No", 270, 995, 470, 1035, 0.97),
        _lr("C***6962", 700, 995, 800, 1035, 0.92),
        _lr("****6962", 702, 997, 802, 1037, 0.99),
        _lr("To Bank", 270, 1055, 390, 1095, 0.98),
        _lr("Commercia] Bank PLCd", 545, 1054, 800, 1096, 0.91),
        _lr("Commercial Bank PLC", 546, 1056, 798, 1096, 0.96),
        _lr("Description", 275, 1110, 430, 1150, 1.00),
        _lr("oniino", 720, 1110, 820, 1152, 0.84),
        _lr("online", 722, 1112, 820, 1152, 0.99),
        _lr("Paid Using", 275, 1168, 420, 1208, 0.98),
        _lr("**1 969 (catheeshkala)d", 510, 1168, 800, 1208, 0.82),
        _lr("****1969 (satheeshkala)", 512, 1170, 800, 1208, 0.99),
        _lr("Transaction ID", 275, 1225, 460, 1265, 0.96),
        _lr("1645839165", 660, 1225, 835, 1265, 1.00),
        _lr("Customer Name", 275, 1285, 485, 1325, 0.98),
        _lr("muththaiya satheeskala", 520, 1285, 835, 1325, 0.99),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "nsb"
    assert r.amount == 500.0
    assert r.fee == 25.0
    assert r.datetime == "2026-12-19T15:32:00"
    assert r.fields["To Account No"] == "****6962"
    assert r.fields["To Bank"] == "Commercial Bank PLC"
    assert r.fields["Description"] == "online"
    assert r.fields["Paid Using"] == "****1969 (satheeshkala)"
    assert r.fields["Transaction ID"] == "1645839165"
    assert r.fields["Customer Name"] == "muththaiya satheeskala"
    assert r.fields["Beneficiary Name"] == "Lak Artha (Pvt) Ltd"


def test_combank_cash_deposit_cardless_logo_prefix_and_fused_account_not_boc():
    """ComBank Cardless 小票：Logo 前缀粘连 DCOMMERCIAL BANK、账号与标签同行、页脚折行 BANK OF CEYLON PLC 不应误判 BOC。"""
    # 按置信度乱序排列，模拟 dedup_lines 顺序（使 THANK YOU FOR BANKING WITH COMMERCIAL 与 BANK OF CEYLON PLC 不相邻）
    lines = [
        _lr("287098", 1601, 1114, 1955, 1209, 0.999),
        _lr("Date", 283, 1032, 499, 1140, 0.999),
        _lr("Time", 1065, 1012, 1306, 1121, 0.998),
        _lr("NARRATION", 186, 2381, 690, 2495, 0.998),
        _lr("NIC NUMBER", 199, 2162, 755, 2273, 0.998),
        _lr("197978501906", 1040, 2179, 1821, 2277, 0.997),
        _lr("THANK YOU FOR BANKING WITH COMMERCIAL", 304, 3724, 2466, 3937, 0.995),
        _lr("13:17", 1074, 1126, 1344, 1218, 0.994),
        _lr("TRANSACTION", 231, 1743, 834, 1835, 0.994),
        _lr("TRANSACTION STATUS : SUCCESSFUL", 484, 3518, 2287, 3685, 0.992),
        _lr(": AEUNA", 1034, 2376, 1423, 2509, 0.991),
        _lr("20.12.2026", 276, 1141, 799, 1216, 0.991),
        _lr("Seq#", 1717, 1003, 1952, 1116, 0.990),
        _lr(": LAK ARTHA SERVICES", 1048, 2070, 2165, 2163, 0.986),
        _lr("TOTAL", 153, 3279, 444, 3382, 0.981),
        _lr(": 16.000.00 LKR", 415, 3287, 1398, 3424, 0.981),
        _lr("ACCOUNT NAME", 219, 2071, 863, 2159, 0.975),
        _lr("ACC0UNT NUMBER : 01001096962", 219, 1953, 1769, 2058, 0.971),
        _lr(": CASH DEPOSIT CARDLESS", 1061, 1751, 2341, 1835, 0.970),
        _lr("BANK OF CEYLON PLC", 810, 3880, 1870, 4016, 0.965),
        _lr("TERMINAL ID: RMUTWAL1", 275, 1336, 1409, 1407, 0.949),
        _lr("DCOMMERCIAL BANK", 639, 391, 2277, 516, 0.929),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "commercial_bank"
    assert r.status == "success"
    assert r.amount == 16000.0
    assert r.fields["ACCOUNT NUMBER"] == "01001096962"
    assert r.fields["ACCOUNT NAME"] == "LAK ARTHA SERVICES"
    assert r.fields["NIC NUMBER"] == "197978501906"
    assert r.fields["NARRATION"] == "AEUNA"
    assert r.fields["SEQ#"] == "287098"
    assert r.fields["TERMINAL ID"] == "RMUTWAL1"
    assert r.fields["DEPOSIT AMOUNT"] == "16,000.00"
    assert r.fields["Date & Time"] == "2026-12-20 13:17:00"
    assert r.fields["TRANSACTION STATUS"] == "SUCCESSFUL"


def test_dialog_pay_sinhala_ui_and_tilted_to_row():
    """Dialog Pay 僧伽罗语界面（标题与底部横幅非英文、轻微顺时针倾斜导致 To 行与上一行金额重叠）应正确识别并抽取全部字段。"""
    lines = [
        _lr("tD q9egcg3S e&>s&o", 696, 274, 1267, 346, 0.566),
        _lr("Total Amount", 290, 357, 541, 417, 0.973),
        _lr("Rs.5,000.00", 1427, 396, 1661, 450, 0.969),
        _lr("Amount", 284, 481, 418, 532, 0.968),
        _lr("Rs.5,000.00", 1450, 523, 1660, 571, 0.954),
        _lr("To", 283, 549, 327, 602, 0.993),
        _lr("Commercial Bank of Ceylon PLC", 1136, 582, 1652, 642, 0.916),
        _lr("Account Number", 285, 647, 556, 687, 0.921),
        _lr("1001096962", 1443, 645, 1657, 685, 0.996),
        _lr("Date and Time", 285, 716, 518, 756, 0.964),
        _lr("20/12/2026|12:15PM", 1273, 726, 1646, 780, 0.956),
        _lr("TransactionID", 278, 767, 511, 815, 0.878),
        _lr("014985", 1519, 807, 1650, 855, 0.989),
        _lr("3Pay", 299, 863, 403, 927, 0.817),
        _lr("gPay", 420, 860, 1525, 942, 0.718),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "dialog_pay"
    assert r.amount == 5000.0
    assert r.total_debit == 5000.0
    assert r.fields["To"] == "Commercial Bank of Ceylon PLC"
    assert r.fields["Account Number"] == "1001096962"
    assert r.fields["Date & Time"] == "2026-12-20 12:15:00"
    assert r.fields["Transaction Reference"] == "014985"
    assert r.fields["Transaction Status"] == "Submitted"


def test_centrix_receipt_extracts_all_fields():
    """Centrix App 转账回执应识别出金额、状态、日期、收付款方、银行、参考号与备注。"""
    lines = [
        _lr("INFORMATION", 120, 700, 320, 745, 1.00),
        _lr("Amount", 120, 815, 250, 850, 1.00),
        _lr("Rs. 3000.00", 890, 815, 1110, 850, 1.00),
        _lr("Status", 120, 950, 230, 990, 1.00),
        _lr("SUCCESS", 910, 950, 1110, 990, 1.00),
        _lr("Date", 115, 1088, 202, 1128, 1.00),
        _lr("22 Dec 2026, 05:27 PM", 700, 1088, 1110, 1128, 1.00),
        _lr("Beneficiary Name", 115, 1220, 418, 1263, 1.00),
        _lr("Lak Artha Services Pvt Ltd", 650, 1220, 1110, 1263, 0.99),
        _lr("To Account No", 115, 1353, 350, 1401, 1.00),
        _lr("1001096962", 891, 1353, 1112, 1401, 1.00),
        _lr("To Bank", 115, 1493, 270, 1536, 1.00),
        _lr("Commercial bank PLC", 724, 1493, 1107, 1536, 1.00),
        _lr("Paid Using", 115, 1625, 307, 1677, 1.00),
        _lr("Peoples bank - 1658", 750, 1625, 1110, 1677, 1.00),
        _lr("Description", 117, 1769, 311, 1808, 1.00),
        _lr("loan payment", 860, 1769, 1110, 1808, 0.98),
        _lr("Transaction ID", 115, 1904, 350, 1945, 1.00),
        _lr("4626241", 956, 1904, 1107, 1943, 1.00),
        _lr("Paid via", 540, 2060, 680, 2095, 0.99),
        _lr("centrix", 500, 2150, 700, 2210, 0.99),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "centrix"
    assert r.status == "success"
    assert r.amount == 3000.0
    assert r.datetime == "2026-12-22T17:27:00"
    assert r.payee.name == "Lak Artha (Pvt) Ltd"
    assert r.payee.account == "1001096962"
    assert r.payee.bank == "Commercial bank PLC"
    assert r.payer.bank == "Peoples bank"
    assert r.payer.account == "1658"
    assert r.fields["Amount"] == "LKR 3,000.00"
    assert r.fields["Date & Time"] == "2026-12-22 17:27:00"
    assert r.fields["Transaction Reference"] == "4626241"
    assert r.fields["Remarks"] == "loan payment"


def test_seylan_fund_transfer_receipt_pdf_extracts_all_fields():
    """Seylan 网银 PDF 转账回执（Source Account / Destination Account Details）应正确提取全部字段。"""
    lines = [
        _lr("SEYLAN", 180, 360, 340, 420, 1.00),
        _lr("Fund Transfer Receipt", 100, 500, 500, 550, 1.00),
        _lr("Transaction Reference", 100, 600, 340, 635, 1.00),
        _lr("FT0010775317", 380, 600, 560, 635, 1.00),
        _lr("Transaction Type", 100, 640, 300, 675, 1.00),
        _lr("INTERNAL", 380, 640, 520, 675, 1.00),
        _lr("Transaction Date/Time", 100, 680, 340, 715, 1.00),
        _lr("2026/12/22 06:20:01", 380, 680, 600, 715, 1.00),
        _lr("Amount", 100, 720, 200, 750, 1.00),
        _lr("LKR 5,000.00", 380, 720, 540, 750, 0.98),
        _lr("Status", 100, 755, 200, 785, 1.00),
        _lr("Completed", 380, 755, 520, 785, 1.00),
        _lr("Beneficiary Reference", 100, 790, 320, 825, 1.00),
        _lr("W A Dinesh", 380, 790, 530, 825, 1.00),
        _lr("Transaction Purpose", 100, 828, 320, 860, 1.00),
        _lr("Rent or Lease payment", 380, 828, 630, 860, 1.00),
        _lr("Source Account", 100, 895, 280, 930, 1.00),
        _lr("Account No", 100, 965, 240, 1000, 1.00),
        _lr("065013893692001", 380, 965, 590, 1000, 1.00),
        _lr("Account Type", 100, 1005, 260, 1040, 1.00),
        _lr("Current Account", 380, 1005, 570, 1040, 1.00),
        _lr("Destination Account Details", 100, 1075, 390, 1110, 1.00),
        _lr("Account No", 100, 1145, 240, 1180, 1.00),
        _lr("175013968708001", 380, 1145, 590, 1180, 1.00),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "seylan_bank"
    assert r.status == "success"
    assert r.amount == 5000.0
    assert r.datetime == "2026-12-22T06:20:01"
    assert r.payer.account == "065013893692001"
    assert r.payee.account == "175013968708001"
    assert r.payee.bank == "Seylan Bank"
    assert r.fields["Amount"] == "LKR 5,000.00"
    assert r.fields["Transaction Reference"] == "FT0010775317"
    assert r.fields["Payer Account No"] == "065013893692001"
    assert r.fields["Beneficiary Account Number"] == "175013968708001"
    assert r.fields["Remarks"] == "W A Dinesh"


def test_peoples_bank_scrolled_email_cefts_extracts_all_fields():
    """People's Bank 邮件回执顶部滚动截断且 Payment Mode 为 CEFTS（无 LANKAPAY）时，仍应命中邮件抽取器。"""
    lines = [
        _lr("Instruction : 2026-12-22 08:26", 82, 366, 682, 468, 1.00),
        _lr("Date", 89, 428, 190, 478, 1.00),
        _lr("Transfer", 86, 483, 260, 542, 1.00),
        _lr(": 2026-12-22 08:26", 309, 514, 675, 564, 1.00),
        _lr("Date", 87, 539, 193, 589, 1.00),
        _lr("Reference", 86, 600, 298, 653, 1.00),
        _lr("2612222608608415", 314, 653, 704, 703, 1.00),
        _lr("No.", 87, 656, 164, 706, 1.00),
        _lr("From", 80, 713, 200, 770, 1.00),
        _lr(": 2**644", 305, 761, 477, 817, 1.00),
        _lr("Account", 86, 763, 260, 820, 1.00),
        _lr("No.", 84, 822, 159, 867, 1.00),
        _lr("To", 87, 881, 147, 928, 1.00),
        _lr("Account", 87, 928, 257, 975, 1.00),
        _lr(": 1**962", 300, 928, 473, 975, 0.99),
        _lr("No.", 87, 981, 159, 1028, 1.00),
        _lr("Transfer", 87, 1042, 254, 1092, 1.00),
        _lr(": LKR 500.00", 305, 1066, 557, 1120, 1.00),
        _lr("Amount", 87, 1095, 251, 1142, 1.00),
        _lr("Charges", 89, 1158, 257, 1206, 1.00),
        _lr(": LKR 25.00", 309, 1164, 531, 1203, 1.00),
        _lr("Exchange", 83, 1330, 286, 1387, 1.00),
        _lr(" : 1.0000000", 264, 1347, 543, 1418, 0.95),
        _lr("Rate", 83, 1380, 183, 1432, 1.00),
        _lr("Beneficiary : LAK ARTHA", 87, 1447, 562, 1495, 1.00),
        _lr("Name", 84, 1497, 211, 1547, 1.00),
        _lr("SERVICES PVT LTD", 312, 1503, 678, 1542, 1.00),
        _lr("Payment", 80, 1555, 266, 1615, 1.00),
        _lr(": CEFTS", 302, 1580, 465, 1637, 1.00),
        _lr("Mode", 77, 1602, 206, 1662, 1.00),
        _lr(" Beneficiary : Commercial Banke", 76, 1663, 679, 1768, 0.94),
        _lr("Bank", 81, 1722, 190, 1772, 1.00),
        _lr("PLC", 309, 1750, 392, 1795, 1.00),
        _lr("Name", 81, 1772, 208, 1822, 1.00),
        _lr("Beneficiary", 80, 1830, 304, 1890, 1.00),
        _lr(": Head Office.", 312, 1895, 557, 1934, 0.95),
        _lr("Branch", 84, 1886, 225, 1936, 1.00),
        _lr("Name", 77, 1933, 209, 1990, 1.00),
        _lr("Remark", 81, 2000, 242, 2047, 1.00),
        _lr(": UPTX5Z", 306, 2003, 493, 2050, 1.00),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "peoples_bank"
    assert r.amount == 500.0
    assert r.fee == 25.0
    assert r.total_debit == 525.0
    assert r.payer.name is None
    assert r.payer.account == "2**644"
    assert r.payee.account == "1**962"
    assert r.payee.name == "LAK ARTHA SERVICES PVT LTD"
    assert r.payee.bank == "Commercial Bank PLC"
    assert r.fields["Reference No."] == "2612222608608415"
    assert r.fields["Beneficiary Branch Name"] == "Head Office"
    assert r.fields["Date & Time"] == "2026-12-22 08:26:00"
    assert r.fields["Remarks"] == "UPTX5Z"


def test_peoples_web_interbank_result_cut_off_does_not_steal_header_as_payer_name():
    """People's Bank 网页端 Interbank Fund Transfer Result 底部截断时，不应把标题误抽为 Payer Name，且应保留参考号与付款账号/姓名。"""
    lines = [
        _lr("PEOPLE'S", 140, 310, 280, 365, 0.98),
        _lr("InterbankFund Transfer'Result", 80, 560, 780, 620, 0.98),
        _lr("Transaction Successful", 380, 960, 920, 1030, 1.00),
        _lr("Reference Number I", 380, 1070, 870, 1138, 0.99),
        _lr("2612222609551777", 380, 1180, 880, 1245, 1.00),
        _lr("From Account", 80, 1680, 440, 1740, 0.99),
        _lr("From", 100, 1865, 220, 1925, 1.00),
        _lr("LKR 192-2-001-6-", 110, 1935, 500, 1995, 0.99),
        _lr("0064463 RM", 110, 2000, 420, 2060, 1.00),
        _lr("NAMAL", 110, 2070, 310, 2130, 1.00),
        _lr("PRIYADARSHA", 110, 2135, 460, 2195, 1.00),
        _lr("Transfer Information", 80, 2280, 590, 2345, 0.99),
        _lr("Payment Mode", 110, 2475, 400, 2535, 1.00),
        _lr("Immediate", 110, 2545, 370, 2605, 1.00),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "peoples_bank"
    assert r.status == "success"
    assert r.amount is None
    assert r.payer.account == "LKR 192-2-001-6-0064463"
    assert r.payer.name == "RM NAMAL PRIYADARSHA"
    assert r.fields["Reference Number"] == "2612222609551777"
    assert r.fields["Payment Mode"] == "Immediate"
    assert r.fields["Status"] == "Transaction Successful"


def test_seylan_transfer_voucher_rotation_and_extraction():
    """Seylan Bank 竖拍 FUNDS TRANSFER VOUCHER 应检测 90 度旋转并从机打验讫块提取转出/转入账号、金额、日期与参考号。"""
    import cv2
    from repayment_slip_ocr.main import _sideways_seylan_voucher_rotation

    sideways = [
        _lr("SSEYLAN", 870, 270, 950, 495, 0.90),
        _lr("FUNDS TRANSFER VOUCHER", 846, 910, 905, 1310, 0.97),
        _lr("PLEASE DEBIT MY ACCOUNT/", 765, 290, 832, 825, 0.92),
        _lr("Account Transfer", 509, 695, 545, 935, 0.96),
        _lr("ValueDate 2026-12-22", 485, 425, 530, 760, 0.94),
        _lr("Amount", 368, 190, 408, 325, 1.00),
        _lr("AUTHORIZED", 188, 1100, 218, 1245, 1.00),
        _lr("SIGNATORY", 152, 1100, 183, 1235, 1.00),
    ]
    assert _sideways_seylan_voucher_rotation(sideways, 900) == cv2.ROTATE_90_COUNTERCLOCKWISE

    upright = [
        _lr("SEYLAN", 350, 50, 520, 110, 1.00),
        _lr("FUNDS TRANSFER VOUCHER", 900, 80, 1300, 120, 0.97),
        _lr("0060 2026-12-22 16:31:13", 300, 390, 720, 430, 0.93),
        _lr("0060 2025-12-22 16:31:13", 300, 392, 720, 432, 0.98),
        _lr("Account Transfer", 750, 390, 980, 430, 0.97),
        _lr("ValueDate 2026-12-22", 400, 430, 740, 470, 0.95),
        _lr("00012874712", 780, 430, 980, 470, 0.99),
        _lr("Dr.006000832608145SUS-CRMEXCESS", 300, 470, 860, 510, 0.99),
        _lr("Cr.175013968708001LAKARTHASERV", 300, 510, 860, 550, 0.99),
        _lr("Amount", 300, 555, 430, 595, 1.00),
        _lr("LKR", 450, 555, 520, 595, 1.00),
        _lr("21,700.00", 600, 555, 780, 595, 0.95),
        _lr("***21,700.000", 580, 557, 790, 597, 0.94),
        _lr("REV CASH EXCESS ON 22/12/2026", 300, 640, 860, 680, 1.00),
    ]
    r = extract(upright)
    assert r.success is True
    assert r.bank == "seylan_bank"
    assert r.amount == 21700.0
    assert r.datetime == "2026-12-22T16:31:13"
    assert r.payer.account == "006000832608145"
    assert r.payer.name == "SUS-CRM EXCESS"
    assert r.payee.account == "175013968708001"
    assert r.payee.name == "Lak Artha (Pvt) Ltd"
    assert r.fields["Amount"] == "LKR 21,700.00"
    assert r.fields["Transaction Reference"] == "00012874712"
    assert r.fields["Remarks"] == "REV CASH EXCESS ON 22/12/2026"


def test_combank_ereceipt_heavily_clipped_left_labels_recovers_right_column():
    """Transfer within ComBank 左侧标签被大幅裁掉（仅剩 ber/Currency/umber/Narration）时，应从右列恢复全部字段且 Narration 不吞入时间。"""
    lines = [
        _lr("Transfer within ComBank", 88, 862, 1081, 933, 0.999),
        _lr("0600090647633", 635, 1058, 1085, 1117, 0.976),
        _lr("O600090647633", 631, 1062, 1085, 1117, 0.956),
        _lr("ber", 0, 1154, 84, 1221, 0.991),
        _lr("80+++++*74", 623, 1146, 932, 1217, 0.945),
        _lr("80******74", 627, 1142, 932, 1212, 0.921),
        _lr("MS GNEI ZAHEEDA SALLY", 635, 1238, 1282, 1296, 0.937),
        _lr("5,000.00", 627, 1321, 876, 1392, 0.987),
        _lr("LKR", 627, 1421, 743, 1483, 0.996),
        _lr("LAK ARTHA SERVICES (PVT) LTD", 635, 1504, 1454, 1562, 0.917),
        _lr("Currency", 0, 1591, 238, 1672, 0.954),
        _lr("LKR", 627, 1592, 743, 1658, 0.997),
        _lr("umber", 0, 1683, 181, 1758, 0.994),
        _lr("1001096962", 635, 1675, 984, 1746, 0.997),
        _lr("Z969601001", 639, 1683, 976, 1742, 0.954),
        _lr("Narration", 4, 1771, 257, 1829, 0.988),
        _lr("commercial bank", 634, 1749, 1086, 1830, 0.967),
        _lr("23/12/2026 05:05 PM", 638, 1829, 1226, 1909, 0.993),
        _lr("23-12-26", 639, 1921, 888, 1992, 0.981),
        _lr("Completed", 638, 2000, 931, 2075, 0.994),
        _lr("Page 1 of 1", 1522, 2197, 1765, 2255, 0.807),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.doc_type == "e_receipt"
    assert r.bank == "commercial_bank"
    assert r.status == "success"
    assert r.amount == 5000.0
    assert r.datetime == "2026-12-23T17:05:00"
    assert r.payer.name == "MS GNEI ZAHEEDA SALLY"
    assert r.payer.account == "80******74"
    assert r.payee.name == "Lak Artha (Pvt) Ltd"
    assert r.payee.account == "1001096962"
    assert r.references.bank_reference_number == "O600090647633"
    assert r.references.remarks == "commercial bank"
    assert r.fields["Bank Reference Number"] == "O600090647633"
    assert r.fields["Payment Reference"] == "O600090647633"
    assert r.fields["Transfer Amount"] == "5,000.00"
    assert r.fields["Beneficiary Account Number"] == "1001096962"
    assert r.fields["Beneficiary's Account Narration"] == "commercial bank"
    assert r.fields["Transaction Date/Time"] == "2026-12-23 17:05:00"
    assert r.fields["Status"] == "Completed"
    assert r.fields["Remarks"] == "commercial bank"


def test_inline_transaction_successful_receipt_extracts_all_fields():
    """内联冒号版 Transaction Successful 凭证（Amount / Transaction ID / Paid From / Sent to / 时间-日期）应完整提取。"""
    clean_lines = [
        _lr("Transaction Successful", 188, 1011, 858, 1071, 0.99),
        _lr("Amount : 17000.00", 254, 1213, 794, 1266, 0.98),
        _lr("Transaction ID : 1654089341", 232, 1313, 810, 1369, 0.98),
        _lr("Paid From : ****7181 (neluma )", 188, 1406, 858, 1469, 0.98),
        _lr("Sent to : lak artha services - 1001096962", 18, 1513, 1044, 1582, 0.98),
        _lr("01.28 PM - 23.12.2026", 292, 1617, 757, 1676, 0.98),
    ]
    r_clean = extract(clean_lines)
    assert r_clean.success is True
    assert r_clean.status == "success"
    assert r_clean.amount == 17000.0
    assert r_clean.datetime == "2026-12-23T13:28:00"
    assert r_clean.payer.account == "****7181"
    assert r_clean.payer.name == "neluma"
    assert r_clean.payee.name == "Lak Artha (Pvt) Ltd"
    assert r_clean.payee.account == "1001096962"
    assert r_clean.fields["Amount"] == "LKR 17,000.00"
    assert r_clean.fields["Transaction ID"] == "1654089341"
    assert r_clean.fields["Payment Reference"] == "1654089341"
    assert r_clean.fields["Paid From"] == "****7181 (neluma)"
    assert r_clean.fields["Beneficiary Name"] == "Lak Artha (Pvt) Ltd"
    assert r_clean.fields["Beneficiary Account Number"] == "1001096962"
    assert r_clean.fields["Date & Time"] == "2026-12-23 13:28:00"

    noisy_lines = [
        _lr("Transaction Successful", 188, 1011, 858, 1071, 0.987),
        _lr("Amount:17000.00", 247, 1207, 798, 1271, 0.981),
        _lr("Transaction 1D:1654089341", 232, 1313, 810, 1369, 0.921),
        _lr("Transaction i0 : 16540s9341", 236, 1315, 810, 1367, 0.913),
        _lr("Pald From:t7181 (neluma)", 184, 1402, 861, 1471, 0.838),
        _lr("Paid From:t*w7181 (neluma)", 188, 1406, 858, 1469, 0.829),
        _lr("Sent to:lak artha services-1001096962", 18, 1513, 1044, 1582, 0.951),
        _lr("01.28FM-2%.12.2026", 292, 1617, 757, 1676, 0.952),
    ]
    r_noisy = extract(noisy_lines)
    assert r_noisy.success is True
    assert r_noisy.amount == 17000.0
    assert r_noisy.datetime is None
    assert r_noisy.payer.account == "****7181"
    assert r_noisy.payer.name == "neluma"
    assert r_noisy.payee.account == "1001096962"
    assert r_noisy.fields["Transaction ID"] == "1654089341"
    assert r_noisy.fields["Paid From"] == "****7181 (neluma)"
    assert r_noisy.fields["Beneficiary Account Number"] == "1001096962"


def test_sinhala_combank_digital_with_sampath_beneficiary_extracts_bank_name_remarks_and_time():
    """僧伽罗语 ComBank Digital 转账至 Sampath Bank 时，bank 仍应判为 commercial_bank，
    并完整提取短昵称 Beneficiary Name (lak)、内联备注 (-kumara) 与完整时间 (11.05 AM)。"""
    lines = [
        _lr("11:06", 75, 29, 178, 69, 0.99),
        _lr("soGca!", 377, 811, 701, 888, 0.61),
        _lr("LKR 5,050.00", 301, 932, 744, 1004, 0.99),
        _lr("Cas36G 65y3 3o6", 282, 1054, 767, 1110, 0.53),
        _lr("lak", 560, 1258, 643, 1314, 0.99),
        _lr("000911004008", 386, 1326, 693, 1382, 0.99),
        _lr("Sampath Bank PLC", 363, 1545, 717, 1597, 0.99),
        _lr("Sesoocs -kumara", 371, 1726, 692, 1782, 0.94),
        _lr("-185532/167411573", 350, 1865, 712, 1917, 0.99),
        _lr("E3cs es 6@ -24/12/2026 : 11.05 AM", 229, 1966, 976, 2020, 0.92),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "commercial_bank"
    assert r.amount == 5050.0
    assert r.datetime == "2026-12-24T11:05:00"
    assert r.payee.name == "lak"
    assert r.payee.account == "000911004008"
    assert r.payee.bank == "Sampath Bank PLC"
    assert r.references.bank_reference_number == "185532/167411573"
    assert r.references.receiver_ref == "kumara"
    assert r.references.remarks == "kumara"
    assert r.fields["Amount"] == "LKR 5,050.00"
    assert r.fields["Beneficiary Name"] == "lak"
    assert r.fields["Beneficiary Account Number"] == "000911004008"
    assert r.fields["Beneficiary Bank"] == "Sampath Bank PLC"
    assert r.fields["Receiver Reference"] == "kumara"
    assert r.fields["Remarks"] == "kumara"
    assert r.fields["Payment Reference"] == "185532/167411573"
    assert r.fields["Transaction Reference"] == "185532/167411573"
    assert r.fields["Date & Time"] == "2026-12-24 11:05:00"


def test_seylan_paper_deposit_slip_with_account_holder_ocr_typos_is_unsupported():
    from repayment_slip_ocr.main import _is_unsupported_paper_deposit_form

    lines = [
        _lr("SEYLAN", 1736, 411, 1806, 588, 0.99),
        _lr("Deposit Slip", 1721, 1995, 1791, 2296, 0.98),
        _lr("Narne of Account Hoider", 1600, 700, 1650, 1100, 0.92),
        _lr("200X", 975, 1518, 1022, 1616, 0.97),
        _lr("100X", 900, 1518, 946, 1614, 0.96),
        _lr("2026-12-2", 400, 1000, 440, 1200, 0.90),
    ]
    assert _is_unsupported_paper_deposit_form(lines) is True


def test_recognize_impl_rejects_paper_deposit_form_revealed_after_cdm_crops(monkeypatch):
    import numpy as np
    from repayment_slip_ocr import main

    class FakeEngine:
        calls = 0

        def recognize(self, image):
            self.calls += 1
            if self.calls == 1:
                # Primary pass: only partial CDM-like lines, not enough for paper form detection
                return [
                    _lr("Deposit Slip", 10, 10, 100, 40, 0.98),
                    _lr("200X", 10, 50, 60, 80, 0.97),
                    _lr("2026-12-02", 10, 90, 120, 120, 0.95),
                ]
            # Subsequent crop pass reveals the second paper-form feature
            return [
                _lr("Name of Account Holder", 10, 130, 220, 160, 0.95),
                _lr("100X", 10, 170, 60, 200, 0.96),
            ]

    monkeypatch.setattr(main, "_engine", FakeEngine())
    monkeypatch.setattr(main, "load_image", lambda buf: np.zeros((200, 200, 3), dtype=np.uint8))
    monkeypatch.setattr(main, "build_variants", lambda *args, **kwargs: [
        {"name": "color_raw", "img": np.zeros((200, 200, 3), dtype=np.uint8)},
    ])

    assert main._recognize_impl(b"image", include_lines=False) == {"success": False}


def test_peoples_pay_sinhala_wrapped_datetime_extracts_full_time_and_trace_no():
    """僧伽罗语 People's Pay 大字号把日期与时间拆成上下两行（2026/12/24 + 11:39:29）且总额拆成 3 行时，
    仍应完整提取 Date & Time (2026-12-24 11:39:29) 与下方的 16 位 Trace No。"""
    lines = [
        _lr("PEOPLE'S", 539, 152, 919, 233, 0.99),
        _lr("BANK", 528, 208, 738, 306, 1.00),
        _lr("People's Bank", 756, 1028, 1093, 1105, 1.00),
        _lr("148200*******78", 694, 1128, 1092, 1195, 1.00),
        _lr("LKR", 975, 1233, 1083, 1290, 1.00),
        _lr("SGN JAYARATHNA", 642, 1324, 1092, 1386, 0.99),
        _lr("Lak Alart", 841, 1708, 1093, 1791, 1.00),
        _lr("Commercial Bank PLC", 562, 1819, 1083, 1881, 1.00),
        _lr("1001096962", 751, 1904, 1084, 1981, 1.00),
        _lr("9cC(LKR)", 117, 2176, 478, 2257, 0.86),
        _lr("1,000.00", 862, 2176, 1083, 2243, 1.00),
        _lr("G(LKR)", 109, 2556, 507, 2648, 0.80),
        _lr("25.00", 938, 2576, 1083, 2643, 1.00),
        _lr("1,02", 970, 2676, 1078, 2733, 1.00),
        _lr("yGqC (LKR) 5.0", 122, 2723, 1083, 2795, 0.76),
        _lr("0", 1041, 2800, 1083, 2847, 0.99),
        _lr("Eocs a cSea", 122, 3062, 605, 3128, 0.56),
        _lr("2026/12/24", 784, 3027, 1079, 3105, 1.00),
        _lr("11:39:29", 860, 3099, 1074, 3167, 1.00),
        _lr("GcSg qoWcS", 117, 3357, 502, 3423, 0.74),
        _lr("2026122400110460", 582, 3347, 1074, 3424, 1.00),
        _lr("csDas - cs8o qsa616", 108, 3604, 896, 3695, 0.76),
        _lr("www.peoplespay.lk", 352, 4266, 816, 4338, 1.00),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "peoples_bank"
    assert r.payer.name == "SGN JAYARATHNA"
    assert r.payer.account == "148200*******78"
    assert r.payee.name == "Lak Alart"
    assert r.payee.account == "1001096962"
    assert r.amount == 1000.0
    assert r.fee == 25.0
    assert r.total_debit == 1025.0
    assert r.datetime == "2026-12-24T11:39:29"
    assert r.trace_no == "2026122400110460"
    assert r.fields["Amount (LKR)"] == "1,000.00"
    assert r.fields["Fee Amount (LKR)"] == "25.00"
    assert r.fields["Total debit amount (LKR)"] == "1,025.00"
    assert r.fields["Date & Time"] == "2026-12-24 11:39:29"
    assert r.fields["Trace No"] == "2026122400110460"
    assert "Remarks" not in r.fields


def test_boc_mobile_txn_details_top_half_without_bank_or_fees():
    """上半截 BOC 手机 Transaction Details（底部 Bank of Ceylon / Fees & Charges 被滑出屏幕）
    仍应识别为 boc 并完整提取顶部金额、收付款账号/银行/姓名。"""
    lines = [
        _lr("Transaction Details", 471, 424, 760, 451, 0.99),
        _lr("LKR 2,000.00", 477, 586, 748, 627, 0.93),
        _lr("Receiver's Account No 000911004008", 365, 708, 837, 731, 0.93),
        _lr("Receiver's Bank", 359, 823, 555, 849, 0.97),
        _lr("Sampath Bank", 660, 824, 845, 851, 1.00),
        _lr("Receiver's Name", 352, 943, 561, 969, 0.97),
        _lr("lak cash", 742, 941, 848, 968, 0.97),
        _lr("Sender's Account No", 344, 1068, 609, 1095, 0.96),
        _lr("*****3091", 736, 1058, 855, 1096, 0.99),
        _lr("Sender's Name", 339, 1199, 537, 1225, 0.96),
        _lr("MRS A PK LAKMALI", 581, 1197, 856, 1224, 0.91),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "boc"
    assert r.amount == 2000.0
    assert r.fields["Transfer Amount"] == "LKR 2,000.00"
    assert r.fields["Receiver's Account No"] == "000911004008"
    assert r.fields["Receiver's Bank"] == "Sampath Bank"
    assert r.fields["Receiver's Name"] == "lak cash"
    assert r.fields["Sender's Account No"] == "*****3091"
    assert r.fields["Sender's Name"] == "MRS A PK LAKMALI"
    assert r.payee.account == "000911004008"
    assert r.payee.bank == "Sampath Bank"
    assert r.payee.name == "lak cash"
    assert r.payer.account == "*****3091"
    assert r.payer.bank == "Bank of Ceylon"


def test_initiate_repayment_app_pages_rejected():
    """新版还款 App「Initiate repayment」英/僧伽罗语界面不是银行凭证，应返回 success=false。"""
    en_lines = [
        _lr("Initiate repayment", 300, 80, 650, 120, 0.99),
        _lr("Total due", 120, 180, 300, 210, 0.99),
        _lr("LKR 3,000.00", 120, 230, 480, 290, 0.99),
        _lr("Due 30-12-2026", 120, 310, 320, 340, 0.99),
        _lr("Enter this code in the bank transfer Remarks / Reference /", 100, 500, 900, 530, 0.98),
        _lr("Repayment screenshot", 300, 700, 700, 740, 0.99),
        _lr("Tap to choose a photo.", 350, 760, 650, 790, 0.99),
        _lr("Submit for review", 350, 1100, 650, 1140, 0.99),
    ]
    r_en = extract(en_lines)
    assert r_en.doc_type == "unknown"
    assert r_en.success is False
    assert any("不是银行交易凭证" in w for w in r_en.warnings)

    si_lines = [
        _lr("LKR 3,000.00", 120, 230, 480, 290, 0.99),
        _lr("S 84 A J X", 120, 420, 340, 460, 0.99),
        _lr("Remarks / Reference / Description / Receiver", 200, 500, 880, 540, 0.98),
        _lr("31-12-2026", 300, 310, 480, 340, 0.98),
    ]
    r_si = extract(si_lines)
    assert r_si.doc_type == "unknown"
    assert r_si.success is False
    assert any("不是银行交易凭证" in w for w in r_si.warnings)


def test_fintrex_fund_transfer_receipt_extracts_all_fields():
    """Fintrex Finance 电子转账回执应识别为 fintrex 并完整提取金额、手续费、参考号与收付款方字段。"""
    lines = [
        _lr("FINTREX", 170, 753, 415, 803, 1.00),
        _lr("finance", 274, 803, 421, 847, 0.99),
        _lr("FUND TRANSFER", 839, 695, 1168, 731, 1.00),
        _lr("Receipt #9551", 874, 783, 1165, 831, 1.00),
        _lr("Amount", 29, 956, 176, 1000, 1.00),
        _lr("LKR 5,500.00", 923, 953, 1171, 1000, 1.00),
        _lr("Transaction Date & Time", 32, 1050, 459, 1089, 1.00),
        _lr("27-12-2026 18:04", 860, 1050, 1168, 1089, 1.00),
        _lr("Charges & Fee", 35, 1145, 291, 1183, 1.00),
        _lr("LKR 25.00", 978, 1142, 1171, 1189, 1.00),
        _lr("Remarks", 26, 1233, 193, 1281, 1.00),
        _lr("ruwan", 1055, 1233, 1172, 1281, 1.00),
        _lr("Transaction Status", 32, 1331, 355, 1370, 1.00),
        _lr("SUCCESS", 975, 1325, 1168, 1372, 1.00),
        _lr("Beneficiary A/C Number", 32, 1461, 444, 1500, 1.00),
        _lr("1001096962", 952, 1461, 1168, 1500, 1.00),
        _lr("Beneficiary Name", 32, 1553, 338, 1592, 1.00),
        _lr("lak artha service", 877, 1550, 1162, 1589, 0.98),
        _lr("Beneficiary Bank", 32, 1647, 326, 1686, 1.00),
        _lr("Commercial Bank Of Ceylon PLC", 594, 1647, 1162, 1684, 1.00),
        _lr("Sender A/C Number", 32, 1772, 375, 1811, 1.00),
        _lr("**20", 1085, 1775, 1168, 1817, 1.00),
        _lr("Sender's Name", 32, 1870, 297, 1909, 1.00),
        _lr("ruwan", 1056, 1872, 1171, 1911, 1.00),
        _lr("Sender's Bank", 32, 1964, 283, 2003, 1.00),
        _lr("Fintrex", 1040, 1955, 1175, 2009, 1.00),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "fintrex"
    assert r.status == "success"
    assert r.amount == 5500.0
    assert r.fee == 25.0
    assert r.total_debit == 5525.0
    assert r.datetime == "2026-12-27T18:04:00"
    assert r.payer.name == "ruwan"
    assert r.payer.account == "**20"
    assert r.payer.bank == "Fintrex"
    assert r.payee.name == "Lak Artha (Pvt) Ltd"
    assert r.payee.account == "1001096962"
    assert r.payee.bank == "Commercial Bank Of Ceylon PLC"
    assert r.references.bank_reference_number == "9551"
    assert r.references.remarks == "ruwan"
    assert r.fields["Amount"] == "LKR 5,500.00"
    assert r.fields["Charges & Fee"] == "LKR 25.00"
    assert r.fields["Transaction Status"] == "SUCCESS"
    assert r.fields["Beneficiary A/C Number"] == "1001096962"
    assert r.fields["Payment Reference"] == "9551"


def test_peoples_bank_email_ocr_typos_and_conflicting_amounts():
    """People's Bank 邮件回执暗色翻拍出现标签拆分错字及冲突金额候选时，仍应命中并用加和一致性选出正确金额。"""
    lines = [
        _lr("Thetollowing tnterbank Tanster is successful", 85, 750, 920, 810, 0.86),
        _lr("mstruction", 101, 980, 293, 1022, 0.93),
        _lr("Date", 107, 1033, 184, 1067, 0.74),
        _lr("2026-12-2717:06", 347, 965, 682, 1025, 0.90),
        _lr("enster", 143, 1084, 258, 1126, 0.95),
        _lr("sfe", 193, 1088, 250, 1118, 0.84),
        _lr("Date", 107, 1135, 189, 1169, 0.85),
        _lr("2026-12-2717:06", 351, 1080, 687, 1130, 0.92),
        _lr("Reference", 107, 1190, 287, 1232, 0.94),
        _lr("No", 107, 1241, 168, 1275, 0.79),
        _lr("2612272649888843", 347, 1200, 723, 1256, 0.95),
        _lr("From", 106, 1295, 211, 1344, 0.98),
        _lr("AccountND", 101, 1335, 325, 1380, 0.89),
        _lr("7*787", 355, 1293, 506, 1342, 0.68),
        _lr("ToAccount", 105, 1405, 300, 1445, 0.95),
        _lr("No.", 111, 1458, 168, 1492, 0.75),
        _lr("0008", 363, 1405, 518, 1450, 0.70),
        _lr("Trensfer", 111, 1513, 266, 1560, 0.88),
        _lr("Amount", 105, 1558, 264, 1605, 0.97),
        _lr("LKR71400.00", 376, 1510, 649, 1558, 0.86),
        _lr("LKR11400.00", 363, 1508, 653, 1556, 0.85),
        _lr("Charges", 111, 1624, 270, 1670, 0.98),
        _lr("LKR25.00", 363, 1595, 588, 1650, 0.93),
        _lr("TotalDeblt", 114, 1682, 322, 1726, 0.93),
        _lr("Total Dabn", 102, 1678, 326, 1724, 0.74),
        _lr("Amount", 115, 1738, 270, 1781, 0.99),
        _lr("LKR11425.00", 372, 1688, 661, 1733, 0.94),
        _lr("LKR1425.00", 368, 1686, 661, 1731, 0.93),
        _lr("Exchange", 111, 1802, 307, 1849, 0.96),
        _lr("Rate", 111, 1853, 213, 1900, 0.99),
        _lr("1.0000000", 371, 1800, 608, 1850, 0.92),
        _lr("Beneficiary", 110, 1917, 331, 1964, 0.96),
        _lr("Name", 109, 1968, 236, 2010, 0.98),
        _lr("LAKARTHA", 388, 1920, 630, 1960, 0.99),
        _lr("Pal", 123, 2044, 184, 2074, 0.79),
        _lr("ment", 195, 2037, 292, 2074, 0.98),
        _lr("Mode", 119, 2082, 238, 2129, 0.98),
        _lr(":LANKAPAY-", 380, 2000, 641, 2058, 0.94),
        _lr("ONLINE", 393, 2066, 549, 2108, 0.99),
        _lr("Beneficiary", 118, 2151, 336, 2198, 0.96),
        _lr("BankName", 118, 2200, 310, 2242, 0.96),
        _lr("-Sampath Bank PLC", 380, 2140, 773, 2186, 0.91),
        _lr("Beneficiary", 127, 2274, 340, 2316, 0.94),
        _lr("Branch", 127, 2325, 262, 2372, 0.99),
        _lr("lame", 156, 2384, 246, 2418, 0.96),
        _lr(":Nawam Mawatha", 380, 2320, 720, 2370, 0.93),
        _lr("Remark", 122, 2446, 284, 2492, 0.94),
        _lr("851314709V", 396, 2415, 669, 2472, 0.92),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "peoples_bank"
    assert r.amount == 11400.0
    assert r.fee == 25.0
    assert r.total_debit == 11425.0
    assert r.datetime == "2026-12-27T17:06:00"
    assert r.payee.name == "LAKARTHA"
    assert r.payee.account == "0008"
    assert r.payee.bank == "Sampath Bank PLC"
    assert r.payer.account == "7*787"
    assert r.fields["Reference No."] == "2612272649888843"
    assert r.fields["Beneficiary Bank Name"] == "Sampath Bank PLC"
    assert r.fields["Beneficiary Branch Name"] == "Nawam Mawatha"
    assert r.fields["Remarks"] == "851314709V"
    assert "Amount" not in r.fields
    assert "Bank Name" not in r.fields


def test_bank_sms_alert_unsorted_lines_and_letter_o_in_amount():
    """银行短信通知的 OCR 行按置信度乱序排列、且金额数字 0 被识别成字母 O 时，仍应准确抽取金额与银行。"""
    lines = [
        _lr("LANKAPAY - ONLINE Transfer of", 168, 110, 1703, 192, 0.99),
        _lr("2026-12-27 12:43 Ref", 167, 437, 1172, 525, 0.99),
        _lr("2612272647953561 is successful.", 167, 607, 1701, 682, 0.98),
        _lr("CallCentre 1961", 170, 772, 882, 847, 0.98),
        _lr("LKR 66OO.OO to A/C 1**962 on", 162, 256, 1632, 371, 0.94),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "peoples_bank"
    assert r.amount == 6600.0
    assert r.fields["Amount"] == "LKR 6,600.00"
    assert r.payee.account == "1**962"
    assert r.datetime == "2026-12-27T12:43:00"
    assert r.fields["Payment Reference"] == "2612272647953561"
    assert r.fields["Status"] == "Successful"


def test_combank_cdm_faded_header_daie_top_clipped_time_and_customer_typo():
    """热敏头顶部断针导致 DATE->DAIE、21:24->01:24（同框另有 21.84/2124）、
    SERVICES->BERVICES、MOBILE->MUBILE 时，应恢复紧致单行票头窗并准确还原各字段。"""
    import numpy as np
    from repayment_slip_ocr.main import (
        _add_cdm_explicit_nulls,
        _cdm_header_direct_windows,
    )

    img = np.zeros((2667, 1200, 3), dtype=np.uint8)
    lines = [
        _lr("CID COMMERCIAL BANK", 291, 415, 947, 490, 0.88),
        _lr("KURUN MA CRM1 BR", 433, 611, 750, 659, 0.79),
        _lr("DAIE", 239, 711, 335, 758, 0.80),
        _lr("27/12/26", 222, 745, 415, 804, 0.74),
        _lr("TIME", 473, 722, 557, 775, 0.95),
        _lr("01:24", 475, 762, 571, 802, 0.68),
        _lr("21.84", 475, 762, 572, 803, 0.65),
        _lr("TERMINAL ID", 683, 717, 907, 767, 0.95),
        _lr("RKURUNE1HT", 680, 760, 878, 802, 0.91),
        _lr("TRACE", 231, 810, 342, 871, 0.96),
        _lr("191", 490, 833, 554, 881, 0.98),
        _lr("TRANSACTION", 229, 930, 454, 987, 0.99),
        _lr("CARDLESS DEPOSIT", 542, 945, 857, 992, 0.95),
        _lr("ACCOUNT NUMBER", 229, 1008, 540, 1065, 0.94),
        _lr("1001096962", 525, 1022, 738, 1061, 0.99),
        _lr("CUSTOMER NAME LAK ARTHA BERVICES", 220, 1083, 881, 1134, 0.89),
        _lr("NARRATION LON", 210, 1192, 474, 1231, 0.94),
        _lr("MUBILE NO.", 192, 1290, 396, 1337, 0.87),
        _lr("SOURCE OF FUNDS:UNKNOWN", 184, 1356, 661, 1406, 0.91),
        _lr("DEPOSIT AMOUNT:", 144, 1717, 470, 1756, 0.98),
        _lr("LKR", 545, 1703, 623, 1747, 1.00),
        _lr("1,700.00", 773, 1701, 976, 1751, 0.94),
        _lr("TRANSACTION STATUS : SUCCESSFUL", 196, 1800, 895, 1848, 0.99),
    ]
    wins = _cdm_header_direct_windows(
        img, [ln for ln in lines if ln.text != "27/12/26"]
    )
    assert len(wins) == 3
    # DAIE 命中后单行值窗顶边必须在标签内部下沿附近（> 735），不得回退成包含整行标签的 653..830 双行高窗。
    assert wins[0][1] > 735 and (wins[0][3] - wins[0][1]) < 80

    r = extract(lines)
    assert r.success is True
    assert r.bank == "commercial_bank"
    assert r.datetime == "2026-12-27T21:24:00"
    assert r.fields["DATE"] == "2026-12-27 00:00:00"
    assert r.fields["TIME"] == "21:24"
    assert r.fields["Date & Time"] == "2026-12-27 21:24:00"
    assert r.fields["Transaction Date/Time"] == "2026-12-27 21:24:00"
    assert r.fields["CUSTOMER NAME"] == "LAK ARTHA SERVICES"

    out = dict(r.fields)
    _add_cdm_explicit_nulls(out, r, lines)
    assert "MOBILE NO." in out and out["MOBILE NO."] is None


def test_ipay_transaction_summary_without_footer_and_lolc_payer():
    """底部 iPay 页脚被裁剪时，凭 Transaction Summary 与完整字段集合仍应提取全部字段。"""
    lines = [
        _lr("Transaction Summary", 463, 90, 823, 129, 1.0),
        _lr("Rs.4,000.00", 552, 299, 738, 331, 1.0),
        _lr("Transaction Date", 93, 476, 318, 503, 0.97),
        _lr("2026-12-28 16:00:39", 649, 475, 926, 502, 0.99),
        _lr("Transaction ID", 91, 573, 288, 602, 0.97),
        _lr("2026122810303800001", 649, 573, 962, 600, 1.0),
        _lr("Type", 89, 656, 163, 692, 1.0),
        _lr("Fund Transfer", 649, 658, 838, 687, 1.0),
        _lr("From", 92, 762, 164, 798, 1.0),
        _lr("Ragulan", 648, 734, 763, 767, 1.0),
        _lr("LOLC Finance PLC *******0633", 648, 792, 1066, 823, 0.99),
        _lr("To", 87, 890, 132, 925, 0.99),
        _lr("Sampath Bank PLC", 650, 865, 912, 894, 1.0),
        _lr("000911004008", 648, 923, 849, 951, 1.0),
        _lr("Recipient", 91, 1010, 220, 1042, 1.0),
        _lr("Lak artha pvt ltd", 646, 995, 864, 1028, 1.0),
        _lr("Remarks", 90, 1115, 215, 1148, 1.0),
        _lr("0771241443", 648, 1118, 817, 1147, 1.0),
        _lr("Status", 90, 1221, 181, 1258, 1.0),
        _lr("SUCCESS", 648, 1222, 796, 1255, 1.0),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "ipay"
    assert r.doc_type == "fund_transfer_receipt"
    assert r.amount == 4000.0
    assert r.datetime == "2026-12-28T16:00:39"
    assert r.payer.name == "Ragulan"
    assert r.payer.bank == "LOLC Finance PLC"
    assert r.payer.account == "*******0633"
    assert r.payee.bank == "Sampath Bank PLC"
    assert r.payee.account == "000911004008"
    assert r.payee.name == "Lak Artha (Pvt) Ltd"
    assert r.references.transaction_id == "2026122810303800001"
    assert r.references.remarks == "0771241443"
    assert r.fields["Amount"] == "Rs.4,000.00"
    assert r.fields["Status"] == "SUCCESS"


def test_lb_finance_cim_commercialbank_no_space_not_misclassified():
    """LB Finance 回执中 To Bank 被 OCR 粘连为 CommercialBank 时，不得抢判为 commercial_bank。"""
    lines = [
        _lr("FUND TRANSFER", 54, 62, 348, 92, 1.0),
        _lr("ACKNOWLEDGEMENT", 57, 112, 429, 136, 1.0),
        _lr("From", 91, 545, 181, 588, 1.0),
        _lr(": A P D S SANDARUWAN Pathirana", 504, 549, 1064, 584, 0.99),
        _lr("From Bank", 96, 591, 268, 623, 1.0),
        _lr(": LB Finance PLC", 505, 591, 777, 622, 0.98),
        _lr("From Account", 95, 629, 314, 664, 0.97),
        _lr(": XXXX XXXX 5189", 504, 632, 805, 662, 0.99),
        _lr("To Bank", 95, 671, 229, 703, 1.0),
        _lr("CommercialBank", 505, 673, 800, 703, 0.99),
        _lr("To Account", 95, 708, 277, 746, 1.0),
        _lr(": 1001096962", 504, 710, 721, 746, 1.0),
        _lr("Beneficiary Name", 93, 747, 368, 788, 1.0),
        _lr(": Lak Artha (Pvt) Ltd", 504, 749, 816, 784, 0.98),
        _lr("Amount", 95, 792, 220, 823, 1.0),
        _lr(": 11,600.00 LKR", 500, 790, 757, 825, 0.98),
        _lr("Remarks", 96, 831, 236, 862, 1.0),
        _lr(": AV4JNK", 504, 831, 661, 862, 1.0),
        _lr("Transaction Date & Time : 28/12/2026 03.16 PM", 93, 868, 859, 903, 1.0),
        _lr("Reference No.", 93, 905, 317, 946, 1.0),
        _lr(": 0060798941", 504, 907, 718, 942, 1.0),
        _lr("Status", 94, 943, 199, 987, 1.0),
        _lr(": Successful", 504, 947, 698, 983, 0.97),
        _lr("Cash In Mobile by LB FINANCE", 329, 1657, 859, 1691, 0.92),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "lb_finance"
    assert r.amount == 11600.0
    assert r.payee.account == "1001096962"
    assert r.fields["To Account"] == "1001096962"
    assert r.fields["From Bank"] == "LB Finance PLC"
    assert r.fields["From Account"] == "XXXX XXXX 5189"
    assert r.fields["Reference No."] == "0060798941"


def test_combank_cdm_dim_typos_and_zero_qty_crop_noise():
    """暗光/拇指遮挡下 CDM 出现 GARDLESSDEPOGIT / AQQOUNT / SERVIGES / SOURQE / SUGGFSSFL 及 '000' 噪点时，
    仍应识别为 CDM 并完整还原账号、户名、单笔存款总额、来源、状态且不把 SOURCE OF FUNDS 当 Remarks。"""
    lines = [
        _lr("RPELIYAIHT", 576, 221, 759, 230, 0.98),
        _lr("TRACE", 182, 316, 274, 363, 0.84),
        _lr("7255", 387, 311, 459, 340, 0.85),
        _lr("GARDLESSDEPOGIT", 449, 403, 743, 414, 0.78),
        _lr("AQQOUNT NUMBER1001096962", 178, 484, 632, 499, 0.80),
        _lr("QUTOMER NAME I LAK ARTHA SERVIGES", 176, 551, 783, 557, 0.85),
        _lr("NARRATION", 173, 652, 331, 686, 0.99),
        _lr("MOBILE NO", 172, 722, 328, 758, 0.93),
        _lr("SOURQE OF FUNDS UNKNOWN", 174, 790, 571, 823, 0.84),
        _lr("NOTES", 167, 895, 264, 937, 0.91),
        _lr("VALUE", 317, 893, 412, 938, 0.99),
        _lr("AMOUNT", 726, 888, 852, 943, 0.96),
        _lr("1", 215, 966, 245, 1020, 0.95),
        _lr("LKR1.000.00", 314, 963, 536, 1015, 0.88),
        _lr("1,000.00", 690, 966, 856, 1024, 0.95),
        _lr("000", 571, 957, 913, 1001, 0.41),
        _lr("00", 571, 957, 913, 1001, 0.28),
        _lr("OS AMOUNT", 221, 1038, 427, 1084, 0.82),
        _lr("LKR", 488, 1047, 557, 1092, 0.92),
        _lr("1.00000", 692, 1043, 857, 1104, 0.87),
        _lr("RANSACTION STATUE SUGGFSSFL", 240, 1109, 788, 1176, 0.81),
        _lr("THANK YOU FOR BANKING WITH US", 235, 1186, 778, 1254, 0.87),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "commercial_bank"
    assert r.doc_type == "cash_deposit_slip"
    assert r.amount == 1000.0
    assert r.fields["DEPOSIT AMOUNT"] == "1,000.00"
    assert r.fields["ACCOUNT NUMBER"] == "1001096962"
    assert r.fields["CUSTOMER NAME"] == "LAK ARTHA SERVICES"
    assert r.fields["TERMINAL ID"] == "RPELIYA1HT"
    assert r.fields["SOURCE OF FUNDS"] == "UNKNOWN"
    assert r.fields["TRANSACTION STATUS"] == "SUCCESSFUL"
    assert "Remarks" not in r.fields


def test_combank_sinhala_digital_receipt_with_symf_ref():
    """ComBank Digital 僧伽罗语转账回执无英文标签时，应提取金额、收付款账号、户名、时间、参考号与备注。"""
    lines = [
        _lr("LKR3,000.00", 306, 722, 563, 748, 0.97),
        _lr("Lak Artha Servces", 282, 1065, 592, 1091, 1.0),
        _lr("1001096962", 366, 1129, 510, 1153, 1.0),
        _lr("G 28, 2026 12:15 8.0.", 295, 1173, 574, 1195, 0.93),
        _lr("Gsyo s0:", 147, 1312, 274, 1337, 0.56),
        _lr("102000156407", 547, 1300, 726, 1326, 1.0),
        _lr("SYMF202612281215046082963", 145, 1373, 731, 1393, 0.98),
        _lr("Oed ssgD:", 146, 1438, 296, 1469, 0.61),
        _lr("Rathna", 644, 1429, 735, 1460, 1.0),
        _lr("C@saed ecsgo:", 141, 1498, 369, 1531, 0.56),
        _lr("Lakcash", 631, 1498, 735, 1522, 1.0),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "commercial_bank"
    assert r.status == "success"
    assert r.amount == 3000.0
    assert r.datetime == "2026-12-28T12:15:00"
    assert r.payer.account == "102000156407"
    assert r.payee.account == "1001096962"
    assert r.payee.name == "Lak Artha (Pvt) Ltd"
    assert r.references.bank_reference_number == "SYMF202612281215046082963"
    assert r.fields["Payment Reference"] == "SYMF202612281215046082963"
    assert r.fields["Transaction Reference"] == "SYMF202612281215046082963"
    assert r.references.my_ref == "Rathna"
    assert r.references.receiver_ref == "Lakcash"
    assert r.references.remarks == "Lakcash"
    assert r.fields["Amount"] == "LKR 3,000.00"
    assert r.fields["Remarks"] == "Lakcash"


def test_seylan_fund_transfer_sideways_and_cropped_header():
    """Seylan PDF 转账回执被裁掉顶部标题且顺时针横拍时，应检测到旋转并准确提取全部字段。"""
    import cv2
    from repayment_slip_ocr.main import _sideways_seylan_fund_transfer_rotation

    tall_lines = [
        _lr("Transaction Reference", 1465, 311, 1550, 905, 0.99),
        _lr("Transaction Type", 1368, 319, 1458, 772, 0.99),
        _lr("Transaction Date/Time", 1276, 314, 1361, 902, 0.99),
        _lr("Beneficiary Reference", 1002, 311, 1081, 883, 0.99),
        _lr("Transaction Purpose", 902, 317, 984, 851, 0.99),
        _lr("Source Account", 732, 309, 812, 726, 0.99),
        _lr("Destination Account Details", 285, 309, 353, 1011, 0.99),
    ]
    assert _sideways_seylan_fund_transfer_rotation(tall_lines, 1650) == cv2.ROTATE_90_COUNTERCLOCKWISE

    upright_cropped = [
        _lr("Transaction Reference", 300, 100, 750, 145, 0.99),
        _lr("FT0010830719", 950, 100, 1280, 145, 0.99),
        _lr("Transaction Type", 300, 180, 680, 225, 0.99),
        _lr("INTERNAL", 950, 180, 1180, 225, 0.99),
        _lr("Transaction Date/Time", 300, 260, 760, 305, 0.99),
        _lr("2026/12/29 16:55:35", 950, 260, 1380, 305, 0.99),
        _lr("Amount", 300, 340, 480, 385, 0.99),
        _lr("LKR 13,800.00", 950, 340, 1280, 385, 0.99),
        _lr("Status", 300, 420, 450, 465, 0.99),
        _lr("Completed", 950, 420, 1180, 465, 0.99),
        _lr("Beneficiary Reference", 300, 500, 750, 545, 0.99),
        _lr("online loan", 950, 500, 1200, 545, 0.99),
        _lr("Transaction Purpose", 300, 580, 730, 625, 0.99),
        _lr("Rent or Lease payment", 950, 580, 1420, 625, 0.99),
        _lr("Source Account", 300, 720, 650, 765, 0.99),
        _lr("Account No", 300, 840, 560, 885, 0.99),
        _lr("065013893692001", 950, 840, 1350, 885, 0.99),
        _lr("Account Type", 300, 920, 600, 965, 0.99),
        _lr("Current Account", 950, 920, 1320, 965, 0.99),
        _lr("Destination Account Details", 300, 1080, 860, 1125, 0.99),
        _lr("Account No", 300, 1220, 560, 1265, 0.99),
        _lr("175013968708001", 950, 1220, 1350, 1265, 0.99),
    ]
    r = extract(upright_cropped)
    assert r.success is True
    assert r.bank == "seylan_bank"
    assert r.amount == 13800.0
    assert r.datetime == "2026-12-29T16:55:35"
    assert r.payer.account == "065013893692001"
    assert r.payee.account == "175013968708001"
    assert r.payee.bank == "Seylan Bank"
    assert r.fields["Transaction Reference"] == "FT0010830719"
    assert r.fields["Beneficiary Reference"] == "online loan"


def test_dfcc_glued_txnref_date_and_sinhala_receiver_ref():
    """DFCC 回执：粘连的 TxnRef、Dec29.20260258PM 与僧伽罗语 Receiver Ref 均应正确提取。"""
    lines = [
        _lr("Fund Transfer Receipt", 248, 135, 955, 202, 0.97),
        _lr("LKR 1,000.00", 345, 332, 855, 411, 0.98),
        _lr("Dec29.20260258PM", 378, 534, 828, 577, 0.95),
        _lr("From", 540, 804, 666, 867, 1.0),
        _lr("Hewana Hendige Ruwini", 252, 910, 950, 968, 0.99),
        _lr("Tharangani Fernando", 300, 986, 905, 1040, 0.99),
        _lr("*****0582", 514, 1078, 758, 1140, 0.91),
        _lr("To", 575, 1237, 630, 1283, 0.98),
        _lr("Lasp Ltd", 475, 1334, 730, 1395, 0.99),
        _lr("1001096962", 460, 1439, 742, 1490, 0.99),
        _lr("COMMERCIAL BANK", 372, 1533, 828, 1577, 0.91),
        _lr("TxnRef:SYMF202612291458185492172", 152, 1807, 1050, 1850, 0.98),
        _lr("x:lakartha", 282, 1891, 920, 1945, 0.89),
        _lr("DFCC BANK", 434, 2222, 808, 2295, 0.93),
        _lr("This is an auto generated receipt", 263, 2346, 943, 2399, 0.96),
    ]
    r = extract(lines)
    assert r.bank == "dfcc"
    assert r.amount == 1000.0
    assert r.datetime == "2026-12-29T14:58:00"
    assert r.fields["Date & Time"] == "2026-12-29 14:58:00"
    assert r.fields["Txn Ref"] == "SYMF202612291458185492172"
    assert r.fields["Transaction Reference"] == "SYMF202612291458185492172"
    assert r.fields["Receiver Ref"] == "lakartha"


def test_boc_flex_low_res_ocr_typos_and_two_column_sections():
    """BOC Flex 低分辨率截图出现标签拼写损坏及双变体日期/银行名冲突时，应正确归类与纠错。"""
    lines = [
        _lr("BOC", 69, 304, 178, 361, 0.98),
        _lr("Flex Online Banking", 76, 368, 873, 445, 0.94),
        _lr("Fund Transfer", 495, 555, 705, 588, 0.98),
        _lr("Transaction Details", 67, 630, 278, 657, 0.91),
        _lr("Trarsactian Arourt", 73, 722, 294, 750, 0.85),
        _lr(":LKR1,000.00", 491, 718, 671, 752, 0.93),
        _lr("Trarsaction Date &Time", 73, 765, 341, 793, 0.90),
        _lr("29-12-20260611AM", 493, 765, 754, 793, 0.89),
        _lr(":29-12-202506:11AM", 493, 765, 754, 793, 0.86),
        _lr("TrarsactionID", 70, 804, 235, 842, 0.94),
        _lr(": FX14299093900000", 490, 805, 742, 840, 0.98),
        _lr("Charges & Fee", 71, 852, 241, 885, 0.93),
        _lr("LKR25.00", 491, 852, 639, 885, 0.96),
        _lr("Remarks", 69, 897, 176, 931, 0.91),
        _lr(":rilartidesha", 489, 897, 675, 931, 0.79),
        _lr("Transaction Statun", 73, 944, 276, 972, 0.86),
        _lr(":SUCCESS", 491, 941, 639, 974, 0.97),
        _lr("Sender AC Detalls", 69, 1041, 276, 1068, 0.89),
        _lr("Account Number", 68, 1127, 259, 1165, 0.95),
        _lr("6926", 491, 1123, 597, 1163, 0.95),
        _lr("Sender's Name", 69, 1175, 245, 1208, 0.96),
        _lr(":MRSTNSNDESILVA", 493, 1177, 782, 1204, 0.98),
        _lr("Sender's Bank", 73, 1222, 233, 1249, 0.91),
        _lr(": Bant d Cryo", 495, 1222, 683, 1249, 0.87),
        _lr("Bank of Ceylon", 493, 1220, 683, 1248, 0.83),
        _lr("BensfclaryAVC Datals", 69, 1318, 318, 1346, 0.86),
        _lr("Account No", 69, 1407, 203, 1440, 0.93),
        _lr("100106962", 493, 1409, 655, 1436, 0.96),
        _lr("BenefciaryName", 69, 1450, 268, 1484, 0.96),
        _lr("lak artha services", 493, 1450, 711, 1484, 0.89),
        _lr("BengficiaryBank", 71, 1497, 261, 1531, 0.91),
        _lr(":Commercial Bark", 495, 1497, 711, 1525, 0.92),
    ]
    r = extract(lines)
    assert r.bank == "boc"
    assert r.amount == 1000.0
    assert r.fee == 25.0
    assert r.datetime == "2026-12-29T06:11:00"
    assert r.payer.account == "6926"
    assert r.payer.bank == "Bank of Ceylon"
    assert r.payee.account == "100106962"
    assert r.payee.bank == "Commercial Bank"
    assert r.fields["Transaction Amount"] == "LKR 1,000.00"
    assert r.fields["Transaction Date & Time"] == "2026-12-29 06:11:00"
    assert r.fields["Transaction ID"] == "FX14299093900000"
    assert r.fields["Transaction Status"] == "SUCCESS"
    assert r.fields["Sender's Bank"] == "Bank of Ceylon"
    assert r.fields["Beneficiary Bank"] == "Commercial Bank"


def test_sampath_tilted_atm_trx_ids_and_thumb_covered_total_with_tilted_denom_table():
    """Sampath 倾斜小票上 ATM ID / TRX ID 错位且 TOTAL 被手指遮挡时，按斜率对齐编号与面额表汇总金额。"""
    from app.ocr_engine import OcrLine

    lines = [
        OcrLine("Sampath Bank PLC", 0.99, [[369, 166], [775, 89], [789, 160], [382, 237]]),
        OcrLine("DATE", 0.99, [[98, 268], [221, 274], [219, 321], [96, 315]]),
        OcrLine("28-12-2026", 0.99, [[286, 275], [554, 287], [552, 332], [284, 319]]),
        OcrLine("TIME", 0.99, [[101, 316], [223, 316], [223, 362], [101, 362]]),
        OcrLine("9:44 PM", 0.99, [[370, 317], [565, 327], [563, 374], [368, 364]]),
        OcrLine("ATM ID :", 0.96, [[638, 281], [837, 236], [849, 292], [650, 337]]),
        OcrLine("A0011721", 0.98, [[911, 208], [1131, 154], [1144, 210], [925, 264]]),
        OcrLine("TRXID", 0.94, [[645, 330], [802, 297], [814, 354], [657, 387]]),
        OcrLine("133778", 0.99, [[971, 248], [1145, 205], [1159, 261], [985, 304]]),
        OcrLine("TRANSACTION", 0.99, [[111, 411], [413, 416], [412, 462], [110, 457]]),
        OcrLine("CARDLESS CASH DEPOSIT", 0.98, [[575, 417], [1133, 318], [1147, 394], [589, 493]]),
        OcrLine("CUSTOMER NAME", 0.99, [[115, 517], [466, 525], [465, 571], [114, 564]]),
        OcrLine("ACCOUNT NUMBER :", 0.99, [[115, 575], [547, 580], [547, 625], [115, 620]]),
        OcrLine("000911004008", 0.99, [[577, 580], [896, 536], [903, 589], [584, 633]]),
        OcrLine("DENOM", 0.99, [[117, 631], [262, 631], [262, 680], [117, 680]]),
        OcrLine("QTY", 0.99, [[535, 630], [624, 623], [628, 677], [539, 683]]),
        OcrLine("AMOUNT", 0.99, [[975, 567], [1148, 538], [1156, 584], [983, 613]]),
        OcrLine("0100", 0.99, [[117, 680], [240, 680], [240, 735], [117, 735]]),
        OcrLine("0005", 0.99, [[535, 680], [646, 672], [650, 724], [539, 732]]),
        OcrLine("500", 0.99, [[1057, 600], [1154, 584], [1162, 636], [1065, 651]]),
        OcrLine("0500", 0.99, [[121, 738], [240, 738], [240, 787], [121, 787]]),
        OcrLine("0001", 0.99, [[539, 730], [643, 721], [648, 772], [544, 781]]),
        OcrLine("500", 0.99, [[1061, 648], [1159, 636], [1165, 687], [1067, 699]]),
        OcrLine("1000", 0.99, [[128, 789], [243, 789], [243, 840], [128, 840]]),
        OcrLine("0004", 0.99, [[539, 781], [648, 771], [652, 822], [544, 832]]),
        OcrLine("4000", 0.99, [[1032, 702], [1163, 684], [1170, 740], [1040, 758]]),
        OcrLine("LKR5.000.00", 0.98, [[400, 1134], [690, 1110], [694, 1159], [404, 1183]]),
        OcrLine("SUCCESS", 0.99, [[396, 1184], [571, 1170], [575, 1219], [400, 1233]]),
        OcrLine("A001172120261228214405-03", 0.99, [[389, 1234], [1043, 1183], [1047, 1236], [393, 1288]]),
    ]
    r = extract(lines)
    assert r.bank == "sampath_bank"
    assert r.fields["ATM ID"] == "A0011721"
    assert r.fields["TRX ID"] == "133778"
    assert r.amount == 5000.0
    assert r.fields["TOTAL"] == "5,000.00"
    assert r.fields["STATUS"] == "SUCCESS"
    assert r.fields["REFNO"] == "A001172120261228214405-03"


def test_combank_cdm_dim_union_pl_recovers_amount_notes_account_date_and_blank_narration():
    """暗光手持 ComBank CDM（UNION PL-CRM3）：
    1) 5.70000 丢第二小数点（或线上噪点 70,050.00）且首行张数 2 漏检时，应反推 NOTES=2 | 1 | 1 并还原 DEPOSIT AMOUNT=5,700.00；
    2) 1001056962 / 10010569620（9->5 模糊 + 末尾粘 0）结合户名 LAK ARTHA 还原为 1001096962；
    3) CUSTONER/CUSTUNER NAME LAK ARTHA SEAVICES 剥离错字标签前缀并归一化为 LAK ARTHA SERVICES；
    4) 独立高置信 NARRATION 标签行被直读臆造低置信乱码（CSAPNAAO / EASEPAMA）时应剔除并保留 NARRATION=null；
    5) SCURCE OF FUNDS UNKNO / MCBILE NO 应识别为 SOURCE OF FUNDS=UNKNOWN 与 MOBILE NO.=null；
    6) DATE 年份误读为 2020 时 _cdm_missing_header_fields 应返回 True 触发票头复检以恢复 2026。"""
    from types import SimpleNamespace
    from repayment_slip_ocr.main import (
        _add_cdm_explicit_nulls,
        _cdm_missing_header_fields,
    )

    stale_hdr = SimpleNamespace(
        doc_type="cash_deposit_slip",
        fields={
            "DATE": "2020-12-29 00:00:00",
            "TIME": "21:18",
            "TERMINAL ID": "RUNICN3HT",
            "BRANCH": "UNION PL-CRM3 BR",
            "TRANSACTION": "CARDLESS DEPOSIT",
        },
    )
    assert _cdm_missing_header_fields(stale_hdr) is True

    lines = [
        _lr("COMMERCIAL BANK", 285, 377, 881, 482, 0.93),
        _lr("UNION PL-CRM3 BR", 421, 577, 702, 637, 0.78),
        _lr("DATE", 236, 667, 326, 707, 0.99),
        _lr("29/12/20", 235, 700, 387, 748, 0.98),
        _lr("29/12/26", 222, 696, 400, 752, 0.86),
        _lr("TIME", 454, 679, 535, 726, 0.99),
        _lr("2118", 452, 715, 548, 761, 0.99),
        _lr("TERMINAL ID", 643, 691, 836, 736, 0.81),
        _lr("RUNICNF3HT", 625, 721, 848, 769, 0.84),
        _lr("TRACE", 236, 768, 332, 817, 0.98),
        _lr("8265", 448, 779, 530, 830, 0.99),
        _lr("TRANSACTION", 235, 875, 435, 925, 0.99),
        _lr("CARDLESS DEFOSIT", 517, 889, 790, 936, 0.80),
        _lr("ACCOUNT NUMBER", 232, 947, 500, 998, 0.88),
        _lr("10010569620", 508, 947, 927, 1006, 0.62),
        _lr("1001056962", 508, 947, 710, 1006, 0.87),
        _lr("CUSTUNER NAME LAK ARTHA SEAVICES", 230, 1016, 808, 1067, 0.90),
        _lr("NARRATION", 221, 1116, 397, 1161, 0.98),
        _lr("NARRATIONCSAPNAAO", 178, 1120, 927, 1178, 0.58),
        _lr("MCBILE NO", 223, 1223, 393, 1260, 0.87),
        _lr("SCURCE OF FUNDS UNKNO", 218, 1289, 627, 1329, 0.90),
        _lr("NOTES", 213, 1396, 318, 1437, 0.99),
        _lr("VALUE", 371, 1389, 470, 1429, 0.97),
        _lr("AMOUNT", 755, 1390, 868, 1444, 0.95),
        _lr("LKR10000", 364, 1458, 591, 1496, 0.97),
        _lr("200.00", 753, 1457, 868, 1511, 0.94),
        _lr("LKR500.00", 370, 1492, 590, 1530, 0.85),
        _lr("50000", 753, 1490, 866, 1545, 0.87),
        _lr("LKR5.00000", 370, 1525, 587, 1565, 0.95),
        _lr("5.000.00", 720, 1524, 866, 1580, 0.87),
        _lr("DEPOSIT AMOUNT", 209, 1605, 464, 1643, 0.92),
        _lr("5.70000", 716, 1590, 862, 1649, 0.93),
        _lr("IRANSACLIOH STATUS", 270, 1673, 582, 1704, 0.83),
        _lr("SUCCESSFO", 630, 1657, 791, 1702, 0.88),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "commercial_bank"
    assert r.amount == 5700.0
    assert r.total_debit == 5700.0
    assert r.datetime == "2026-12-29T21:18:00"
    assert r.fields["DATE"] == "2026-12-29 00:00:00"
    assert r.fields["TIME"] == "21:18"
    assert r.fields["Date & Time"] == "2026-12-29 21:18:00"
    assert r.fields["Transaction Date/Time"] == "2026-12-29 21:18:00"
    assert r.fields["ACCOUNT NUMBER"] == "1001096962"
    assert r.fields["CUSTOMER NAME"] == "LAK ARTHA SERVICES"
    assert r.fields["NOTES"] == "2 | 1 | 1"
    assert r.fields["VALUE"] == "LKR 100.00 | LKR 500.00 | LKR 5,000.00"
    assert r.fields["AMOUNT"] == "200.00 | 500.00 | 5,000.00"
    assert r.fields["DEPOSIT AMOUNT"] == "5,700.00"
    assert r.fields["SOURCE OF FUNDS"] == "UNKNOWN"
    assert r.fields["TRANSACTION STATUS"] == "SUCCESSFUL"
    assert "NARRATION" not in r.fields
    assert "Remarks" not in r.fields

    out = dict(r.fields)
    _add_cdm_explicit_nulls(out, r, lines)
    assert "NARRATION" in out and out["NARRATION"] is None
    assert "MOBILE NO." in out and out["MOBILE NO."] is None


def test_boc_flex_low_res_pn_time_and_garbled_labels():
    """BOC Flex 低分辨率截图：PN 误读与 Trarsaction Anount/TrareecSonArmourt 等标签损坏应完整提取。"""
    lines_a = [
        _lr("Flex Online Banking", 200, 310, 720, 350, 0.99),
        _lr("Trarsaction Anount", 80, 645, 290, 675, 0.96),
        _lr(":LKR500.00", 500, 645, 640, 675, 0.99),
        _lr("TrarrsacticnDute&Time", 80, 690, 320, 720, 0.72),
        _lr("30-12-202603:24PN", 500, 690, 730, 720, 0.83),
        _lr("Transaction i0", 80, 735, 240, 765, 0.80),
        _lr("FX14368259700000", 500, 735, 730, 765, 0.95),
        _lr("Charges & Fee", 80, 780, 230, 810, 0.91),
        _lr(":LKR25.00", 500, 780, 620, 810, 0.96),
        _lr("Remarks", 80, 825, 170, 855, 0.84),
        _lr(":madusharka", 500, 825, 650, 855, 0.88),
        _lr("TransactionStarus", 80, 870, 260, 900, 0.86),
        _lr(":SUCCESS", 500, 870, 620, 900, 0.96),
        _lr("Sender A/C Details", 80, 965, 260, 995, 0.85),
        _lr("Account Namber", 80, 1055, 240, 1085, 0.74),
        _lr("0786", 500, 1055, 580, 1085, 0.84),
        _lr("Sender'sName", 80, 1100, 230, 1130, 0.96),
        _lr(":MRRDPMADUSANKA", 500, 1100, 760, 1130, 0.90),
        _lr("Sender'sBank", 80, 1145, 220, 1175, 0.93),
        _lr(":Bank ef Ceylon", 500, 1145, 670, 1175, 0.91),
        _lr("BanefciaryAC Detalsl", 80, 1245, 300, 1275, 0.85),
        _lr("AccountNo", 80, 1335, 200, 1365, 0.80),
        _lr("1001006962", 500, 1335, 650, 1365, 0.90),
        _lr("BenefgaryName", 80, 1380, 240, 1410, 0.87),
        _lr("k artha send", 500, 1380, 680, 1410, 0.74),
        _lr("Beneficary Bark", 80, 1425, 240, 1455, 0.85),
        _lr(":Commercial Bark", 500, 1425, 700, 1455, 0.88),
    ]
    ra = extract(lines_a)
    assert ra.bank == "boc"
    assert ra.amount == 500.0
    assert ra.fee == 25.0
    assert ra.datetime == "2026-12-30T15:24:00"
    assert ra.fields["Transaction ID"] == "FX14368259700000"
    assert ra.fields["Transaction Status"] == "SUCCESS"
    assert ra.fields["Account Number"] == "0786"
    assert ra.fields["Sender's Bank"] == "Bank of Ceylon"
    assert ra.fields["Beneficiary Bank"] == "Commercial Bank"
    assert ra.fields["Beneficiary Name"] == "k artha send"

    lines_b = [
        _lr("Flex Online Banking", 200, 205, 720, 245, 0.98),
        _lr("TrareecSonArmourt", 80, 525, 300, 555, 0.78),
        _lr("LKR1,000.00", 500, 525, 660, 555, 0.96),
        _lr("Trarsaction Date & Tine", 80, 565, 330, 595, 0.94),
        _lr(": 30-12-20260128PM", 500, 565, 730, 595, 0.90),
        _lr("TrarsactionID", 80, 610, 250, 640, 0.98),
        _lr(":FX14362332600000", 500, 610, 730, 640, 0.96),
        _lr("Charges &Fee", 80, 650, 250, 680, 0.86),
        _lr("LKR25.00", 500, 650, 630, 680, 0.97),
        _lr("Reraks", 80, 695, 200, 725, 0.84),
        _lr("1000", 500, 695, 570, 725, 0.99),
        _lr("TrarsactionStatus", 80, 740, 280, 770, 0.96),
        _lr(":SUCCESS", 500, 740, 630, 770, 0.92),
        _lr("SanderAC Detals", 80, 835, 280, 865, 0.81),
        _lr("Account Nanbor", 80, 920, 260, 950, 0.92),
        _lr("0652", 500, 920, 580, 950, 0.91),
        _lr("Sorxt nore", 80, 965, 250, 995, 0.65),
        _lr(":MRASSFARVN", 500, 965, 710, 995, 0.95),
        _lr("Sander'sBank", 80, 1005, 240, 1035, 0.93),
        _lr(": Dask of Coy/cn", 500, 1005, 670, 1035, 0.89),
        _lr("Banefciary AC Detalls", 80, 1100, 310, 1130, 0.73),
        _lr("Account Na", 80, 1185, 220, 1215, 0.98),
        _lr("1001050902", 500, 1185, 660, 1215, 0.87),
        _lr("Beneisiary Nare", 80, 1230, 270, 1260, 0.88),
        _lr("lok cooh", 500, 1230, 640, 1260, 0.81),
        _lr("Beneisiary Bank", 80, 1275, 270, 1305, 0.87),
        _lr(":CormercelBark", 500, 1275, 690, 1305, 0.88),
    ]
    rb = extract(lines_b)
    assert rb.bank == "boc"
    assert rb.amount == 1000.0
    assert rb.fee == 25.0
    assert rb.datetime == "2026-12-30T13:28:00"
    assert rb.fields["Remarks"] == "1000"
    assert rb.fields["Account Number"] == "0652"
    assert rb.fields["Sender's Name"] == "MRASSFARVN"
    assert rb.fields["Sender's Bank"] == "Bank of Ceylon"
    assert rb.fields["Account No"] == "1001050902"
    assert rb.fields["Beneficiary Bank"] == "Commercial Bank"


def test_combank_qplus_low_res_fuzzy_labels_and_dc_date():
    """ComBank Q+ 低分辨率回执：标签轻微拼错及 Wd Dc30202614:10 日期应完整识别。"""
    lines = [
        _lr("ComBank Q+ Digital Receipt", 300, 390, 900, 425, 1.00),
        _lr("Reference10", 140, 470, 320, 498, 0.70),
        _lr("636408240602", 650, 470, 890, 498, 0.88),
        _lr("Date", 140, 505, 240, 533, 0.95),
        _lr("Wd Dc30202614:10", 650, 505, 950, 533, 0.85),
        _lr("Recpiert's Bark", 140, 538, 340, 566, 0.74),
        _lr("Cammerdid Bank", 650, 538, 900, 566, 0.79),
        _lr("AocantNo", 140, 571, 300, 599, 0.82),
        _lr("X00XX6962", 650, 571, 860, 599, 0.59),
        _lr("Recpiert's Name", 140, 604, 340, 632, 0.78),
        _lr("LAKARTHASERMCES", 650, 604, 940, 632, 0.93),
        _lr("BilAmount", 140, 635, 300, 663, 0.90),
        _lr("651.17.KR", 650, 635, 850, 663, 0.81),
        _lr("Trraacion Fed", 140, 668, 330, 696, 0.58),
        _lr("25.00", 650, 668, 820, 696, 0.80),
        _lr("Traraa cion sa we", 140, 701, 360, 729, 0.67),
        _lr("SJO", 650, 701, 790, 729, 0.53),
        _lr("Pwpose", 140, 734, 280, 762, 0.80),
        _lr("Ma od leieus f ynmta", 650, 734, 960, 762, 0.70),
        _lr("Trandered From", 140, 767, 340, 795, 0.77),
        _lr("21251", 650, 767, 810, 795, 0.80),
        _lr("2162561", 650, 767, 850, 795, 0.73),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "commercial_bank"
    assert r.amount == 651.17
    assert r.fee == 25.0
    assert r.datetime == "2026-12-30T14:10:00"
    assert r.fields["Reference ID"] == "636408240602"
    assert r.fields["Account No"] == "XXXXX6962"
    assert r.fields["Recipient's Bank"] == "Commercial Bank"
    assert r.fields["Transferred From"] == "2162561"
    assert "Transaction Status" not in r.fields


def test_ndb_receipt_recovers_clipped_pay_to_label():
    """NDB 回执中 Pay To 标签被截断为 Pa 时，仍应识别为 NDB 并提取收款方姓名与账号。"""
    lines = [
        _lr("NDB bank", 80, 70, 270, 105, 0.99),
        _lr("National Development Bank PLC", 80, 140, 460, 175, 1.00),
        _lr("Amount", 550, 340, 670, 372, 1.00),
        _lr("LKR 1,000.00", 490, 412, 730, 452, 1.00),
        _lr("Pa", 95, 548, 155, 580, 1.00),
        _lr("Lak Artha", 980, 544, 1140, 576, 1.00),
        _lr("1001096962", 960, 598, 1140, 630, 1.00),
        _lr("Bank Name", 95, 688, 265, 722, 1.00),
        _lr("Commercial Bank", 900, 688, 1140, 722, 1.00),
        _lr("Pay From", 95, 780, 240, 816, 1.00),
        _lr("**** 8311", 990, 778, 1140, 812, 0.98),
        _lr("M D H PURNIMA", 910, 832, 1140, 864, 0.99),
        _lr("Service Charge", 95, 922, 315, 956, 1.00),
        _lr("LKR .00", 1015, 920, 1140, 954, 0.94),
        _lr("Date & Time", 95, 1012, 275, 1046, 1.00),
        _lr("2026-12-30 10:43:34", 865, 1010, 1140, 1044, 0.98),
        _lr("Receipt ID", 95, 1104, 250, 1138, 1.00),
        _lr("477699", 1030, 1102, 1140, 1136, 1.00),
        _lr("Beneficiary Remarks", 95, 1194, 390, 1228, 1.00),
        _lr("Na", 1085, 1194, 1140, 1228, 1.00),
        _lr("Transaction Status", 95, 1284, 365, 1318, 1.00),
        _lr("Success", 1010, 1282, 1140, 1316, 1.00),
    ]
    r = extract(lines)
    assert r.success is True
    assert r.bank == "ndb"
    assert r.amount == 1000.0
    assert r.datetime == "2026-12-30T10:43:34"
    assert r.payee.name == "Lak Artha"
    assert r.payee.account == "1001096962"
    assert r.payee.bank == "Commercial Bank"
    assert r.payer.name == "M D H PURNIMA"
    assert r.payer.account == "**** 8311"
    assert r.fields["Amount"] == "1,000.00"
    assert r.fields["Beneficiary Account Number"] == "1001096962"
    assert r.fields["Receipt ID"] == "477699"
    assert r.fields["Beneficiary Remarks"] == "Na"


def test_combank_cdm_trace_rejects_far_right_margin_single_digit_noise():
    """ComBank CDM 票据左右侧票外背景边缘的 '1' 噪点不得抢占或冒充 TRACE（3100496579_1798704166785_09320879）。"""
    base_lines = [
        _lr("COMMERCIAL BANK OF CEYLON PLC", 329, 341, 1120, 408, 0.99),
        _lr("PANCHIKA-CRM2 BR", 509, 457, 950, 515, 0.99),
        _lr("DATE", 244, 623, 359, 678, 0.99),
        _lr("31/12/26", 244, 678, 460, 730, 1.00),
        _lr("TIME", 564, 621, 679, 678, 0.99),
        _lr("13:10", 561, 678, 706, 732, 0.99),
        _lr("TERMINAL ID", 866, 621, 1171, 673, 0.99),
        _lr("RPANCHI2HT", 859, 678, 1144, 727, 0.99),
        _lr("TRACE", 249, 784, 386, 838, 0.99),
        _lr("1", 27, 828, 59, 875, 0.89),      # 票外左边缘桌面木纹噪声（OSS 原图实测坐标）
        _lr("1", 1484, 785, 1511, 835, 0.86),  # 票外右边缘背景噪声
        _lr("TRANSACTION", 258, 942, 546, 992, 0.99),
        _lr("CARDLESS DEPOSIT", 620, 947, 1102, 989, 0.97),
        _lr("ACCOUNT NUMBER: 1001096962", 256, 1039, 940, 1093, 0.99),
        _lr("CUSTOMER NAME :LAK ARTHA SERVICES", 244, 1137, 1130, 1192, 0.99),
        _lr("NOTES", 214, 1714, 359, 1768, 0.99),
        _lr("VALUE", 452, 1710, 606, 1779, 0.99),
        _lr("AMOUNT", 1065, 1728, 1249, 1799, 0.99),
        _lr("3", 347, 1823, 389, 1874, 1.00),
        _lr("LKR 1,000.00", 452, 1824, 791, 1885, 0.98),
        _lr("3,000.00", 1006, 1839, 1248, 1907, 0.99),
        _lr("DEPOSIT AMOUNT:", 204, 1923, 613, 1991, 0.99),
        _lr("3,000.00", 1003, 1950, 1246, 2019, 0.98),
        _lr("TRANSACTION STATUS : SUCCESSFUL", 275, 2039, 1150, 2130, 0.99),
    ]
    # 1) 无 970 时不应把左右边缘票外噪点误报为 TRACE="1"
    r_no_trace = extract(base_lines)
    assert r_no_trace.fields.get("TRACE") != "1"
    # 2) 有 970 时左侧噪点不得凭借 tuple 结构错位抢赢右侧 970
    r_with_trace = extract(base_lines + [_lr("970", 586, 781, 682, 841, 1.00)])
    assert r_with_trace.fields.get("TRACE") == "970"











