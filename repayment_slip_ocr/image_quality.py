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


def _has_clipped_edge_text(gray: np.ndarray) -> bool:
    """Detect multiple character-sized dark components cut by an image edge."""
    height, width = gray.shape
    ink = cv2.adaptiveThreshold(
        gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 31, 12
    )
    _, _, stats, _ = cv2.connectedComponentsWithStats(ink, 8)
    edges = {"left": [], "right": [], "top": [], "bottom": []}
    for x, y, cw, ch, area in stats[1:]:
        if not (2 <= cw <= 100 and 7 <= ch <= 65 and area >= 10 and cw <= 3 * ch):
            continue
        cx, cy = min(width - 1, x + cw // 2), min(height - 1, y + ch // 2)
        region = gray[max(0, cy - 25):min(height, cy + 25), max(0, cx - 40):min(width, cx + 40)]
        if not region.size or float(np.median(region)) < 150:
            continue
        if x == 0:
            edges["left"].append(cy)
        if x + cw >= width:
            edges["right"].append(cy)
        if y == 0:
            edges["top"].append(cx)
        if y + ch >= height:
            edges["bottom"].append(cx)
    # A sequence of distinct cut text rows is stronger evidence than a single
    # icon, decorative line, or dark background touching the picture edge.
    for edge in ("left", "right"):
        rows = []
        for position in sorted(edges[edge]):
            if not rows or position - rows[-1] > max(10, height * 0.012):
                rows.append(position)
        if len(rows) >= 3:
            return True
    for edge in ("top", "bottom"):
        positions = sorted(edges[edge])
        if len(positions) >= 8 and positions[-1] - positions[0] >= width * 0.35:
            return True
    return False


def completeness(img: np.ndarray) -> str:
    """Detect obvious content or paper clipping; return unknown when uncertain.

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
    if _has_clipped_edge_text(gray):
        return "incomplete"
    gray = cv2.GaussianBlur(gray, (5, 5), 0)
    height, width = gray.shape
    _, otsu_mask = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    _, white_mask = cv2.threshold(gray, 245, 255, cv2.THRESH_BINARY)
    incomplete = False
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5))
    for mask in (otsu_mask, white_mask):
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for contour in sorted(contours, key=cv2.contourArea, reverse=True):
            if cv2.contourArea(contour) / float(width * height) < 0.2:
                break
            polygon = cv2.approxPolyDP(contour, 0.03 * cv2.arcLength(contour, True), True)
            if len(polygon) != 4 or not cv2.isContourConvex(polygon):
                continue
            x, y, cw, ch = cv2.boundingRect(contour)
            margin_x, margin_y = max(2, round(width * 0.01)), max(2, round(height * 0.01))
            touches = (x <= margin_x, y <= margin_y,
                       x + cw >= width - margin_x, y + ch >= height - margin_y)
            if not any(touches):
                return "complete"
            if sum(touches) == 1:
                points = polygon.reshape(-1, 2)
                edge_counts = (sum(points[:, 0] <= margin_x), sum(points[:, 1] <= margin_y),
                               sum(points[:, 0] >= width - margin_x), sum(points[:, 1] >= height - margin_y))
                if max(edge_counts) == 1:
                    return "complete"
                incomplete = True
    return "incomplete" if incomplete else "unknown"


def assess_image_quality(img: np.ndarray, *, max_blur_score: float = 65.0) -> dict:
    score = blur_score(img)
    status = completeness(img)
    # These are conservative reference levels, not a measured percentage of
    # visible content. Unknown images must not be assigned a confident 100.
    completeness_score = 100 if status == "complete" else 80
    clear = score <= max_blur_score
    complete = {"complete": True, "incomplete": False, "unknown": None}[status]
    needs_reupload = True if not clear or complete is False else (False if complete else None)
    return {
        "success": True,
        "blur_score": score,
        "blur_threshold": max_blur_score,
        "is_clear": clear,
        "completeness_score": completeness_score,
        "completeness": status,
        "is_complete": complete,
        "needs_reupload": needs_reupload,
    }
