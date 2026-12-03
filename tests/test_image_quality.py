import asyncio

import cv2
import numpy as np
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from repayment_slip_ocr import main
from repayment_slip_ocr.image_quality import assess_image_quality, blur_score, completeness


def _receipt(*, cropped=False):
    image = np.full((400, 600, 3), 30, dtype=np.uint8)
    right = 599 if cropped else 540
    cv2.rectangle(image, (60, 50), (right, 350), (245, 245, 245), -1)
    for row in range(90, 300, 30):
        cv2.putText(image, "TRANSFER 5,000", (90, row), cv2.FONT_HERSHEY_SIMPLEX,
                    0.6, (0, 0, 0), 2, cv2.LINE_AA)
    return image


def test_blur_score_increases_with_gaussian_blur():
    image = _receipt()
    blurry = cv2.GaussianBlur(image, (21, 21), 5)
    assert 0 <= blur_score(image) < blur_score(blurry) <= 100
    assert blur_score(np.zeros((40, 40, 3), dtype=np.uint8)) == 100.0


def test_completeness_reports_visible_clipping_and_ambiguous_frames():
    assert completeness(_receipt()) == "complete"
    assert completeness(_receipt(cropped=True)) == "incomplete"
    assert completeness(np.full((400, 600, 3), 255, dtype=np.uint8)) == "unknown"


def test_completeness_detects_multiple_rows_cut_at_image_edge():
    screenshot = np.full((420, 600, 3), 255, dtype=np.uint8)
    for row in range(70, 371, 60):
        cv2.putText(screenshot, "TRANSFER AMOUNT 1000", (20, row),
                    cv2.FONT_HERSHEY_SIMPLEX, 1.0, (0, 0, 0), 2, cv2.LINE_AA)
    assert completeness(screenshot[:, 25:]) == "incomplete"
    # A full-frame screenshot alone provides no proof of completeness.
    assert completeness(screenshot) == "unknown"


def test_completeness_accepts_inset_screenshot_and_paper_corner():
    screenshot = np.full((600, 400, 3), 190, dtype=np.uint8)
    cv2.rectangle(screenshot, (25, 70), (375, 460), (255, 255, 255), -1)
    cv2.rectangle(screenshot, (25, 461), (375, 500), (30, 30, 180), -1)
    cv2.putText(screenshot, "PAYMENT", (60, 160), cv2.FONT_HERSHEY_SIMPLEX,
                1.0, (0, 0, 0), 2, cv2.LINE_AA)
    assert completeness(screenshot) == "complete"

    photo = np.full((400, 400, 3), 30, dtype=np.uint8)
    cv2.fillConvexPoly(photo, np.array([[30, 30], [370, 25], [399, 370], [45, 380]]), (240, 240, 240))
    cv2.putText(photo, "RECEIPT", (80, 120), cv2.FONT_HERSHEY_SIMPLEX,
                0.8, (0, 0, 0), 2, cv2.LINE_AA)
    assert completeness(photo) == "complete"


def test_quality_decision_handles_unknown_and_thresholds():
    complete = assess_image_quality(_receipt(), max_blur_score=100)
    assert complete["is_clear"] is True
    assert complete["is_complete"] is True
    assert complete["completeness_score"] == 100
    assert complete["needs_reupload"] is False
    cropped = assess_image_quality(_receipt(cropped=True), max_blur_score=100)
    assert cropped["is_complete"] is False
    assert cropped["completeness_score"] == 80
    assert cropped["needs_reupload"] is True
    screenshot = assess_image_quality(np.full((400, 600, 3), 255, dtype=np.uint8), max_blur_score=100)
    assert screenshot["is_complete"] is None
    assert screenshot["completeness_score"] == 80
    assert screenshot["needs_reupload"] is None
    assert assess_image_quality(_receipt(), max_blur_score=0)["needs_reupload"] is True


def test_quality_endpoint_downloads_and_does_not_need_ocr(monkeypatch):
    image = _receipt()
    encoded, buffer = cv2.imencode(".png", image)
    assert encoded
    monkeypatch.setattr(main, "fetch_image_bytes", lambda url, settings: buffer.tobytes())
    monkeypatch.setattr(main, "_ocr_worker", None)

    result = asyncio.run(main.image_quality(main.ImageQualityRequest(
        image_url="https://example.com/image.png", max_blur_score=100
    )))
    assert result["success"] is True
    assert result["is_complete"] is True
    assert result["completeness_score"] == 100
    assert result["is_clear"] is True
    assert result["needs_reupload"] is False


def test_quality_rejects_bad_image_and_invalid_threshold(monkeypatch):
    monkeypatch.setattr(main, "fetch_image_bytes", lambda url, settings: b"not an image")
    with pytest.raises(HTTPException) as exc:
        main._image_quality_url_impl("https://example.com/image.png", 65)
    assert exc.value.status_code == 400
    with pytest.raises(ValidationError):
        main.ImageQualityRequest(image_url="https://example.com/image.png", max_blur_score=101)
