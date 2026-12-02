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


def test_unknown_layouts_do_not_become_successful_from_generic_fields():
    def lines(*texts):
        return [OcrLine(text=text, confidence=0.95, box=[[0, 0], [50, 0], [50, 10], [0, 10]]) for text in texts]

    assert not main._is_supported_receipt_layout(lines(
        "Transaction Receipt", "Transaction Successful!", "Reference Id", "633508157384",
        "Date", "Time", "Recipient's Bank", "Commercial Bank", "Account No", "XXXXXX6962",
        "Recipient's Name", "Amount", "6300.00 LKR", "Transaction Fee", "25.00 LKR",
        "Description", "Success", "Purpose", "Transferred From",
    ))
    assert not main._is_supported_receipt_layout(lines(
        "Transaction Successful", "Commercial Bank", "Amount 1,000.00", "Account No 1234567890"
    ))
    assert not main._is_supported_receipt_layout(lines(
        "Fund Transfer Receipt", "From", "To", "Commercial Bank", "Receiver Reference"
    ))
    assert not main._is_supported_receipt_layout(lines(
        "Transaction confirmation", "Pay to", "Amount (LKR)", "Trace No"
    ))
    assert not main._is_supported_receipt_layout(lines("some unrelated picture"))


def test_supported_layouts_need_more_than_a_destination_bank():
    def lines(*texts):
        return [OcrLine(text=text, confidence=0.95, box=[[0, 0], [50, 0], [50, 10], [0, 10]]) for text in texts]

    assert main._is_supported_receipt_layout(lines(
        "COMMERCIAL BANK OF CEYLON PLC", "CARDLESS DEPOSIT", "TERMINAL ID", "DEPOSIT AMOUNT"
    ))
    assert main._is_supported_receipt_layout(lines(
        "Sampath Bank PLC", "CARDLESS DEPOSIT", "ATM ID", "TRX ID", "TOTAL"
    ))
    assert main._is_supported_receipt_layout(lines(
        "ComBank Q+ Digital Receipt", "Reference ID", "Bill Amount", "Transaction Fee", "Transferred From"
    ))
    assert main._is_supported_receipt_layout(lines(
        "Transfer Successful!", "To", "Transaction reference", "Date/Time", "Beneficiary Notified"
    ))
    assert main._is_supported_receipt_layout(lines(
        "Fund Transfer Receipt", "Pay From", "Bank Pan Asia Bank", "Pay To", "Retrieval Ref"
    ))
    assert main._is_supported_receipt_layout(lines(
        "Fund Transfer Receipt", "Sender's Bank Bank of Ceylon", "Sender's Name", "Beneficiary Bank Commercial Bank of Ceylon"
    ))
    assert main._is_supported_receipt_layout(lines(
        "People's Bank", "Transaction confirmation", "Pay to", "Amount (LKR)", "Trace No"
    ))


def test_unknown_layout_stops_before_field_extraction(monkeypatch):
    class FakeEngine:
        def recognize(self, image):
            return [OcrLine(text=text, confidence=0.95, box=[[0, 0], [50, 0], [50, 10], [0, 10]])
                    for text in ("Transaction Receipt", "Amount", "Commercial Bank")]

    monkeypatch.setattr(main, "_engine", FakeEngine())
    monkeypatch.setattr(main, "load_image", lambda buf: np.zeros((10, 10, 3), dtype=np.uint8))
    monkeypatch.setattr(main, "build_variants", lambda *args, **kwargs: [{"name": "color", "img": None}])
    monkeypatch.setattr(main, "_extract_timed", lambda *args, **kwargs: pytest.fail("must not extract fields"))
    assert main._recognize_impl(b"image", include_lines=True) == {"success": False}


def test_supported_looking_result_without_bank_is_rejected(monkeypatch):
    image = np.zeros((10, 10, 3), dtype=np.uint8)
    monkeypatch.setattr(main, "load_image", lambda buf: image)
    monkeypatch.setattr(main, "build_variants", lambda *args, **kwargs: [])
    monkeypatch.setattr(main, "_is_supported_receipt_layout", lambda lines: True)
    monkeypatch.setattr(main, "_extract_timed", lambda *args, **kwargs: RepaymentResult(
        success=True, bank=None, fields={"Amount": "1,000.00"}
    ))
    assert main._recognize_impl(b"image") == {"success": False}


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
    monkeypatch.setattr(main, "_is_supported_receipt_layout", lambda lines: True)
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
