import json
import sys

import numpy as np
import pytest

from repayment_slip_ocr import cli, main
from repayment_slip_ocr.schemas import RepaymentResult
from app.ocr_engine import OcrLine


def test_paper_deposit_form_returns_only_false_without_further_ocr(monkeypatch):
    def line(text):
        return OcrLine(text=text, confidence=0.95, box=[[0, 0], [50, 0], [50, 10], [0, 10]])

    class FakeEngine:
        calls = 0

        def recognize(self, image):
            self.calls += 1
            return [line(text) for text in (
                "SEYLAN", "Deposit Slip", "Name of Account Holder", "Cheque No.",
                "20X", "50X", "5000X", "Cash Deposit", "5,000.00",
            )]

    engine = FakeEngine()
    monkeypatch.setattr(main, "_engine", engine)
    monkeypatch.setattr(main, "load_image", lambda buf: np.zeros((10, 10, 3), dtype=np.uint8))
    monkeypatch.setattr(main, "build_variants", lambda *args, **kwargs: [
        {"name": "color", "img": None}, {"name": "enhanced", "img": None},
    ])
    monkeypatch.setattr(main, "_extract_timed", lambda *args, **kwargs: pytest.fail("must not extract fields"))

    assert main._recognize_impl(b"image", include_lines=True) == {"success": False}
    assert engine.calls == 1


def test_paper_form_detection_requires_multiple_form_features():
    def lines(*texts):
        return [OcrLine(text=text, confidence=0.95, box=[[0, 0], [50, 0], [50, 10], [0, 10]]) for text in texts]

    assert main._is_unsupported_paper_deposit_form(lines(
        "CASH CREDIT SLIP", "Name of Account Holder", "5000 X", "1000 X"
    ))
    assert not main._is_unsupported_paper_deposit_form(lines(
        "COMMERCIAL BANK", "CARDLESS DEPOSIT", "NOTES", "VALUE", "AMOUNT", "DEPOSIT AMOUNT"
    ))
    assert not main._is_unsupported_paper_deposit_form(lines(
        "Seylan Bank", "Cash Deposit", "Transaction Successful"
    ))
    assert not main._is_unsupported_paper_deposit_form(lines(
        "Deposit Slip", "Amount", "Transaction Successful"
    ))


@pytest.mark.parametrize("include_lines", [False, True])
def test_commercial_counter_form_without_title_returns_only_false(monkeypatch, include_lines):
    def line(text):
        return OcrLine(text=text, confidence=0.95, box=[[0, 0], [100, 0], [100, 10], [0, 10]])

    class FakeEngine:
        calls = 0

        def recognize(self, image):
            self.calls += 1
            return [line(text) for text in (
                "COMMERCIAL BANK", "DEPOSIT BY - ACCOUNT HOLDER",
                "NAME AND ADDRESS OF THE DEPOSITOR", "PURPOSE AND SOURCE OF FUNDS",
                "CURRENT ACCOUNT - CASH DEPOSIT", "LKR 500.00",
            )]

    engine = FakeEngine()
    monkeypatch.setattr(main, "_engine", engine)
    monkeypatch.setattr(main, "load_image", lambda buf: np.zeros((10, 10, 3), dtype=np.uint8))
    monkeypatch.setattr(main, "build_variants", lambda *args, **kwargs: [
        {"name": "color", "img": None}, {"name": "enhanced", "img": None},
    ])
    monkeypatch.setattr(main, "_extract_timed", lambda *args, **kwargs: pytest.fail("must not extract fields"))

    assert main._recognize_impl(b"image", include_lines=include_lines) == {"success": False}
    assert engine.calls == 1


def test_counter_form_missing_title_does_not_reject_electronic_receipts():
    def lines(*texts):
        return [OcrLine(text=text, confidence=0.95, box=[[0, 0], [100, 0], [100, 10], [0, 10]]) for text in texts]

    assert not main._is_unsupported_paper_deposit_form(lines(
        "COMMERCIAL BANK", "e-Slip Cash Deposit", "Account holder's Name",
        "Account Number", "Deposit Amount", "Status", "Completed",
    ))
    assert not main._is_unsupported_paper_deposit_form(lines(
        "COMMERCIAL BANK", "CARDLESS DEPOSIT", "CUSTOMER NAME",
        "SOURCE OF FUNDS: UNKNOWN", "NOTES", "VALUE", "AMOUNT",
    ))
    assert not main._is_unsupported_paper_deposit_form(lines(
        "COMMERCIAL BANK", "DEPOSIT BY - ACCOUNT HOLDER", "Transaction Successful",
    ))


def test_cdm_header_direct_window_crops_merged_date_value():
    def line(text, box):
        return OcrLine(text=text, confidence=0.95, box=box)

    lines = [
        line("03T2/26", [[262, 781], [430, 781], [430, 867], [262, 867]]),
        line("TIME", [[482, 777], [561, 785], [556, 826], [477, 818]]),
        line("TRACE", [[271, 866], [367, 873], [364, 918], [267, 910]]),
    ]
    image = np.zeros((2700, 1200, 3), dtype=np.uint8)
    windows = main._cdm_header_direct_windows(image, lines)
    x0, y0, x1, y1 = windows[0]
    assert x0 <= 262 and x1 >= 430
    assert 800 < y0 < 830 and y1 >= 867
    outside = [line("03T2/26", [[800, 781], [968, 781], [968, 867], [800, 867]])] + lines[1:]
    assert main._cdm_header_direct_windows(image, outside) == main._cdm_header_standard_windows(image, outside)


def test_frimi_rechecks_unreadable_masked_sender(monkeypatch):
    def line(text, left, top, right, bottom, confidence=0.99):
        return OcrLine(text=text, confidence=confidence, box=[
            [left, top], [right, top], [right, bottom], [left, bottom]
        ])

    primary = [
        line("FriMi", 500, 100, 690, 150),
        line("Transaction summary", 430, 200, 760, 240),
        line("LKR 15,500.00", 450, 300, 750, 340),
        line("From account", 72, 400, 254, 430),
        line("X98XXXXXXXX", 914, 400, 1131, 430, 0.8),
        line("To", 72, 500, 104, 530),
        line("1001096962", 969, 500, 1131, 530),
        line("Bank name", 70, 600, 220, 630),
        line("Commercial Bank PLC", 822, 600, 1134, 630),
        line("Reference", 68, 700, 203, 730),
        line("2634102120484180", 871, 700, 1128, 730),
    ]

    class Engine:
        def recognize(self, image):
            return primary

    image = np.zeros((1000, 1200, 3), dtype=np.uint8)
    monkeypatch.setattr(main, "_engine", Engine())
    monkeypatch.setattr(main, "load_image", lambda data: image)
    monkeypatch.setattr(main, "build_variants", lambda *args, **kwargs: [{"name": "color_raw", "img": image}])
    calls = []
    def recover(engine, img, windows, **kwargs):
        calls.append(windows)
        return [line("XXXXXXXX8603", 914, 400, 1131, 430, 0.94)]
    monkeypatch.setattr(main, "_run_cdm_direct_line_windows", recover)

    result = main._recognize_impl(b"image")
    assert result["From account"] == "XXXXXXXX8603"
    assert result["To account"] == "1001096962"
    assert result["Reference"] == "2634102120484180"
    assert calls


def test_unrecognized_bank_does_not_block_generic_result(monkeypatch):
    image = np.zeros((10, 10, 3), dtype=np.uint8)
    monkeypatch.setattr(main, "load_image", lambda buf: image)
    monkeypatch.setattr(main, "build_variants", lambda *args, **kwargs: [])
    monkeypatch.setattr(main, "_extract_timed", lambda *args, **kwargs: RepaymentResult(
        success=True, bank=None, fields={"Amount": "1,000.00"}
    ))
    assert main._recognize_impl(b"image") == {
        "success": True, "Amount": "1,000.00", "bank": ""
    }


@pytest.mark.parametrize("include_lines", [False, True])
@pytest.mark.parametrize("has_fields", [False, True])
def test_api_omits_warnings_even_when_extractor_reports_them(monkeypatch, include_lines, has_fields):
    result = RepaymentResult(
        success=True,
        bank="ndb",
        amount=1200.0,
        fields={"Amount": "1,200.00"} if has_fields else {},
        warnings=["纸币明细校验不一致"],
    )
    image = np.zeros((10, 10, 3), dtype=np.uint8)
    monkeypatch.setattr(main, "load_image", lambda buf: image)
    monkeypatch.setattr(main, "build_variants", lambda *args, **kwargs: [])
    monkeypatch.setattr(main, "_extract_timed", lambda *args, **kwargs: result)

    response = main._recognize_impl(b"image", include_lines=include_lines)

    assert response["success"] is True
    assert response["bank"] == "NDB"
    assert response.get("Amount", response.get("amount")) in ("1,200.00", 1200.0)
    assert "warnings" not in response
    assert result.warnings == ["纸币明细校验不一致"]


def test_cli_omits_warnings(monkeypatch, tmp_path, capsys):
    class FakeEngine:
        def warmup(self):
            pass

        def recognize(self, image):
            return []

    image_path = tmp_path / "receipt.jpg"
    image_path.write_bytes(b"image")
    result = RepaymentResult(success=True, amount=1200, warnings=["纸币明细校验不一致"])
    monkeypatch.setattr(sys, "argv", ["cli", str(image_path)])
    monkeypatch.setattr(cli, "create_engine", lambda settings: FakeEngine())
    monkeypatch.setattr(cli, "load_image", lambda buf: None)
    monkeypatch.setattr(cli, "build_variants", lambda image: [{"img": image}])
    monkeypatch.setattr(cli, "extract", lambda lines: result)

    assert cli.main() == 0
    response = json.loads(capsys.readouterr().out)
    assert response["amount"] == 1200
    assert "warnings" not in response
