"""Lightweight image quality checks, independent of OCR inference."""
from __future__ import annotations

import cv2
import numpy as np


def blur_score(img: np.ndarray) -> float:
    """Estimate whole-image blur from 0 to 100; higher means less detail."""
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    h, w = gray.shape
    if max(h, w) > 1600:
        scale = 1600 / max(h, w)
        gray = cv2.resize(
            gray, (max(1, round(w * scale)), max(1, round(h * scale))),
            interpolation=cv2.INTER_AREA,
        )
    sharpness = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    return round(100.0 / (1.0 + sharpness / 100.0), 2)


def completeness(img: np.ndarray) -> str:
    """Detect obvious paper boundary clipping; return unknown when uncertain.

    A visible paper outline is only a geometric cue: it cannot prove that the
    receipt content itself is complete. Screen captures and complex outlines
    deliberately remain unknown instead of being rejected.
    """
    h, w = img.shape[:2]
    scale = min(1.0, 900.0 / max(h, w))
    if scale < 1:
        img = cv2.resize(img, (max(1, round(w * scale)), max(1, round(h * scale))),
                         interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    gray = cv2.GaussianBlur(gray, (5, 5), 0)
    _, mask = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    height, width = gray.shape
    for contour in sorted(contours, key=cv2.contourArea, reverse=True):
        area = cv2.contourArea(contour) / float(width * height)
        if area < 0.2:
            break
        perimeter = cv2.arcLength(contour, True)
        polygon = cv2.approxPolyDP(contour, 0.02 * perimeter, True)
        if len(polygon) != 4 or not cv2.isContourConvex(polygon):
            continue
        x, y, cw, ch = cv2.boundingRect(contour)
        margin_x, margin_y = max(2, round(width * 0.01)), max(2, round(height * 0.01))
        touching = sum((x <= margin_x, y <= margin_y,
                        x + cw >= width - margin_x, y + ch >= height - margin_y))
        if touching == 0:
            return "complete"
        if touching == 1:
            return "incomplete"
        # A screen capture or full-frame document is indistinguishable from a
        # clipped image based on the outer border alone.
        return "unknown"
    return "unknown"


def assess_image_quality(img: np.ndarray, *, max_blur_score: float = 65.0) -> dict:
    score = blur_score(img)
    status = completeness(img)
    clear = score <= max_blur_score
    complete = {"complete": True, "incomplete": False, "unknown": None}[status]
    needs_reupload = True if not clear or complete is False else (False if complete else None)
    return {
        "success": True,
        "blur_score": score,
        "blur_threshold": max_blur_score,
        "is_clear": clear,
        "completeness": status,
        "is_complete": complete,
        "needs_reupload": needs_reupload,
    }
