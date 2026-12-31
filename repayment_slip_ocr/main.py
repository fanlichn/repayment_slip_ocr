"""还款/转账凭证信息提取 FastAPI 服务。

复用 sri_lanka_nic_ocr 的图像预处理、OCR 引擎与远程图片下载（含 SSRF 防护），
与身份证主服务相互独立，可单独部署。
"""
from __future__ import annotations

import base64
import binascii
import asyncio
import re
import time
from contextlib import asynccontextmanager
from typing import Any, Callable, Dict, List, Optional

import cv2
import numpy as np
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.config import get_settings
from app.logging_setup import setup_logging
from app.ocr_engine import OcrLine
from app.preprocessing import (
    build_binarized_variant,
    build_variants,
    load_image,
)
from app.url_fetch import UrlFetchError, fetch_image_bytes
from app.stage_timing import (
    current_operation,
    operation,
    request_timing,
    stage,
)

from .extractor import (
    _is_frimi_transaction_summary,
    _is_peoples_bank_email,
    _is_tall_box,
    _is_ntb_description_code,
    _is_ntb_ocr_junk_token,
    _is_ntb_watermark_text,
    _ntb_description_contaminated,
    _parse_money,
    _reliable_explicit_cdm_deposit_amount,
    _scrub_ntb_watermark_glue,
    dedup_lines,
    extract,
)
from .worker import OcrTimeout, OcrWorker
from .image_quality import assess_image_quality

setup_logging("repayment_ocr")

_engine = None
_ocr_request_slots = None
_ocr_worker = None
_REQUEST_TIMEOUT_SECONDS = 180


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _ocr_worker
    _ocr_worker = OcrWorker()
    yield
    await run_in_threadpool(_ocr_worker.close)
    _ocr_worker = None


app = FastAPI(
    title="Repayment Slip OCR",
    description="识别斯里兰卡银行的还款/转账凭证并抽取付款方、收款方、金额、日期、参考号等字段。",
    version="1.0.0",
    lifespan=lifespan,
)


class Base64Request(BaseModel):
    image_base64: str


class UrlRequest(BaseModel):
    image_url: str


class ImageQualityRequest(BaseModel):
    image_url: str
    max_blur_score: float = Field(default=65.0, ge=0, le=100)


def _structured_fallback(result) -> Dict[str, Any]:
    """无明确 label 的图片：用统一的结构化字段名作为 key 返回。"""
    refs = result.references
    transaction_reference = (
        refs.txn_ref or refs.transaction_id or refs.bank_reference_number
        or refs.retrieval_ref or refs.e_receipt_reference or refs.my_ref
        or refs.receiver_ref
    )
    values = {
        "status": result.status,
        "bank": result.bank,
        "amount": result.amount,
        "fee": result.fee,
        "total_debit": result.total_debit,
        "currency": result.currency,
        "datetime": result.datetime,
        "payer_name": result.payer.name,
        "payer_account": result.payer.account,
        "payer_bank": result.payer.bank,
        "payee_name": result.payee.name,
        "payee_account": result.payee.account,
        "payee_bank": result.payee.bank,
        "transaction_reference": transaction_reference,
        "remarks": refs.remarks,
    }
    return {key: value for key, value in values.items() if value is not None}


def _add_cdm_explicit_nulls(
    out: Dict[str, Any], result, lines: List[OcrLine]
) -> None:
    """票面有空标签时明确返回 null；仅依据识别到的标签，不臆造字段。"""
    is_digital = getattr(result, "doc_type", None) == "digital_cash_deposit_slip"
    is_total_deposit_cdm = getattr(result, "doc_type", None) == "cash_deposit_slip" and (
        "CDM ID" in out or "TOTAL DEPOSIT" in out
    )
    if not _is_cdm_result(result) and not is_digital and not is_total_deposit_cdm:
        return
    compacts = [re.sub(r"[^a-z]", "", ln.text.lower()) for ln in lines]
    if is_digital and "customername" in compacts:
        out.setdefault("CUSTOMER NAME", None)
    if any("narration" in text or "arration" in text for text in compacts):
        out.setdefault("NARRATION", None)
    if any(
        re.search(r"m[oujc]?b[il]le[nm][ouc]?|ob[il]le[nm][ouc]?", text)
        for text in compacts
    ):
        out.setdefault("MOBILE NO.", None)
    if is_total_deposit_cdm and any(text == "reference" for text in compacts):
        out.setdefault("REFERENCE", None)


def _line_center_y(box) -> float:
    return sum(p[1] for p in box) / len(box)


def _line_center_x(box) -> float:
    return sum(p[0] for p in box) / len(box)


def _is_cdm_result(result) -> bool:
    fields = result.fields or {}
    if getattr(result, "doc_type", None) == "digital_cash_deposit_slip":
        return False
    # The cash-deposit-cardless ATM layout has a different header and total
    # section from the CDM layout targeted by the extra crop passes below.
    if str(fields.get("TRANSACTION", "")).upper() == "CASH DEPOSIT CARDLESS":
        return False
    if fields.get("TOTAL DEPOSIT") or (fields.get("CDM ID") and fields.get("TRANSACTION NO")):
        return False
    if getattr(result, "bank", None) in {"sampath_bank", "seylan_bank"}:
        return False
    return (
        result.doc_type == "cash_deposit_slip"
        or str(fields.get("TRANSACTION", "")).upper().find("CARDLESS") >= 0
        or bool(fields.get("TERMINAL ID") and fields.get("DEPOSIT AMOUNT"))
        or bool(fields.get("SOURCE OF FUNDS"))
    )


def _cdm_account_digits_weak(acct: Optional[str]) -> bool:
    """截断账号（如 00109696←1001096962）视为弱，需中间带复检。"""
    digits = re.sub(r"\D", "", str(acct or ""))
    if not digits:
        return True
    if len(digits) < 10:
        return True
    if digits.startswith("00"):
        return True
    return False


def _cdm_missing_party_fields(result) -> bool:
    """CDM 缺少户名，或账号缺失/截断时，需要对中间带复检。"""
    if not _is_cdm_result(result):
        return False
    fields = result.fields or {}
    if not fields.get("CUSTOMER NAME"):
        return True
    return _cdm_account_digits_weak(fields.get("ACCOUNT NUMBER"))


def _cdm_missing_deposit_amount(result, lines: List[OcrLine]) -> bool:
    """CDM 缺存款总额时，对金额带（DEPOSIT AMOUNT / 面额表）复检。"""
    if not _is_cdm_result(result):
        return False
    fields = result.fields or {}
    amt = result.amount
    dep = fields.get("DEPOSIT AMOUNT")
    parsed = _parse_money(str(dep)) if dep else None
    # 行小计（如 400=4×100）被当成总额时仍须复检
    if any(
        value is not None and _looks_like_row_subtotal_deposit(value, fields)
        for value in (amt, parsed)
    ):
        # 单张存款的总额本来就等于面额，有明确总额行时无需反复 OCR。
        return (
            amt is None
            or parsed != amt
            or _reliable_explicit_cdm_deposit_amount(lines) != amt
        )
    if dep and amt is not None:
        return False
    # A structured amount inferred from unreliable note rows does not replace
    # a missing outward DEPOSIT AMOUNT field; retry the amount region.
    return True


def _cdm_missing_header_fields(result) -> bool:
    """缺 DATE/TIME/TERMINAL ID/BRANCH，或 DATE 年份因 26->20 误读明显过旧时复检票头。"""
    if not _is_cdm_result(result):
        return False
    fields = result.fields or {}
    if any(
        not fields.get(key)
        for key in ("DATE", "TIME", "TERMINAL ID", "BRANCH")
    ):
        return True
    m_year = re.match(r"^\s*(20\d{2})[-/]", str(fields.get("DATE") or ""))
    if m_year and int(m_year.group(1)) < time.localtime().tm_year - 1:
        return True
    return False


def _looks_like_row_subtotal_deposit(amount: float, fields: dict) -> bool:
    """无可靠大额时，偏小的「存款额」更像面额表行 AMOUNT。"""
    if amount < 100:
        return False
    # 常见面额面值（含 10,000 行小计）不得充当 DEPOSIT 总额而停止复检
    if amount in {100.0, 200.0, 500.0, 1000.0, 2000.0, 5000.0, 10000.0}:
        return True
    if amount >= 5000:
        return False
    for denom in (100.0, 500.0, 1000.0, 2000.0, 5000.0):
        if denom > amount:
            continue
        qty = amount / denom
        if abs(qty - round(qty)) < 0.01 and 2 <= round(qty) <= 50:
            return True
    return False


def _anchor_ys(lines: List[OcrLine], patterns: List[str]) -> List[float]:
    hits: List[float] = []
    for ln in lines:
        low = ln.text.lower()
        if any(p in low for p in patterns):
            hits.append(_line_center_y(ln.box))
    return hits


def _anchor_boxes(lines: List[OcrLine], patterns: List[str]) -> List[list]:
    boxes: List[list] = []
    for ln in lines:
        low = ln.text.lower()
        if any(p in low for p in patterns):
            boxes.append(ln.box)
    return boxes


def _offset_ocr_lines(lines: List[OcrLine], dy: float, dx: float = 0.0, scale: float = 1.0) -> List[OcrLine]:
    out: List[OcrLine] = []
    inv = 1.0 / scale if scale else 1.0
    for ln in lines:
        box = [[p[0] * inv + dx, p[1] * inv + dy] for p in ln.box]
        out.append(OcrLine(text=ln.text, confidence=ln.confidence, box=box))
    return out


def _line_max_y(lines: List[OcrLine]) -> float:
    ys = [max(p[1] for p in ln.box) for ln in lines if ln.box]
    return max(ys) if ys else 1.0


def _has_strong_cdm_account(lines: List[OcrLine]) -> bool:
    """是否已读到完整账号（拒 8 位/00 开头截断，拒把 CARDLESS 当 party）。"""
    for ln in lines:
        for m in re.finditer(r"(?<!\d)(\d{9,14})(?!\d)", ln.text):
            digits = m.group(1)
            if not digits.startswith("00"):
                return True
    return False


def _has_cdm_party_text(lines: List[OcrLine]) -> bool:
    """中间带早停：须有完整账号，或同时有账号标签+≥8 位数字。"""
    if _has_strong_cdm_account(lines):
        return True
    blob = " ".join(ln.text.lower() for ln in lines)
    if ("account" in blob or "customer" in blob or "acc0unt" in blob) and re.search(
        r"(?<!\d)\d{8,14}(?!\d)", blob
    ):
        # 仍可能是截断号；有强账号才真正早停
        return _has_strong_cdm_account(lines)
    return False


def _has_cdm_deposit_amount_text(lines: List[OcrLine]) -> bool:
    """金额带早停：须看到金额值，单独的 DEPOSIT AMOUNT 标签不够。"""
    if _reliable_explicit_cdm_deposit_amount(lines) is not None:
        return True
    for line in lines:
        compact = re.sub(r"[^a-z]", "", line.text.lower())
        if "depositamount" in compact:
            amount = _parse_money(line.text)
            if amount is not None and 100 <= amount < 50_000_000:
                return True
    vals = []
    for ln in lines:
        low = ln.text.lower()
        if "fee" in low or "charge" in low:
            continue
        if re.search(r"(?i)\bnotes\b|\bvalue\b", low) and "deposit" not in low:
            if not re.search(r"\d", ln.text):
                continue
        val = _parse_money(ln.text)
        if val is None or val < 100 or val >= 50_000_000:
            continue
        vals.append(val)
    if not vals:
        return False
    max_v = max(vals)
    # 面额面值（含 10,000 行 AMOUNT）不算读到总额，继续扫 LKR 旁 11,400
    if max_v in {100.0, 200.0, 500.0, 1000.0, 2000.0, 5000.0, 10000.0}:
        return False
    if max_v <= 5000 and any(
        abs(max_v / d - round(max_v / d)) < 0.01 and 2 <= round(max_v / d) <= 50
        for d in (100.0, 500.0, 1000.0, 2000.0, 5000.0)
        if d <= max_v
    ):
        return False
    return max_v >= 1000


def _anchor_scale_y(img_h: float, lines: List[OcrLine]) -> float:
    """仅当行框明显超出当前图高（来自更大 variant）时才缩小；禁止把空白底边当成缩放。

    旧逻辑用 h/max_line_y：收据未铺满画布时 max_line_y < h，会把 TRANSACTION~NARRATION
    错映射到下方 NOTES 表，账号行永远裁不到。
    """
    ref = _line_max_y(lines)
    if ref > img_h * 1.05:
        return img_h / ref
    return 1.0


def _roi_from_boxes(
    img: np.ndarray, boxes: List[list], pad_x: float = 0.04, pad_y: float = 0.04
) -> Optional[tuple]:
    """锚点框并集裁剪：(crop, top, left)。用于竖排/合成图（Truecaller+收据）。"""
    if not boxes:
        return None
    h, w = img.shape[:2]
    xs = [float(p[0]) for b in boxes for p in b]
    ys = [float(p[1]) for b in boxes for p in b]
    x0 = max(0, int(min(xs) - w * pad_x))
    x1 = min(w, int(max(xs) + w * pad_x))
    y0 = max(0, int(min(ys) - h * pad_y))
    y1 = min(h, int(max(ys) + h * pad_y))
    if x1 - x0 < 40 or y1 - y0 < 40:
        return None
    crop = img[y0:y1, x0:x1]
    if crop.size == 0:
        return None
    return crop, float(y0), float(x0)


def _cdm_receipt_x_bounds(lines: List[OcrLine], img_w: int) -> tuple:
    """按已识别文字框估计收据左右边界，裁掉手/地面背景以免干扰 OCR。"""
    xs = [float(p[0]) for ln in lines if ln.box for p in ln.box]
    if not xs:
        return 0, img_w
    x0 = max(0, int(min(xs) - img_w * 0.02))
    x1 = min(img_w, int(max(xs) + img_w * 0.04))
    if x1 - x0 < img_w * 0.35:
        return 0, img_w
    return x0, x1


def _prepare_cdm_band_crops(img: np.ndarray, lines: List[OcrLine]) -> List[tuple]:
    """生成若干中间带裁剪：(crop, top, left)。

    NAWALAPI 类折痕凭条：全幅裁易被背景干扰；用 TRACE/TRANSACTION→NOTES
    锚定，限制在收据 x 范围内切细条，专打 ACCOUNT/CUSTOMER。
    """
    h, w = img.shape[:2]
    scale_y = _anchor_scale_y(float(h), lines)
    rx0, rx1 = _cdm_receipt_x_bounds(lines, w)

    out: List[tuple] = []
    seen = set()

    def _add_crop(crop, top: float, left: float) -> None:
        if crop is None or crop.size == 0:
            return
        key = (int(top) // 12, int(left) // 12, crop.shape[0] // 12, crop.shape[1] // 20)
        if key in seen:
            return
        seen.add(key)
        out.append((crop, float(top), float(left)))

    # 竖排/合成图：ACCOUNT/CUSTOMER/TRANSACTION 等锚点并集（含邻近纯数字行）
    party_boxes = _anchor_boxes(
        lines,
        [
            "account",
            "customer",
            "cardless",
            "transaction",
            "ransaction",
            "narration",
            "mobile",
        ],
    )
    if party_boxes:
        xs0 = min(p[0] for b in party_boxes for p in b)
        xs1 = max(p[0] for b in party_boxes for p in b)
        ys0 = min(p[1] for b in party_boxes for p in b)
        ys1 = max(p[1] for b in party_boxes for p in b)
        for ln in lines:
            if not re.search(r"\d{6,}", ln.text):
                continue
            cx = sum(p[0] for p in ln.box) / 4.0
            cy = sum(p[1] for p in ln.box) / 4.0
            if xs0 - 80 <= cx <= xs1 + 80 and ys0 - 80 <= cy <= ys1 + 120:
                party_boxes.append(ln.box)
        roi = _roi_from_boxes(img, party_boxes, pad_x=0.06, pad_y=0.05)
        if roi:
            _add_crop(*roi)

    y0_hits = _anchor_ys(lines, ["cardless", "transaction", "trace"])
    y1_hits = _anchor_ys(lines, ["narration", "mobile", "source of funds", "notes", "hotes", "value"])
    # TRACE 下方即 TRANSACTION/ACCOUNT；NOTES 上方结束中间段
    y_trace = min(_anchor_ys(lines, ["trace"]), default=None)
    y_txn = min(_anchor_ys(lines, ["transaction", "cardless"]), default=None)
    y_notes = min(_anchor_ys(lines, ["notes", "hotes", "value"]), default=None)
    y0 = None
    if y_txn is not None:
        y0 = y_txn * scale_y
    elif y_trace is not None:
        y0 = y_trace * scale_y + 40
    elif y0_hits:
        y0 = min(y0_hits) * scale_y
    y1 = None
    if y_notes is not None:
        y1 = y_notes * scale_y
    elif y1_hits:
        below = [y * scale_y for y in y1_hits if y0 is None or y * scale_y > y0 + 40]
        y1 = min(below) if below else min(y1_hits) * scale_y

    # 细条带优先：限制在收据宽度内，避免右手/地面进框
    strip_windows: List[tuple] = []
    if y0 is not None and y1 is not None and y1 > y0 + 80:
        gap0 = y0 + 20
        gap1 = y1 - 10
        strip_h = max(110.0, min(200.0, (gap1 - gap0) / 4.5))
        step = strip_h * 0.50
        y = gap0
        while y < gap1 - 60:
            strip_windows.append((y, min(gap1, y + strip_h)))
            y += step
        # 半段 / 整段放后：细条先跑，避免宽幅热敏区整段漏读
        strip_windows.append((gap0 + (gap1 - gap0) * 0.05, gap0 + (gap1 - gap0) * 0.55))
        strip_windows.append((gap0 + (gap1 - gap0) * 0.35, gap0 + (gap1 - gap0) * 0.95))
        strip_windows.append((gap0, gap1))
    else:
        for ya, yb in (
            (h * 0.36, h * 0.40),
            (h * 0.38, h * 0.42),
            (h * 0.40, h * 0.44),
            (h * 0.42, h * 0.55),
            (h * 0.35, h * 0.55),
            (h * 0.45, h * 0.65),
        ):
            strip_windows.append((ya, yb))

    # 中间字段在收据左~75%：裁掉右侧手/地面，对齐诊断 party_mid
    party_x1 = min(rx1, max(rx0 + int((rx1 - rx0) * 0.78), int(w * 0.62)))
    strip_out: List[tuple] = []
    strip_seen = set()
    for y_a, y_b in strip_windows:
        top = max(0, int(y_a))
        bottom = min(h, int(y_b))
        if bottom - top < 50:
            continue
        key = (top // 10, bottom // 10, rx0 // 20)
        if key in strip_seen:
            continue
        strip_seen.add(key)
        crop = img[top:bottom, rx0:party_x1]
        if crop.size:
            strip_out.append((crop, float(top), float(rx0)))
    out = strip_out + out

    windows: List[tuple] = []
    windows.extend(
        [
            (h * 0.34, h * 0.47),
            (h * 0.32, h * 0.50),
            (h * 0.30, h * 0.55),
            (h * 0.40, h * 0.68),
            (h * 0.55, h * 0.85),
        ]
    )
    if y0 is not None and y1 is not None and y1 > y0 + 60:
        span = y1 - y0
        windows.append((y0 + span * 0.10, y1 - span * 0.05))
        windows.append((y0 + 15, y1 - 5))

    for y_a, y_b in windows:
        top = max(0, int(y_a))
        bottom = min(h, int(y_b))
        if bottom - top < 40:
            continue
        _add_crop(img[top:bottom, rx0:party_x1], float(top), float(rx0))
    return out


def _prepare_cdm_amount_band_crops(img: np.ndarray, lines: List[OcrLine]) -> List[tuple]:
    """DEPOSIT AMOUNT / NOTES 面额表区域裁剪。

    诊断：右侧 AMOUNT 列 + 底部 LKR 旁 11,400 在紧裁下清晰；宽幅全图易漏。
    """
    h, w = img.shape[:2]
    out: List[tuple] = []
    seen = set()
    rx0, rx1 = _cdm_receipt_x_bounds(lines, w)

    def _add(crop, top: float, left: float) -> None:
        if crop is None or crop.size == 0:
            return
        key = (int(top) // 12, int(left) // 12, crop.shape[0] // 12)
        if key in seen:
            return
        seen.add(key)
        out.append((crop, float(top), float(left)))

    amt_boxes = _anchor_boxes(
        lines,
        [
            "deposit",
            "depusi",
            "amount",
            "mount",
            "notes",
            "hotes",
            "value",
            "lkr",
            "successful",
            "status",
        ],
    )
    # AMOUNT 列表头左缘：专裁右列（400 / 1,000 / 10,000 / 11,400）
    amount_xs = []
    notes_ys = []
    lkr_ys = []
    for ln in lines:
        low = ln.text.strip().lower()
        cy = _line_center_y(ln.box)
        if low.rstrip(":.") == "amount" or low.startswith("amount"):
            amount_xs.append(min(p[0] for p in ln.box))
        if _looks_like_notes_header_text(low) or low.startswith("value"):
            notes_ys.append(cy)
        if re.fullmatch(r"lkr", low) and cy > h * 0.55:
            lkr_ys.append(cy)
            amount_xs.append(min(p[0] for p in ln.box))

    # 总额数字比 AMOUNT 表头更靠左，少裁会只剩 ".00"
    col_x0 = int(min(amount_xs) - 220) if amount_xs else int(w * 0.42)
    col_x0 = max(rx0, min(col_x0, int(w * 0.55)))
    y_notes = min(notes_ys) if notes_ys else h * 0.65
    y_lkr = max(lkr_ys) if lkr_ys else h * 0.82

    # 右列：NOTES 表到页脚（诊断裁 notes_right / amt_lkr）
    for y_a, y_b, x_a in (
        (y_notes - 40, min(h, y_lkr + 180), col_x0),
        (y_notes - 20, min(h, y_notes + (h - y_notes) * 0.85), col_x0 - 40),
        (y_lkr - 80, min(h, y_lkr + 160), max(rx0, int(w * 0.35))),
        (y_lkr - 40, min(h, y_lkr + 120), col_x0 - 100),
        (max(0, y_lkr - 30), min(h, y_lkr + 100), max(rx0, int(w * 0.40))),
    ):
        top = max(0, int(y_a))
        bottom = min(h, int(y_b))
        x0 = max(0, int(x_a))
        if bottom - top < 36:
            continue
        _add(img[top:bottom, x0:rx1], float(top), float(x0))

    if amt_boxes:
        roi = _roi_from_boxes(img, amt_boxes, pad_x=0.10, pad_y=0.12)
        if roi:
            _add(*roi)

    for y_a, y_b, x_a in (
        (h * 0.65, h * 0.98, 0.45),
        (h * 0.70, h * 0.99, 0.50),
        (h * 0.75, h * 1.00, 0.40),
        (h * 0.58, h * 0.92, 0.48),
    ):
        top = max(0, int(y_a))
        bottom = min(h, int(y_b))
        x0 = max(rx0, int(w * x_a))
        if bottom - top < 40:
            continue
        _add(img[top:bottom, x0:rx1], float(top), float(x0))
    return out


def _looks_like_notes_header_text(text: str) -> bool:
    t = " ".join((text or "").lower().split()).strip(":.")
    return t in {"notes", "hotes", "hote"} or t.startswith(("notes", "hotes"))


def _prepare_cdm_header_band_crops(img: np.ndarray, lines: List[OcrLine]) -> List[tuple]:
    """TERMINAL ID / BRANCH：DATE-TIME 行右侧与银行名下方。"""
    h, w = img.shape[:2]
    rx0, rx1 = _cdm_receipt_x_bounds(lines, w)
    out: List[tuple] = []
    seen = set()

    def _add(crop, top: float, left: float) -> None:
        if crop is None or crop.size == 0:
            return
        key = (int(top) // 12, int(left) // 12, crop.shape[0] // 12)
        if key in seen:
            return
        seen.add(key)
        out.append((crop, float(top), float(left)))

    y_date = min(_anchor_ys(lines, ["date"]), default=None)
    y_time = min(_anchor_ys(lines, ["time", "tiwe"]), default=None)
    y_trace = min(_anchor_ys(lines, ["trace"]), default=None)
    y0 = min(v for v in (y_date, y_time) if v is not None) if (y_date or y_time) else h * 0.22
    y1 = y_trace if y_trace is not None else y0 + h * 0.12
    # TERMINAL 在 TIME 右侧（诊断裁 term）；上扩避免切掉 TERMINAL 标签
    x_term = int(w * 0.42)
    for ya, yb, xa in (
        (y0 - 60, y1 + 40, rx0),
        (y0 - 100, y1 + 40, x_term),
        (y0 - 140, y1 + 80, int(w * 0.38)),
        (max(0, y0 - h * 0.10), min(h, y1 + 20), int(w * 0.40)),
        (max(0, y0 - h * 0.08), y0 + 40, rx0),  # BRANCH 在 DATE 上方
        (h * 0.12, h * 0.32, rx0),
        (h * 0.15, h * 0.36, int(w * 0.40)),
    ):
        top = max(0, int(ya))
        bottom = min(h, int(yb))
        left = max(rx0, int(xa))
        if bottom - top < 40:
            continue
        _add(img[top:bottom, left:rx1], float(top), float(left))
    return out


def _cdm_band_prep_variants(crop_img: np.ndarray, heavy: bool = False) -> List[np.ndarray]:
    """复检预处理。默认轻量（原图+CLAHE+锐化）；heavy 才上二值，避免上百次空跑。"""
    out = [crop_img]
    if len(crop_img.shape) == 3:
        gray = cv2.cvtColor(crop_img, cv2.COLOR_BGR2GRAY)
    else:
        gray = crop_img
    clahe = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8))
    enhanced = clahe.apply(gray)
    out.append(enhanced)
    blur = cv2.GaussianBlur(enhanced, (0, 0), 1.0)
    sharp = cv2.addWeighted(enhanced, 1.6, blur, -0.6, 0)
    out.append(sharp)
    h_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 1))
    out.append(cv2.morphologyEx(sharp, cv2.MORPH_CLOSE, h_kernel, iterations=1))
    if not heavy:
        return out
    binary = cv2.adaptiveThreshold(
        enhanced, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 11
    )
    out.append(binary)
    out.append(cv2.morphologyEx(binary, cv2.MORPH_CLOSE, h_kernel, iterations=1))
    _, otsu = cv2.threshold(sharp, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    out.append(otsu)
    kernel = np.ones((2, 2), np.uint8)
    out.append(cv2.dilate(binary, kernel, iterations=1))
    out.append(cv2.bitwise_not(binary))
    return out


def _pad_crop_for_ocr(
    crop_img: np.ndarray, top: float, left: float, pad: int = 24
) -> tuple:
    """Paddle 检测器对无边距细条常漏字；白边 padding 后偏移回推。"""
    if crop_img is None or crop_img.size == 0:
        return crop_img, top, left
    if len(crop_img.shape) == 3:
        value = (255, 255, 255)
    else:
        value = 255
    padded = cv2.copyMakeBorder(
        crop_img, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=value
    )
    return padded, float(top) - pad, float(left) - pad


def _run_cdm_band_ocr(
    engine,
    crop_img: np.ndarray,
    top: float,
    left: float,
    scales: tuple,
    heavy: bool = False,
    stop_when: Optional[Callable[[List[OcrLine]], bool]] = None,
) -> List[OcrLine]:
    found: List[OcrLine] = []
    crop_img, top, left = _pad_crop_for_ocr(crop_img, top, left)
    parent_operation = current_operation()
    with operation(f"{parent_operation}:band"):
        for prep in _cdm_band_prep_variants(crop_img, heavy=heavy):
            for scale in scales:
                work = prep
                if scale != 1.0:
                    work = cv2.resize(
                        prep, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC
                    )
                raw = engine.recognize(work)
                found = dedup_lines(
                    found + _offset_ocr_lines(raw, dy=top, dx=left, scale=scale)
                )
                if stop_when is not None and stop_when(found):
                    return found
    return found


def _run_cdm_direct_line_windows(
    engine,
    img: np.ndarray,
    windows: List[tuple],
    prep_indices: tuple = (0, 1),
) -> List[OcrLine]:
    """对已知单行窗口跳过 detector，直接调用 Paddle recognition model。"""
    recognize_line = getattr(engine, "recognize_line", None)
    if not callable(recognize_line):
        return []
    h, w = img.shape[:2]
    found: List[OcrLine] = []
    parent_operation = current_operation()
    with operation(f"{parent_operation}:direct"):
        for x0, y0, x1, y1 in windows:
            left, right = max(0, int(x0)), min(w, int(x1))
            top, bottom = max(0, int(y0)), min(h, int(y1))
            if right - left < 40 or bottom - top < 24:
                continue
            crop = img[top:bottom, left:right]
            if crop.size == 0:
                continue
            # recognition-only 不需要 detector 的大白边；灰底实拍若补纯白框会产生强边框阶跃干扰淡墨点阵字。
            pad_y = max(2, min(10, int(crop.shape[0] * 0.08)))
            pad_x = max(4, min(16, int(crop.shape[0] * 0.14)))
            padded = cv2.copyMakeBorder(
                crop, pad_y, pad_y, pad_x, pad_x, cv2.BORDER_REPLICATE
            )
            ptop, pleft = float(top) - pad_y, float(left) - pad_x
            # 单行细裁使用更细粒度的局部 CLAHE(2.0, 4x4)，避免 8x8 + clip 3.0 放大纸纹噪点。
            if padded.shape[0] < 120:
                gray_line = (
                    cv2.cvtColor(padded, cv2.COLOR_BGR2GRAY)
                    if len(padded.shape) == 3
                    else padded
                )
                clahe_line = cv2.createCLAHE(
                    clipLimit=2.0, tileGridSize=(4, 4)
                ).apply(gray_line)
                if len(padded.shape) == 3:
                    clahe_line = cv2.cvtColor(clahe_line, cv2.COLOR_GRAY2BGR)
                preps = [padded, clahe_line]
            else:
                preps = _cdm_band_prep_variants(padded, heavy=False)[:2]
            for prep_index in prep_indices:
                if prep_index >= len(preps):
                    continue
                prep = preps[prep_index]
                raw = [
                    ln
                    for ln in recognize_line(prep)
                    if float(getattr(ln, "confidence", 0.0) or 0.0) >= 0.50
                ]
                found = dedup_lines(
                    found + _offset_ocr_lines(raw, dy=ptop, dx=pleft, scale=1.0)
                )
    return found


def _cdm_party_direct_windows(img: np.ndarray, lines: List[OcrLine]) -> List[tuple]:
    """TRANSACTION→NOTES 内固定字段行：ACCOUNT/CUSTOMER/NARRATION/MOBILE/SOURCE。"""
    h, w = img.shape[:2]
    rx0, rx1 = _cdm_receipt_x_bounds(lines, w)
    party_x1 = min(rx1, max(rx0 + int((rx1 - rx0) * 0.84), int(w * 0.66)))
    y_txn = min(
        _anchor_ys(lines, ["transaction", "cardless"]),
        default=min(_anchor_ys(lines, ["trace"]), default=h * 0.38) + h * 0.06,
    )
    y_notes = min(
        _anchor_ys(lines, ["notes", "hotes", "value"]),
        default=h * 0.71,
    )
    span = y_notes - y_txn
    if span < max(60.0, h * 0.07):
        span = h * 0.28
        y_notes = min(h, y_txn + span)
    # 单行直读不得夹入下一行；按票面缩放，兼容 1024px 远拍与 4096px 原图。
    half = max(14.0, min(68.0, span * 0.05))
    centers = (0.15, 0.28, 0.49, 0.69, 0.84)
    full_rows = [
        (rx0, y_txn + span * frac - half, party_x1, y_txn + span * frac + half)
        for frac in centers
    ]
    # 右侧值单独直读：尤其 SOURCE OF FUNDS: UNKNOWN，整行识别常只剩标签。
    value_x0 = rx0 + (party_x1 - rx0) * 0.45
    value_rows = [
        (
            value_x0,
            y_txn + span * frac - half,
            party_x1,
            y_txn + span * frac + half,
        )
        for frac in centers
    ]
    return full_rows + value_rows


def _cdm_amount_direct_windows(img: np.ndarray, lines: List[OcrLine]) -> List[tuple]:
    """NOTES 后右侧金额行：各面额小计、DEPOSIT AMOUNT、STATUS。"""
    h, w = img.shape[:2]
    rx0, rx1 = _cdm_receipt_x_bounds(lines, w)
    y_notes = min(
        _anchor_ys(lines, ["notes", "hotes", "value", "amount"]),
        default=h * 0.68,
    )
    left = max(rx0, int(w * 0.34))
    # 以票高归一化，覆盖 400/1000/10000、11,400 和状态行。
    offsets = (0.040, 0.065, 0.090, 0.132, 0.170)
    half = max(12.0, min(62.0, h * 0.0135))
    windows = [
        (left, y_notes + h * frac - half, rx1, y_notes + h * frac + half)
        for frac in offsets
    ]
    # 倾斜凭条的总额低于左侧 LKR；固定薄行会截掉千位数字。
    # 只锚定 NOTES 表下方的独立币种，避开表内各行的 LKR。
    currencies = [
        ln for ln in lines
        if re.fullmatch(r"(?i)\s*lkr\s*", ln.text)
        and _line_center_y(ln.box) > y_notes + h * 0.08
        and not _is_tall_box(ln.box)
    ]
    if currencies:
        anchor = max(currencies, key=lambda ln: _line_center_y(ln.box))
        cy = _line_center_y(anchor.box)
        x0 = max(left, max(p[0] for p in anchor.box) + w * 0.08)
        windows.append((x0, cy - h * 0.002, rx1, cy + h * 0.04))
    return windows


def _cdm_table_direct_windows(img: np.ndarray, lines: List[OcrLine]) -> List[tuple]:
    """按 NOTES/VALUE/AMOUNT 三列逐格直读，保留多行纸币明细。"""
    h, w = img.shape[:2]
    rx0, rx1 = _cdm_receipt_x_bounds(lines, w)
    header_lines = {}
    for ln in lines:
        key = ln.text.strip().lower().rstrip(": .")
        if _looks_like_notes_header_text(key):
            key = "notes"
        if key in {"notes", "value", "amount"} and key not in header_lines:
            header_lines[key] = ln

    if all(key in header_lines for key in ("notes", "value", "amount")):
        centers_x = {
            key: _line_center_x(header_lines[key].box)
            for key in ("notes", "value", "amount")
        }
        header_ys = {
            key: _line_center_y(header_lines[key].box)
            for key in ("notes", "value", "amount")
        }
    else:
        span = rx1 - rx0
        centers_x = {
            "notes": rx0 + span * 0.18,
            "value": rx0 + span * 0.43,
            "amount": rx0 + span * 0.78,
        }
        base_y = min(
            _anchor_ys(lines, ["notes", "hotes", "value", "amount"]),
            default=h * 0.68,
        )
        header_ys = {"notes": base_y, "value": base_y, "amount": base_y}

    b1 = (centers_x["notes"] + centers_x["value"]) / 2
    b2 = (centers_x["value"] + centers_x["amount"]) / 2
    x_windows = {
        "notes": (max(rx0, centers_x["notes"] - (b1 - centers_x["notes"]) * 0.9), b1),
        "value": (b1, b2),
        "amount": (b2, rx1),
    }
    base_header_y = header_ys["notes"]
    deposit_label_ys = [
        _line_center_y(ln.box)
        for ln in lines
        if "amount" in re.sub(r"[^a-z]", "", ln.text.lower())
        and any(
            token in re.sub(r"[^a-z]", "", ln.text.lower())
            for token in ("deposit", "eposit", "deposi")
        )
    ]
    table_end_y = (
        min(deposit_label_ys) - 2
        if deposit_label_ys
        else base_header_y + h * 0.18
    )
    qty_ys = sorted(
        _line_center_y(ln.box)
        for ln in lines
        if re.fullmatch(r"\s*\d{1,3}\s*", ln.text)
        and base_header_y + 5 < _line_center_y(ln.box) < table_end_y
        and _line_center_x(ln.box) < b1
    )
    unique_qty_ys = []
    for y in qty_ys:
        if not unique_qty_ys or abs(y - unique_qty_ys[-1]) > max(4.0, h * 0.006):
            unique_qty_ys.append(y)
    if unique_qty_ys:
        row_offsets = [y - base_header_y for y in unique_qty_ys[:8]]
    else:
        row_offsets = [h * frac for frac in (0.040, 0.065, 0.090)]

    half = max(10.0, min(56.0, h * 0.012))
    windows = []
    for offset in row_offsets:
        for key in ("notes", "value", "amount"):
            center_y = header_ys[key] + offset
            x0, x1 = x_windows[key]
            windows.append((x0, center_y - half, x1, center_y + half))
    return windows


def _cdm_header_direct_windows(img: np.ndarray, lines: List[OcrLine]) -> List[tuple]:
    """DATE/TIME/TERMINAL 的值行分三列直读，避免 17:00 噪声抢占 08:03。"""
    h, w = img.shape[:2]
    rx0, rx1 = _cdm_receipt_x_bounds(lines, w)
    # DATE and its value can merge into one tall detection. Read the lower
    # part again only when it is aligned with the TIME/TRACE header.
    damaged_date_windows = []
    time_lines = [ln for ln in lines if _norm_main_label(ln.text) == "time"]
    trace_lines = [ln for ln in lines if _norm_main_label(ln.text) == "trace"]
    if time_lines and trace_lines:
        time_line = min(time_lines, key=lambda ln: _line_center_y(ln.box))
        trace_y = min(_line_center_y(ln.box) for ln in trace_lines)
        for line in lines:
            text = line.text.strip()
            if not re.fullmatch(r"(?i)\d{1,2}[a-z0-9./-]{1,5}/\d{2,4}", text):
                continue
            left, right = min(p[0] for p in line.box), max(p[0] for p in line.box)
            top, bottom = min(p[1] for p in line.box), max(p[1] for p in line.box)
            height = bottom - top
            if (height < 45 or right > min(p[0] for p in time_line.box) + 20
                    or abs(_line_center_y(line.box) - _line_center_y(time_line.box)) > max(120.0, height * 1.5)
                    or bottom > trace_y):
                continue
            damaged_date_windows.append((left - 15, top + height * 0.35, right + 10, bottom + 5))
    if damaged_date_windows:
        return damaged_date_windows + _cdm_header_standard_windows(img, lines)
    return _cdm_header_standard_windows(img, lines)


def _cdm_header_label_role(text: str) -> Optional[str]:
    norm = _norm_main_label(text)
    if norm in {"date", "daie", "dati", "daii", "datee", "oate"}:
        return "date"
    if norm in {"time", "tiwe", "timi", "timl", "fime", "fiml", "1imi", "iimi"}:
        return "time"
    if norm in {"terminalid", "terminal"} or re.fullmatch(
        r"[tfhie]?erminal(?:[it1s]?[do0s])?", norm
    ):
        return "terminal"
    return None


def _cdm_header_standard_windows(img: np.ndarray, lines: List[OcrLine]) -> List[tuple]:
    """Default date/time/terminal column windows."""
    h, w = img.shape[:2]
    rx0, rx1 = _cdm_receipt_x_bounds(lines, w)
    labels = [
        ln
        for ln in lines
        if _cdm_header_label_role(ln.text) is not None
    ]
    label_bottoms = [max(p[1] for p in ln.box) for ln in labels]
    trace_boxes = [
        ln.box
        for ln in lines
        if _norm_main_label(ln.text) in {"trace", "tace", "trac", "irac", "track"}
    ]
    y_trace = min(_anchor_ys(lines, ["trace", "tace"]), default=h * 0.37)
    trace_top = min(
        (min(p[1] for p in box) for box in trace_boxes),
        default=y_trace - max(10.0, h * 0.015),
    )
    # 各列标签有倾斜，取最早底边并上扩，避免切掉 08:03 / TERMINAL 首行。
    y0 = min(label_bottoms, default=y_trace - h * 0.075) - 15
    # TRACE 数值在标签上方，至少留约 2% 票高间隔，避免和 TIME 合成一行。
    y1 = y_trace - max(10.0, h * 0.02)
    if y1 - y0 < 50:
        y0, y1 = y_trace - h * 0.07, y_trace - 10
    date_lines = [ln for ln in labels if _cdm_header_label_role(ln.text) == "date"]
    time_lines = [ln for ln in labels if _cdm_header_label_role(ln.text) == "time"]
    term_lines = [ln for ln in labels if _cdm_header_label_role(ln.text) == "terminal"]
    if date_lines and time_lines:
        def _col_y_span(col_labels: List[OcrLine], top_frac: float, h_mult: float) -> tuple[float, float]:
            best_lbl = max(
                col_labels,
                key=lambda ln: float(getattr(ln, "confidence", 0.0) or 0.0),
            )
            ly0 = min(p[1] for p in best_lbl.box)
            ly1 = max(p[1] for p in best_lbl.box)
            lh = max(16.0, ly1 - ly0)
            cy0 = ly0 + top_frac * lh
            cy1 = min(trace_top - 2.0, cy0 + h_mult * lh)
            if cy1 - cy0 < 24.0:
                cy1 = cy0 + max(28.0, lh)
            return cy0, cy1

        d_lbl = max(date_lines, key=lambda ln: float(getattr(ln, "confidence", 0.0) or 0.0))
        t_lbl = max(time_lines, key=lambda ln: float(getattr(ln, "confidence", 0.0) or 0.0))
        d_x0, d_x1 = min(p[0] for p in d_lbl.box), max(p[0] for p in d_lbl.box)
        t_x0, t_x1 = min(p[0] for p in t_lbl.box), max(p[0] for p in t_lbl.box)
        d_w = max(24.0, d_x1 - d_x0)
        t_w = max(24.0, t_x1 - t_x0)
        date_cx = _line_center_x(d_lbl.box)
        time_cx = _line_center_x(t_lbl.box)
        gap = max(w * 0.08, time_cx - date_cx)
        boundary = (date_cx + time_cx) / 2

        dy0, dy1 = _col_y_span(date_lines, 0.72, 1.25)
        dx0 = max(rx0, d_x0 - 0.18 * d_w)
        dx1 = min(t_x0 - 0.15 * d_w, d_x0 + 1.83 * d_w)
        if dx1 - dx0 < 40.0:
            dx0, dx1 = max(rx0, date_cx - gap * 0.55), boundary

        ty0, ty1 = _col_y_span(time_lines, 0.68, 0.96)
        tx0 = max(rx0, t_x0 - 0.10 * t_w)
        tx1 = min(rx1, t_x0 + 1.30 * t_w)
        if tx1 - tx0 < 40.0:
            tx0, tx1 = boundary, min(rx1, time_cx + gap * 0.65)

        if term_lines:
            m_lbl = max(term_lines, key=lambda ln: float(getattr(ln, "confidence", 0.0) or 0.0))
            m_x0, m_x1 = min(p[0] for p in m_lbl.box), max(p[0] for p in m_lbl.box)
            m_w = max(40.0, m_x1 - m_x0)
            my0, my1 = _col_y_span(term_lines, 0.74, 1.02)
            mx0 = max(rx0, m_x0 - 0.06 * m_w)
            mx1 = min(rx1, m_x1 + 0.04 * m_w)
        else:
            my0, my1 = ty0, ty1
            mx0 = max(rx0, time_cx + gap * 0.50)
            mx1 = min(rx1, time_cx + gap * 1.85)

        return [
            (dx0, dy0, dx1, dy1),
            (tx0, ty0, tx1, ty1),
            (mx0, my0, mx1, my1),
        ]
    span_x = rx1 - rx0
    cuts = (0.0, 0.27, 0.50, 1.0)
    return [
        (rx0 + span_x * cuts[i], y0, rx0 + span_x * cuts[i + 1], y1)
        for i in range(3)
    ]


def _cdm_branch_direct_windows(img: np.ndarray, lines: List[OcrLine]) -> List[tuple]:
    """银行名下、DATE 上方的网点行（如 NAWALAPI-CRM1 BR）。"""
    h, w = img.shape[:2]
    rx0, rx1 = _cdm_receipt_x_bounds(lines, w)
    y_date = min(_anchor_ys(lines, ["date"]), default=h * 0.31)
    half = max(12.0, min(68.0, h * 0.014))
    span_x = rx1 - rx0
    # 不同拍摄留白比例不同，网点行距 DATE 约 4.5%–9.5% 票高。
    return [
        (
            rx0 + span_x * 0.16,
            y_date - h * frac - half,
            rx0 + span_x * 0.84,
            y_date - h * frac + half,
        )
        for frac in (0.045, 0.070, 0.095)
    ]


def _norm_main_label(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def _priority_cdm_party_crops(img: np.ndarray, lines: List[OcrLine]) -> List[tuple]:
    """优先中高裁：TRANSACTION→NOTES 整段（诊断 party_mid），Paddle 需要上下文。"""
    h, w = img.shape[:2]
    rx0, rx1 = _cdm_receipt_x_bounds(lines, w)
    party_x1 = min(rx1, max(rx0 + int((rx1 - rx0) * 0.82), int(w * 0.65)))
    y_txn = min(_anchor_ys(lines, ["transaction", "cardless", "trace"]), default=h * 0.35)
    y_notes = min(_anchor_ys(lines, ["notes", "hotes", "value"]), default=h * 0.70)
    y0 = max(0, int(y_txn - 20))
    y1 = min(h, int(y_notes + 10))
    out: List[tuple] = []
    if y1 - y0 >= 80:
        # 整段 + 上半（ACCOUNT/CUSTOMER 常在 TRANSACTION 下 0–55%）
        for ya, yb in (
            (y0, y1),
            (y0, y0 + int((y1 - y0) * 0.55)),
            (y0 + int((y1 - y0) * 0.15), y0 + int((y1 - y0) * 0.70)),
        ):
            crop = img[ya:yb, rx0:party_x1]
            if crop.size:
                out.append((crop, float(ya), float(rx0)))
    return out


def _priority_cdm_amount_crops(img: np.ndarray, lines: List[OcrLine]) -> List[tuple]:
    """优先右列 AMOUNT + 底部 LKR 总额（诊断 notes_right / amt_lkr）。

    注意：11,400 / 10,000 左缘常比 AMOUNT 表头更靠左，col 起点须再左移。
    """
    h, w = img.shape[:2]
    rx0, rx1 = _cdm_receipt_x_bounds(lines, w)
    y_notes = min(_anchor_ys(lines, ["notes", "hotes", "value", "amount"]), default=h * 0.65)
    amount_lefts = [
        min(p[0] for p in ln.box)
        for ln in lines
        if ln.text.strip().lower().rstrip(":.").startswith("amount")
    ]
    # 表头左缘再左偏，避免裁掉 10,000 / 11,400 千位
    col_x0 = int(min(amount_lefts) - 220) if amount_lefts else int(w * 0.42)
    col_x0 = max(rx0, min(col_x0, int(w * 0.55)))
    y0 = max(0, int(y_notes - 30))
    out: List[tuple] = []
    for ya, yb, xa in (
        (y0, h, col_x0),
        (y0, min(h, y0 + int(h * 0.28)), col_x0),
        (int(h * 0.70), h, max(rx0, int(w * 0.32))),
        (int(h * 0.78), h, max(rx0, col_x0 - 120)),
        (int(h * 0.78), h, max(rx0, int(w * 0.38))),
    ):
        top, bottom = max(0, ya), min(h, yb)
        left = max(0, xa)
        if bottom - top < 40:
            continue
        crop = img[top:bottom, left:rx1]
        if crop.size:
            out.append((crop, float(top), float(left)))
    return out


def _probe_cdm_result(
    base_lines: List[OcrLine], extras: List[OcrLine], pass_name: str
):
    probe = dedup_lines(base_lines + extras)
    with stage("field_extraction", pass_name=pass_name, line_count=len(probe)):
        return extract(probe, include_lines=False)


def _cdm_amount_fields_complete(
    base_lines: List[OcrLine], extras: List[OcrLine]
) -> bool:
    result = _probe_cdm_result(base_lines, extras, "cdm_amount_early_stop")
    if _cdm_missing_deposit_amount(result, base_lines + extras):
        return False
    headers = {
        (
            "notes"
            if _looks_like_notes_header_text(
                ln.text.strip().lower().rstrip(": .")
            )
            else ln.text.strip().lower().rstrip(": .")
        )
        for ln in base_lines
    }
    if {"notes", "value", "amount"}.issubset(headers):
        fields = result.fields or {}
        return (
            bool(result.deposit_breakdown)
            and all(fields.get(key) for key in ("NOTES", "VALUE", "AMOUNT"))
        )
    return True


def _ocr_cdm_party_band_legacy(
    engine, img: np.ndarray, lines: List[OcrLine]
) -> List[OcrLine]:
    found = _run_cdm_direct_line_windows(
        engine, img, _cdm_party_direct_windows(img, lines)
    )
    if _has_strong_cdm_account(found):
        return found
    for crop, top, left in _priority_cdm_party_crops(img, lines):
        found = dedup_lines(
            found
            + _run_cdm_band_ocr(
                engine, crop, top, left, (1.5, 2.0, 2.5)
            )
        )
        if _has_strong_cdm_account(found):
            return found
    for crop, top, left in _prepare_cdm_band_crops(img, lines)[:10]:
        scales = (2.0, 2.5) if crop.shape[0] < 220 else (1.5, 2.0)
        found = dedup_lines(
            found + _run_cdm_band_ocr(engine, crop, top, left, scales)
        )
        if _has_strong_cdm_account(found):
            return found
    if not _has_strong_cdm_account(found):
        for crop, top, left in _priority_cdm_party_crops(img, lines)[:2]:
            found = dedup_lines(
                found
                + _run_cdm_band_ocr(
                    engine,
                    crop,
                    top,
                    left,
                    (2.0, 2.5),
                    heavy=True,
                )
            )
            if _has_strong_cdm_account(found):
                return found
    return found


def _ocr_cdm_amount_band_legacy(
    engine, img: np.ndarray, lines: List[OcrLine]
) -> List[OcrLine]:
    found = _run_cdm_direct_line_windows(
        engine,
        img,
        _cdm_amount_direct_windows(img, lines)
        + _cdm_table_direct_windows(img, lines),
    )
    if _has_cdm_deposit_amount_text(found):
        return found
    for crop, top, left in _priority_cdm_amount_crops(img, lines):
        found = dedup_lines(
            found
            + _run_cdm_band_ocr(
                engine, crop, top, left, (1.5, 2.0, 2.5)
            )
        )
        if _has_cdm_deposit_amount_text(found):
            return found
    for crop, top, left in _prepare_cdm_amount_band_crops(img, lines)[:8]:
        found = dedup_lines(
            found
            + _run_cdm_band_ocr(engine, crop, top, left, (2.0, 2.5))
        )
        if _has_cdm_deposit_amount_text(found):
            return found
    if not _has_cdm_deposit_amount_text(found):
        for crop, top, left in _priority_cdm_amount_crops(img, lines)[:2]:
            found = dedup_lines(
                found
                + _run_cdm_band_ocr(
                    engine,
                    crop,
                    top,
                    left,
                    (2.0, 2.5),
                    heavy=True,
                )
            )
            if _has_cdm_deposit_amount_text(found):
                return found
    return found


def _ocr_cdm_header_band_legacy(
    engine, img: np.ndarray, lines: List[OcrLine]
) -> List[OcrLine]:
    found = _run_cdm_direct_line_windows(
        engine,
        img,
        _cdm_header_direct_windows(img, lines)
        + _cdm_branch_direct_windows(img, lines),
    )
    if _has_cdm_terminal_text(found):
        return found
    for crop, top, left in _prepare_cdm_header_band_crops(img, lines)[:6]:
        found = dedup_lines(
            found
            + _run_cdm_band_ocr(
                engine, crop, top, left, (1.5, 2.0, 2.5)
            )
        )
        if _has_cdm_terminal_text(found):
            return found
    return found


def _ocr_cdm_party_band(engine, img, lines: List[OcrLine]) -> List[OcrLine]:
    """对 CDM 的 TRANSACTION~NARRATION 中间带二次 OCR，补账号/户名。"""
    if not get_settings().cdm_adaptive_early_stop:
        return _ocr_cdm_party_band_legacy(engine, img, lines)
    windows = _cdm_party_direct_windows(img, lines)
    found = _run_cdm_direct_line_windows(
        engine, img, windows, prep_indices=(0,)
    )
    if not _cdm_missing_party_fields(
        _probe_cdm_result(lines, found, "cdm_party_direct_raw")
    ):
        return found
    found = dedup_lines(
        found
        + _run_cdm_direct_line_windows(
            engine, img, windows, prep_indices=(1,)
        )
    )
    if not _cdm_missing_party_fields(
        _probe_cdm_result(lines, found, "cdm_party_direct_clahe")
    ):
        return found
    # 两种直读均未补齐户名时，沿用旧版“强账号即可停止”的门槛；
    # 不为单个缺失字段触发数百次 detector OCR。
    if _has_strong_cdm_account(found):
        return found

    def complete(extras: List[OcrLine]) -> bool:
        return _has_strong_cdm_account(found + extras)

    # 1) 中高优先裁 + 轻量预处理（原先细条×重预处理把账号跑丢且极慢）
    for crop, top, left in _priority_cdm_party_crops(img, lines):
        found = dedup_lines(
            found
            + _run_cdm_band_ocr(
                engine,
                crop,
                top,
                left,
                (1.5, 2.0, 2.5),
                stop_when=complete,
            )
        )
        if complete([]):
            return found
    # 2) 细条/宽窗兜底，仍限轻量
    for crop, top, left in _prepare_cdm_band_crops(img, lines)[:10]:
        scales = (2.0, 2.5) if crop.shape[0] < 220 else (1.5, 2.0)
        found = dedup_lines(
            found
            + _run_cdm_band_ocr(
                engine, crop, top, left, scales, stop_when=complete
            )
        )
        if complete([]):
            return found
    # 3) 仍无强账号时，对优先裁加重预处理一次
    if not _has_strong_cdm_account(found):
        for crop, top, left in _priority_cdm_party_crops(img, lines)[:2]:
            found = dedup_lines(
                found
                + _run_cdm_band_ocr(
                    engine,
                    crop,
                    top,
                    left,
                    (2.0, 2.5),
                    heavy=True,
                    stop_when=complete,
                )
            )
            if complete([]):
                return found
    return found


def _ocr_cdm_amount_band(engine, img, lines: List[OcrLine]) -> List[OcrLine]:
    """复检 CDM DEPOSIT AMOUNT / 面额表区域。"""
    if not get_settings().cdm_adaptive_early_stop:
        return _ocr_cdm_amount_band_legacy(engine, img, lines)
    windows = (
        _cdm_amount_direct_windows(img, lines)
        + _cdm_table_direct_windows(img, lines)
    )
    found = _run_cdm_direct_line_windows(
        engine, img, windows, prep_indices=(0,)
    )
    if _cdm_amount_fields_complete(lines, found):
        return found
    found = dedup_lines(
        found
        + _run_cdm_direct_line_windows(
            engine, img, windows, prep_indices=(1,)
        )
    )
    if _cdm_amount_fields_complete(lines, found):
        return found
    # 完整表格未恢复时沿用旧版总额门槛，避免为了表格单元格进入重型风暴。
    if _has_cdm_deposit_amount_text(found):
        return found

    def complete(extras: List[OcrLine]) -> bool:
        return _has_cdm_deposit_amount_text(found + extras)

    for crop, top, left in _priority_cdm_amount_crops(img, lines):
        found = dedup_lines(
            found
            + _run_cdm_band_ocr(
                engine,
                crop,
                top,
                left,
                (1.5, 2.0, 2.5),
                stop_when=complete,
            )
        )
        if complete([]):
            return found
    for crop, top, left in _prepare_cdm_amount_band_crops(img, lines)[:8]:
        found = dedup_lines(
            found
            + _run_cdm_band_ocr(
                engine, crop, top, left, (2.0, 2.5), stop_when=complete
            )
        )
        if complete([]):
            return found
    if not _has_cdm_deposit_amount_text(found):
        for crop, top, left in _priority_cdm_amount_crops(img, lines)[:2]:
            found = dedup_lines(
                found
                + _run_cdm_band_ocr(
                    engine,
                    crop,
                    top,
                    left,
                    (2.0, 2.5),
                    heavy=True,
                    stop_when=complete,
                )
            )
            if complete([]):
                return found
    return found


def _has_cdm_terminal_text(lines: List[OcrLine]) -> bool:
    blob = " ".join(ln.text for ln in lines)
    if re.search(r"(?i)terminal", blob):
        return True
    return any(
        re.fullmatch(r"[A-Z]{1,3}[A-Z0-9]{5,12}", ln.text.strip().upper())
        for ln in lines
    )


def _ocr_cdm_header_band(engine, img, lines: List[OcrLine]) -> List[OcrLine]:
    """复检 DATE / TIME / TERMINAL ID / BRANCH。"""
    if not get_settings().cdm_adaptive_early_stop:
        return _ocr_cdm_header_band_legacy(engine, img, lines)
    header_wins = _cdm_header_direct_windows(img, lines)
    windows = header_wins + _cdm_branch_direct_windows(img, lines)
    found = _run_cdm_direct_line_windows(
        engine, img, windows, prep_indices=(0, 1)
    )
    # DATE 首字符紧贴左裁剪边时易落入 CNN 左零填充感受野（如 27 误读为 20/21）；
    # 用更宽水平边缘复制（px=20）补读一次 DATE 单行窗，让高置信真值胜出。
    recognize_line = getattr(engine, "recognize_line", None)
    if header_wins and callable(recognize_line):
        h, w = img.shape[:2]
        # 原有读法：首个 DATE 窗（可能是 damaged 窗）+ 水平 px=20 边缘复制，保持不变（修复 27->21）。
        ox0, oy0, ox1, oy1 = header_wins[0]
        oleft, oright = max(0, int(ox0)), min(w, int(ox1))
        otop, obottom = max(0, int(oy0)), min(h, int(oy1))
        if oright - oleft >= 40 and obottom - otop >= 24:
            ocrop = img[otop:obottom, oleft:oright]
            if ocrop.size > 0:
                found = dedup_lines(
                    found
                    + _offset_ocr_lines(
                        recognize_line(
                            cv2.copyMakeBorder(ocrop, 4, 4, 20, 20, cv2.BORDER_REPLICATE)
                        ),
                        dy=float(otop) - 4,
                        dx=float(oleft) - 20,
                        scale=1.0,
                    )
                )
        # 追加：若标准 1.25x 窗口仍未读出有效年份，再用 1.40x + CLAHE 放大读一次 DATE
        # （避免 29/12/26 的 6 底部被切掉而误读成 20；正常情况不触发，避免影响 27/12/26）。
        pre_probe = _probe_cdm_result(lines, found, "cdm_header_pre_clahe")
        pre_year_m = re.match(r"^\s*(20\d{2})[-/]", str((pre_probe.fields or {}).get("DATE") or ""))
        need_tall_date = not (pre_probe.fields or {}).get("DATE") or (
            pre_year_m is not None and int(pre_year_m.group(1)) < time.localtime().tm_year - 1
        )
        std_wins = _cdm_header_standard_windows(img, lines)
        dx0, dy0, dx1, dy1 = std_wins[0] if std_wins else header_wins[0]
        if need_tall_date:
            dy1 = min(float(h), dy0 + (dy1 - dy0) * (1.40 / 1.25))
        left, right = max(0, int(dx0)), min(w, int(dx1))
        top, bottom = max(0, int(dy0)), min(h, int(dy1))
        if need_tall_date and right - left >= 40 and bottom - top >= 24:
            dcrop = img[top:bottom, left:right]
            if dcrop.size > 0:
                for sc in (1.0, 2.5):
                    scaled_d = (
                        cv2.resize(
                            dcrop, None, fx=sc, fy=sc, interpolation=cv2.INTER_CUBIC
                        )
                        if sc != 1.0
                        else dcrop
                    )
                    py_d = int(round(6 * sc))
                    px_d = int(round(16 * sc))
                    wide_pad = cv2.copyMakeBorder(
                        scaled_d, py_d, py_d, px_d, px_d, cv2.BORDER_REPLICATE
                    )
                    g_d = (
                        cv2.cvtColor(wide_pad, cv2.COLOR_BGR2GRAY)
                        if len(wide_pad.shape) == 3
                        else wide_pad
                    )
                    cl_d = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(4, 4)).apply(g_d)
                    if len(wide_pad.shape) == 3:
                        cl_d = cv2.cvtColor(cl_d, cv2.COLOR_GRAY2BGR)
                    candidates_d = [wide_pad, cl_d] if sc == 1.0 else [cl_d]
                    for cand_img in candidates_d:
                        raw_d = [
                            ln
                            for ln in recognize_line(cand_img)
                            if float(getattr(ln, "confidence", 0.0) or 0.0) >= 0.50
                        ]
                        found = dedup_lines(
                            found
                            + _offset_ocr_lines(
                                raw_d,
                                dy=float(top) - 6.0,
                                dx=float(left) - 16.0,
                                scale=sc,
                            )
                        )
    direct_probe = _probe_cdm_result(lines, found, "cdm_header_direct")
    if not (direct_probe.fields or {}).get("TRACE") and callable(recognize_line):
        trace_lbls = [
            ln for ln in lines
            if _norm_main_label(ln.text) in {"trace", "tace", "trac", "irac", "track"}
        ]
        if trace_lbls:
            tl = max(trace_lbls, key=lambda ln: float(getattr(ln, "confidence", 0.0) or 0.0))
            tl_x1 = max(p[0] for p in tl.box)
            tl_w = max(24.0, tl_x1 - min(p[0] for p in tl.box))
            tl_y0, tl_y1 = min(p[1] for p in tl.box), max(p[1] for p in tl.box)
            tl_h = max(16.0, tl_y1 - tl_y0)
            h_img, w_img = img.shape[:2]
            tx0 = max(0, int(tl_x1 + tl_w * 0.4))
            tx1 = min(w_img, int(tl_x1 + tl_w * 3.0))
            ty0 = max(0, int(tl_y0 - tl_h * 0.3))
            ty1 = min(h_img, int(tl_y1 + tl_h * 0.3))
            if tx1 - tx0 >= 30 and ty1 - ty0 >= 18:
                tcrop = img[ty0:ty1, tx0:tx1]
                if tcrop.size > 0:
                    tpad = cv2.copyMakeBorder(tcrop, 6, 6, 12, 12, cv2.BORDER_REPLICATE)
                    traw = [
                        ln for ln in recognize_line(tpad)
                        if float(getattr(ln, "confidence", 0.0) or 0.0) >= 0.50
                    ]
                    found = dedup_lines(
                        found + _offset_ocr_lines(traw, dy=float(ty0) - 6.0, dx=float(tx0) - 12.0, scale=1.0)
                    )
                    direct_probe = _probe_cdm_result(lines, found, "cdm_header_trace")
    if not _cdm_missing_header_fields(direct_probe):
        return found
    # 若四个票头字段均已有值（仅因 DATE 年份偏旧触发了上面的单行放大 CLAHE 复检），不再进入耗时的 6 窗检测器循环。
    if all((direct_probe.fields or {}).get(k) for k in ("DATE", "TIME", "TERMINAL ID", "BRANCH")):
        return found

    def complete(extras: List[OcrLine]) -> bool:
        probe = _probe_cdm_result(
            lines, found + extras, "cdm_header_band_complete"
        )
        return not _cdm_missing_header_fields(probe)

    for crop, top, left in _prepare_cdm_header_band_crops(img, lines)[:6]:
        found = dedup_lines(
            found
            + _run_cdm_band_ocr(
                engine,
                crop,
                top,
                left,
                (1.5, 2.0, 2.5),
                stop_when=complete,
            )
        )
        if complete([]):
            return found
    return found


def _variant_img(variants: List[dict], name: str):
    for v in variants:
        if v.get("name") == name:
            return v["img"]
    return variants[0]["img"]


def _boc_missing_hero_amount(result) -> bool:
    """BOC Transaction Details 已识别但漏了顶部大额 Transfer Amount。"""
    fields = result.fields or {}
    if not fields.get("Receiver's Account No") and not fields.get("Sender's Account No"):
        return False
    if fields.get("Transfer Amount"):
        return False
    if result.amount is None:
        return True
    fee = _parse_money(fields["Fees & Charges"]) if fields.get("Fees & Charges") else None
    if fee is not None and abs(result.amount - fee) < 0.01:
        return True
    return False


def _has_boc_hero_amount_text(lines: List[OcrLine], fee_hint: Optional[float] = None) -> bool:
    for ln in lines:
        low = ln.text.lower()
        if "fee" in low or "charge" in low:
            continue
        if not re.search(r"(?i)\blkr\b", ln.text) and not re.search(
            r"\d{1,3}(?:,\d{3})+\.\d{2}|\d+\.\d{2}", ln.text
        ):
            continue
        m = _parse_money(ln.text)
        if m is None or m < 100:
            continue
        if fee_hint is not None and abs(m - fee_hint) < 0.01:
            continue
        return True
    return False


def _boc_amount_band_windows(img: np.ndarray, lines: List[OcrLine]) -> List[tuple]:
    """标题到 Receiver 之间的多个裁剪窗；(crop, top, left)。"""
    h, w = img.shape[:2]
    scale_y = _anchor_scale_y(float(h), lines)
    y0 = h * 0.06
    y1 = h * 0.30
    for ln in lines:
        low = ln.text.lower()
        if "transaction detail" in low:
            y0 = max(p[1] for p in ln.box) * scale_y
        if "receiver" in low and "account" in low:
            y1 = min(y1, min(p[1] for p in ln.box) * scale_y)
    if y1 <= y0 + 30:
        y0, y1 = h * 0.08, h * 0.28
    windows = [
        # 全宽标题~Receiver
        (y0, y1, w * 0.05, w * 0.95),
        # 居中大额（避开右上反光）
        (y0, y1, w * 0.15, w * 0.85),
        (y0 + (y1 - y0) * 0.1, y0 + (y1 - y0) * 0.85, w * 0.20, w * 0.80),
        # 固定比例兜底
        (h * 0.08, h * 0.28, w * 0.12, w * 0.88),
        (h * 0.10, h * 0.26, w * 0.18, w * 0.82),
    ]
    out = []
    seen = set()
    for ya, yb, xa, xb in windows:
        top = max(0, int(ya))
        bottom = min(h, int(yb))
        left = max(0, int(xa))
        right = min(w, int(xb))
        if bottom - top < 30 or right - left < 40:
            continue
        key = (top // 10, bottom // 10, left // 20)
        if key in seen:
            continue
        seen.add(key)
        crop = img[top:bottom, left:right]
        if crop.size:
            out.append((crop, float(top), float(left)))
    return out


def _boc_amount_prep_variants(crop_img: np.ndarray) -> List[np.ndarray]:
    """抗反光预处理：CLAHE、压高光、提蓝字、二值。"""
    out = [crop_img]
    if len(crop_img.shape) == 3:
        bgr = crop_img
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        # BOC 金额多为蓝色大字：强化 B 通道
        b, g, r = cv2.split(bgr)
        blue_emph = cv2.addWeighted(b, 1.4, gray, -0.2, 0)
        out.append(blue_emph)
        hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
        # 压掉过曝反光后再 OCR
        v = hsv[:, :, 2]
        v = np.clip(v, 0, 220).astype(np.uint8)
        hsv2 = hsv.copy()
        hsv2[:, :, 2] = v
        out.append(cv2.cvtColor(hsv2, cv2.COLOR_HSV2BGR))
    else:
        gray = crop_img
    clahe = cv2.createCLAHE(clipLimit=3.5, tileGridSize=(8, 8))
    enhanced = clahe.apply(gray)
    out.append(enhanced)
    binary = cv2.adaptiveThreshold(
        enhanced, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 9
    )
    out.append(binary)
    out.append(cv2.bitwise_not(binary))
    return out


def _ocr_boc_amount_band(engine, img, lines: List[OcrLine]) -> List[OcrLine]:
    """复检 BOC Transaction Details 顶部大额（标题 ~ Receiver's Account 之间）。"""
    found: List[OcrLine] = []

    def _run(crop_img: np.ndarray, top: float, left: float, scale: float) -> List[OcrLine]:
        work = crop_img
        if scale != 1.0:
            work = cv2.resize(
                crop_img, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC
            )
        raw = engine.recognize(work)
        return _offset_ocr_lines(raw, dy=top, dx=left, scale=scale)

    for crop, top, left in _boc_amount_band_windows(img, lines):
        for prep in _boc_amount_prep_variants(crop):
            for scale in (1.0, 2.0, 2.5):
                found = dedup_lines(found + _run(prep, top, left, scale))
                if _has_boc_hero_amount_text(found):
                    return found
    return found


def _ntb_needs_description_band(result, lines: List[OcrLine]) -> bool:
    """NTB Description 仍粘 Nations 水印（NatiPU8QAW / 3 Nat PU8QAW）时复检。"""
    if (result.bank or "").lower() != "ntb":
        return False
    desc = (result.fields or {}).get("Description") or ""
    # 已是干净短码（PU8QAW）或无水印正文则跳过
    if desc and not _ntb_description_contaminated(desc):
        return False
    if _ntb_description_contaminated(desc):
        return True
    for ln in lines:
        t = ln.text.strip()
        if re.match(r"(?i)^(?:\d+\s*)?(?:nati|nat|nations?).+\d", t):
            return True
    return False


def _has_clean_ntb_description(lines: List[OcrLine]) -> bool:
    for ln in lines:
        if _is_ntb_watermark_text(ln.text):
            continue
        scrubbed = _scrub_ntb_watermark_glue(ln.text)
        if not scrubbed or _ntb_description_contaminated(scrubbed):
            continue
        if _is_ntb_description_code(scrubbed):
            return True
        if re.fullmatch(r"[A-Za-z][A-Za-z\s.'-]{1,40}", scrubbed) and len(scrubbed) >= 4:
            if scrubbed.lower() not in {"description", "success", "status", "bank"}:
                return True
    return False


def _prepare_ntb_description_crops(img: np.ndarray, lines: List[OcrLine]) -> List[tuple]:
    h, w = img.shape[:2]
    y0, y1 = h * 0.62, h * 0.78
    for ln in lines:
        if "description" in ln.text.lower():
            cy = sum(p[1] for p in ln.box) / 4.0
            y0 = max(0.0, cy - h * 0.03)
            y1 = min(float(h), cy + h * 0.04)
            break
    windows = [
        (y0, y1, w * 0.45, w * 0.98),
        (y0, y1, w * 0.55, w * 0.99),
        (y0 - h * 0.01, y1 + h * 0.01, w * 0.40, w * 0.99),
    ]
    out = []
    seen = set()
    for ya, yb, xa, xb in windows:
        top = max(0, int(ya))
        bottom = min(h, int(yb))
        left = max(0, int(xa))
        right = min(w, int(xb))
        if bottom - top < 20 or right - left < 40:
            continue
        key = (top // 8, bottom // 8, left // 20)
        if key in seen:
            continue
        seen.add(key)
        crop = img[top:bottom, left:right]
        if crop.size:
            out.append((crop, float(top), float(left)))
    return out


def _ntb_desc_prep_variants(crop_img: np.ndarray) -> List[np.ndarray]:
    """压浅色水印、强化深色正文。"""
    out = [crop_img]
    if len(crop_img.shape) == 3:
        gray = cv2.cvtColor(crop_img, cv2.COLOR_BGR2GRAY)
    else:
        gray = crop_img
    clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8))
    enhanced = clahe.apply(gray)
    out.append(enhanced)
    # 浅灰水印抬亮后二值，保留深字
    blur = cv2.GaussianBlur(enhanced, (3, 3), 0)
    _, binary = cv2.threshold(blur, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    out.append(binary)
    out.append(cv2.bitwise_not(binary))
    adaptive = cv2.adaptiveThreshold(
        enhanced, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 7
    )
    out.append(adaptive)
    return out


def _ocr_ntb_description_band(engine, img, lines: List[OcrLine]) -> List[OcrLine]:
    found: List[OcrLine] = []

    def _run(crop_img: np.ndarray, top: float, left: float, scale: float) -> List[OcrLine]:
        work = crop_img
        if scale != 1.0:
            work = cv2.resize(
                crop_img, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC
            )
        raw = engine.recognize(work)
        return _offset_ocr_lines(raw, dy=top, dx=left, scale=scale)

    for crop, top, left in _prepare_ntb_description_crops(img, lines):
        for prep in _ntb_desc_prep_variants(crop):
            for scale in (1.5, 2.0, 2.5):
                found = dedup_lines(found + _run(prep, top, left, scale))
                if _has_clean_ntb_description(found):
                    return found
    return found


def _extract_timed(lines: List[OcrLine], *, include_lines: bool, pass_name: str):
    with stage("field_extraction", pass_name=pass_name, line_count=len(lines)):
        return extract(lines, include_lines=include_lines)


def _cdm_conflicting_account_row(lines: List[OcrLine]):
    """Find distinct full account readings of the same printed account row."""
    pattern = re.compile(
        r"(?i)\bacc[o0]unt\s*(?:num(?:ber)?|no\.?)\s*[:：]?\s*(\d{8,14})(?!\d)"
    )
    readings = []
    for line in lines:
        match = pattern.search(line.text)
        if not match or line.confidence < 0.8 or _is_tall_box(line.box):
            continue
        readings.append((line, match.group(1)))
    for anchor, first in readings:
        left = min(point[0] for point in anchor.box)
        right = max(point[0] for point in anchor.box)
        height = max(point[1] for point in anchor.box) - min(point[1] for point in anchor.box)
        candidates = {
            value for line, value in readings
            if len(value) == len(first)
            and abs(_line_center_y(line.box) - _line_center_y(anchor.box)) <= max(12, height * 0.75)
            and max(left, min(point[0] for point in line.box)) < min(right, max(point[0] for point in line.box))
        }
        if len(candidates) > 1:
            return anchor, candidates
    return None


def _is_unsupported_paper_deposit_form(lines: List[OcrLine]) -> bool:
    """Identify counter deposit forms, not ATM or electronic deposit receipts."""
    normalized = [re.sub(r"[^a-z0-9]", "", line.text.lower()) for line in lines]
    has_title = any(
        "depositslip" in text
        or "cashcreditslip" in text
        or "forcashdeposit" in text
        for text in normalized
    )
    denom_count = sum(
        bool(
            re.fullmatch(
                r"(?:10|20|50|100|200|500|1000|2000|5000)x|x(?:10|20|50|100|200|500|1000|2000|5000)",
                text,
            )
        )
        for text in normalized
    )
    has_denom_grid = denom_count >= 2
    has_depositor = any(
        "nameandaddressofthedepositor" in text
        or "nameaddressofdepositor" in text
        or "addressofdepositor" in text
        for text in normalized
    )
    has_funds_purpose = any("purposeandsourceoffunds" in text for text in normalized)
    has_signature = any("depositorssignature" in text for text in normalized)
    form_features = (
        any(
            re.search(r"(?:name|narne|nane)[oa]facc[o0]unth[o0][ilc]der", text)
            for text in normalized
        ),
        any("chequeno" in text or "checkno" in text for text in normalized),
        has_denom_grid,
        has_depositor,
        has_funds_purpose,
    )
    if has_title and sum(form_features) >= 2:
        return True
    if has_denom_grid and has_funds_purpose and (has_depositor or has_signature):
        return True
    has_teller_officer = any("teller" in text for text in normalized) and any("officer" in text for text in normalized)
    has_counter_cues = any("section4" in text or "epositor" in text or "positor" in text or "refnumber" in text for text in normalized)
    if denom_count >= 4 and (has_teller_officer or has_counter_cues):
        return True
    # The title may be cut off. Require the distinctive counter-form heading
    # and two independent form features rather than a generic deposit label.
    has_deposit_by = any(
        "depositbyaccountholder" in text or "depositbyaccounthclder" in text
        for text in normalized
    )
    return has_deposit_by and sum((form_features[0], has_denom_grid, has_depositor, has_funds_purpose)) >= 2


def _sideways_cdm_rotation(lines: List[OcrLine], image_width: int) -> Optional[int]:
    """Infer a 90-degree correction only from vertically oriented CDM anchors."""
    header_positions = []
    body_positions = []
    for line in lines:
        if not _is_tall_box(line.box):
            continue
        label = re.sub(r"[^a-z]", "", line.text.lower())
        x = _line_center_x(line.box)
        if label in {"date", "time", "trace", "terminalid"}:
            header_positions.append(x)
        elif (
            "cardlessdeposit" in label
            or "carolessdeposit" in label
            or "depositamount" in label
            or "ositamount" in label
            or "transactionstatus" in label
        ):
            body_positions.append(x)
    if len(header_positions) < 2 or not body_positions:
        return None
    difference = float(np.median(body_positions) - np.median(header_positions))
    if abs(difference) < image_width * 0.1:
        return None
    return cv2.ROTATE_90_CLOCKWISE if difference > 0 else cv2.ROTATE_90_COUNTERCLOCKWISE


def _sideways_sampath_rotation(lines: List[OcrLine], image_width: int) -> Optional[int]:
    """Detect a sideways Sampath ATM slip from its vertical header and body."""
    headers, body, middle = [], [], []
    has_bank = has_atm_id = has_cardless = False
    for line in lines:
        if not _is_tall_box(line.box):
            continue
        label = re.sub(r"[^a-z]", "", line.text.lower())
        x = _line_center_x(line.box)
        if "sampathbank" in label:
            has_bank = True
            headers.append(x)
        elif label in {"date", "time"} or label.startswith(("atmid", "trxid")):
            headers.append(x)
            has_atm_id |= label.startswith(("atmid", "trxid"))
        elif label.startswith(("total", "refno")):
            body.append(x)
        elif "cardless" in label:
            has_cardless = True
            middle.append(x)
    if not body:
        body = middle
    if not headers or not body or not ((has_bank and (has_atm_id or has_cardless))
                                       or (has_atm_id and has_cardless)):
        return None
    difference = float(np.median(body) - np.median(headers))
    if abs(difference) < image_width * 0.1:
        return None
    return cv2.ROTATE_90_CLOCKWISE if difference > 0 else cv2.ROTATE_90_COUNTERCLOCKWISE


def _sideways_seylan_fund_transfer_rotation(lines: List[OcrLine], image_width: int) -> Optional[int]:
    """Detect a sideways Seylan fund transfer receipt even if its top title is cropped."""
    headers, body = [], []
    distinct_top = set()
    top_keys = {
        "transactionreference", "transactiontype", "transactiondatetime",
        "beneficiaryreference", "transactionpurpose",
    }
    for line in lines:
        if not _is_tall_box(line.box):
            continue
        label = re.sub(r"[^a-z]", "", line.text.lower())
        x = _line_center_x(line.box)
        if label in top_keys or label in {"amount", "status", "fundtransferreceipt", "seylan"}:
            headers.append(x)
            if label in top_keys:
                distinct_top.add(label)
        elif label in {"sourceaccount", "destinationaccountdetails", "destinationaccount"}:
            body.append(x)
    if len(distinct_top) < 2 or not headers or not body:
        return None
    difference = float(np.median(body) - np.median(headers))
    if abs(difference) < image_width * 0.1:
        return None
    return cv2.ROTATE_90_CLOCKWISE if difference > 0 else cv2.ROTATE_90_COUNTERCLOCKWISE


def _sideways_seylan_rotation(lines: List[OcrLine], image_width: int) -> Optional[int]:
    """Detect a sideways Seylan CDM slip from its vertical header and footer anchors."""
    headers, body = [], []
    has_seylan = False
    for line in lines:
        if not _is_tall_box(line.box):
            continue
        label = re.sub(r"[^a-z]", "", line.text.lower())
        x = _line_center_x(line.box)
        if "seylan" in label:
            has_seylan = True
            headers.append(x)
        elif label in {"cashdeposit", "datetime", "cdmid", "transactionno"}:
            headers.append(x)
        elif (
            "totaldeposit" in label
            or "transactionsuccessful" in label
            or "traneactionsuccessful" in label
            or "thankyou" in label
            or "denominations" in label
            or "denosinations" in label
        ):
            body.append(x)
    if not has_seylan or not headers or not body:
        return None
    difference = float(np.median(body) - np.median(headers))
    if abs(difference) < image_width * 0.1:
        return None
    return cv2.ROTATE_90_CLOCKWISE if difference > 0 else cv2.ROTATE_90_COUNTERCLOCKWISE


def _sideways_seylan_fund_transfer_rotation(lines: List[OcrLine], image_width: int) -> Optional[int]:
    """Detect a sideways Seylan fund transfer receipt even if its top title is cropped."""
    headers, body = [], []
    distinct_top = set()
    top_keys = {
        "transactionreference", "transactiontype", "transactiondatetime",
        "beneficiaryreference", "transactionpurpose",
    }
    for line in lines:
        if not _is_tall_box(line.box):
            continue
        label = re.sub(r"[^a-z]", "", line.text.lower())
        x = _line_center_x(line.box)
        if label in top_keys or label in {"amount", "status", "fundtransferreceipt", "seylan"}:
            headers.append(x)
            if label in top_keys:
                distinct_top.add(label)
        elif label in {"sourceaccount", "destinationaccountdetails", "destinationaccount"}:
            body.append(x)
    if len(distinct_top) < 2 or not headers or not body:
        return None
    difference = float(np.median(body) - np.median(headers))
    if abs(difference) < image_width * 0.1:
        return None
    return cv2.ROTATE_90_CLOCKWISE if difference > 0 else cv2.ROTATE_90_COUNTERCLOCKWISE


def _sideways_nsb_pay_rotation(lines: List[OcrLine], image_width: int) -> Optional[int]:
    """Detect a sideways NSB Pay screen photo from its vertical header and body anchors."""
    headers, body = [], []
    has_payment_details = has_fund_transfer = has_paid_using = False
    for line in lines:
        if not _is_tall_box(line.box):
            continue
        label = re.sub(r"[^a-z]", "", line.text.lower())
        x = _line_center_x(line.box)
        if label.startswith(("paymentdetail", "paymentdetall", "goodafternoon", "goodmorning", "goodevening", "nsb")):
            if label.startswith(("paymentdetail", "paymentdetall")):
                has_payment_details = True
            headers.append(x)
        elif label in {"fundtransfer", "toaccountno", "tobank", "paidusing", "transactionid", "customername", "back"} or label.startswith("beneficiaryname"):
            if label == "fundtransfer":
                has_fund_transfer = True
            elif label == "paidusing":
                has_paid_using = True
            body.append(x)
    if not (has_payment_details and (has_fund_transfer or has_paid_using)) or not headers or not body:
        return None
    difference = float(np.median(body) - np.median(headers))
    if abs(difference) < image_width * 0.1:
        return None
    return cv2.ROTATE_90_CLOCKWISE if difference > 0 else cv2.ROTATE_90_COUNTERCLOCKWISE


def _sideways_seylan_fund_transfer_rotation(lines: List[OcrLine], image_width: int) -> Optional[int]:
    """Detect a sideways Seylan fund transfer receipt even if its top title is cropped."""
    headers, body = [], []
    distinct_top = set()
    top_keys = {
        "transactionreference", "transactiontype", "transactiondatetime",
        "beneficiaryreference", "transactionpurpose",
    }
    for line in lines:
        if not _is_tall_box(line.box):
            continue
        label = re.sub(r"[^a-z]", "", line.text.lower())
        x = _line_center_x(line.box)
        if label in top_keys or label in {"amount", "status", "fundtransferreceipt", "seylan"}:
            headers.append(x)
            if label in top_keys:
                distinct_top.add(label)
        elif label in {"sourceaccount", "destinationaccountdetails", "destinationaccount"}:
            body.append(x)
    if len(distinct_top) < 2 or not headers or not body:
        return None
    difference = float(np.median(body) - np.median(headers))
    if abs(difference) < image_width * 0.1:
        return None
    return cv2.ROTATE_90_CLOCKWISE if difference > 0 else cv2.ROTATE_90_COUNTERCLOCKWISE


def _sideways_seylan_voucher_rotation(lines: List[OcrLine], image_width: int) -> Optional[int]:
    """Detect a sideways Seylan Bank funds transfer voucher from vertical header and validation anchors."""
    headers, body = [], []
    has_seylan = has_voucher = False
    for line in lines:
        if not _is_tall_box(line.box):
            continue
        label = re.sub(r"[^a-z]", "", line.text.lower())
        x = _line_center_x(line.box)
        if "seylan" in label:
            has_seylan = True
            headers.append(x)
        elif "fundstransfervoucher" in label or label.startswith(("pleasedebitmyaccount", "andcreditaccount")):
            has_voucher |= "fundstransfervoucher" in label
            headers.append(x)
        elif (
            "accounttransfer" in label
            or "valuedate" in label
            or "revcashexcess" in label
            or label in {"amount", "authorized", "signatory"}
        ):
            body.append(x)
    if not has_seylan or not has_voucher or not headers or not body:
        return None
    difference = float(np.median(body) - np.median(headers))
    if abs(difference) < image_width * 0.1:
        return None
    return cv2.ROTATE_90_CLOCKWISE if difference > 0 else cv2.ROTATE_90_COUNTERCLOCKWISE


def _sideways_seylan_fund_transfer_rotation(lines: List[OcrLine], image_width: int) -> Optional[int]:
    """Detect a sideways Seylan fund transfer receipt even if its top title is cropped."""
    headers, body = [], []
    distinct_top = set()
    top_keys = {
        "transactionreference", "transactiontype", "transactiondatetime",
        "beneficiaryreference", "transactionpurpose",
    }
    for line in lines:
        if not _is_tall_box(line.box):
            continue
        label = re.sub(r"[^a-z]", "", line.text.lower())
        x = _line_center_x(line.box)
        if label in top_keys or label in {"amount", "status", "fundtransferreceipt", "seylan"}:
            headers.append(x)
            if label in top_keys:
                distinct_top.add(label)
        elif label in {"sourceaccount", "destinationaccountdetails", "destinationaccount"}:
            body.append(x)
    if len(distinct_top) < 2 or not headers or not body:
        return None
    difference = float(np.median(body) - np.median(headers))
    if abs(difference) < image_width * 0.1:
        return None
    return cv2.ROTATE_90_CLOCKWISE if difference > 0 else cv2.ROTATE_90_COUNTERCLOCKWISE


def _verify_cdm_account_conflict(engine, variants, conflict):
    """Confirm a conflicting account with two separately preprocessed crops."""
    anchor, candidates = conflict
    left = min(point[0] for point in anchor.box)
    right = max(point[0] for point in anchor.box)
    top = min(point[1] for point in anchor.box)
    bottom = max(point[1] for point in anchor.box)
    width, height = right - left, bottom - top
    if width <= 0 or height <= 0:
        return None
    window = [(left + width * 0.6, top - max(10, height * 0.35), right + 15, bottom + max(10, height * 0.35))]
    votes = []
    for name in ("color_raw", "enhanced"):
        image = next((v["img"] for v in variants if v.get("name") == name), None)
        if image is None:
            return None
        found = _run_cdm_direct_line_windows(engine, image, window, prep_indices=(0,))
        values = {
            match.group()
            for line in found if line.confidence >= 0.85
            for match in re.finditer(r"(?<!\d)\d{8,14}(?!\d)", line.text)
            if match.group() in candidates
        }
        if len(values) != 1:
            return None
        votes.append(values.pop())
    return votes[0] if votes[0] == votes[1] else None


def _sampath_refno_windows(lines: List[OcrLine], image_width: int, image_height: int) -> List[tuple]:
    """Crop candidate bands right of the REFNO anchor when full-image OCR misses the reference."""
    anchors = [line for line in lines if _norm_main_label(line.text) in {"refno", "refn0"}]
    if not anchors:
        return []
    anchor = max(anchors, key=lambda line: line.confidence)
    right = max(p[0] for p in anchor.box)
    top = min(p[1] for p in anchor.box)
    bottom = max(p[1] for p in anchor.box)
    center_y = (top + bottom) / 2.0
    line_h = max(24.0, min(bottom - top, abs(anchor.box[3][1] - anchor.box[0][1]) or (bottom - top)))
    status_lines = [line for line in lines if _norm_main_label(line.text) == "status"]
    if status_lines:
        status = max(status_lines, key=lambda line: line.confidence)
        right = max(right, max(p[0] for p in status.box))
    left = max(0.0, right + 10.0)
    max_x = min(float(image_width), image_width * 0.94)
    if left >= max_x - 40:
        return []
    return [
        (left, max(0.0, top - 1.1 * line_h), max_x, min(float(image_height), center_y + 0.1 * line_h)),
        (left, max(0.0, top - 0.35 * line_h), max_x, min(float(image_height), bottom + 0.35 * line_h)),
    ]


def _combank_cardless_status_windows(lines: List[OcrLine], image_width: int, image_height: int) -> List[tuple]:
    """Bound the status row between the printed total and the receipt footer."""
    totals = [line for line in lines if re.match(r"(?i)^\s*total\b|^\s*total(?=\d)", line.text)]
    if not totals:
        return []
    total = max(totals, key=lambda line: line.confidence)
    y = _line_center_y(total.box)
    height = max(p[1] for p in total.box) - min(p[1] for p in total.box)
    footers = [_line_center_y(line.box) for line in lines
               if re.search(r"(?i)\bbank\s+of\s+ceylon\b", line.text)
               and _line_center_y(line.box) > y + height]
    center = y + (min(footers) - y) * 0.45 if footers else y + height * 1.6
    half = max(24, height * 0.65)
    left = max(0, min(p[0] for p in total.box) - height)
    return [(left, max(0, center - half), image_width * 0.92, min(image_height, center + half))]


def _peoples_email_needs_table_crop(result, lines: List[OcrLine]) -> bool:
    if result.bank != "peoples_bank" or not _is_peoples_bank_email(lines):
        return False
    fields = result.fields or {}
    bank_name = str(fields.get("Beneficiary Bank Name") or "").strip()
    bank_truncated = bool(bank_name) and (
        bank_name.lower().startswith("th ") or not re.search(r"(?i)\b(?:bank|plc)\b", bank_name)
    )
    return (
        not fields.get("Transfer Amount")
        or not fields.get("Total Debit Amount")
        or not fields.get("Reference No.")
        or not fields.get("To Account No.")
        or not bank_name
        or bank_truncated
        or not fields.get("Beneficiary Branch Name")
    )


def _peoples_email_table_crop(img: np.ndarray, lines: List[OcrLine]):
    h, w = img.shape[:2]
    table_boxes = [
        ln.box for ln in lines
        if ln.box and re.search(
            r"(?i)instruction|transfer|reference|account|amount|charges|exchange|beneficiary|payment|remark|lankapay|cefts",
            ln.text,
        )
    ]
    if not table_boxes:
        return None
    y0 = max(0, int(min(p[1] for box in table_boxes for p in box) - 180))
    y1 = min(h, int(max(p[1] for box in table_boxes for p in box) + 180))
    x0 = max(0, int(min(p[0] for box in table_boxes for p in box) - 80))
    x1 = min(w, int(max(p[0] for box in table_boxes for p in box) + 350))
    if y1 - y0 < 100 or x1 - x0 < 150:
        return None
    return img[y0:y1, x0:x1], float(y0), float(x0)


def _recognize_impl(buf: bytes, include_lines: bool = False) -> Dict[str, Any]:
    settings = get_settings()
    if len(buf) > settings.max_upload_bytes:
        raise HTTPException(status_code=413, detail="文件过大")
    t0 = time.perf_counter()
    try:
        with stage("image_decode", image_bytes=len(buf)):
            img = load_image(buf)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="无法解码图片") from exc
    with stage("image_preprocess", width=img.shape[1], height=img.shape[0]):
        variants = build_variants(
            img, fast_denoise=settings.fast_preprocessing
        )
    lines: List[OcrLine] = []
    primary_lines: Dict[str, List[OcrLine]] = {}
    index = 0
    orientation_checked = False
    while index < len(variants):
        variant = variants[index]
        name = str(variant.get("name") or "unknown")
        with operation(f"primary:{name}"):
            with stage("ocr_primary_variant", variant=name):
                recognized = _engine.recognize(variant["img"])
        primary_lines[name] = recognized
        lines.extend(recognized)
        # A minimal OCR pass is needed to recognize the form; once identified,
        # skip field extraction and all further OCR passes.
        if _is_unsupported_paper_deposit_form(lines):
            return {"success": False}
        if not orientation_checked:
            rotation = _sideways_cdm_rotation(lines, img.shape[1])
            if rotation is None:
                rotation = _sideways_sampath_rotation(lines, img.shape[1])
            if rotation is None:
                rotation = _sideways_seylan_rotation(lines, img.shape[1])
            if rotation is None:
                rotation = _sideways_nsb_pay_rotation(lines, img.shape[1])
            if rotation is None:
                rotation = _sideways_seylan_voucher_rotation(lines, img.shape[1])
            if rotation is None:
                rotation = _sideways_seylan_fund_transfer_rotation(lines, img.shape[1])
            if rotation is not None:
                orientation_checked = True
                img = cv2.rotate(img, rotation)
                with stage("image_preprocess_sideways_cdm"):
                    variants = build_variants(img, fast_denoise=settings.fast_preprocessing)
                lines = []
                primary_lines = {}
                index = 0
                continue
        index += 1

    with stage("line_dedup", input_lines=len(lines)):
        unique = dedup_lines(lines)

    result = _extract_timed(unique, include_lines=False, pass_name="initial")
    if ((result.fields or {}).get("TRANSACTION") == "CASH DEPOSIT CARDLESS"
            and not (result.fields or {}).get("TRANSACTION STATUS")):
        source = _variant_img(variants, "color_raw")
        if source is not None:
            height, width = source.shape[:2]
            windows = _combank_cardless_status_windows(unique, width, height)
            if windows:
                with stage("ocr_combank_cardless_status"):
                    extra = _run_cdm_direct_line_windows(_engine, source, windows)
                if extra:
                    probe = dedup_lines(unique + extra)
                    candidate = _extract_timed(probe, include_lines=include_lines, pass_name="combank_cardless_status")
                    if (candidate.fields or {}).get("TRANSACTION STATUS"):
                        unique, result = probe, candidate
    if _is_cdm_result(result) and not (result.fields or {}).get("TRANSACTION STATUS"):
        source = _variant_img(variants, "color_raw")
        if source is not None:
            height, width = source.shape[:2]
            dep_anchors = [
                ln for ln in unique
                if "depositamount" in _norm_main_label(ln.text)
            ]
            if dep_anchors:
                dep = max(dep_anchors, key=lambda ln: _line_center_y(ln.box))
                dep_bottom = max(p[1] for p in dep.box)
                dep_h = max(24.0, dep_bottom - min(p[1] for p in dep.box))
                y0 = int(max(0, dep_bottom - dep_h * 0.25))
                y1 = int(min(height, dep_bottom + max(120.0, dep_h * 3.5)))
                x0 = int(width * 0.10)
                x1 = int(width * 0.92)
                crop = source[y0:y1, x0:x1]
                if crop.size > 0:
                    with stage("ocr_cdm_bottom_status"):
                        raw_extra = _engine.recognize(crop)
                    extra = _offset_ocr_lines(raw_extra, dy=float(y0), dx=float(x0))
                    if extra:
                        probe = dedup_lines(unique + extra)
                        candidate = _extract_timed(probe, include_lines=include_lines, pass_name="cdm_bottom_status")
                        if (candidate.fields or {}).get("TRANSACTION STATUS"):
                            unique, result = probe, candidate
    if result.bank == "nsb" and not result.datetime:
        source = _variant_img(variants, "color_raw")
        if source is not None:
            height, width = source.shape[:2]
            pd_ys = [
                min(p[1] for p in ln.box)
                for ln in unique
                if _norm_main_label(ln.text).startswith(("paymentdetail", "goodafternoon", "goodmorning", "goodevening"))
            ]
            if pd_ys:
                anchor_y = int(min(pd_ys))
                y0 = max(0, anchor_y - max(36, int(height * 0.025)))
                y1 = min(height, anchor_y + max(18, int(height * 0.012)))
                x0 = int(width * 0.48)
                x1 = int(width * 0.98)
                crop = source[y0:y1, x0:x1]
                if crop.size > 0:
                    up = cv2.resize(crop, None, fx=2.0, fy=2.0, interpolation=cv2.INTER_CUBIC)
                    with stage("ocr_nsb_pay_datetime"):
                        raw_extra = _engine.recognize(up)
                    extra = _offset_ocr_lines(raw_extra, dy=float(y0), dx=float(x0), scale=2.0)
                    if extra:
                        probe = dedup_lines(unique + extra)
                        candidate = _extract_timed(probe, include_lines=include_lines, pass_name="nsb_pay_datetime")
                        if candidate.datetime:
                            unique, result = probe, candidate
    if result.bank == "sampath_bank" and not (result.fields or {}).get("REFNO"):
        source = _variant_img(variants, "color_raw")
        if source is not None:
            height, width = source.shape[:2]
            windows = _sampath_refno_windows(unique, width, height)
            if windows:
                extras = []
                for window in windows:
                    with stage("ocr_sampath_refno"):
                        extras.extend(_run_cdm_direct_line_windows(_engine, source, [window]))
                    if extras:
                        probe = dedup_lines(unique + extras)
                        candidate = _extract_timed(probe, include_lines=include_lines, pass_name="sampath_refno")
                        if (candidate.fields or {}).get("REFNO"):
                            unique, result = probe, candidate
                            break
    if _is_frimi_transaction_summary(unique) and not (result.fields or {}).get("From account"):
        anchors = [line for line in unique if _norm_main_label(line.text) == "fromaccount"]
        windows = []
        for anchor in anchors:
            right = max(p[0] for p in anchor.box)
            top, bottom = min(p[1] for p in anchor.box), max(p[1] for p in anchor.box)
            for line in unique:
                if min(p[0] for p in line.box) <= right:
                    continue
                line_top, line_bottom = min(p[1] for p in line.box), max(p[1] for p in line.box)
                if max(top, line_top) >= min(bottom, line_bottom):
                    continue
                if not re.search(r"(?i)[x*]", line.text):
                    continue
                left, right_edge = min(p[0] for p in line.box), max(p[0] for p in line.box)
                windows.extend((
                    (left - 6, line_top - 5, right_edge + 7, line_bottom + 8),
                    (left - 4, line_top - 5, right_edge + 6, line_bottom + 5),
                    (left - 12, line_top - 10, right_edge + 12, line_bottom + 10),
                ))
        if windows:
            extras = []
            for name in ("color_raw", "enhanced"):
                with stage("ocr_frimi_from_account", variant=name):
                    extras.extend(_run_cdm_direct_line_windows(
                        _engine, _variant_img(variants, name), windows[:4]
                    ))
                probe = dedup_lines(unique + extras)
                candidate = _extract_timed(probe, include_lines=include_lines, pass_name="frimi_account_probe")
                if (candidate.fields or {}).get("From account"):
                    unique, result = probe, candidate
                    break
    if _peoples_email_needs_table_crop(result, unique):
        source = _variant_img(variants, "color_raw")
        if source is not None:
            cropped = _peoples_email_table_crop(source, unique)
            if cropped is not None:
                crop_img, y0, x0 = cropped
                with stage("ocr_peoples_email_table"):
                    raw_extra = _engine.recognize(crop_img)
                extra = _offset_ocr_lines(raw_extra, dy=y0, dx=x0)
                if extra:
                    probe = dedup_lines(unique + extra)
                    candidate = _extract_timed(
                        probe,
                        include_lines=include_lines,
                        pass_name="peoples_email_table",
                    )
                    if len(candidate.fields or {}) >= len(result.fields or {}):
                        unique, result = probe, candidate
    account_conflict = (
        _cdm_conflicting_account_row(unique)
        if result.bank == "commercial_bank" and _is_cdm_result(result)
        else None
    )
    verified_account = None
    if account_conflict:
        with stage("ocr_cdm_account_conflict"):
            verified_account = _verify_cdm_account_conflict(_engine, variants, account_conflict)
    # 快速二值图在极少数低对比大票上会漏 DATE。仅在该强类型字段缺失时，
    # 补跑一次原 NLM 二值 variant；正常图片不支付数秒 NLM 成本。
    if (
        settings.fast_preprocessing
        and _is_cdm_result(result)
        and not (result.fields or {}).get("DATE")
    ):
        with stage("image_preprocess_slow_binarized"):
            slow_binarized = build_binarized_variant(
                img, fast_denoise=False
            )
        with operation("primary:binarized_slow_fallback"):
            with stage(
                "ocr_primary_variant", variant="binarized_slow_fallback"
            ):
                slow_lines = _engine.recognize(slow_binarized)
        # 用慢速二值结果替换快速二值结果；两者同时参与 dedup 时，高置信错误
        # （如 10,000 被读成 1,000）可能压过正确的慢速结果。
        non_binarized = [
            line
            for name, variant_lines in primary_lines.items()
            if name != "binarized"
            for line in variant_lines
        ]
        unique = dedup_lines(non_binarized + slow_lines)
        result = _extract_timed(
            unique,
            include_lines=False,
            pass_name="slow_binarized_fallback",
        )
    # CDM 复检只用未纠偏原图：框坐标来自多 variant 混合，套到 rotate 后的 color 会裁空
    _cdm_band_variants = ("color_raw", "enhanced")
    # CDM 中间段（ACCOUNT/CUSTOMER）易被拇指/倾角/合成截图漏检或截断：对中间带复检
    if _cdm_missing_party_fields(result):
        extras: List[OcrLine] = []
        for name in _cdm_band_variants:
            with operation(f"cdm_party:{name}"):
                with stage("ocr_band_cdm_party", variant=name):
                    extras.extend(
                        _ocr_cdm_party_band(
                            _engine, _variant_img(variants, name), unique
                        )
                    )
            probe = dedup_lines(unique + extras)
            probe_result = _extract_timed(
                probe, include_lines=False, pass_name=f"cdm_party_probe:{name}"
            )
            if not _cdm_missing_party_fields(probe_result):
                unique = probe
                result = _extract_timed(
                    unique,
                    include_lines=include_lines,
                    pass_name="cdm_party_final",
                )
                break
        else:
            if extras:
                unique = dedup_lines(unique + extras)
                result = _extract_timed(
                    unique,
                    include_lines=include_lines,
                    pass_name="cdm_party_fallback",
                )
            elif include_lines:
                result = _extract_timed(
                    unique, include_lines=True, pass_name="cdm_party_lines"
                )
    # CDM DEPOSIT AMOUNT：远距/竖排常漏总额，对金额带复检
    if _cdm_missing_deposit_amount(result, unique):
        extras = []
        for name in _cdm_band_variants:
            with operation(f"cdm_amount:{name}"):
                with stage("ocr_band_cdm_amount", variant=name):
                    extras.extend(
                        _ocr_cdm_amount_band(
                            _engine, _variant_img(variants, name), unique
                        )
                    )
            probe = dedup_lines(unique + extras)
            probe_result = _extract_timed(
                probe, include_lines=False, pass_name=f"cdm_amount_probe:{name}"
            )
            if not _cdm_missing_deposit_amount(probe_result, probe):
                unique = probe
                result = _extract_timed(
                    unique,
                    include_lines=include_lines,
                    pass_name="cdm_amount_final",
                )
                break
        else:
            if extras:
                unique = dedup_lines(unique + extras)
                result = _extract_timed(
                    unique,
                    include_lines=include_lines,
                    pass_name="cdm_amount_fallback",
                )
    elif (
        _is_cdm_result(result)
        and result.amount is not None
        and _looks_like_row_subtotal_deposit(result.amount, result.fields)
        and (not result.deposit_breakdown or not result.fields.get("TRANSACTION STATUS"))
    ):
        # 总额已有证据。只补读表格和状态，避免因单张存款扫遍所有金额裁剪。
        img_raw = _variant_img(variants, "color_raw")
        crops = []
        if not result.deposit_breakdown:
            # 第二个裁剪从 NOTES 行开始，左侧留有 VALUE 列的空间。
            crops.extend(_prepare_cdm_amount_band_crops(img_raw, unique)[1:2])
        if not result.fields.get("TRANSACTION STATUS"):
            crops.extend(_priority_cdm_amount_crops(img_raw, unique)[:1])
        extras = []
        with stage("ocr_band_cdm_amount_details"):
            for crop, top, left in crops:
                extras.extend(_run_cdm_band_ocr(_engine, crop, top, left, (1.5,)))
        if extras:
            probe = dedup_lines(unique + extras)
            candidate = _extract_timed(
                probe, include_lines=include_lines, pass_name="cdm_amount_details"
            )
            if candidate.amount == result.amount and result.fields.keys() <= candidate.fields.keys():
                unique, result = probe, candidate
    # CDM TERMINAL ID / BRANCH：并排表头右侧与网点行常漏
    if _cdm_missing_header_fields(result):
        extras = []
        for name in _cdm_band_variants:
            with operation(f"cdm_header:{name}"):
                with stage("ocr_band_cdm_header", variant=name):
                    extras.extend(
                        _ocr_cdm_header_band(
                            _engine, _variant_img(variants, name), unique
                        )
                    )
            probe = dedup_lines(unique + extras)
            probe_result = _extract_timed(
                probe, include_lines=False, pass_name=f"cdm_header_probe:{name}"
            )
            if not _cdm_missing_header_fields(probe_result):
                unique = probe
                result = _extract_timed(
                    unique,
                    include_lines=include_lines,
                    pass_name="cdm_header_final",
                )
                break
        else:
            if extras:
                unique = dedup_lines(unique + extras)
                result = _extract_timed(
                    unique,
                    include_lines=include_lines,
                    pass_name="cdm_header_fallback",
                )
    if (
        _is_cdm_result(result)
        and not (result.fields or {}).get("TRACE")
        and callable(getattr(_engine, "recognize_line", None))
    ):
        trace_lbls = [
            ln for ln in unique
            if _norm_main_label(ln.text) in {"trace", "tace", "trac", "irac", "track"}
        ]
        if trace_lbls:
            tl = max(trace_lbls, key=lambda ln: float(getattr(ln, "confidence", 0.0) or 0.0))
            tl_x1 = max(p[0] for p in tl.box)
            tl_w = max(24.0, tl_x1 - min(p[0] for p in tl.box))
            tl_y0, tl_y1 = min(p[1] for p in tl.box), max(p[1] for p in tl.box)
            tl_h = max(16.0, tl_y1 - tl_y0)
            src_img = _variant_img(variants, "color_raw")
            if src_img is not None:
                h_img, w_img = src_img.shape[:2]
                tx0 = max(0, int(tl_x1 + tl_w * 0.4))
                tx1 = min(w_img, int(tl_x1 + tl_w * 3.0))
                ty0 = max(0, int(tl_y0 - tl_h * 0.3))
                ty1 = min(h_img, int(tl_y1 + tl_h * 0.3))
                if tx1 - tx0 >= 30 and ty1 - ty0 >= 18:
                    tcrop = src_img[ty0:ty1, tx0:tx1]
                    if tcrop.size > 0:
                        tpad = cv2.copyMakeBorder(tcrop, 6, 6, 12, 12, cv2.BORDER_REPLICATE)
                        traw = [
                            ln for ln in _engine.recognize_line(tpad)
                            if float(getattr(ln, "confidence", 0.0) or 0.0) >= 0.50
                        ]
                        if traw:
                            probe = dedup_lines(
                                unique + _offset_ocr_lines(
                                    traw, dy=float(ty0) - 6.0, dx=float(tx0) - 12.0, scale=1.0
                                )
                            )
                            candidate = _extract_timed(
                                probe, include_lines=include_lines, pass_name="cdm_trace_fallback"
                            )
                            if (candidate.fields or {}).get("TRACE"):
                                unique, result = probe, candidate
    # BOC Transaction Details：顶部 LKR 大额常被反光漏读
    if _boc_missing_hero_amount(result):
        extras = []
        for name in ("color_raw", "enhanced", "color"):
            with operation(f"boc_amount:{name}"):
                with stage("ocr_band_boc_amount", variant=name):
                    extras.extend(
                        _ocr_boc_amount_band(
                            _engine, _variant_img(variants, name), unique
                        )
                    )
            probe = dedup_lines(unique + extras)
            probe_result = _extract_timed(
                probe, include_lines=False, pass_name=f"boc_amount_probe:{name}"
            )
            if not _boc_missing_hero_amount(probe_result):
                unique = probe
                result = _extract_timed(
                    unique,
                    include_lines=include_lines,
                    pass_name="boc_amount_final",
                )
                break
        else:
            if extras:
                unique = dedup_lines(unique + extras)
                result = _extract_timed(
                    unique,
                    include_lines=False,
                    pass_name="boc_amount_fallback",
                )
    # NTB：斜向水印粘进 Description（NatiPU8QAW），对描述行复检
    if _ntb_needs_description_band(result, unique):
        extras = []
        for name in ("color_raw", "enhanced", "color"):
            with operation(f"ntb_description:{name}"):
                with stage("ocr_band_ntb_description", variant=name):
                    extras.extend(
                        _ocr_ntb_description_band(
                            _engine, _variant_img(variants, name), unique
                        )
                    )
            probe = dedup_lines(unique + extras)
            probe_result = _extract_timed(
                probe,
                include_lines=False,
                pass_name=f"ntb_description_probe:{name}",
            )
            desc = (probe_result.fields or {}).get("Description")
            if desc and not _ntb_description_contaminated(desc) and len(str(desc)) >= 4:
                # 复检得到更完整描述时采用
                cur = (result.fields or {}).get("Description") or ""
                if len(str(desc)) >= len(str(cur)):
                    unique = probe
                    result = _extract_timed(
                        unique,
                        include_lines=include_lines,
                        pass_name="ntb_description_final",
                    )
                    break
        else:
            if extras:
                unique = dedup_lines(unique + extras)
                result = _extract_timed(
                    unique,
                    include_lines=include_lines,
                    pass_name="ntb_description_fallback",
                )
    if include_lines and not result.lines:
        result = _extract_timed(
            unique, include_lines=True, pass_name="include_lines_final"
        )

    if _is_unsupported_paper_deposit_form(unique):
        return {"success": False}

    result.elapsed_ms = (time.perf_counter() - t0) * 1000
    with stage("result_assembly"):
        out: Dict[str, Any] = {"success": result.success}
        out.update(result.fields if result.fields else _structured_fallback(result))
        if account_conflict:
            if verified_account:
                out["ACCOUNT NUMBER"] = verified_account
            else:
                out.pop("ACCOUNT NUMBER", None)
                out.pop("payee_account", None)
        # 对外统一存款总额格式，不受 OCR 是否读到 LKR 前缀影响。
        if out.get("DEPOSIT AMOUNT"):
            deposit_amount = _parse_money(str(out["DEPOSIT AMOUNT"]))
            if deposit_amount is not None:
                out["DEPOSIT AMOUNT"] = f"{deposit_amount:,.2f}"
        out["bank"] = result.bank.upper() if result.bank else ""
        _add_cdm_explicit_nulls(out, result, unique)
        if include_lines:
            out["lines"] = [l.dict() for l in result.lines]
    return out


def _recognize(buf: bytes, include_lines: bool = False) -> Dict[str, Any]:
    slots = _ocr_request_slots
    if slots is None:
        return _recognize_impl(buf, include_lines=include_lines)
    with stage("request_slot_wait"):
        slots.acquire()
    try:
        return _recognize_impl(buf, include_lines=include_lines)
    finally:
        slots.release()


@app.get("/health")
def health():
    return {"status": "ok"}


def _image_quality_url_impl(image_url: str, max_blur_score: float) -> Dict[str, Any]:
    settings = get_settings()
    try:
        with stage("image_download"):
            buf = fetch_image_bytes(image_url, settings)
    except UrlFetchError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if len(buf) > settings.max_upload_bytes:
        raise HTTPException(status_code=413, detail="文件过大")
    try:
        with stage("image_decode", image_bytes=len(buf)):
            img = load_image(buf)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="无法解码图片") from exc
    with stage("image_quality"):
        return assess_image_quality(img, max_blur_score=max_blur_score)


@app.post("/image_quality", response_model=Dict[str, Any])
async def image_quality(req: ImageQualityRequest):
    settings = get_settings()
    with request_timing(settings.stage_timing_log, service="repayment", route="image_quality"):
        try:
            return await asyncio.wait_for(
                run_in_threadpool(_image_quality_url_impl, req.image_url, req.max_blur_score),
                timeout=_REQUEST_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            return JSONResponse(status_code=504, content={"success": False, "error": "图片质量检测超时"})


async def _run_request(kind, payload, include_lines, deadline):
    if _ocr_worker is None:
        raise HTTPException(status_code=503, detail="OCR 服务尚未启动")
    try:
        status, result = await asyncio.wait_for(
            run_in_threadpool(_ocr_worker.run, kind, payload, include_lines, deadline),
            timeout=max(0, deadline - time.monotonic()),
        )
    except (OcrTimeout, asyncio.TimeoutError):
        return JSONResponse(status_code=504, content={"success": False, "error": "OCR 识别超时，已超过 180 秒"})
    if status == "error":
        code, detail = result
        raise HTTPException(status_code=code, detail=detail)
    return result


@app.post("/ocr", response_model=Dict[str, Any])
async def ocr(file: UploadFile = File(...), include_lines: bool = False):
    deadline = time.monotonic() + _REQUEST_TIMEOUT_SECONDS
    settings = get_settings()
    with request_timing(
        settings.stage_timing_log, service="repayment", route="ocr"
    ):
        with stage("upload_read"):
            try:
                buf = await asyncio.wait_for(file.read(), timeout=max(0, deadline - time.monotonic()))
            except asyncio.TimeoutError:
                return JSONResponse(status_code=504, content={"success": False, "error": "OCR 识别超时，已超过 180 秒"})
        return await _run_request("ocr", buf, include_lines, deadline)


@app.post("/ocr_base64", response_model=Dict[str, Any])
async def ocr_base64(req: Base64Request, include_lines: bool = False):
    deadline = time.monotonic() + _REQUEST_TIMEOUT_SECONDS
    settings = get_settings()
    with request_timing(
        settings.stage_timing_log, service="repayment", route="ocr_base64"
    ):
        try:
            with stage("base64_decode"):
                buf = base64.b64decode(req.image_base64, validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(status_code=400, detail="无效的 base64 图片数据")
        return await _run_request("ocr_base64", buf, include_lines, deadline)


@app.post("/ocr_url", response_model=Dict[str, Any])
async def ocr_url(req: UrlRequest, include_lines: bool = False):
    deadline = time.monotonic() + _REQUEST_TIMEOUT_SECONDS
    settings = get_settings()
    with request_timing(
        settings.stage_timing_log, service="repayment", route="ocr_url"
    ):
        return await _run_request("ocr_url", req.image_url, include_lines, deadline)
