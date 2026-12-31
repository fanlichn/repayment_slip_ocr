"""还款/转账凭证的字段抽取。

从 OCR 行中抽取：单据类型、交易状态、付款方/收款方、金额、手续费、总扣款、
日期时间、各类参考号，以及现金存款凭条的纸币明细。不同银行版式（People's Bank /
Pan Asia Bank / BOC Flex / Commercial Bank）标签措辞不同，故使用多组同义词标签 + 分区
归属（Pay from / Pay to 上下区）来定位字段，识别不到时降级为 null 并写入 warnings。
"""
from __future__ import annotations

import copy
import re
import statistics
from collections import Counter
from datetime import datetime
from typing import List, Optional

from .schemas import (
    DenominationOut,
    OcrLineOut,
    PartyOut,
    ReferencesOut,
    RepaymentResult,
)

# ---- 分区锚点：判断某行属于付款方区还是收款方区 ----
# 仅保留明确的「分区标题」，避免与字段行（如 "Sender's Account Number"）混淆；
# Sender / Beneficiary 等方向性字段另用方向性标签与就近定位处理。
_PAYER_SECTION = ["pay from", "payer", "paid using", "paid from", "debit from"]
_PAYEE_SECTION = ["pay to", "payee", "credit to", "credited to"]

# ---- 姓名 ----
_PAYER_NAME_LABELS = [
    "sender's name", "sender name", "account holder name", "card holder name",
    "payer name", "from name", "account name", "from",
]
_PAYEE_NAME_LABELS = [
    "beneficiary name", "beneficiary's name", "receiver name", "payee name",
    "to name", "customer name", "account name",
]

# ---- 账号 ----
_PAYER_ACCOUNT_LABELS = [
    "sender's account", "sender account", "from account", "paid using",
    "account no", "account number", "account",
]
_PAYEE_ACCOUNT_LABELS = [
    "beneficiary account", "beneficiary's account", "to account",
    "credit account", "account no", "account number", "account",
]

# ---- 银行 ----
_PAYER_BANK_LABELS = ["sender's bank", "sender bank", "from bank", "payer bank", "bank"]
_PAYEE_BANK_LABELS = [
    "beneficiary bank", "beneficiary's bank", "to bank", "bank name",
    "payee bank", "bank",
]

# ---- 日期时间 ----
_DATETIME_LABELS = [
    "date & time", "transaction date & time", "transaction date/time",
    "date/time", "date &time", "transaction date", "generated at", "printed on",
]
_DATE_LABELS = ["payment date", "date"]
_TIME_LABELS = ["time"]

# ---- 参考号 ----
_REF_KEYS = [
    ("transaction_id", "transaction id"),
    ("txn_ref", "txn ref"),
    ("txn_ref", "transaction reference"),
    ("retrieval_ref", "retrieval ref"),
    ("bank_reference_number", "bank reference number"),
    ("bank_reference_number", "reference no"),
    ("bank_reference_number", "reference number"),
    ("e_receipt_reference", "e-receipt reference"),
    ("my_ref", "my ref"),
    ("receiver_ref", "receiver ref"),
    ("receiver_ref", "receiver reference"),
    ("remarks", "beneficiary's account narration"),
    ("remarks", "account narration"),
    ("remarks", "remarks"),
    ("remarks", "narration"),
    ("remarks", "description"),
]

_MONTH_SHORT = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

_MONEY_RE = re.compile(r"[\d,]+\.\d{1,2}")
_ACCOUNT_RE = re.compile(r"[0-9*Xx]{6,}")

_COMMON_DENOMS = {20, 50, 100, 200, 500, 1000, 2000, 5000}


def _account_token(s: Optional[str]) -> Optional[str]:
    """从文本提取账号/掩码值（数字、*、X），容忍 "XXXX XXXX 2851" 这类带空格的掩码。"""
    if not s:
        return None
    m = _ACCOUNT_RE.search(re.sub(r"\s+", "", s))
    return m.group(0) if m else None


def _line_center_y(box) -> float:
    ys = [p[1] for p in box]
    return sum(ys) / len(ys)


def _line_center_x(box) -> float:
    xs = [p[0] for p in box]
    return sum(xs) / len(xs)


def _cdm_skew_slope(lines) -> float:
    """Estimate receipt text slope from several independent CDM labels."""
    categories = {}
    for line in lines:
        match = re.search(r"(?i)account\s*number|customer\s*name|narration|source\s*of\s*funds|deposit\s*amount|transaction\s*status|terminal\s*id", line.text)
        if not match:
            continue
        box = line.box
        dx = box[1][0] - box[0][0]
        if dx < 100 or float(getattr(line, "confidence", 0.0) or 0.0) < 0.8:
            continue
        slope = (box[1][1] - box[0][1]) / dx
        if abs(slope) <= 0.3:
            category = re.sub(r"\s+", "", match.group(0).lower())
            categories.setdefault(category, []).append(slope)
    if len(categories) < 3:
        return 0.0
    slopes = [statistics.median(values) for values in categories.values()]
    median = statistics.median(slopes)
    if not 0.08 <= abs(median) <= 0.25:
        return 0.0
    if sum(abs(value - median) <= 0.035 for value in slopes) < 3:
        return 0.0
    return median


def _local_cdm_label_slope(lines, label_line) -> float:
    """Estimate local text slope around a curved CDM DEPOSIT AMOUNT row."""
    box = label_line.box
    if not box or len(box) < 4:
        return 0.0
    dx = box[1][0] - box[0][0]
    if dx < 80:
        return 0.0
    label_slope = (box[1][1] - box[0][1]) / dx
    if not 0.06 <= abs(label_slope) <= 0.30:
        return 0.0
    label_cy = _line_center_y(box)
    agreeing = [label_slope]
    for other in lines:
        if other is label_line or not other.box or len(other.box) < 4:
            continue
        if abs(_line_center_y(other.box) - label_cy) > 260.0:
            continue
        odx = other.box[1][0] - other.box[0][0]
        if odx < 80 or float(getattr(other, "confidence", 0.0) or 0.0) < 0.8:
            continue
        os = (other.box[1][1] - other.box[0][1]) / odx
        if abs(os - label_slope) <= 0.045:
            agreeing.append(os)
    if len(agreeing) < 3:
        return 0.0
    return statistics.median(agreeing)


def _is_rotated_box(box) -> bool:
    """检测非水平/垂直的旋转文本框（如截图上的斜向水印、批注）。

    正常文本四边分别接近水平/垂直，斜向文本顶边两点 y 差（或侧边 x 差）明显偏大。
    """
    (x0, y0), (x1, y1), (x2, y2), (x3, y3) = box
    return (
        abs(y0 - y1) > 25.0
        or abs(y2 - y3) > 25.0
        or abs(x0 - x3) > 25.0
        or abs(x1 - x2) > 25.0
    )


def _is_tall_box(box) -> bool:
    """轴对齐但明显竖直的文本框（竖拍凭条上 OCR 读出的竖排标签）。"""
    xs = [p[0] for p in box]
    ys = [p[1] for p in box]
    w = max(xs) - min(xs)
    h = max(ys) - min(ys)
    return h > max(60.0, 1.5 * max(w, 1.0))


def _sorted_by_y(lines) -> List:
    return sorted(lines, key=lambda l: _line_center_y(l.box))


def dedup_lines(lines) -> List:
    """按「文本 + 位置」去重 OCR 行。

    多个预处理变体会对同一图像产生近似重复的行（同文本、近似同坐标），需要合并；
    但现金存款凭条的表格里，同文本可能出现在不同单元格 / 不同行（如 NOTES 列多个
    "1"、VALUE 与 AMOUNT 列的 "100.00"），纯文本去重会把它们错误合并成一列。这里用
    (小写文本, y 桶, x 桶) 作为键，既合并变体重复行，又保留不同位置的同文本行。
    """
    dedup: dict = {}
    for ln in lines:
        key = ln.text.strip().lower()
        if not key:
            continue
        pos = (int(_line_center_y(ln.box) // 8), int(_line_center_x(ln.box) // 8))
        k = (key, pos)
        if k not in dedup or ln.confidence > dedup[k].confidence:
            dedup[k] = ln
    return sorted(dedup.values(), key=lambda l: l.confidence, reverse=True)


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip(" .:：-[]")


def _parse_money(s: str) -> Optional[float]:
    if not s:
        return None
    # OCR 把币种词 LKR 读成 "1.KR"、"1KR" 等：短数字+点/无点+字母，不是金额
    if re.match(r"^\s*\d{1,2}\.?[A-Za-z]{1,3}\s*$", s):
        return None
    # 账号形态（如 "LKR 055-2-001-2-3595355"）不能当金额
    if re.search(r"\d+-\d+-\d+", s):
        return None
    # OCR 常在千分位逗号后插入空格（如 "5, 000.00"），先去掉数字间空格
    s = re.sub(r"(?<=\d)[,\s]+(?=\d)", ",", s)
    s = re.sub(r"(?<=\d)\s+(?=\d)", "", s)
    m = _MONEY_RE.search(s)
    if m:
        # 多个点号说明 OCR 把千分位逗号读成了点（如 "5.000.00"），
        # _MONEY_RE 只匹配到 "5.00"，需用 flexible 解析还原
        if s.count(".") > 1:
            return _parse_flexible_money(s)
        try:
            return float(m.group(0).replace(",", ""))
        except ValueError:
            return None
    # _MONEY_RE 匹配不到（无小数点、或点号混淆），尝试 flexible 解析
    val = _parse_flexible_money(s)
    if val is not None:
        return val
    m = re.search(r"\d[\d,]*", s)
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return None


def _value_after_label(line_text: str, label: str) -> Optional[str]:
    # label 中字母数字易混淆字符做 OCR 容错（O↔0、I↔1），兼容 "ACC0UNT" 匹配 "ACCOUNT"
    pattern = re.escape(label)
    pattern = re.sub(r"[Oo0]", "[O0]", pattern)
    pattern = re.sub(r"[Ii1]", "[I1]", pattern)
    # 短标签 "Bank" 必须在行首，否则 "Commercial Bank PLC" 会被截成 "PLC"
    if label.lower() in {"bank", "name"}:
        m = re.search(r"^\s*" + pattern + r"\b\s*[:：]?\s*(.+)", line_text, re.IGNORECASE)
    else:
        m = re.search(r"\b" + pattern + r"\b\s*[:：]?\s*(.+)", line_text, re.IGNORECASE)
    if not m:
        return None
    value = _clean(m.group(1))
    return value or None


def _value_line_above(idx: int, lines, label_line):
    """取标签正上方同列最近的值行（竖拍手机截图：原左值转到标签上方）。"""
    tall = _is_tall_box(label_line.box)
    label_top = min(p[1] for p in label_line.box)
    base_y = label_top if tall else _line_center_y(label_line.box)
    label_left = min(p[0] for p in label_line.box)
    label_cx = _line_center_x(label_line.box)
    best = None
    for j, other in enumerate(lines):
        if j == idx:
            continue
        text = other.text.strip()
        if not text or _looks_like_label_text(text):
            continue
        other_bottom = max(p[1] for p in other.box)
        y = _line_center_y(other.box)
        other_left = min(p[0] for p in other.box)
        other_cx = _line_center_x(other.box)
        if tall:
            dy = base_y - other_bottom
            # 竖拍手机 UI 标签与值纵向间距常 400–600px
            if dy < -40 or dy > 700:
                continue
            dy = max(dy, 0.0) + 0.01
        else:
            dy = base_y - y
            if dy <= 2 or dy > 180:
                continue
        dx = min(abs(other_left - label_left), abs(other_cx - label_cx))
        if dx >= 140:
            continue
        score = (dy, dx)
        if best is None or score < best[0]:
            best = (score, other)
    return best[1] if best else None


def _value_above(idx: int, lines, label_line) -> Optional[str]:
    """取标签正上方最近的值行文本。"""
    ln = _value_line_above(idx, lines, label_line)
    return _clean(ln.text) if ln else None


def _merge_x_adjacent_fragments(lines, seed_line, wanted_norms: set) -> str:
    """竖排 OCR 把长姓名拆成左右相邻碎片时，按 x 拼回同一值。"""
    sy0 = min(p[1] for p in seed_line.box)
    sy1 = max(p[1] for p in seed_line.box)
    seed_h = max(sy1 - sy0, 1.0)
    cands = []
    for other in lines:
        text = other.text.strip()
        if not text or _looks_like_label_text(text):
            continue
        if _norm_label(text) in wanted_norms:
            continue
        oy0 = min(p[1] for p in other.box)
        oy1 = max(p[1] for p in other.box)
        overlap = max(0.0, min(sy1, oy1) - max(sy0, oy0))
        if overlap < 0.25 * min(seed_h, max(oy1 - oy0, 1.0)):
            continue
        cands.append(other)
    if not cands:
        return _clean(seed_line.text)
    # 同框 OCR 变体（掩码账号 90***/00***）只留置信度最高者，避免拼成两串
    cands.sort(
        key=lambda ln: (
            -float(getattr(ln, "confidence", 0.0) or 0.0),
            _line_center_x(ln.box),
        )
    )
    unique = []
    for ln in cands:
        cx, cy = _line_center_x(ln.box), _line_center_y(ln.box)
        if any(abs(cx - _line_center_x(u.box)) < 35 and abs(cy - _line_center_y(u.box)) < 35 for u in unique):
            continue
        unique.append(ln)
    cands = sorted(unique, key=lambda ln: (_line_center_x(ln.box), _line_center_y(ln.box)))
    xs = [_line_center_x(ln.box) for ln in cands]
    seed_i = next((i for i, ln in enumerate(cands) if ln is seed_line), None)
    if seed_i is None:
        seed_i = min(
            range(len(cands)),
            key=lambda i: abs(xs[i] - _line_center_x(seed_line.box)),
        )
    lo = hi = seed_i
    while lo > 0 and xs[lo] - xs[lo - 1] < 90:
        lo -= 1
    while hi + 1 < len(cands) and xs[hi + 1] - xs[hi] < 90:
        hi += 1
    parts = [_clean(ln.text) for ln in cands[lo : hi + 1] if _clean(ln.text)]
    out = []
    for p in parts:
        if out and _norm_label(out[-1]) == _norm_label(p):
            continue
        out.append(p)
    return " ".join(out)


def _boxes_overlap_same_row(box_a, box_b) -> bool:
    """判断两个 OCR 框是否指向同一行文本（高重合度的多变体重复检测）。"""
    ax0, ax1 = min(p[0] for p in box_a), max(p[0] for p in box_a)
    ay0, ay1 = min(p[1] for p in box_a), max(p[1] for p in box_a)
    bx0, bx1 = min(p[0] for p in box_b), max(p[0] for p in box_b)
    by0, by1 = min(p[1] for p in box_b), max(p[1] for p in box_b)
    min_w = min(ax1 - ax0, bx1 - bx0)
    min_h = min(ay1 - ay0, by1 - by0)
    if min_w <= 0 or min_h <= 0:
        return False
    inter_x = max(0.0, min(ax1, bx1) - max(ax0, bx0))
    inter_y = max(0.0, min(ay1, by1) - max(ay0, by0))
    return (inter_x / min_w) >= 0.5 and (inter_y / min_h) >= 0.5


def _value_below(idx: int, lines, label_line) -> Optional[str]:
    """取标签正下方最近的值行。

    用中心点 x + 收紧的水平窗口，避免 CDM 并排表头把邻列 TERMINAL ID
    （left-x 仍可能落入旧的 200px 窗口）抢给 DATE/TIME。
    打分优先更近的下一行（dy），再比水平对齐（dx）：TRACE 的值常印在 TIME
    列正下方，若先比 dx 会越过本列的 HH:MM 误取 TRACE 号。
    竖排高标签以底边起算 dy，否则标签自身高度会把正下方值挤出 160px 窗口。
    同一位置多变体重复框（X/Y 高重合）优先取置信度更高者，避免 1–2px 抖动选中噪点尾字符。
    """
    tall = _is_tall_box(label_line.box)
    label_bottom = max(p[1] for p in label_line.box)
    base_y = label_bottom if tall else _line_center_y(label_line.box)
    label_left = min(p[0] for p in label_line.box)
    label_cx = _line_center_x(label_line.box)
    best = None
    for j, other in enumerate(lines):
        if j == idx:
            continue
        text = other.text.strip()
        if not text or _looks_like_label_text(text):
            continue
        other_top = min(p[1] for p in other.box)
        y = _line_center_y(other.box)
        other_left = min(p[0] for p in other.box)
        other_cx = _line_center_x(other.box)
        if tall:
            dy = other_top - base_y
            if dy < -15 or dy > 220:
                continue
            dy = max(dy, 0.0) + 0.01  # 保持「越近越好」
        else:
            dy = y - base_y
            if dy <= 2 or dy > 160:
                continue
        # 宽标签（如 Beneficiary Account Number）中心偏右，值往往左对齐；
        # 窄并列表头则中心对齐更稳。取 left/center 较小 dx。
        dx = min(abs(other_left - label_left), abs(other_cx - label_cx))
        if dx >= 140:
            continue
        score = (dy, dx)
        if best is None:
            best = (score, text, other.box, other.confidence)
        elif _boxes_overlap_same_row(best[2], other.box):
            if other.confidence > best[3]:
                best = (min(best[0], score), text, other.box, other.confidence)
        elif score < best[0]:
            best = (score, text, other.box, other.confidence)
    return best[1] if best else None


def _value_to_right(idx: int, lines, label_line) -> Optional[str]:
    """左标右值的两栏版式：取与标签行同一水平带、位于其右侧的值行文本。

    用垂直重叠度挑选右侧候选行，避免把相邻标签的值张冠李戴。
    """
    best_line = _value_line_to_right(idx, lines, label_line)
    return _clean(best_line.text) if best_line else None


def _value_line_to_right(idx: int, lines, label_line):
    """返回与标签同行、位于右侧的最佳值行对象。

    同一位置多变体重复框（X/Y 高重合）优先取置信度更高者，避免 1–2px 抖动选中噪点字符。
    """
    ly0 = min(p[1] for p in label_line.box)
    ly1 = max(p[1] for p in label_line.box)
    label_right_x = max(p[0] for p in label_line.box)
    best = None
    for j, other in enumerate(lines):
        if j == idx:
            continue
        ox0 = min(p[0] for p in other.box)
        oy0 = min(p[1] for p in other.box)
        oy1 = max(p[1] for p in other.box)
        if ox0 < label_right_x - 20:
            continue
        if max(ly0, oy0) >= min(ly1, oy1):
            continue  # 无垂直重叠
        overlap = min(ly1, oy1) - max(ly0, oy0)
        if best is None:
            best = (overlap, other)
        elif _boxes_overlap_same_row(best[1].box, other.box):
            if other.confidence > best[1].confidence:
                best = (max(best[0], overlap), other)
        elif overlap > best[0]:
            best = (overlap, other)
    return best[1] if best else None


def _value_line_to_left(idx: int, lines, label_line):
    """返回与标签同一水平带、位于左侧的最佳值行（竖拍 CDM：值在标签左侧）。"""
    ly0 = min(p[1] for p in label_line.box)
    ly1 = max(p[1] for p in label_line.box)
    label_left_x = min(p[0] for p in label_line.box)
    best = None
    for j, other in enumerate(lines):
        if j == idx:
            continue
        ox1 = max(p[0] for p in other.box)
        oy0 = min(p[1] for p in other.box)
        oy1 = max(p[1] for p in other.box)
        if ox1 > label_left_x + 25:
            continue
        if max(ly0, oy0) >= min(ly1, oy1):
            continue
        overlap = min(ly1, oy1) - max(ly0, oy0)
        gap = label_left_x - ox1
        score = (-overlap, gap)
        if best is None or score < best[0]:
            best = (score, other)
    return best[1] if best else None


def _right_column_value(idx: int, lines, label_line, max_vy: float = 170.0) -> Optional[str]:
    """左标右值两栏版式：取标签行右侧（可略偏下）最近的一条右列值行文本。

    部分电子回单的值比标签略低（如 BOC "Other Charges" 的值在标签下一行），严格按
    垂直重叠会取空，这里用「在标签右侧 + 垂直方向不高于 max_vy」的宽松窗口兜底。
    """
    best_line = _right_column_line(idx, lines, label_line, max_vy=max_vy)
    return _clean(best_line.text) if best_line else None


def _right_column_line(idx: int, lines, label_line, max_vy: float = 170.0):
    """返回标签右侧（可略偏下）的最佳值行对象。"""
    ly = _line_center_y(label_line.box)
    rx = max(p[0] for p in label_line.box)
    best = None
    for j, other in enumerate(lines):
        if j == idx:
            continue
        ox = min(p[0] for p in other.box)
        oy = _line_center_y(other.box)
        if ox < rx - 15:
            continue
        if oy < ly - 5 or oy - ly > max_vy:
            continue
        if best is None or oy < best[0]:
            best = (oy, other)
    return best[1] if best else None


def _row_has_left_label(lines, value_line, other, base_left_x, x_tol: float = 140.0, y_tol: float = 20.0) -> bool:
    """判断候选行 other 左侧同一水平带是否存在标签行。"""
    oy = _line_center_y(other.box)
    for peer in lines:
        if peer is value_line or peer is other:
            continue
        py = _line_center_y(peer.box)
        if abs(py - oy) > y_tol:
            continue
        px = min(p[0] for p in peer.box)
        if px < base_left_x - x_tol:
            return True
    return False


def _collect_column_block(lines, value_line, max_gap: float = 400.0, x_tol: float = 140.0, min_gap: float = 30.0) -> str:
    """拼接同一右列连续值块，兼容目标值换到下一行的电子回执版式。

    向下扫描，区分三种情况：
    * y 间距过小（min_gap）视为同一水平带的 OCR 重复变体，跳过；
    * 左侧同一水平带出现标签行，说明进入下一组字段，停止；
    * 右侧同列的行视为当前值的续行，拼接。
    """
    parts = [_clean(value_line.text)]
    base_left_x = min(p[0] for p in value_line.box)
    last_y = _line_center_y(value_line.box)
    seen_value = False
    for other in _sorted_by_y(lines):
        if other is value_line:
            seen_value = True
            continue
        if not seen_value:
            continue
        oy = _line_center_y(other.box)
        dy = oy - last_y
        if dy > max_gap:
            break
        if dy < min_gap:
            continue  # 同一水平带的重复变体
        ox = min(p[0] for p in other.box)
        if ox < base_left_x - x_tol:
            break  # 左侧出现新标签行，进入下一组字段
        if _row_has_left_label(lines, value_line, other, base_left_x, x_tol=x_tol):
            break  # 右侧行但左侧同行有标签，属下一字段
        if ox > base_left_x + x_tol:
            continue  # 更靠右的其它内容（如 logo）
        text = _clean(other.text)
        if not text or _looks_like_label_text(text):
            continue
        parts.append(text)
        last_y = oy
    return " ".join(parts)


def _looks_like_notes_header(text: str) -> bool:
    """NOTES 表头；OCR 常把 N 读成 H（HOTES）。"""
    t = " ".join((text or "").lower().split()).strip(":.")
    return t in {"notes", "hotes", "hote"} or t.startswith(("notes", "hotes"))


def _has_notes_value_table(lines) -> bool:
    texts = {" ".join(ln.text.lower().split()) for ln in lines}
    has_notes = any(_looks_like_notes_header(t) for t in texts)
    has_value = any("value" == t or t.startswith("value") for t in texts)
    if has_notes and has_value:
        return True
    # Left-edge crop can clip "NOTES" to "OTES" when VALUE + AMOUNT headers are intact.
    has_clipped_notes = any(t.strip(":.") == "otes" for t in texts)
    has_amount = any(t.strip(":.") in {"amount", "anount"} for t in texts)
    return has_clipped_notes and has_value and has_amount


def _recover_cdm_deposit_amount_from_notes_band(lines) -> Optional[float]:
    """CDM 漏读 DEPOSIT AMOUNT 标签时：从 NOTES/VALUE/AMOUNT 带回收总额。

    典型：表头 + 行金额/存款总额均为 15.000.00，标签被拇指挡住。
    不完整面额表只有行金额（如 400.00=4×100）时不得当成存款总额。
    """
    if not lines:
        return None
    # 面额表三条 AMOUNT 行齐全时，列加总比被折痕误读的总额行更可靠。
    # 例如总额 11,400 被识别成 400，但行小计仍是 400+1,000+10,000。
    summed = _sum_cdm_notes_amount_column(lines)
    if summed is not None:
        return summed
    anchor_ys = []
    for ln in lines:
        low = " ".join(ln.text.lower().split())
        if (
            _looks_like_notes_header(low)
            or low in {"value", "amount"}
            or low.startswith(("value", "deposit amount", "depositamount"))
        ):
            anchor_ys.append(_line_center_y(ln.box))
        elif re.search(r"(?i)\blkr\b", ln.text) and _parse_money(ln.text) is None:
            # 单独 LKR 常在总额旁
            anchor_ys.append(_line_center_y(ln.box))
    if anchor_ys:
        y_min = min(anchor_ys) - 80
    else:
        ys = [_line_center_y(ln.box) for ln in lines if ln.box]
        if not ys:
            return None
        y_min = max(ys) * 0.55

    cands: list = []
    qty_like = 0
    for ln in lines:
        if not ln.box:
            continue
        cy = _line_center_y(ln.box)
        if cy < y_min:
            continue
        text = ln.text.strip()
        if re.fullmatch(r"\d{1,3}", text):
            qty_like += 1
            continue  # 张数
        if _is_denomination_label_line(text):
            continue
        if _looks_like_label_text(text):
            continue
        val = _parse_money(text)
        if val is None or val < 100 or val >= 50_000_000:
            continue
        # 无小数形态的超长整数多半是账号
        if val >= 1_000_000 and val == int(val) and not re.search(
            r"(?i)lkr|rs\.?|[.,]\d{2}", text
        ):
            continue
        conf = float(getattr(ln, "confidence", 0.0) or 0.0)
        cands.append((val, cy, conf, val in _COMMON_DENOMS))
    if not cands:
        return None
    counts = Counter(round(c[0], 2) for c in cands)
    non = [c for c in cands if not c[3]]
    picked = None
    if non:
        max_val = max(c[0] for c in non)
        # 行 AMOUNT + DEPOSIT 总额重复出现 → 可信
        if counts[round(max_val, 2)] >= 2:
            top = [c for c in non if abs(c[0] - max_val) < 0.01]
            top.sort(key=lambda c: (-c[2], -c[1]))
            picked = top[0][0]
        else:
            others = [c[0] for c in cands if abs(c[0] - max_val) > 0.01]
            # 多行面额表时：候选必须严格大于带内其它金额，否则只是某一行小计（如 400）
            if not (others and max_val <= max(others) + 0.01) and not (
                qty_like >= 2 and not others
            ):
                top = [c for c in non if abs(c[0] - max_val) < 0.01]
                top.sort(key=lambda c: (-c[2], -c[1]))
                picked = top[0][0]
    if picked is None:
        # 仅有面额面值时：同一金额至少出现两次（行 AMOUNT + DEPOSIT 总额）才采纳
        dups = [v for v, n in counts.items() if n >= 2]
        if dups:
            picked = max(dups)
    if picked is None:
        # VALUE 列漏读时：NOTES 张数行与 AMOUNT 列行数一致则加总行小计
        picked = _sum_cdm_notes_amount_column(lines)
    return picked


def _last_cdm_fused_money(text: str) -> Optional[float]:
    """取直读粘连行最右金额：``LKR5000.0010.000.00`` → 10,000。

    CDM 行直读会把 VALUE 与 AMOUNT 两列粘在一起；票面 AMOUNT 在最右侧，
    因而只能在 NOTES 表上下文中使用这个规则。
    """
    compact = re.sub(r"\s+", "", text or "")
    # 拆开粘连的两列金额（如 "1.000.002.000.00" → "1.000.00" + "2.000.00"）
    parts = re.split(r"(?<=[.,]00)(?=[1-9])", compact)
    tail = parts[-1]
    matches = list(re.finditer(r"\d{1,3}(?:[.,]\d{3})*[.,]\d{1,2}", tail))
    if not matches:
        return None
    last_m = matches[-1]
    # 若最右小数金额后面还紧跟数字（如 "500.001000"），说明匹配到的是左侧 VALUE，
    # 而右侧 AMOUNT 缺小数点；勿把左侧面额误当右侧行金额。
    if last_m.end() < len(tail) and re.fullmatch(r"\d{3,}", tail[last_m.end():]):
        return None
    val = _parse_money(last_m.group(0))
    if val is None or val < 100 or val >= 50_000_000:
        return None
    return val


def _sum_cdm_notes_amount_column(lines) -> Optional[float]:
    """NOTES/VALUE/AMOUNT 表：张数行与 AMOUNT 列一一对应时加总为存款额。

    折痕常漏 VALUE 的 5,000，但仍可能认出 AMOUNT 的 10,000.00；
    此时 400+1000+10000=11400 比放弃更可靠。
    """
    if not _has_notes_value_table(lines):
        return None
    ordered = _sorted_by_y(lines)
    headers: dict = {}
    for ln in ordered:
        t = ln.text.strip().lower().rstrip(":.")
        if _looks_like_notes_header(t):
            t = "notes"
        if t in ("notes", "value", "amount") and t not in headers:
            headers[t] = (ln, _line_center_x(ln.box), _line_center_y(ln.box))
    if not ("notes" in headers and "amount" in headers):
        return None
    notes_cx = headers["notes"][1]
    amount_cx = headers["amount"][1]
    value_cx = headers["value"][1] if "value" in headers else (notes_cx + amount_cx) / 2
    if not (notes_cx < value_cx < amount_cx or notes_cx < amount_cx):
        return None
    b_amt = (value_cx + amount_cx) / 2 if "value" in headers else (notes_cx + amount_cx) / 2
    header_y = min(headers[k][2] for k in headers)
    qty_rows: list = []
    amount_cands: list = []
    total_lkr_ys = [
        _line_center_y(ln.box)
        for ln in ordered
        if re.fullmatch(r"(?i)\s*lkr\s*", ln.text)
        and _line_center_y(ln.box) > header_y + 180
    ]
    # 最底部独立 LKR 是 DEPOSIT AMOUNT 行；它及其误读总额不能混入行小计。
    row_y_max = max(total_lkr_ys) - 45 if total_lkr_ys else float("inf")
    deposit_label_y = _cdm_deposit_label_y(ordered)
    if deposit_label_y is not None:
        row_y_max = min(row_y_max, deposit_label_y - 2)
    notes_box = headers["notes"][0].box
    notes_left = min(p[0] for p in notes_box)
    notes_w = max(p[0] for p in notes_box) - notes_left
    notes_x_min = notes_left - max(120.0, notes_w)
    for ln in ordered:
        y = _line_center_y(ln.box)
        if y <= header_y + 2:
            continue
        t = ln.text.strip()
        low = t.lower().rstrip(":.")
        if low in ("notes", "value", "amount") or "deposit" in low:
            continue
        cx = _line_center_x(ln.box)
        if y >= row_y_max:
            continue
        if notes_x_min <= cx < b_amt and re.fullmatch(r"\d{1,3}", t):
            conf = float(getattr(ln, "confidence", 0.0) or 0.0)
            if qty_rows and abs(y - qty_rows[-1][0]) < 15:
                if conf > qty_rows[-1][2]:
                    qty_rows[-1] = (y, int(t), conf)
            else:
                qty_rows.append((y, int(t), conf))
        elif cx >= b_amt:
            # 宽框是 direct-recognition 行，最右 token 才是 AMOUNT；
            # 普通窄框仍按原始金额解析。
            box_w = max(p[0] for p in ln.box) - min(p[0] for p in ln.box)
            val = _last_cdm_fused_money(t) if box_w > 700 else _parse_money(t)
            if val is None or val < 100 or val >= 50_000_000:
                continue
            conf = float(getattr(ln, "confidence", 0.0) or 0.0)
            has_dec = bool(re.search(r"[.,]\s*\d{2}\s*$", t))
            amount_cands.append((y, val, conf, has_dec))

    # 同行多个 OCR 变体按 y 聚类，再取金额众数（优先带标准 .00 小数格式，拒绝丢小数点放大 100 倍的整数）。
    amount_groups: list = []
    for y, val, conf, has_dec in sorted(amount_cands):
        if amount_groups and abs(y - amount_groups[-1][0][0]) < 40:
            amount_groups[-1].append((y, val, conf, has_dec))
        else:
            amount_groups.append([(y, val, conf, has_dec)])
    amount_rows: list = []
    for group in amount_groups:
        dec_group = [item for item in group if item[3]]
        active = dec_group if dec_group else group
        counts = Counter(round(item[1], 2) for item in active)
        picked_val = max(
            counts,
            key=lambda value: (
                counts[value],
                max(item[2] for item in active if round(item[1], 2) == value),
            ),
        )
        matching = [item for item in active if round(item[1], 2) == picked_val]
        best = max(matching, key=lambda item: item[2])
        amount_rows.append((sum(item[0] for item in matching) / len(matching), best[1]))

    if len(amount_rows) > len(qty_rows) >= 2:
        amount_rows = amount_rows[: len(qty_rows)]
    if len(qty_rows) < 2 or len(qty_rows) != len(amount_rows):
        return None
    total = sum(v for _, v in amount_rows)
    if total < 100:
        return None
    # 加总必须严格大于任一单行（否则只是重复识别同一行）
    if total <= max(v for _, v in amount_rows) + 0.01:
        return None
    return total


def _money_near_label_right(lines, label_line, max_dy: float = 260.0) -> Optional[float]:
    """取 DEPOSIT AMOUNT 旁最近的金额。

    正拍：标签右侧（可略偏上下）；竖排：同列（近 x，值常在标签上方），
    有 NOTES/VALUE 面额表时优先非面额面值（避免 5,000 抢走 10,200）。
    """
    ly = _line_center_y(label_line.box)
    label_cx = _line_center_x(label_line.box)
    rx = max(p[0] for p in label_line.box) - 15
    tall = _is_tall_box(label_line.box)
    label_is_deposit = "deposit" in label_line.text.lower() and "amount" in _norm_label(
        label_line.text
    )
    skip_denoms = label_is_deposit and _has_notes_value_table(lines)
    slope = (
        (_cdm_skew_slope(lines) or _local_cdm_label_slope(lines, label_line))
        if (label_is_deposit and not tall)
        else 0.0
    )
    cands: list = []
    for other in lines:
        if other is label_line:
            continue
        if re.search(r"(?i)account\s*number|customer\s*name|source\s*of\s*funds", other.text):
            continue
        val = _parse_money(other.text)
        if val is None:
            continue
        if val < 100 and val == int(val):
            continue
        if val >= 50_000_000 or (
            val >= 1_000_000
            and val == int(val)
            and not re.search(r"(?i)lkr|rs\.?|[.,]\d{2}", other.text)
        ):
            continue
        ox0 = min(p[0] for p in other.box)
        ocx = _line_center_x(other.box)
        ocy = _line_center_y(other.box)
        expected_y = ly + slope * (ocx - label_cx) if slope != 0.0 else ly
        dy = abs(ocy - expected_y)
        dx = abs(ocx - label_cx)
        if tall:
            # 竖排同列：允许较大纵向间距（金额在标签上方）
            if dx > 150:
                continue
            if dy > max(max_dy * 3.0, 900.0):
                continue
            score = (dx, dy, -val)
        else:
            if ox0 < rx:
                continue
            if dy > max_dy:
                continue
            if skip_denoms and val in {20, 50, 100, 200, 500, 1000, 2000} and dy > 60:
                continue
            score = (dy, dx, -val)
        cands.append((score, val, val in _COMMON_DENOMS, bool(re.search(r"[.,]\s*\d{2}\b", other.text))))
    if not cands:
        return None
    # 有面额表时：DEPOSIT AMOUNT 取「大于最大面额」的最大非面额额（如 11,400），
    # 切勿取几何最近的行小计（400=4×100）。真总额恰等于面额时仍可回退面额候选。
    if skip_denoms:
        non_denom = [c for c in cands if not c[2]]
        denom_vals = [c[1] for c in cands if c[2]]
        max_denom = max(denom_vals) if denom_vals else 0.0
        big_non = [c for c in non_denom if c[1] > max_denom + 0.01]
        if big_non:
            dec_big = [c for c in big_non if c[3]]
            pool = dec_big if dec_big else big_non
            return max(pool, key=lambda c: c[1])[1]
        if non_denom and not denom_vals:
            # 仅有行小计（400、1000）时不要把最近的当总额
            max_non = max(c[1] for c in non_denom)
            others = [c[1] for c in non_denom if abs(c[1] - max_non) > 0.01]
            if others and max_non > max(others) + 0.01:
                return max_non
            return None
        # 非面额都不超过面额面值：可能真存一张 5000；取最大面额候选
        if denom_vals and not big_non:
            return max(denom_vals)
        return None
    cands.sort(key=lambda c: c[0])
    return cands[0][1]


def _right_column_for(ordered, label_texts) -> Optional[str]:
    """在有序行里找标签独占一行（精确匹配）后取右列值。"""
    wanted = {t.lower().strip(":：. ") for t in label_texts}
    for i, ln in enumerate(ordered):
        t = ln.text.strip().strip(":：. ").lower()
        if t not in wanted:
            continue
        v = _right_column_value(i, ordered, ln)
        if v and not _looks_like_label_text(v):
            return v
    return None


def _match_label_value(lines, labels) -> Optional[str]:
    """按标签（同名多词）定位取值，支持行内值、右侧两栏值与下一行取值。"""
    ordered = _sorted_by_y(lines)
    for ln in ordered:
        for lbl in labels:
            if lbl == "name":
                continue  # 通用 name 用专门的 _match_name 处理，避免 "bank name" 干扰
            value = _value_after_label(ln.text, lbl)
            if value and not _looks_like_label_text(value):
                return value
    # 标签单独一行 -> 先右侧两栏（电子回单），再正下方（纸质上下版式）
    for i, ln in enumerate(ordered):
        t = ln.text.strip().strip(":：. ").lower()
        for lbl in labels:
            if t == lbl.lower():
                side = _value_to_right(i, ordered, ln)
                if side and not _looks_like_label_text(side):
                    return side
                below = _value_below(i, ordered, ln)
                if below and not _looks_like_label_text(below):
                    return below
    return None


_FIELD_WORDS = {
    "no", "no.", "name", "number", "bank", "ref", "reference", "amount",
    "date", "time", "currency", "narration", "status", "account", "code",
    "terminal", "id", "trace", "branch", "mobile", "source", "funds",
    "notes", "value", "customer", "transaction",
}


def _is_transaction_type(low: str) -> bool:
    """判断是否为交易类型描述（如 'cardless deposit'、'cash withdrawal'）。

    这类行不是金额标签，其右侧/下方的值不属于金额，提取主金额时需跳过，
    避免把交易类型后面的无关文本（甚至收据外的噪点）误解析为金额。
    """
    return any(k in low for k in ("cardless", "carless", "caroless", "withdrawal", "transfer", "cheque", "cash "))


_KNOWN_LABEL_COMPACT = frozenset(
    {
        "narration",
        "mobileno",
        "accountnumber",
        "accountno",
        "customername",
        "sourceoffunds",
        "depositamount",
        "transaction",
        "transactionstatus",
        "terminalid",
        "trace",
        "date",
        "time",
        "notes",
        "value",
        "amount",
        "remarks",
        "branch",
        "status",
        "receiversaccountno",
        "receiversaccountnumber",
        "receiversbank",
        "receiversname",
        "sendersaccountno",
        "sendersaccountnumber",
        "sendersname",
        "sendersbank",
        "sendersbankname",
        "feescharges",
        "feesandcharges",
        "feecharges",
    }
)


def _is_near_known_label(value: str) -> bool:
    """识别 OCR 残缺/串字标签：IARRATION、IOBILE NO、IT AMOUNT、NSACTION STATUS 等。"""
    compact = _norm_label(value)
    if not compact or len(compact) < 4:
        return False
    if compact in _KNOWN_LABEL_COMPACT:
        return True
    # ACCOUNT NUMISE H / ACCOUNT NUMBE 等：以 accountnum 开头的残片
    if compact.startswith("accountnum") and len(compact) <= 16:
        return True
    for lab in _KNOWN_LABEL_COMPACT:
        if len(lab) < 4:
            continue
        # 前缀 1–2 个噪点字母：iarration / iobileno / itamount
        if compact.endswith(lab) and 0 < len(compact) - len(lab) <= 2:
            return True
        # 截断标签：nsactionstatus / erminalid / ranaction
        if lab.endswith(compact) and 0 < len(lab) - len(compact) <= 3:
            return True
        if abs(len(compact) - len(lab)) > 3:
            continue
        # 少量替换：iobileno ↔ mobileno；accountnumiseh ↔ accountnumber
        # 短标签（如 date/time/name）只允许 1 字符误差，避免把 case/cash/loan/paid 等常见备注误判为标签
        mismatch = sum(1 for a, b in zip(compact, lab) if a != b)
        mismatch += abs(len(compact) - len(lab))
        limit = 3 if len(lab) >= 10 else (2 if len(lab) >= 6 else 1)
        if mismatch <= limit:
            return True
    return False


def _looks_like_label_text(value: str) -> bool:
    """某些标签后紧跟的其实是另一个标签（如账户行 "Account No 138200..." 里
    "account" 匹配后得到 "no 138200..."）。此处用于剔除明显是标签残留的取值。"""
    low = value.lower().strip()
    words = [w for w in re.split(r"[\s:：.\-&]+", low) if w]
    if not words:
        return True
    if all(w in _FIELD_WORDS for w in words):
        return True  # 整值只由字段词组成，如 "Reference Number"
    if _is_near_known_label(value):
        return True
    # BOC/NSB 等：整行就是下一字段标题（Sender's Account No / Fees & Charges）
    if re.match(
        r"(?i)^(sender|receiver|beneficiary)'?s?\s+(account|name|bank)\b",
        low,
    ):
        return True
    if re.match(r"(?i)^fees?\s*&?\s*charges?$", low.replace(" ", "")) or re.match(
        r"(?i)^fees?\s*&?\s*charges?$", low
    ):
        return True
    for token in ("no", "no.", "name", "number", "bank", "ref", "amount", "date"):
        if low == token or low.startswith(token + " "):
            rest = low[len(token):].strip(" .:：")
            if not rest:
                return True
    return False


def _match_name(zone_lines, directional_labels) -> Optional[str]:
    """姓名：先用方向性标签（sender's name / beneficiary name ...），
    再用行首的通用 "Name" 兜底（分区已区分付款/收款，避免歧义）。"""
    v = _match_label_value(zone_lines, directional_labels)
    if v:
        return _clean(v)
    ordered = _sorted_by_y(zone_lines)
    for ln in ordered:
        m = re.match(r"^\s*name\b\s*[:：]?\s*(.+)", ln.text, re.IGNORECASE)
        if m:
            v = _clean(m.group(1))
            if v and not re.match(r"^\d", v):
                return v
    # 标签独占一行 -> 右侧两栏 / 正下方取值（People's Pay 等左标右值版式）
    for i, ln in enumerate(ordered):
        if ln.text.strip().strip(":：. ").lower() != "name":
            continue
        side = _value_to_right(i, ordered, ln)
        if side and not _looks_like_label_text(side) and not re.match(r"^\d", side):
            return side
        below = _value_below(i, ordered, ln)
        if below and not _looks_like_label_text(below) and not re.match(r"^\d", below):
            return below
    return None


def _extract_account(zone_lines, labels) -> Optional[str]:
    """在区域内用账号标签找第一个能提取出数字/掩码的行。

    要求真正的账号数字（至少 6 位数字/星号），避免把 "Account Currency" /
    "Account Name" 这些仅含 "account" 关键词的行误当成账号。
    """
    ordered = _sorted_by_y(zone_lines)
    for ln in ordered:
        for lbl in labels:
            value = _value_after_label(ln.text, lbl)
            if value:
                tok = _account_token(value)
                if tok:
                    return tok
    # 标签独占一行 -> 右侧两栏 / 正下方取值
    for i, ln in enumerate(ordered):
        t = ln.text.strip().strip(":：. ").lower()
        for lbl in labels:
            if t == lbl.lower():
                side = _value_to_right(i, ordered, ln)
                if side:
                    tok = _account_token(side)
                    if tok:
                        return tok
                below = _value_below(i, ordered, ln)
                if below:
                    tok = _account_token(below)
                    if tok:
                        return tok
    return None


def _derive_account_parts(account: Optional[str]):
    if not account:
        return None, None
    prefix = None
    last4 = None
    digits = re.sub(r"[^0-9]", "", account)
    if len(digits) >= 4:
        last4 = digits[-4:]
        prefix = digits[:4] if len(digits) >= 8 else None
    return prefix, last4


def _split_zones(lines):
    """按 Pay from / Pay to 分区锚点把行分成付款方区与收款方区。

    返回 (payer_zone, payee_zone, has_anchor)。无任何锚点时两区为空，
    调用方改用方向性标签在全部行上匹配。
    """
    payer_y = None
    payee_y = None
    for ln in lines:
        t = ln.text.strip().lower()
        if payer_y is None:
            for lbl in _PAYER_SECTION:
                if lbl in t:
                    payer_y = _line_center_y(ln.box)
                    break
        if payee_y is None:
            for lbl in _PAYEE_SECTION:
                if lbl in t:
                    payee_y = _line_center_y(ln.box)
                    break

    payer_zone: List = []
    payee_zone: List = []
    has_anchor = payer_y is not None or payee_y is not None
    if not has_anchor:
        return payer_zone, payee_zone, False

    for ln in lines:
        y = _line_center_y(ln.box)
        if payee_y is not None and y > payee_y:
            payee_zone.append(ln)
        elif payer_y is not None and y > payer_y and (payee_y is None or y < payee_y):
            payer_zone.append(ln)
        elif payee_y is not None and payer_y is None and y < payee_y:
            payer_zone.append(ln)
    return payer_zone, payee_zone, True


def _find_name_anchor(lines, labels):
    """返回第一个含方向性姓名标签的行，供无分区时就近定位账号。

    纯标签行（如两栏里的 "Sender's Name"）本身取不到值，但仍是有效锚点，
    故按标签子串匹配即可。
    """
    for ln in _sorted_by_y(lines):
        t = ln.text.strip().strip(":：. ").lower()
        for lbl in labels:
            if lbl == "name":
                continue
            if lbl in t:
                return ln
    return None


def _account_from_line(text: str) -> Optional[str]:
    """从单行文本提取账号值（数字或掩码）。"""
    for lbl in ("account number", "account no", "account"):
        value = _value_after_label(text, lbl)
        if value:
            tok = _account_token(value)
            if tok:
                return tok
    return None


def _account_near(lines, anchor_line) -> Optional[str]:
    """无分区场景下，取距离姓名锚点行最近的账号标签行。

    账号值可能在标签同行（"Account No 138200..."），也可能在右侧两栏
    （左 "Account Number" / 右 "138200..."）。
    """
    if anchor_line is None:
        return None
    ay = _line_center_y(anchor_line.box)
    best = None
    for idx, ln in enumerate(lines):
        if ln is anchor_line:
            continue
        low = ln.text.lower()
        if "account" not in low and "a/c" not in low:
            continue
        value = _account_from_line(ln.text)
        if not value:
            side = _value_to_right(idx, lines, ln)
            if side:
                value = _account_token(side)
        if not value:
            continue
        gap = abs(_line_center_y(ln.box) - ay)
        if best is None or gap < best[0]:
            best = (gap, value)
    return best[1] if best else None


def _extract_union_ubgo_parties(lines) -> tuple[PartyOut, PartyOut]:
    """Union Bank UBgo：Paid From / Pay To / Beneficiary Name + 金额下收款行。"""
    payer, payee = PartyOut(), PartyOut()
    fields = _build_union_ubgo_fields(lines)
    if fields.get("Paid From"):
        payer.account = fields["Paid From"].strip()
    if fields.get("Pay To"):
        payee.account = _account_token(fields["Pay To"]) or fields["Pay To"].strip()
    if fields.get("Beneficiary Name"):
        payee.name = fields["Beneficiary Name"].strip(" .")
    if fields.get("Beneficiary Bank"):
        payee.bank = fields["Beneficiary Bank"]
    payer.bank = "Union Bank of Colombo PLC"
    payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
    payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
    return payer, payee


def _extract_parties(lines, bank: Optional[str] = None) -> tuple[PartyOut, PartyOut]:
    if bank == "ipay":
        return _extract_ipay_parties(lines)
    if bank == "peoples_bank":
        return _extract_peoples_bank_parties(lines)
    if bank == "union_bank":
        return _extract_union_ubgo_parties(lines)
    if _is_boc_mobile_txn_details(lines):
        return _extract_boc_mobile_txn_parties(lines)
    if _is_boc_app(lines):
        return _extract_boc_app_parties(lines)
    if _is_cash_deposit(lines):
        return _extract_cdm_parties(lines)
    if _is_cash_credit_slip(lines):
        return _extract_cash_credit_slip_parties(lines)
    if _is_hnb_app_receipt(lines):
        return _extract_hnb_app_parties(lines)
    if _is_to_only_receipt(lines):
        return _extract_to_only_parties(lines)

    payer, payee = PartyOut(), PartyOut()
    payer_zone, payee_zone, has_anchor = _split_zones(lines)

    payer_name_anchor = _find_name_anchor(lines, _PAYER_NAME_LABELS)
    payee_name_anchor = _find_name_anchor(lines, _PAYEE_NAME_LABELS)

    # 分区非空时在分区内匹配，否则退回全卡
    payer.name = _match_name(payer_zone or lines, _PAYER_NAME_LABELS)
    payee.name = _match_name(payee_zone or lines, _PAYEE_NAME_LABELS)

    if has_anchor:
        payer.account = _extract_account(payer_zone, _PAYER_ACCOUNT_LABELS) or _account_near(lines, payer_name_anchor)
        payee.account = _extract_account(payee_zone, _PAYEE_ACCOUNT_LABELS) or _account_near(lines, payee_name_anchor)
        payer.bank = _match_label_value(payer_zone, _PAYER_BANK_LABELS)
        payee.bank = _match_label_value(payee_zone, _PAYEE_BANK_LABELS)
    else:
        # 方向性账户标签优先，其次按姓名锚点就近定位（如 BOC 两个 "Account Number"）
        payer.account = _extract_account(lines, _PAYER_ACCOUNT_LABELS[:4]) or _account_near(lines, payer_name_anchor)
        payee.account = _extract_account(lines, _PAYEE_ACCOUNT_LABELS[:4]) or _account_near(lines, payee_name_anchor)
        payer.bank = _match_label_value(lines, _PAYER_BANK_LABELS)
        payee.bank = _match_label_value(lines, _PAYEE_BANK_LABELS)

    payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
    payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)

    # 宽泛的 "bank" 标签可能误取银行页脚地址（如 e-Receipt 底部的抬头声明），
    # 这类值不含交易对手银行信息，直接丢弃。
    if _is_address_like(payer.bank):
        payer.bank = None
    if _is_address_like(payee.bank):
        payee.bank = None
    return payer, payee


def _is_address_like(value: Optional[str]) -> bool:
    if not value:
        return False
    low = value.lower()
    if len(value) > 60:
        return True
    for tok in ("colombo", "mawatha", "street", "road", "p.o.", "tel", "bristol"):
        if tok in low:
            return True
    return False


_DENOM_LABEL_RE = re.compile(r"^\s*\d{2,5}\s*[xX]\b")


def _is_denomination_label_line(text: str) -> bool:
    """判断是否为现金存款凭条的面额标签行（如 "5000 X"、"2000 X"）。

    这类行含数字但不是交易金额，提取主金额时需跳过，避免把 5000 当成存款金额。
    """
    return bool(_DENOM_LABEL_RE.match(text.strip()))


def _parse_money_skip_denom(text: str) -> Optional[float]:
    """解析金额，但如果整行是面额标签行则返回 None。"""
    if _is_denomination_label_line(text):
        return None
    return _parse_money(text)


def _extract_amounts(lines) -> tuple[Optional[float], Optional[float], Optional[float]]:
    """返回 (amount, fee, total_debit)。

    金额行通常只有一个数字，按行内子串特征（fee/charge、total、amount/deposit）
    分类提取，避免 "total debit amount" 里的 "amount" 把总额误判为主金额。
    现金存款凭条的面额标签行（"5000 X" 等）会被跳过，防止把面额当成交易金额。
    """
    if _is_cash_credit_slip(lines):
        # Paper forms contain numbered labels and handwritten currency cells,
        # not the label/value layout used by electronic receipts.
        amount = _find_credit_slip_printed_amount(lines)
        if amount is None:
            amount = _find_deposit_total_from_table(lines)
        return amount, None, amount

    fee = None
    total = None
    amount = None
    ordered0 = _sorted_by_y(lines)
    # 先扫 "amount charged"（PayMaster 扣款总额），优先级高于 subtotal/total
    for i, ln in enumerate(ordered0):
        low = ln.text.lower()
        if "amount charged" in low:
            total = _parse_money(ln.text)
            if total is None:
                side = _value_to_right(i, ordered0, ln)
                if not side:
                    side = _right_column_value(i, ordered0, ln)
                if side:
                    total = _parse_money(side)
    for i, ln in enumerate(ordered0):
        low = ln.text.lower()
        # "amount charged" 是扣款总额（如 PayMaster），不是手续费；subtotal 不是总额
        is_amount_charged = "amount charged" in low
        if fee is None and ("fee" in low or "charges" in low) and not is_amount_charged:
            fee = _parse_money(ln.text)
            if fee is None:
                side = _value_to_right(i, ordered0, ln)
                if not side:
                    side = _right_column_value(i, ordered0, ln)
                if side:
                    fee = _parse_money(side)
        if total is None and "total" in low and "subtotal" not in low:
            total = _parse_money(ln.text)
            if total is None:
                side = _value_to_right(i, ordered0, ln)
                if not side:
                    side = _right_column_value(i, ordered0, ln)
                if side:
                    total = _parse_money(side)

    ordered = _sorted_by_y(lines)
    # In cash-deposit slips, prioritize explicit DEPOSIT AMOUNT rows over generic
    # header lines that happen to contain "deposit" (e.g., "CARLESS DEPOSIT").
    deposit_amt_rows = [
        (i, ln) for i, ln in enumerate(ordered)
        if "deposit amount" in ln.text.lower() or _norm_label(ln.text).startswith("depositamount")
    ]
    scan_order = deposit_amt_rows + [(i, ln) for i, ln in enumerate(ordered) if (i, ln) not in deposit_amt_rows]
    for i, ln in scan_order:
        low = ln.text.lower()
        # "subtotal" 是本金（如 PayMaster），不是 total，不跳过
        is_subtotal = "subtotal" in low
        if ("total" in low and not is_subtotal) or "fee" in low or "charge" in low:
            continue
        if "amount" in low or "deposit" in low or is_subtotal:
            is_deposit_amt_label = (
                "deposit amount" in low
                or _norm_label(ln.text).startswith("depositamount")
            )
            # 纯表头 NOTES/AMOUNT 跳过；DEPOSIT AMOUNT: 标签本身要去旁侧找总额
            if _looks_like_label_text(ln.text) and not is_deposit_amt_label:
                continue
            if is_deposit_amt_label:
                # 同行已带总额（DEPOSIT AMOUNT LKR 7,600.00）先解析；再旁侧同列几何
                inline = _parse_money_skip_denom(ln.text)
                near = _money_near_label_right(ordered, ln, max_dy=400.0)
                cands = [v for v in (inline, near) if v is not None and 100 <= v < 50_000_000]
                if cands:
                    den = [v for v in cands if v in _COMMON_DENOMS]
                    non = [v for v in cands if v not in _COMMON_DENOMS]
                    if (
                        _has_notes_value_table(ordered)
                        and non
                        and (not den or max(non) > max(den) + 0.01)
                    ):
                        amount = max(non)
                    elif inline is not None and inline < 50_000_000:
                        amount = inline
                    else:
                        amount = near
                    if amount is not None:
                        break
                continue
            amount = _parse_money_skip_denom(ln.text)
            # OCR 常把标签读坏产生小整数噪声（如 "JF11jS11 AMOUNT" → 11），
            # 含 amount/deposit 的行解析出 < 100 的纯整数通常是噪声，跳过；>= 50M 多为账号
            if amount is not None and ((amount < 100 and amount == int(amount)) or amount >= 50_000_000):
                amount = None
            if amount is None:
                # 交易类型描述行（如 "CARDLESS DEPOSIT"）不是金额标签，
                # 其右侧/下方的值不属于金额，跳过避免误取（如把收据外的 "13" 当金额）
                if "amount" not in low and _is_transaction_type(low):
                    continue
                side = _value_to_right(i, ordered, ln)
                if side and not _is_denomination_label_line(side):
                    amount = _parse_money(side)
                    if amount is not None and ((amount < 100 and amount == int(amount)) or amount >= 50_000_000):
                        amount = None
            if amount is None:
                side = _right_column_value(i, ordered, ln)
                if side and not _is_denomination_label_line(side):
                    amount = _parse_money(side)
                    if amount is not None and ((amount < 100 and amount == int(amount)) or amount >= 50_000_000):
                        amount = None
            if amount is not None:
                break

    # 头部无标签金额行（如 "LKR 37,800.00"）
    if amount is None:
        for ln in _sorted_by_y(lines):
            low = ln.text.lower()
            if ("lkr" in low or "rs." in low or low.startswith("rs")) and "total" not in low and "fee" not in low:
                amount = _parse_money_skip_denom(ln.text)
                if amount is not None:
                    break

    # 现金存款：TOTAL 行即存款总额，优先采用（面额表的 TOTAL 比散点金额更可靠）
    if amount is None and total is not None:
        amount = total
    # CDM 漏读 DEPOSIT AMOUNT 标签：从 NOTES/AMOUNT 带回收（如仅有 15.000.00）
    low_all = "\n".join(ln.text.lower() for ln in lines)
    is_cdm_amt = "cardless" in low_all or "deposit" in low_all or _has_notes_value_table(lines)
    if is_cdm_amt and fee is None:
        summed_rows = _sum_cdm_notes_amount_column(lines)
        if summed_rows is not None:
            # 三行 AMOUNT 与张数行一一对应时，列加总覆盖被折痕截成 400 的总额。
            amount = summed_rows
        elif amount is None or _looks_like_cdm_notes_row_amount(amount, lines):
            recovered = _recover_cdm_deposit_amount_from_notes_band(lines)
            if recovered is not None:
                amount = recovered
    # 现金存款（CDM）无 TOTAL 行，DEPOSIT AMOUNT 即总额。
    # 注意：若已识别到 fee（转账收据），不应把 total 设为 amount，
    # 否则 amount+fee != total 会产生误报。
    if total is None and amount is not None and fee is None:
        if "deposit" in low_all or "cardless" in low_all or _has_notes_value_table(lines):
            total = amount
    return amount, fee, total


def _is_app_loan_page(full_text: str) -> bool:
    """检测是否为还款 App 的非凭证页面（如「发起还款」「上传截图」页）。

    这类页面包含 loan amount / due date / upload / repayment screenshot /
    camera / album / cancel 等 App UI 词，不是银行交易凭证。
    """
    t = full_text.lower()
    app_indicators = [
        "loan amount",
        "due date",
        "upload repayment",
        "repayment screenshot",
        "total amount",
        "initiate repayment",
        "tap to choose a photo",
        "submit for review",
        "repayment bank account",
        "upload transferreceipt",
        "upload transfer receipt",
    ]
    app_picker = ("camera" in t and "album" in t and "cancel" in t)
    remarks_guide = bool(
        re.search(r"remarks\s*/\s*reference\s*/\s*description\s*/\s*receiver", t)
    )
    hit = sum(1 for w in app_indicators if w in t)
    return hit >= 2 or app_picker or remarks_guide


def _detect_doc_type(full_text: str) -> Optional[str]:
    t = full_text.lower()
    if _is_app_loan_page(full_text):
        return "unknown"
    # Check e-Receipt before generic "deposit" so narration like "deposit"
    # on a Commercial Bank e-Receipt does not misroute it to CDM crops.
    if (
        "e-receipt" in t
        or "transfer within combank" in t
        or re.search(r"(?:e-?receipt|eceipt|ceipt)\s+reference\b", t)
    ):
        return "e_receipt"
    if "deposit" in t or "cardless" in t:
        return "cash_deposit_slip"
    # OCR 常把标题截成 "Transaction confirmat..."
    if "confirmation" in t or "confirmat" in t or "payment details" in t:
        return "payment_confirmation"
    if "receipt" in t or "transfer" in t or "payment" in t:
        return "fund_transfer_receipt"
    return "unknown"


def _detect_status(full_text: str) -> Optional[str]:
    t = full_text.lower()
    if "successful" in t or " successfully " in t or "completed" in t or "success" in t:
        return "success"
    if "failed" in t or "declined" in t or "unsuccessful" in t:
        return "failed"
    if "pending" in t:
        return "pending"
    return None


def _parse_datetime(s: str) -> Optional[str]:
    if not s:
        return None
    s = re.sub(r"\s+", " ", s.strip())
    s = re.sub(r"(?<=\d)['’](?=\d)", "/", s)
    # The date/time separator and the clock's colon are sometimes misread.
    s = re.sub(r"(?i)(\d{1,2}[/.-]\d{1,2}[/.-]\d{4})\s*[-:]\s*(?=\d{1,2}[.:/]\d{2}\s*(?:am|pm))", r"\1 ", s)
    s = re.sub(r"(?i)(\d{1,2})/(\d{2})\s*(am|pm)\b", r"\1:\2 \3", s)
    s = re.sub(
        r"(?i)(\d{1,2}[/.-]\d{1,2}[/.-]\d{4})\s*[-:]?\s*(0?[1-9]|1[0-2])([0-5]\d)\s*(am|pm)\b",
        r"\1 \2:\3 \4",
        s,
    )
    s = re.sub(r"(?i)\b(am|pm)\b", lambda m: m.group(1).upper(), s)
    # OCR 把日期中的 1 读成 t/l： "02-1t-2026" / "02-1l-2026" → "02-11-2026"
    s = re.sub(r"(?i)(\d{1,2})[/.-](\d)[tl][/.-](\d{2,4})", r"\1/\g<2>1/\3", s)
    # 时间点号： "1.43 PM" / "1.43PM" -> "1:43 PM"
    s = re.sub(r"(?i)(\d{1,2})\.(\d{2})\s*(am|pm)", r"\1:\2 \3", s)
    # Glued English month/day/year/time variants like "Dec29.20260258PM" or "Aug12,202604:38PM"
    s = re.sub(
        r"(?i)\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\s*(\d{1,2})\s*[.,/ ]*\s*((?:19|20)\d{2})\s*(0?[1-9]|1[0-2])[:.]?([0-5]\d)\s*(am|pm)\b",
        r"\1 \2 \3 \4:\5 \6",
        s,
    )
    # UBgo："02-Nov-2026 | 02:09 PM" / "02-Nov-202602:09PM"
    s = re.sub(r"\s*\|\s*", " ", s)
    s = re.sub(r"(?i)([A-Za-z]{3}-\d{4})(\d{1,2}:\d{2})", r"\1 \2", s)
    # 去掉小数秒（如 WePay 的 "2026-12-03 08:00:41.0"），须在 "." 替换为 "/" 之前执行
    s = re.sub(r"(\d{2}:\d{2}:\d{2})\.\d+\b", r"\1", s)
    # 归一化：日期分隔符 "." 统一为 "/"，去掉日期与时间之间的逗号，补偿
    # "10.08.2026 , 06:45 PM" / "10.08.202606:45PM" 这类带逗号或无空格写法。
    s = s.replace(".", "/")
    s = re.sub(r"\s*,\s*", " ", s)
    s = re.sub(r"(?i)^(?:mon|tue|wed|thu|fri|sat|sun)\s+", "", s)
    # OCR may join the day, four-digit year and time: Aug7202617:35.
    s = re.sub(
        r"(?i)\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\s*"
        r"(\d{1,2})\s*((?:19|20)\d{2})\s*((?:[01]?\d|2[0-3]):[0-5]\d)\b",
        r"\1 \2 \3 \4",
        s,
    )
    s = re.sub(r"(?i)(\d{1,2})(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)", r"\1 \2", s)
    s = re.sub(r"(?i)(?:19|20)\d{2}(?=\d{2}:\d{2})", lambda m: m.group(0) + " ", s)
    s = re.sub(r"(?i)\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)(?=\d)", r"\1 ", s)
    s = re.sub(r"(\d{4}[-/]\d{1,2}[-/]\d{2})(\d{1,2}:\d{2})", r"\1 \2", s)
    s = re.sub(r"(?i)(\d{2,4})(\d{1,2}:\d{2})", r"\1 \2", s)
    # 日期与时间以冒号粘连且为 12 小时制（如 "2026:1:43 PM"）拆开；
    # 仅限 AM/PM 后缀，避免误拆 24 小时制 "08:08:32"。
    s = re.sub(r"(?i)(\d{2,4})\s*:\s*(\d{1,2}:\d{2}\s*(?:am|pm))", r"\1 \2", s)
    s = re.sub(r"(?i)(\d{1,2}:\d{2})(am|pm)", r"\1 \2", s)
    # Some receipts append PM to an already 24-hour time (e.g. 13:38 PM).
    s = re.sub(r"(?i)\b(1[3-9]|2[0-3]):([0-5]\d)\s*PM\b", r"\1:\2", s)
    s = re.sub(r"\s+", " ", s).strip()
    # Reorder "HH:MM AM - DD/MM/YYYY" (e.g. "01.28 PM - 23.12.2026") to "DD/MM/YYYY HH:MM AM".
    m_rev = re.fullmatch(
        r"(\d{1,2}:\d{2}(?::\d{2})?(?:\s*(?:AM|PM))?)\s*[-–]\s*(\d{1,4}[/-]\d{1,2}[/-]\d{1,4})",
        s,
        re.IGNORECASE,
    )
    if m_rev:
        s = f"{m_rev.group(2)} {m_rev.group(1)}".strip()
    formats = [
        "%Y/%m/%d %H:%M",
        "%Y-%m-%d %H:%M",
        "%d/%m/%Y %H:%M",
        "%d-%m-%Y %H:%M",
        "%Y/%m/%d %H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%d/%m/%Y %H:%M:%S",
        "%d-%m-%Y %H:%M:%S",
        "%d/%m/%Y %I:%M:%S %p",
        "%d-%m-%Y %I:%M:%S %p",
        "%d/%m/%Y %I:%M %p",
        "%d-%m-%Y %I:%M %p",
        "%d-%b-%Y %I:%M %p",
        "%d-%b-%Y %H:%M",
        "%d-%b-%Y %I:%M:%S %p",
        "%d %b %Y %I:%M %p",
        "%b %d %Y %I:%M %p",
        "%b %d %Y %H:%M",
        "%d %b %Y %H:%M:%S",
        "%d %b %Y %H:%M",
        "%d-%b-%Y",
        "%d %b %Y",
        "%d/%m/%Y",
        "%d-%m-%Y",
        "%d/%m/%y",
        "%d-%m-%y",
        "%d/%m/%y %H:%M",
        "%d-%m-%y %H:%M",
        "%d/%m/%y %H:%M:%S",
        "%d-%m-%y %H:%M:%S",
        "%Y/%m/%d",
        "%Y-%m-%d",
        # MM/DD 美式日期兜底（如 "10/27/2026"）：仅当上面的 DD/MM 解析失败（月 > 12）时命中
        "%m/%d/%Y %H:%M:%S",
        "%m-%d-%Y %H:%M:%S",
        "%m/%d/%Y %H:%M",
        "%m-%d-%Y %H:%M",
        "%m/%d/%Y %I:%M:%S %p",
        "%m-%d-%Y %I:%M:%S %p",
        "%m/%d/%Y %I:%M %p",
        "%m-%d-%Y %I:%M %p",
        "%m/%d/%Y",
        "%m-%d-%Y",
        "%m/%d/%y",
        "%m-%d-%y",
    ]
    for fmt in formats:
        try:
            return datetime.strptime(s, fmt).isoformat()
        except ValueError:
            continue
    return None


def _find_stacked_datetime(lines) -> Optional[tuple[str, float]]:
    """识别同列上下两行拆分的日期+时间（如大字号折行成 "2026/12/24" 与下一行 "11:39:29"）。"""
    ordered = _sorted_by_y(lines)
    for idx, ln_d in enumerate(ordered):
        d_txt = ln_d.text.strip().strip(",， ")
        if not re.fullmatch(
            r"\d{4}[./-]\d{1,2}[./-]\d{1,2}|\d{1,2}[./-]\d{1,2}[./-]\d{4}",
            d_txt,
        ):
            continue
        if not _parse_datetime(d_txt):
            continue
        cy_d = _line_center_y(ln_d.box)
        h_d = max(16.0, max(p[1] for p in ln_d.box) - min(p[1] for p in ln_d.box))
        d_x0 = min(p[0] for p in ln_d.box)
        d_x1 = max(p[0] for p in ln_d.box)
        max_dy = max(120.0, 2.6 * h_d)
        for ln_t in ordered[idx + 1 :]:
            cy_t = _line_center_y(ln_t.box)
            dy = cy_t - cy_d
            if dy < 6.0:
                continue
            if dy > max_dy:
                break
            t_txt = ln_t.text.strip()
            if not re.fullmatch(
                r"([01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?(?:\s*(?:[AaPp][Mm]))?",
                t_txt,
            ):
                continue
            t_x0 = min(p[0] for p in ln_t.box)
            t_x1 = max(p[0] for p in ln_t.box)
            overlap_x = min(d_x1, t_x1) - max(d_x0, t_x0)
            if overlap_x < 20.0 and abs(d_x1 - t_x1) > 40.0:
                continue
            parsed = _parse_datetime(f"{d_txt} {t_txt}")
            if parsed and not parsed.endswith("T00:00:00"):
                return parsed, cy_t
    return None


def _find_datetime(lines) -> Optional[str]:
    if _is_cash_credit_slip(lines):
        # Machine print can lose all date separators and the separator before
        # seconds: "2026100909:2416" means 2026-10-09 09:24:16.
        compact_pattern = re.compile(
            r"(?<!\d)(20\d{2})(0[1-9]|1[0-2])([0-2]\d|3[01])"
            r"([01]\d|2[0-3]):([0-5]\d)([0-5]\d)(?!\d)"
        )
        for ln in lines:
            match = compact_pattern.search(ln.text)
            if match:
                try:
                    return datetime(
                        int(match.group(1)),
                        int(match.group(2)),
                        int(match.group(3)),
                        int(match.group(4)),
                        int(match.group(5)),
                        int(match.group(6)),
                    ).isoformat()
                except ValueError:
                    pass
        printed = [
            ln for ln in lines
            if re.search(r"\d{1,2}:\d{2}", ln.text)
            and re.search(r"\d{1,2}[/-]\d{1,2}[/-]\d{2,4}", ln.text)
        ]
        for ln in _sorted_by_y(printed):
            match = re.search(
                r"\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\s+\d{1,2}:\d{2}(?::\d{2})?",
                ln.text,
            )
            if match:
                parsed = _parse_datetime(match.group(0))
                if parsed:
                    return parsed
    dt_text = _match_label_value(lines, _DATETIME_LABELS)
    if dt_text:
        parsed = _parse_datetime(dt_text)
        if parsed:
            return parsed

    # 全卡扫描带时间的完整日期时间（优先于纯日期，避免误取 Payment Date 的无时间值）
    # 必须先匹配 4 位年，且日/月模式加 (?<!\d)：否则 "2026/10/30 14:21:53"
    # 会被 `\d{1,2}/...` 吃成 "26/10/30 14:21:53" → 2030-10-26。
    datetime_pats = [
        r"(?<!\d)\d{4}[/-]\d{1,2}[/-]\d{1,2}[ T]\s*\d{1,2}:\d{2}(?::\d{2})?",
        r"(?<!\d)\d{1,2}[/-]\d{1,2}[/-]\d{4}\s*\|\s*\d{1,2}:\d{2}(?::\d{2})?\s*(?:am|pm)?",
        r"(?<!\d)\d{1,2}[./-]\d{1,2}[./-]\d{2,4}\s*[,\s]?\s*\d{1,2}:\d{2}(?::\d{2})?\s*(?:am|pm)?",
        r"(?<!\d)\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\s+\d{1,2}:\d{2}(?::\d{2})?\s*(?:am|pm)?",
        r"(?<!\d)\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}\s+\d{1,2}:\d{2}(?::\d{2})?\s*(?:am|pm)?",
    ]
    for ln in lines:
        for pat in datetime_pats:
            m = re.search(pat, ln.text, re.IGNORECASE)
            if m:
                parsed = _parse_datetime(m.group(0))
                if parsed:
                    return parsed

    # 日期与时间分行（如纸质凭条 DATE 07/10/26 / TIME 18:12）
    d = _match_label_value(lines, _DATE_LABELS)
    t = _match_label_value(lines, _TIME_LABELS)
    # 校验时间值必须是 HH:MM 格式，否则可能误取了日期/其他值
    if t and not re.match(r"^\s*([01]?\d|2[0-3]):[0-5]\d\s*$", t):
        t = None
    # 兜底：OCR 把 TIME 标签和值拆成两行，扫描全卡找 HH:MM 时间
    if not t:
        for ln in lines:
            tm = re.search(r"\b([01]?\d|2[0-3]):[0-5]\d\b", ln.text)
            if tm and not re.search(r"\d{1,2}[/-]\d{1,2}[/-]\d{2,4}", ln.text):
                t = tm.group(0)
                break
    if d:
        combined = _parse_datetime(f"{d} {t}" if t else d)
        if combined:
            return combined
        # d 可能是 OCR 损坏值（如 "2509/26"），尝试从全卡找有效日期与 t 组合
        if t:
            for ln in lines:
                dm = re.search(r"\d{1,2}[/-]\d{1,2}[/-]\d{2,4}", ln.text)
                if dm:
                    combined = _parse_datetime(f"{dm.group(0)} {t}")
                    if combined:
                        return combined

    stacked_dt = _find_stacked_datetime(lines)
    if stacked_dt:
        return stacked_dt[0]

    # 兜底：纯日期（同样先 4 位年，避免从 2026/10/30 里截出 26/10/30）
    for ln in lines:
        for pat in (
            r"(?<!\d)\d{4}[/-]\d{1,2}[/-]\d{1,2}(?!\d)",
            r"(?<!\d)\d{1,2}[/-]\d{1,2}[/-]\d{2,4}(?!\d)",
        ):
            m = re.search(pat, ln.text)
            if m:
                parsed = _parse_datetime(m.group(0))
                if parsed:
                    return parsed
    return None


def _find_datetime_raw(lines) -> Optional[str]:
    """提取无标签的纯日期时间行原文（如 "10.08.2026 , 06:45 PM"）。

    只匹配整行几乎就是日期时间的行，避免把带标签的时间行
    （如 "Date & Time : 09/10/2026 01:19 PM"）重复提取。
    """
    pats = [
        re.compile(
            r"(?<!\d)\d{4}[./-]\d{1,2}[./-]\d{1,2}\s*[,\s]?\s*\d{1,2}:\d{2}(?::\d{2})?\s*(?:am|pm)?",
            re.IGNORECASE,
        ),
        re.compile(
            r"(?<!\d)\d{1,2}[./-]\d{1,2}[./-]\d{2,4}\s*[,\s]?\s*\d{1,2}:\d{2}(?::\d{2})?\s*(?:am|pm)?",
            re.IGNORECASE,
        ),
    ]
    for ln in _sorted_by_y(lines):
        text = ln.text.strip()
        for pat in pats:
            m = pat.search(text)
            if not m:
                continue
            rest = (text[: m.start()] + text[m.end() :]).strip(" :：.-,，")
            if rest:
                continue
            raw = m.group(0).strip()
            if _parse_datetime(raw):
                return raw
    return None


_REMARKS_LABELS = [
    "beneficiary's account narration", "account narration", "remarks",
    "narration", "description", "reference/remarks",
]
_REMARKS_LABEL_SET = set(_REMARKS_LABELS)


def _looks_like_remarks_hint(value: str) -> bool:
    """某些回执把备注占位写成 "Remarks - Max N characters"，需当作标签残留而非值。"""
    v = value.lower().strip(" .:：-–")
    return bool(re.fullmatch(r"(?:remarks?\s*[-–:]?\s*)?max\s*\d+\s*(characters?|chars?)\b.*", v))


def _extract_remarks(lines) -> Optional[str]:
    """提取备注/附言，兼容三种版式：标签+值同行、左标右值、标签在上值在下。"""
    ordered = _sorted_by_y(lines)
    for ln in ordered:
        core = re.sub(r"(?i)\s*[-–]\s*max\s*\d+\s*(characters?|chars?)\b.*$", "", ln.text)
        for lbl in _REMARKS_LABELS:
            value = _value_after_label(core, lbl)
            if value and not _looks_like_remarks_hint(value):
                return value
    for i, ln in enumerate(ordered):
        t = ln.text.strip().strip(":：. ").lower()
        if not (t.startswith("remark") or t in _REMARKS_LABEL_SET):
            continue
        eligible = [other for other in ordered if other is ln or not _looks_like_remarks_hint(other.text)]
        current = eligible.index(ln)
        side = _value_to_right(current, eligible, ln)
        if (
            side
            and not _looks_like_remarks_hint(side)
            and not _looks_like_label_text(side)
            and not re.search(r"(?i)\bs[o0]ur[cqg]e\s*[o0]f\s*funds\b", side)
        ):
            return side
        below = _value_below(current, eligible, ln)
        if (
            below
            and not _looks_like_remarks_hint(below)
            and not _looks_like_label_text(below)
            and not re.search(r"(?i)\bs[o0]ur[cqg]e\s*[o0]f\s*funds\b", below)
        ):
            return below
    return None


def _extract_references(lines) -> ReferencesOut:
    refs = ReferencesOut()
    values = {}
    for field, label in _REF_KEYS:
        if field in values and values[field]:
            continue
        if field == "remarks":
            continue  # 备注单独走 _extract_remarks，避免占位提醒干扰
        v = _match_label_value(lines, [label])
        if v:
            values[field] = v
    refs.transaction_id = values.get("transaction_id")
    refs.txn_ref = values.get("txn_ref")
    refs.retrieval_ref = values.get("retrieval_ref")
    raw_bank_ref = values.get("bank_reference_number")
    if raw_bank_ref:
        refs.bank_reference_number = (
            _normalize_combank_bank_reference(raw_bank_ref) or raw_bank_ref
        )
    refs.e_receipt_reference = values.get("e_receipt_reference")
    refs.my_ref = values.get("my_ref")
    refs.receiver_ref = values.get("receiver_ref")
    refs.remarks = _extract_remarks(lines)

    # 无标签的独立参考号（如 BOC "UFT7304438337322"）：字母前缀 + 长数字的单行
    # 现金存款 CDM 小票无此类独立参考号，避免 "NER1001096962" / "KR100000200" 误当参考号
    full_low = " ".join(ln.text.lower() for ln in lines)
    is_cdm_slip = "cardless deposit" in full_low or "deposit amount" in full_low
    if not refs.transaction_id and not is_cdm_slip:
        for ln in _sorted_by_y(lines):
            t = ln.text.strip()
            if re.fullmatch(r"[A-Za-z]{2,5}\d{9,}", t) and not re.match(
                r"(?i)^(?:l?kr|rs|ner|ber|acc)", t
            ):
                refs.transaction_id = t
                break
    return refs


def _find_deposit_breakdown(lines, total_amount: Optional[float] = None) -> List[DenominationOut]:
    """现金存款凭条：识别纸币明细。

    兼容三种版式：
    * CDM 三栏式（Commercial Bank CDM）：NOTES(张数) / VALUE(面额) / AMOUNT(金额)；
    * 纸质凭条三栏式（Commercial Bank CASH CREDIT SLIP）：NOTES(面额标签) / RS.(张数) / CTS(金额)；
    * 单行式（旧版 "面值 张数 金额" 同行）作为兜底。
    """
    if _is_cash_credit_slip(lines):
        return _breakdown_from_credit_slip_columns(lines, total_amount)
    cols = _breakdown_from_columns(lines, total_amount)
    if cols:
        return cols
    credit = _breakdown_from_credit_slip_columns(lines, total_amount)
    if credit:
        return credit
    return _breakdown_single_line(lines)


def _reliable_explicit_cdm_deposit_amount(lines) -> Optional[float]:
    """只取 DEPOSIT AMOUNT 同行右侧、带小数格式的明确总额证据。"""
    ordered = _sorted_by_y(lines)
    global_slope = _cdm_skew_slope(lines)
    for label in ordered:
        norm = _norm_label(label.text)
        if "depositamount" not in norm:
            continue
        slope = global_slope if global_slope != 0.0 else _local_cdm_label_slope(lines, label)
        label_cy = _line_center_y(label.box)
        label_right = max(p[0] for p in label.box)
        label_h = max(p[1] for p in label.box) - min(p[1] for p in label.box)
        best = None
        for other in ordered:
            if other is label:
                continue
            if min(p[0] for p in other.box) < label_right - 20:
                continue
            expected_y = label_cy + slope * (_line_center_x(other.box) - _line_center_x(label.box))
            dy = abs(_line_center_y(other.box) - expected_y)
            if dy > max(50.0, label_h * 1.4):
                continue
            if not re.search(r"(?:[.,]\s*\d{2}|[.,]\d{3}00)\b", other.text):
                continue
            val = _parse_money(other.text)
            if val is None or val < 100 or val >= 50_000_000:
                continue
            has_nonzero_cents = abs(val - round(val)) > 0.001
            score = (has_nonzero_cents, dy, -float(getattr(other, "confidence", 0.0) or 0.0))
            if best is None or score < best[0]:
                best = (score, val)
        if best:
            return best[1]
    return None


def _cdm_deposit_amount_has_lkr(lines) -> bool:
    """DEPOSIT AMOUNT 标签同行明确出现 LKR 时保留币种前缀。"""
    ordered = _sorted_by_y(lines)
    labels = [
        ln for ln in ordered
        if "depositamount" in _norm_label(ln.text)
    ]
    for label in labels:
        if re.search(r"(?i)\blkr\b", label.text):
            return True
        label_cy = _line_center_y(label.box)
        label_h = max(p[1] for p in label.box) - min(p[1] for p in label.box)
        label_left = min(p[0] for p in label.box)
        label_right = max(p[0] for p in label.box)
        for other in ordered:
            if not re.fullmatch(r"(?i)\s*lkr\s*", other.text):
                continue
            if abs(_line_center_y(other.box) - label_cy) > max(55.0, label_h * 1.5):
                continue
            other_cx = _line_center_x(other.box)
            if other_cx >= label_left - 40 and other_cx <= label_right + 600:
                return True
    return False


def _parse_denomination(s: str, *, allow_denom_shrink: bool = True) -> Optional[float]:
    """解析纸币面额（VALUE 列），容忍 OCR 千分位分隔符的混合写法。

    收据面额恒为整数元（100/1000/5000 等），末尾两位 ".00" 为分。把数字按分隔符
    切成分组、末组 "00" 视为分，其余拼接成整数，从而正确还原
    "LKR 5, 000. 00" / "LKR5.000.00" -> 5000、"LKR 1,000.00" -> 1000。

    OCR 严重损坏的行（如 "LKR 5 0OU OO"，含字母 OU）会误解析为 50，
    因此去掉币种词后仍含字母的行直接返回 None。
    但部分字母是数字的常见 OCR 误读（Q/O→0、I/l→1、Z→2、S→5、B→8），
    先还原再判断。
    """
    # 直读单元格常裁掉 L，或把 L 读成 T：KR100 / TKR5,000。
    s = re.sub(r"(?i)^[LT]?KR", "", s).strip()
    s = re.sub(r"(?i)\brs\.?", "", s).strip()
    # OCR 常见数字→字母误读还原（仅在还原后无字母时才使用）
    restored = s.translate(str.maketrans({"Q": "0", "q": "0", "O": "0", "o": "0",
                                          "I": "1", "l": "1", "Z": "2", "z": "2",
                                          "S": "5", "s": "5", "B": "8", "b": "8"}))
    if re.search(r"[a-zA-Z]", restored):
        return None
    s = restored
    groups = re.findall(r"\d+", s)
    if not groups:
        return None
    if len(groups) >= 2 and groups[-1] == "00":
        val = float(int("".join(groups[:-1])))
    elif not allow_denom_shrink and len(groups) >= 2 and len(groups[-1]) == 2:
        # AMOUNT 列可能出现非 .00 的小数误读（如 500.05），勿把分位并入整数变成 50005。
        val = float(f"{''.join(groups[:-1])}.{groups[-1]}")
    else:
        integer = "".join(groups)
        if not integer:
            return None
        val = float(int(integer))
    # OCR 可能丢了小数点导致面额放大 10/100/1000 倍（如 "5.00000" / "50000" → 5000 / 500），
    # 纯整数或末组 5 位（丢 ".00" 的点）优先按 100 缩小；末组 4 位（如 "1.0000"）优先按 10 缩小。
    # 注意：仅用于 VALUE 面额列，AMOUNT 列（如 2×5,000=10,000.00）不得做面额缩小。
    if allow_denom_shrink and val not in _COMMON_DENOMS:
        divs = (100, 10, 1000) if (len(groups) == 1 or len(groups[-1]) == 5) else (10, 100, 1000)
        for div in divs:
            if val / div in _COMMON_DENOMS:
                return val / div
    return val


def _cdm_deposit_label_y(lines) -> Optional[float]:
    """Return the first DEPOSIT AMOUNT label row, including cropped OCR variants."""
    ys = []
    for ln in lines:
        compact = re.sub(r"[^a-z]", "", ln.text.lower())
        if "amount" not in compact:
            continue
        if "deposit" in compact or "eposit" in compact or "deposi" in compact:
            ys.append(_line_center_y(ln.box))
    return min(ys) if ys else None


def _breakdown_from_columns(lines, total_amount: Optional[float]) -> List[DenominationOut]:
    """三栏式 NOTES/VALUE/AMOUNT 布局：按表头 x 分列，各列按 y 排序后逐行配对。"""
    ordered = _sorted_by_y(lines)
    headers: dict = {}
    for ln in ordered:
        t = ln.text.strip().lower().rstrip(":.")
        if t in ("notes", "value", "amount") and t not in headers:
            headers[t] = (ln, _line_center_x(ln.box), _line_center_y(ln.box))
    if not ("notes" in headers and "value" in headers and "amount" in headers):
        return []
    notes_cx = headers["notes"][1]
    value_cx = headers["value"][1]
    amount_cx = headers["amount"][1]
    if not (notes_cx < value_cx < amount_cx):
        return []
    b1 = (notes_cx + value_cx) / 2
    b2 = (value_cx + amount_cx) / 2
    header_y = min(headers[k][2] for k in headers)
    notes_header_y = headers["notes"][2]
    value_header_y = headers["value"][2]
    amount_header_y = headers["amount"][2]
    total_lkr_ys = [
        _line_center_y(ln.box)
        for ln in ordered
        if re.fullmatch(r"(?i)\s*lkr\s*", ln.text)
        and _line_center_y(ln.box) > header_y + 180
    ]
    row_y_max = max(total_lkr_ys) - 45 if total_lkr_ys else float("inf")
    deposit_label_y = _cdm_deposit_label_y(ordered)
    if deposit_label_y is not None:
        row_y_max = min(row_y_max, deposit_label_y - 2)

    qty_rows: List[tuple] = []
    denom_rows: List[tuple] = []
    amount_rows: List[tuple] = []
    merged_qty_rows: List[tuple] = []
    for ln in ordered:
        y = _line_center_y(ln.box)
        if y <= header_y + 2 or y >= row_y_max:
            continue
        t = ln.text.strip().lower().rstrip(":.")
        if t in ("notes", "value", "amount") or "deposit amount" in t:
            continue
        cx = _line_center_x(ln.box)
        text = ln.text.strip()
        # A worn note count and its currency can be detected together as
        # "2LKR"; the left edge must still lie in the NOTES column.
        merged_qty = re.fullmatch(r"(?i)(\d{1,3})\s*LKR", text)
        if merged_qty and min(p[0] for p in ln.box) < b1:
            entry = (y - notes_header_y, int(merged_qty.group(1)), ln.confidence)
            qty_rows.append(entry)
            merged_qty_rows.append(entry)
            continue
        if cx < b1:
            header_box = headers["notes"][0].box
            notes_left = min(p[0] for p in header_box)
            notes_w = max(p[0] for p in header_box) - notes_left
            if cx < notes_left - max(120.0, notes_w):
                continue
            # A detector may merge adjacent quantities (e.g. 3 and 2 into 32).
            # Such tall boxes span multiple rows and must not become a note count.
            box_height = max(p[1] for p in ln.box) - min(p[1] for p in ln.box)
            header_height = max(p[1] for p in header_box) - min(p[1] for p in header_box)
            if box_height > max(30.0, header_height * 1.5):
                continue
            m = re.fullmatch(r"\d{1,3}", text)
            if m:
                qty_rows.append((y - notes_header_y, int(m.group(0)), ln.confidence))
        elif cx < b2:
            val = _parse_denomination(text)
            if val is not None and val in _COMMON_DENOMS:
                has_dec = bool(re.search(r"[.,]\s*\d{2}\s*$", text))
                denom_rows.append((y - value_header_y, val, has_dec, ln.confidence))
        else:
            box_w = max(p[0] for p in ln.box) - min(p[0] for p in ln.box)
            val = _last_cdm_fused_money(text) if box_w > 700 else _parse_denomination(text, allow_denom_shrink=False)
            if val is not None:
                has_dec = bool(re.search(r"[.,]\s*\d{2}\s*$", text))
                amount_rows.append((y - amount_header_y, val, has_dec, ln.confidence))

    if not denom_rows:
        return []
    qty_rows.sort()
    # 数量去重：OCR 常把同一数量识别成多个变体（如 "8" / "18"），
    # 同一 y 行只保留置信度最高的一个，避免与面额行按索引配对时错位
    unique_qty: List[tuple] = []
    for y, qty, conf in qty_rows:
        if unique_qty and abs(y - unique_qty[-1][0]) < 15:
            if conf > unique_qty[-1][2]:
                unique_qty[-1] = (y, qty, conf)
        else:
            unique_qty.append((y, qty, conf))
    qty_rows = [(y, qty) for y, qty, _ in unique_qty]
    denom_rows.sort()
    amount_rows.sort()

    # AMOUNT 同行 OCR 变体去重；优先带明确小数位 (.00) 的候选，避免丢小数点放大 100 倍的纯整数胜出。
    unique_amounts: List[tuple] = []
    for y, amount, has_dec, conf in amount_rows:
        if unique_amounts and abs(y - unique_amounts[-1][0]) < 20:
            if (has_dec, conf) > (unique_amounts[-1][2], unique_amounts[-1][3]):
                unique_amounts[-1] = (y, amount, has_dec, conf)
        else:
            unique_amounts.append((y, amount, has_dec, conf))
    amount_rows = [(y, amount, has_dec) for y, amount, has_dec, _ in unique_amounts]

    # 面额去重：先按同行 y 聚类（优先带 .00 小数格式，避免同行 "50000"/"500.00" 拆成两行），再按面额去重
    y_dedup_denoms: List[tuple] = []
    for y, denom, has_dec, conf in denom_rows:
        if y_dedup_denoms and abs(y - y_dedup_denoms[-1][0]) < 20:
            if (has_dec, conf) > (y_dedup_denoms[-1][2], y_dedup_denoms[-1][3]):
                y_dedup_denoms[-1] = (y, denom, has_dec, conf)
        else:
            y_dedup_denoms.append((y, denom, has_dec, conf))
    seen_denoms = set()
    unique_denoms = []
    for y, denom, _, _ in y_dedup_denoms:
        if denom in seen_denoms:
            continue
        seen_denoms.add(denom)
        unique_denoms.append((y, denom))
    denom_rows = unique_denoms

    # When multiple OCR variants produce conflicting denominations on the
    # same row, a visible merged note count and row amount can disambiguate
    # them. Preserve the original behavior if the evidence is not unique.
    for qty_y, qty, _ in merged_qty_rows:
        nearby_denoms = [(y, denom) for y, denom in denom_rows if abs(y - qty_y) < 55]
        matching = {
            denom for y, denom in nearby_denoms
            if any(abs(y - amount_y) < 55 and abs(qty * denom - value) < 0.01
                   for amount_y, value, _ in amount_rows)
        }
        if len(matching) == 1:
            chosen = matching.pop()
            denom_rows = [(y, denom) for y, denom in denom_rows
                          if abs(y - qty_y) >= 55 or denom == chosen]

    # OCR 漏读 VALUE 列时：NOTES 数量行多于面额行（如 4、3 两行数量但只认出 500），
    # 按索引硬配对会把总额算少；此时放弃不完整明细，避免把 4×500 当成存款总额。
    if len(qty_rows) >= 2 and len(qty_rows) > len(denom_rows):
        return []

    breakdown: List[DenominationOut] = []
    used_qty = set()
    for y_d, denom in denom_rows:
        # 按 y 邻近配对 NOTES 数量，而不是按索引（行高不同时索引会错位）
        best_i = None
        best_dy = 55.0
        for i, (y_q, qty) in enumerate(qty_rows):
            if i in used_qty:
                continue
            dy = abs(y_q - y_d)
            if dy < best_dy:
                best_dy = dy
                best_i = i
        qty = qty_rows[best_i][1] if best_i is not None else 1
        if best_i is not None:
            used_qty.add(best_i)
        amount = denom * qty
        nearest_amount = None
        nearest_has_dec = True
        nearest_dy = 55.0
        for y_a, amt, has_dec in amount_rows:
            dy = abs(y_a - y_d)
            if dy < nearest_dy:
                nearest_dy = dy
                nearest_amount = amt
                nearest_has_dec = has_dec
        if nearest_amount is not None:
            # 无小数点纯整数（如 300000 实为 3,000.00）被放大 100 倍且与 qty×denom 吻合时还原
            if not nearest_has_dec and abs(nearest_amount / 100.0 - denom * qty) <= 0.01:
                amount = nearest_amount / 100.0
            elif (
                abs(nearest_amount - round(nearest_amount)) > 0.001
                and abs(nearest_amount - denom * qty) < 1.0
                and abs(int(nearest_amount) - denom * qty) <= 0.01
            ):
                # 纸币面额行金额不可能有非零分位（如 500.00 被阴影读成 500.05），还原为整数元
                amount = float(int(nearest_amount))
            else:
                amount = nearest_amount
            # 当该行左侧 NOTES 张数淡墨漏检（best_i is None）且行金额是面额的整数倍（如 200 / 100 = 2）时，由金额反推张数。
            if best_i is None and denom > 0 and amount >= denom:
                inferred_qty = round(amount / denom)
                if 1 <= inferred_qty <= 200 and abs(amount - inferred_qty * denom) <= 0.01:
                    qty = int(inferred_qty)
        breakdown.append(DenominationOut(denomination=denom, quantity=qty, amount=amount))
    return breakdown


def _breakdown_from_credit_slip_columns(lines, total_amount: Optional[float]) -> List[DenominationOut]:
    """Paper form: NOTES is denomination; RS./CTS are rupees/cents."""
    ordered = _sorted_by_y(lines)
    breakdown: List[DenominationOut] = []
    seen = set()
    for ln in ordered:
        match = re.fullmatch(r"\s*(\d{2,5})\s*[xX]\s*", ln.text)
        if not match:
            continue
        denom = float(match.group(1))
        if denom not in _COMMON_DENOMS or denom in seen:
            continue
        amount = _credit_slip_row_amount(ordered, ln)
        if amount is None or amount <= 0:
            continue
        qty = round(amount / denom)
        if qty <= 0 or abs(amount - denom * qty) > 0.02:
            continue
        seen.add(denom)
        breakdown.append(DenominationOut(denomination=denom, quantity=qty, amount=amount))
    return breakdown


def _credit_slip_row_amount(lines, label_line) -> Optional[float]:
    """Read only overlapping currency cells, never a nearby row or signature."""
    rs = [ln for ln in lines if ln.text.strip().lower().rstrip(".:") == "rs"]
    if not rs:
        return None
    rs_x = _line_center_x(rs[0].box)
    cts = [ln for ln in lines if ln.text.strip().lower().rstrip(".:") in ("cts", "ct")]
    boundary = (rs_x + _line_center_x(cts[0].box)) / 2 if cts else None
    ly0 = min(p[1] for p in label_line.box)
    ly1 = max(p[1] for p in label_line.box)
    cells = []
    for ln in lines:
        if ln is label_line:
            continue
        x = min(p[0] for p in ln.box)
        y0, y1 = min(p[1] for p in ln.box), max(p[1] for p in ln.box)
        if x < max(p[0] for p in label_line.box) or max(y0, ly0) >= min(y1, ly1):
            continue
        text = ln.text.strip()
        val = _parse_flexible_money(text)
        if val is not None and val >= 0:
            cells.append((x, _line_center_x(ln.box), val))
    rupees = sorted(cell for cell in cells if boundary is None or cell[1] < boundary)
    if not rupees:
        return None
    if len(rupees) != 1:
        return None
    value = rupees[0][2]
    if value == 0 and boundary is not None:
        cents = [cell for cell in cells if cell[1] >= boundary]
        if len(cents) == 1 and 0 <= cents[0][2] < 100:
            value += cents[0][2] / 100
        elif cents:
            return None
    return value


def _parse_flexible_money(text: str) -> Optional[float]:
    """解析 OCR 输出的金额，兼容逗号/点混淆（如 5.300.00、5,300.00、5300）。

    OCR 常把千分位逗号识别成点，导致 "5,300.00" 变成 "5.300.00"。
    规则：
    - 同时有逗号和点：最后的分隔符是小数点，其余是千分位
    - 只有多个点：最后一个点是小数点（5.300.00 → 5300.00）
    - 只有多个逗号：最后一个逗号是小数点（5.300,00 → 5300.00）
    - 单个逗号无点：千分位（5,300 → 5300）
    - 单个点且后接 2 位数字：小数点（5300.00）；否则千分位（5.300 → 5300）
    """
    candidates = [c.strip(".,") for c in re.findall(r"[\d.,]+", text.replace(" ", ""))]
    if not candidates:
        return None
    best_val = None
    best_score = -1
    for s in candidates:
        if not any(c.isdigit() for c in s):
            continue
        original = s
        if "," in s and "." in s:
            last_comma = s.rfind(",")
            last_dot = s.rfind(".")
            if last_dot > last_comma:
                s = s.replace(",", "")
            else:
                s = s.replace(".", "").replace(",", ".")
        elif s.count(".") > 1:
            parts = s.split(".")
            s = "".join(parts[:-1]) + "." + parts[-1]
        elif s.count(",") > 1:
            parts = s.split(",")
            s = "".join(parts[:-1]) + "." + parts[-1]
        elif "," in s and "." not in s:
            parts = s.split(",")
            if (
                len(parts) == 2
                and 1 <= len(parts[0]) <= 3
                and len(parts[1]) == 5
                and parts[1].endswith("00")
            ):
                s = f"{parts[0]}{parts[1][:3]}.{parts[1][3:]}"
            else:
                s = s.replace(",", "")
        elif "." in s and "," not in s:
            parts = s.split(".")
            if len(parts) == 2 and len(parts[1]) == 2:
                pass
            elif (
                len(parts) == 2
                and 1 <= len(parts[0]) <= 3
                and len(parts[1]) == 5
                and parts[1].endswith("00")
            ):
                # 如 "5.70000" / "5.00000"（千分位逗号读成点且丢掉 .00 前的小数点）→ "5700.00"
                s = f"{parts[0]}{parts[1][:3]}.{parts[1][3:]}"
            else:
                s = s.replace(".", "")
        try:
            val = float(s)
        except ValueError:
            continue
        # 优先选位数最多（最像金额）的候选，避免取到 "1" 这类数量词
        score = len(original.replace(",", "").replace(".", ""))
        if score > best_score:
            best_score = score
            best_val = val
    return best_val


def _normalize_money_text(value: str) -> str:
    """OCR 常把金额小数点误读成冒号（如 "2,500:00"），还原为 "2,500.00"。"""
    if not value:
        return value
    value = re.sub(r"(\.00)0\s*$", r"\1", value)
    value = re.sub(r"(\d):(\d{1,2})(?!\d)", r"\1.\2", value)
    match = re.fullmatch(r"(?i)\s*(LKR)?\s*(\d{1,3}(?:\.\d{3})+)\.(\d{2})\s*", value)
    if match:
        currency, integer, decimals = match.groups()
        return f"{'LKR ' if currency else ''}{integer.replace('.', ',')}.{decimals}"
    return value


def _normalize_money_fields(fields: dict) -> dict:
    """对金额类字段的值做冒号→小数点归一化。"""
    for k in list(fields.keys()):
        kl = k.lower()
        if any(w in kl for w in ("amount", "fee", "total", "debit", "charge")):
            fields[k] = _normalize_money_text(fields[k])
        if "currency" in kl and str(fields[k]).strip().upper() in {"LRR", "LKR"}:
            fields[k] = "LKR"
    return fields


_LKR_FLEX_RE = re.compile(
    r"\blkr\b|l\.k\.r|1\.kr|lkr(?=\d)|\bkr\b",
    re.IGNORECASE,
)


def _find_credit_slip_printed_amount(lines) -> Optional[float]:
    """从机打区 LKR 标签附近取存款金额，兼容 OCR 格式错误。

    OCR 常把 "LKR" 读成 "1.KR" / "L KR" / "L.K.R" 或与金额粘连成
    "LKR35,800.00"，因此用宽松正则匹配 LKR 变体。
    若完全未识别到 LKR，则回退到底部区域扫描最大金额。
    """
    ordered = _sorted_by_y(lines)
    lkr_lines = [ln for ln in ordered if _LKR_FLEX_RE.search(ln.text)]

    candidates = []
    for lkr in lkr_lines:
        lkr_y = _line_center_y(lkr.box)
        lkr_x = _line_center_x(lkr.box)
        for ln in ordered:
            ly = _line_center_y(ln.box)
            lx = _line_center_x(ln.box)
            if abs(ly - lkr_y) > 80:
                continue
            if lx < lkr_x - 50 and ln is not lkr:
                continue
            if _is_denomination_label_line(ln.text):
                continue
            val = _parse_flexible_money(ln.text)
            # 拒绝 < 100 的噪声（如 "LKR 5" 截断、数量词等）
            if val is not None and val >= 100:
                candidates.append((abs(ly - lkr_y), abs(lx - lkr_x), val))

    if candidates:
        candidates.sort()
        return candidates[0][2]

    # Fallback: LKR 完全未识别，扫描底部区域找最大金额
    if not lkr_lines:
        all_vals = []
        for ln in ordered:
            if _is_denomination_label_line(ln.text):
                continue
            val = _parse_flexible_money(ln.text)
            # 排除账号/手机号等大整数（>1000万）和 <100 的噪声
            if val is not None and 100 <= val <= 10_000_000:
                all_vals.append((val, _line_center_y(ln.box)))
        if all_vals:
            # 优先取底部（y 较大）的金额，取底部前 5 个中的最大值
            all_vals.sort(key=lambda x: -x[1])
            bottom = all_vals[:5]
            return max(v[0] for v in bottom)

    return None


def _find_deposit_total_from_table(lines) -> Optional[float]:
    """Read the handwritten TOTAL currency row without loose right-column fallback."""
    ordered = _sorted_by_y(lines)
    for ln in ordered:
        t = ln.text.strip().lower().rstrip(":.")
        if t == "total":
            value = _credit_slip_row_amount(ordered, ln)
            if value is not None and value > 0:
                return value
    return None


def _breakdown_single_line(lines) -> List[DenominationOut]:
    """单行式「面值 张数 金额」三元组（旧版兜底）。"""
    breakdown: List[DenominationOut] = []
    seen = set()
    for ln in lines:
        # 形如 "5000 4 20000.00" 或 "100 1 100.00"
        for m in re.finditer(r"(\d[\d,]*)\s+(\d{1,3})\s+([\d,]+\.\d{2})", ln.text):
            denom = float(m.group(1).replace(",", ""))
            qty = int(m.group(2))
            amt = float(m.group(3).replace(",", ""))
            if denom not in _COMMON_DENOMS:
                continue
            if denom in seen:
                continue
            seen.add(denom)
            if abs(denom * qty - amt) > 0.05:
                continue
            breakdown.append(DenominationOut(denomination=denom, quantity=qty, amount=amt))
    return breakdown


# ---- 银行/渠道识别：按收款凭证来源 app 的强特征短语判型 ----
# 越靠前优先级越高；"commercial bank" 这类宽泛词放最后，避免被收款行的
# "Commercial Bank PLC" 误判（还款场景收款方恒为 Lak Artha / Commercial Bank）。
_BANK_MARKERS = [
    ("vishwa", ("vishwa", "transfered date")),
    # iPay / HNB 须抢在 people's bank 之前：回执正文常带付款来源行 "People's Bank **"
    ("ipay", ("ipay", "www.ipay.lk")),
    ("hnb", ("hatton national", "this is an auto generated receipt")),
    ("ntb", ("nations trust", "nationstrust")),
    # Union Bank UBgo：须抢在 commercial_bank 之前（收款行常为 Commercial Bank）
    ("union_bank", ("unionbank", "union bank of colombo", "ubgo", "ubgp", "ubgo trnx")),
    ("peoples_leasing", ("people's leasing", "peoples leasing")),
    ("peoples_bank", ("peoplespay", "people's pay", "people's bank", "people's")),
    ("fintrex", ("fintrex",)),
    # LB Finance CIM：须抢在 commercial_bank 之前（To Bank 常含 Commercial Bank / CommercialBank）
    ("lb_finance", ("cash in mobile", "lb finance", "lbcim", "lb cim")),
    ("ndb", ("national development bank", "ndb bank")),
    ("commercial_bank", ("cardless deposit", "caroless deposit", "commercialbank", "combank", "transfer within", "e-receipt", "bank reference number", "sender's account number", "beneficiary notified", "cash credit slip")),
    ("boc", ("bank of ceylon", "boc flex", "boc smartpay", "boc")),
    ("hnb", ("hnb",)),
    ("dfcc", ("dfcc bank", "dfcc")),
    ("nsb", ("nsb online banking", "nsb online payment", "nsb")),
    ("pay_master", ("paymaster", "pay master")),
    ("qpayment", ("q payment", "qpayment")),
    ("flash", ("flash",)),
]


_BOC_APP_MARKERS = (
    "casa transfer",
    "my bank account",
    "fund transfer/card",
    "settlement service charge",
)

_BOC_SMARTPAY_MARKERS = (
    "boc smartpay",
    "smartpay",
    "sender name:",
    "receiver name:",
    "receiver account & bank",
)


def _is_boc_app(lines) -> bool:
    """BOC 手机银行 "Transaction Successful" 版式（Account Information 卡片）。"""
    full = " ".join(ln.text for ln in lines).lower()
    return any(m in full for m in _BOC_APP_MARKERS)


def _is_boc_smartpay(lines) -> bool:
    """BOC SmartPay / LANKAQR 转账回执：Sender Name / Receiver Name / Invoice Number。"""
    full = " ".join(ln.text for ln in lines).lower()
    if "boc smartpay" in full or ("smartpay" in full and "bank of ceylon" in full):
        return True
    return "sender name:" in full and "receiver name:" in full


_PEOPLES_OTP_MARKERS = (
    "acknowledgement",
    "transfer description",
    "debit amount",
    "beneficiary mobile number",
    "one time transfer",
    "reference number",
    "beneficiary account number",
    "payment option",
)


def _is_peoples_otp(lines) -> bool:
    """People's Bank "One Time Transfer" / "Favourite Transfer" 确认回执（ACKNOWLEDGEMENT），标签在上、值在下。

    有两版：带 Transfer Amount/Debit 的金额确认页，以及带 Status/Reference Number
    的成功回执页。后者 OCR 常把 Beneficiary Mobile Number 读坏，不能只靠它判定。
    """
    full = " ".join(ln.text for ln in lines).lower()
    if "acknowledgement" not in full:
        return False
    if any(m in full for m in ("transfer description", "debit amount", "beneficiary mobile number")):
        return True
    return any(t in full for t in ("one time transfer", "favourite transfer", "favorite transfer")) and any(
        m in full
        for m in ("reference number", "beneficiary account number", "payment option", "from account")
    )


_BOC_FLEX_MARKERS = (
    "flex online banking",
    "sender a/c details",
    "beneficiary a/c details",
)


def _is_boc_flex(lines) -> bool:
    """BOC Flex 网页版转账回执（Transaction Details / A/C Details 分区）。"""
    full = " ".join(ln.text for ln in lines).lower()
    if any(m in full for m in _BOC_FLEX_MARKERS):
        return True
    return bool(re.search(r"\bflex\s*online\s*banking\b", full))


def _is_boc_mobile_txn_details(lines) -> bool:
    """BOC 手机银行 Transaction Details：Receiver's/Sender's Account No + Fees & Charges（含上半截滑屏截图）。"""
    norms = {_norm_label(ln.text) for ln in lines}
    has_recv = any(n.startswith("receivers") for n in norms)
    has_send = any(n.startswith("senders") for n in norms)
    has_fees = any("feescharge" in n or n in {"feescharges", "feesandcharges"} for n in norms)
    if not (has_recv and has_send):
        return False
    full = " ".join(ln.text for ln in lines).lower()
    has_boc_recv = any(
        n.startswith(("receiversaccountno", "receiversbank", "receiversname"))
        for n in norms
    )
    has_boc_send = any(
        n.startswith(("sendersaccountno", "sendersname", "sendersbankname"))
        for n in norms
    )
    return (
        "bank of ceylon" in full
        or has_fees
        or "remarks" in norms
        or (has_boc_recv and has_boc_send and not _is_boc_flex(lines))
    )


def _looks_like_lak_artha_name(name: str) -> bool:
    """Lak Artha 户名容错：Kak Artha / L.a.k Artha / Lakatha 等 OCR 变体。"""
    if not name:
        return False
    low = name.lower()
    compact = re.sub(r"[^a-z]", "", low)
    if "lakartha" in compact or "lak artha" in low or "lak-artha" in low:
        return True
    # 首字母 L↔K/I 混淆；H↔N 混淆（LAK ARTNA）
    if re.match(r"^[ikl]akart[hn]a", compact):
        return True
    if compact in {"lakatha", "lakarth", "kakarth", "lakarthaservices", "lakartnaservices", "kakarthapvt"}:
        return True
    return False


def _pick_boc_hero_transfer_amount(lines, fee: Optional[float]) -> Optional[float]:
    """从 OCR 行挑选 BOC Transaction Details 顶部主金额（排除手续费）。"""
    hero_amounts = []
    for ln in lines:
        if _looks_like_label_text(ln.text):
            continue
        low = ln.text.lower()
        if "fee" in low or "charge" in low:
            continue
        if re.fullmatch(r"\d{4}[./\-]\d{1,2}[./\-]\d{1,2}", ln.text.strip()):
            continue
        if not re.search(r"(?i)\blkr\b", ln.text) and not re.search(
            r"\d{1,3}(?:,\d{3})+\.\d{2}|\d+\.\d{2}", ln.text
        ):
            continue
        if re.fullmatch(r"\d{8,}", re.sub(r"\s", "", ln.text)):
            continue
        m = _parse_money(ln.text)
        if m is not None and m >= 100:
            hero_amounts.append(m)
    if not hero_amounts:
        return None
    hero_amounts.sort(reverse=True)
    for cand in hero_amounts:
        if fee is not None and abs(cand - fee) < 0.01:
            continue
        return cand
    return None


def _boc_sender_name_quality(name: str) -> float:
    """越高越好：偏好全大写整词，惩罚「m R e s」这类单字母碎读。"""
    if not name:
        return -1.0
    letters = [c for c in name if c.isalpha()]
    if not letters:
        return 0.0
    upper_ratio = sum(1 for c in letters if c.isupper()) / len(letters)
    toks = [t for t in re.split(r"\s+", name) if t]
    singles = sum(1 for t in toks if len(re.sub(r"[^A-Za-z]", "", t)) == 1)
    return upper_ratio * 2.0 + min(len(name), 48) * 0.02 - singles * 0.35


def _repair_boc_sender_name(fields: dict, lines) -> None:
    """Sender's Name 被低置信度碎读时，优先取同行高置信全大写姓名。"""
    cur = fields.get("Sender's Name") or ""
    best = None
    for ln in lines:
        raw = ln.text.strip()
        # "Sender's NameMR E S M HI SENEVIRATNE" / "Sender's Name  MR ..."
        m = re.match(
            r"(?i)^\s*sender'?s?\s*name\s*[:：]?\s*(.+)$",
            raw,
        )
        if not m:
            continue
        name = _clean(m.group(1))
        if not name or _looks_like_label_text(name) or len(name) < 6:
            continue
        conf = float(getattr(ln, "confidence", 0.0) or 0.0)
        score = conf + _boc_sender_name_quality(name)
        if best is None or score > best[0]:
            best = (score, name)
    if best and (
        not cur or _boc_sender_name_quality(best[1]) > _boc_sender_name_quality(cur) + 0.15
    ):
        fields["Sender's Name"] = best[1]


_CDM_MARKERS = ("cardless deposit", "caroless deposit")
_CDM_HEADER_NORMS = {"date", "time", "terminalid", "trace", "depositamount"}


def _is_cash_deposit(lines) -> bool:
    """Commercial Bank CDM 无卡存款凭条（CARDLESS DEPOSIT）。"""
    full = " ".join(ln.text for ln in lines).lower()
    if any(m in full for m in _CDM_MARKERS):
        return True
    # OCR 漏读 CARDLESS DEPOSIT 时：并排表头 + DEPOSIT AMOUNT 仍可判定
    headers = {
        _norm_label(ln.text)
        for ln in lines
        if _norm_label(ln.text) in _CDM_HEADER_NORMS
    }
    if len(headers) >= 4 and "deposit" in full:
        return True
    # 折痕/反光漏读标题与中间段：NOTES/VALUE/AMOUNT + DATE/TIME/TRACE 仍可判定
    norms = {_norm_label(ln.text) for ln in lines}
    if _has_notes_value_table(lines):
        # HOTES→NOTES 归一
        if any(_looks_like_notes_header(ln.text) for ln in lines):
            norms.add("notes")
        head = norms & {"date", "time", "trace", "terminalid"}
        if len(head) >= 2 and ("trace" in head or "terminalid" in head):
            return True
        # 暗光/斜拍漏读 DATE/TIME 时：表头/终端锚点 + CDM 正文特征仍可唯一判定为 CDM 小票
        if (
            "trace" in head
            or "terminalid" in head
            or any(_looks_like_terminal_id_value(ln.text) for ln in lines)
        ) and (
            any(k in norms for k in ("narration", "mobileno", "sourceoffunds", "depositamount"))
            or re.search(
                r"(?i)s[o0]ur[cqg]e\s*[o0]f\s*funds|[cg]ardless\s*depos|thank\s+you\s+for\s+banking",
                full,
            )
        ):
            return True
    # 竖拍暗光 CDM：DEPOSIT AMOUNT + (TRACE 或 SOURCE OF FUNDS 或 NOTES/VALUE/AMOUNT 表)
    if (
        "depositamount" in norms
        and not any(b in full for b in ("sampath", "seylan", "total deposit"))
        and (
            "trace" in norms
            or _has_notes_value_table(lines)
            or any("sourceoffunds" in n or "ourceoffunds" in n for n in norms)
        )
    ):
        return True
    return False


_CASH_CREDIT_SLIP_MARKERS = ("cash credit slip", "current account - cash deposit")


def _has_denomination_table(lines) -> bool:
    """检测现金存款凭条右侧的面额表（5000 X / 2000 X / 1000 X ...）。

    OCR 常把 "CASH CREDIT SLIP" 标题读坏，但面额表是结构化印刷体，
    只要识别出 3 个以上面额标签行即可判定为现金存款凭条。
    """
    count = sum(1 for ln in lines if _is_denomination_label_line(ln.text))
    return count >= 3


def _is_cash_credit_slip(lines) -> bool:
    """Commercial Bank 纸质现金存款凭条（CASH CREDIT SLIP）。

    强特征（任一满足）：
    1. 标题 "CASH CREDIT SLIP" 或底部机打 "CURRENT ACCOUNT - CASH DEPOSIT"；
    2. 面额表（3+ 个 "XXXX X" 标签行）+ "commercial bank" 或 "cash deposit"。
    与 CDM（无卡存款）区分：CDM 有 "CARDLESS DEPOSIT"，本版式为手写填表 + 机打底部。
    """
    full = " ".join(ln.text for ln in lines).lower()
    if any(m in full for m in _CASH_CREDIT_SLIP_MARKERS):
        return True
    # 兜底：面额表 + 银行/存款关键词（OCR 把标题读坏时仍能命中）
    if _has_denomination_table(lines) and (
        "commercial bank" in full or "cash deposit" in full or "deposit by" in full
    ):
        return True
    return False


def _looks_like_beneficiary_notified(text: str) -> bool:
    """Match 'Beneficiary Notified' even with common f/l/t OCR confusions."""
    low = text.lower()
    if "beneficiary notified" in low:
        return True
    return bool(re.search(r"\bbene[a-z]{4,10}\s+no[a-z]{2,7}d\b", low))


def _is_to_only_receipt(lines) -> bool:
    """Commercial Bank 手机 App「转账成功」版式：只显示收款方（To），无付款方区。

    强特征 "Beneficiary Notified"；或用 "Transfer Successful!" + 独立的 "To" 行兜底，
    避免与其它银行的同名标题混淆。
    """
    full = " ".join(ln.text for ln in lines).lower()
    if _looks_like_beneficiary_notified(full):
        return True
    if "transfer successful" not in full:
        return False
    if any(ln.text.strip().strip(":：. ").lower() == "to" for ln in lines):
        return True
    # Phone-screen photos may drop the tiny standalone "To" label.
    return (
        "make another payment" in full
        and "commercial bank" in full
        and any(re.fullmatch(r"\d{8,16}", ln.text.strip()) for ln in lines)
    )


def _is_hnb_notified_transfer_receipt(lines) -> bool:
    """HNB success screen with a separate beneficiary bank and no sender section."""
    full = " ".join(line.text.lower() for line in lines)
    if not re.search(r"\bhnb\b|hatton\s+national", full):
        return False
    if any(marker in full for marker in (
        "ipay", "vishwa", "ubgo", "ubgp", "unionbank", "union bank",
        "nations trust", "nationstrust", "peoplespay", "boc smartpay", "flash",
    )):
        return False
    labels = {_norm_label(line.text) for line in lines}
    return (
        "to" in labels
        and "from" not in labels
        and "transfer successful" in full
        and "beneficiary notified" in full
        and bool(re.search(r"\breceiver\s*reference\b", full))
        and bool(re.search(r"\btransaction\s*reference\b", full))
        and bool(re.search(r"(?i)\bdate\s*/\s*time\b", full))
        and "make another payment" in full
    )


def _is_ipay_receipt(lines) -> bool:
    """iPay Transaction Summary：www.ipay.lk / 文件名 ipay_… / 正文 iPay 标识。"""
    full = " ".join(ln.text for ln in lines).lower()
    if "www.ipay.lk" in full or "ipay" in full:
        return True
    # 屏幕照片可能把 iPay 的 i 漏读成 Pay。须同时有页脚和回单结构。
    footer = any(
        re.search(r"(?i)transaction\s+was\s+perform\w*\s+using", ln.text)
        for ln in lines
    )
    website = any(re.search(r"(?i)\bwww\W*pay\b", ln.text) for ln in lines)
    labels = {_norm_label(ln.text) for ln in lines}
    if footer and website and {"transactiondate", "transactionid", "from", "to", "recipient"}.issubset(labels):
        return True
    # 底部 iPay 页脚被裁剪时：Transaction Summary + 完整 iPay 字段集合仍可唯一识别
    return "transactionsummary" in labels and {
        "transactiondate", "transactionid", "type", "from", "to", "recipient", "status",
    }.issubset(labels)


def _is_hnb_app_receipt(lines) -> bool:
    """HNB 手机 App「Fund Transfer Receipt」：居中 From/To，收款方姓名+账号合并一行，
    底部 "This is an auto generated receipt" / "Receiver reference"。"""
    full = " ".join(ln.text for ln in lines).lower()
    # iPay 付款行常写 Hatton National Bank，不能据此判成 HNB App
    if _is_ipay_receipt(lines):
        return False
    if ("beneficiary notified" not in full and re.search(r"\bhnb\b|hatton\s+national", full)
            and re.search(r"\blkr\s*[\d,.]+", full)):
        ordered_text = " ".join(line.text for line in _sorted_by_y(lines))
        if re.search(r"[A-Za-z][A-Za-z .&']*\s*-\s*\d{6,}", ordered_text) or "transaction reference" in full:
            return True
    if "this is an auto generated receipt" in full:
        return True
    if "fund transfer receipt" in full and "receiver reference" in full:
        return True
    # 无页脚时：Hatton National + HNB App 标题才认
    return "hatton national" in full and "fund transfer receipt" in full


def _is_peoples_pay_layout(lines) -> bool:
    """无 PEOPLE'S 字样时，凭版式判定 People's Pay 确认/回执页。

    强特征组合：Pay to + Trace No + Amount(LKR)/Total debit；
    常伴截断标题 Transaction confirmat... 或 Remarks Max 16 characters。
    """
    full = " ".join(ln.text for ln in lines).lower()
    if any(
        m in full
        for m in (
            "ipay",
            "www.ipay.lk",
            "vishwa",
            "smartpay",
            "cardless deposit",
            "acknowledgement",
            "one time transfer",
        )
    ):
        return False
    norms = {_norm_label(ln.text) for ln in lines}
    has_pay_to = any(ln.text.strip().lower() == "pay to" for ln in lines)
    has_trace = "traceno" in norms
    has_amount = bool(norms & {"amountlkr", "totaldebitamountlkr", "feeamountlkr"})
    has_title = "confirmat" in full or "successfully completed" in full
    has_remarks_hint = "max 16 characters" in full
    if has_pay_to and has_trace and has_amount:
        return True
    if has_pay_to and has_amount and (has_title or has_remarks_hint):
        return True
    return False


def _detect_bank(lines) -> Optional[str]:
    full = " ".join(ln.text for ln in _sorted_by_y(lines)).lower()
    if re.search(r"\bpeople'?s\s+leasing\b", full):
        return "peoples_leasing"
    # 抢在 "people's bank" 之前：该版式底部会显示付款来源银行（如 People's Bank）。
    if _is_boc_smartpay(lines) or _is_boc_app(lines) or _is_boc_mobile_txn_details(lines):
        return "boc"
    # iPay 须抢在 HNB 之前：付款行常含 Hatton National
    if _is_ipay_receipt(lines):
        return "ipay"
    if not re.search(r"\bhnb\b|hatton\s+national", full):
        has_recipient = any(_norm_label(line.text) == "to" for line in lines)
        has_notified = _looks_like_beneficiary_notified(full)
        has_references = bool(
            re.search(r"\breceiver\s*re[fl]eren\w*\b", full)
            and re.search(r"\btransaction\s*re[fl]eren\w*\b", full)
        )
        if (
            (has_recipient or "make another payment" in full or has_notified)
            and "commercial bank" in full
            and (has_notified or (re.search(r"\btransfer\s+success", full) and has_references))
        ):
            return "commercial_bank"
    if _is_hnb_notified_transfer_receipt(lines):
        return "hnb"
    if _is_hnb_app_receipt(lines):
        return "hnb"
    if "transfer successful" in full and _looks_like_beneficiary_notified(full) and "commercial bank" in full:
        return "commercial_bank"
    for bank, markers in _BANK_MARKERS:
        for m in markers:
            if m == "bank of ceylon":
                # 仅命中非 "commercial bank of ceylon" 的独立 "bank of ceylon"（区分 BOC 与 ComBank）；
                # 局部裁剪可能切掉行首 COMMERCIAL 只剩 BANK OF CEYLON，若全图已有 COMMERCIAL BANK 或无卡存款特征则不能误判 BOC。
                if (
                    re.search(r"(?<!commercial )bank of ceylon", full)
                    and not _is_cash_deposit(lines)
                    and not re.search(r"c[o0u][mn]{1,2}erc[i1l]a[l1]\s*ba", full)
                ):
                    return bank
                continue
            if m in full:
                return bank
    # Logo / 行名 OCR 漏读或向下滚动裁掉顶部时，用 People's Pay / Vishwa 版式特征兜底
    if _is_peoples_pay_layout(lines):
        return "peoples_bank"
    if (
        ("remarks - max 16" in full or "remarks-max 16" in full or "remarks -max 16" in full)
        or (
            re.search(r"total\s+debit\s+amount\s*\(\s*lkr\s*\)", full)
            and "trace no" in full
        )
        or (
            len(re.findall(r"\(\s*lkr\s*\)", full)) >= 2
            and re.search(r"\b202\d{13}\b", full)
        )
    ):
        return "peoples_bank"
    if (
        "source account" in full
        and "beneficiary account" in full
        and "beneficiary remarks" in full
        and "beneficiary bank" in full
    ):
        return "vishwa"
    return None


def _match_two_column(zone, label_texts) -> Optional[str]:
    """左标右值版式：标签独占一行（精确匹配），取右侧或正下方原文值。"""
    ordered = _sorted_by_y(zone)
    for i, ln in enumerate(ordered):
        t = ln.text.strip().strip(":：. ").lower()
        if t not in label_texts:
            continue
        side = _value_to_right(i, ordered, ln)
        if side and not _looks_like_label_text(side):
            return side
        below = _value_below(i, ordered, ln)
        if below and not _looks_like_label_text(below):
            return below
    return None


def _first_alpha_value(zone, x_threshold: float = 400.0) -> Optional[str]:
    """兜底：取区域内首个「右列 + 含字母」的值行（用于漏识别 Name 标签时）。"""
    for ln in _sorted_by_y(zone):
        if min(p[0] for p in ln.box) < x_threshold:
            continue  # 左列标签行
        t = ln.text.strip()
        if len(t) < 2 or re.fullmatch(r"[\d\s,\.*/\-:]+", t):
            continue
        return t
    return None


def _first_account_line(zone) -> Optional[str]:
    """兜底：取区域内在 y 序上首个纯数字/星号（>=6 位）账号行。"""
    for ln in _sorted_by_y(zone):
        t = ln.text.strip()
        if re.fullmatch(r"[\d*]{6,}", t):
            return t
    return None


def _clean_person_or_org_name(text: str) -> Optional[str]:
    """从 OCR 行抠出付款/收款人姓名（去掉行首 O/0 噪点）。"""
    t = re.sub(r"^[O0\s]+", "", (text or "").strip()).strip(" .")
    if len(t) < 5:
        return None
    if re.search(r"(?i)\bbank\b|lkr|receipt|amount|trace|status", t):
        return None
    if not re.search(r"[A-Za-z]{2,}", t):
        return None
    if len(re.findall(r"[A-Za-z]", t)) < 6:
        return None
    return _clean(t)


def _masked_or_digit_account(text: str) -> Optional[str]:
    """People's Pay 账号：纯数字或带 x/* 掩码（如 149200xxxxxxx84）。"""
    t = (text or "").strip()
    if re.fullmatch(r"\d{8,14}", t):
        return t
    if re.fullmatch(r"[\d*xX]{8,20}", t):
        return t
    return _account_token(t)


def _is_peoples_pay_sinhala_layout(lines) -> bool:
    """僧伽罗语 People's Pay：无英文 Pay from/to，但有 People's Bank + Commercial Bank + 金额。"""
    full = " ".join(ln.text for ln in lines).lower()
    if "people's bank" not in full and "peoples bank" not in full:
        return False
    if "commercial bank" not in full:
        return False
    # 排除 One Time Transfer / 英文 People's Pay
    if any(
        m in full
        for m in ("acknowledgement", "one time transfer", "pay from", "pay to", "trace no")
    ):
        return False
    if any(ln.text.strip().lower() in {"pay from", "pay to"} for ln in lines):
        return False
    has_acct = any(_masked_or_digit_account(ln.text) for ln in lines)
    has_money = any(
        (_parse_money(ln.text) or 0) >= 20
        for ln in lines
        if re.search(r"\d+[.,]\d{2}", ln.text)
    )
    return has_acct and has_money


def _extract_peoples_pay_positional(lines) -> tuple[PartyOut, PartyOut, dict]:
    """英文标签缺失时，按 People's Bank / Commercial Bank 锚点与右列金额位置兜底。"""
    payer, payee = PartyOut(), PartyOut()
    fields: dict = {}
    ordered = _sorted_by_y(lines)

    peoples_ln = None
    commercial_ln = None
    for ln in ordered:
        t = ln.text.strip()
        if peoples_ln is None and re.search(r"(?i)people'?s\s*bank", t):
            peoples_ln = ln
            payer.bank = "People's Bank"
            fields["Payer Bank"] = payer.bank
        elif commercial_ln is None and re.search(r"(?i)commercial\s*bank", t):
            commercial_ln = ln
            payee.bank = re.sub(r"\s+", " ", t).strip(" .")
            fields["Payee Bank"] = payee.bank

    if peoples_ln is not None:
        py = _line_center_y(peoples_ln.box)
        limit_y = _line_center_y(commercial_ln.box) if commercial_ln is not None else py + 500
        # The payee's name normally sits immediately above the destination
        # bank. Do not mistake it for the last line of the payer card.
        recipient_names = [
            ln for ln in ordered if py + 5 < _line_center_y(ln.box) < limit_y - 5
            and _looks_like_lak_artha_name(ln.text)
        ]
        if not recipient_names and commercial_ln is not None:
            name_lines = [
                ln for ln in ordered if py + 5 < _line_center_y(ln.box) < limit_y - 5
                and re.fullmatch(r"[A-Za-z][A-Za-z .'-]+", ln.text.strip())
                and _clean_person_or_org_name(ln.text)
            ]
            # A name immediately above the destination bank is its holder,
            # even when it is not the usual beneficiary.
            if name_lines and limit_y - _line_center_y(name_lines[-1].box) <= 180:
                recipient_names = [name_lines[-1]]
        payer_end = min((_line_center_y(ln.box) for ln in recipient_names), default=limit_y)
        below_bank = [ln for ln in ordered if py + 5 < _line_center_y(ln.box) < payer_end - 5]
        bank_height = max(p[1] for p in peoples_ln.box) - min(p[1] for p in peoples_ln.box)
        above_bank = list(reversed([
            ln for ln in ordered
            if py - max(250.0, 3 * bank_height) <= _line_center_y(ln.box) < py - 5
        ]))
        # English payer names in this interface are usually uppercase. The
        # English OCR model also emits mixed-case Sinhala heading fragments;
        # do not let those outrank the real name in either card layout.
        for candidates, require_upper in ((below_bank, True), (above_bank, True),
                                          (below_bank, False), (above_bank, False)):
            valid = []
            for ln in candidates:
                text = ln.text.strip()
                if not re.fullmatch(r"[A-Za-z][A-Za-z .'-]+", text):
                    continue
                if re.search(r"(?i)\bpeople'?s\b|receipt|transaction|www\.", text):
                    continue
                if candidates is below_bank:
                    bank_left = min(p[0] for p in peoples_ln.box)
                    bank_width = max(p[0] for p in peoples_ln.box) - bank_left
                    if max(p[0] for p in ln.box) < bank_left - max(50.0, bank_width * 0.3):
                        continue
                if require_upper and text != text.upper():
                    continue
                if not require_upper and any(
                    word[0].islower() for word in re.findall(r"[A-Za-z]+", text)
                ):
                    continue
                name = _clean_person_or_org_name(text)
                if name:
                    valid.append((ln, name))
            if valid:
                first = valid[0][0]
                first_y = _line_center_y(first.box)
                height = max(p[1] for p in first.box) - min(p[1] for p in first.box)
                same_row = [(line, name) for line, name in valid
                            if abs(_line_center_y(line.box) - first_y) <= max(15.0, height * 0.5)]
                payer.name = max(same_row, key=lambda item: item[0].confidence)[1]
                fields["Payer Name"] = payer.name
                break
        for ln in ordered:
            y = _line_center_y(ln.box)
            if y <= py + 5 or y >= limit_y:
                continue
            acc = _masked_or_digit_account(ln.text)
            if acc and not payer.account:
                payer.account = acc
                fields["Payer Account No"] = acc
            if ln.text.strip().upper() in {"LKR", "LRR"}:
                fields["Account Currency"] = "LKR"

    if commercial_ln is not None:
        cy = _line_center_y(commercial_ln.box)
        floor = _line_center_y(peoples_ln.box) if peoples_ln is not None else 0.0
        for ln in reversed([x for x in ordered if floor + 30 < _line_center_y(x.box) < cy - 5]):
            name = _clean_person_or_org_name(ln.text)
            if name:
                payee.name = name
                fields["Payee Name"] = name
                break
        for ln in ordered:
            y = _line_center_y(ln.box)
            if y <= cy + 5:
                continue
            acc = _masked_or_digit_account(ln.text)
            if acc and re.fullmatch(r"\d{8,14}", acc):
                payee.account = acc
                fields["Payee Account No"] = acc
                break

    # 金额：优先短行（纯金额），按 y 依次为 Amount / Fee / Total
    money_rows = []
    for ln in ordered:
        if not re.search(r"\d+[.,]\d{2}", ln.text):
            continue
        amt = _parse_money(ln.text)
        if amt is None or amt < 20:
            continue
        non_num = re.sub(r"[\d,.\sLKRRkrs]", "", ln.text)
        score = 0 if len(non_num) <= 4 else 1
        money_rows.append((score, _line_center_y(ln.box), amt))
    money_rows.sort()
    # 同 y 去重后按出现顺序
    picked = []
    for _, y, amt in money_rows:
        if picked and abs(y - picked[-1][0]) < 40 and abs(amt - picked[-1][1]) < 0.01:
            continue
        picked.append((y, amt))
    picked.sort(key=lambda t: t[0])
    if picked:
        fields["Amount (LKR)"] = f"{picked[0][1]:,.2f}"
    if len(picked) >= 2:
        fields["Fee Amount (LKR)"] = f"{picked[1][1]:,.2f}"
    if len(picked) >= 3:
        fields["Total debit amount (LKR)"] = f"{picked[2][1]:,.2f}"
    elif len(picked) >= 2:
        fields["Total debit amount (LKR)"] = f"{picked[0][1] + picked[1][1]:,.2f}"

    date_lines = [
        ln for ln in ordered
        if re.search(r"\d{1,2}:\d{2}", ln.text)
        and _parse_datetime(ln.text.strip())
    ]
    stacked_dt = None if date_lines else _find_stacked_datetime(ordered)
    date_y = None
    if date_lines:
        date_y = max(_line_center_y(ln.box) for ln in date_lines)
    elif stacked_dt:
        fields["Date & Time"] = stacked_dt[0].replace("T", " ")
        date_y = stacked_dt[1]
    else:
        last_money_y = picked[-1][0] if picked else 0.0
        pure_dates = [
            ln for ln in ordered
            if _line_center_y(ln.box) > last_money_y
            and re.fullmatch(
                r"\d{4}[./-]\d{1,2}[./-]\d{1,2}|\d{1,2}[./-]\d{1,2}[./-]\d{4}",
                ln.text.strip(),
            )
            and _parse_datetime(ln.text.strip())
        ]
        if pure_dates:
            date_y = max(_line_center_y(ln.box) for ln in pure_dates)
    if date_y is not None:
        traces = {
            match.group()
            for ln in ordered if _line_center_y(ln.box) > date_y
            for match in re.finditer(r"(?<!\d)20\d{14}(?!\d)", ln.text)
        }
        if len(traces) == 1:
            fields["Trace No"] = traces.pop()

    payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
    payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
    return payer, payee, fields


def _extract_peoples_bank_parties(lines) -> tuple[PartyOut, PartyOut]:
    """People's Bank 回执：兼容两栏（People's Pay 左标右值）与单栏（标签+值同行）。"""
    payer, payee = PartyOut(), PartyOut()
    payer_zone, payee_zone, _ = _split_zones(lines)

    # 两栏（左标右值）
    payer.name = _match_two_column(payer_zone, {"name"})
    payer.account = _match_two_column(payer_zone, {"account no", "account number"})
    payer.bank = _match_two_column(payer_zone, {"bank"})
    payee.name = _match_two_column(payee_zone, {"name"})
    payee.bank = _match_two_column(payee_zone, {"bank name", "beneficiary bank", "beneficiary's bank", "to bank"})
    payee.account = _match_two_column(payee_zone, {"account no", "account number"})

    # 单栏（标签+值同行）回退
    if not payer.name:
        payer.name = _match_name(payer_zone, _PAYER_NAME_LABELS)
    if not payer.account:
        payer.account = _extract_account(payer_zone, _PAYER_ACCOUNT_LABELS)
    if not payer.bank:
        payer.bank = _match_label_value(payer_zone, _PAYER_BANK_LABELS)
    if not payee.name:
        payee.name = _match_name(payee_zone, _PAYEE_NAME_LABELS)
    if not payee.bank:
        payee.bank = _match_label_value(payee_zone, _PAYEE_BANK_LABELS)
    if not payee.account:
        payee.account = _extract_account(payee_zone, _PAYEE_ACCOUNT_LABELS)

    # 漏识别标签时的位置回退（pay to 的 Name / Account No 可能整行漏 OCR）
    if not payee.name:
        payee.name = _first_alpha_value(payee_zone)
    if not payee.account:
        payee.account = _first_account_line(payee_zone)

    # 僧伽罗语版：英文分区/标签缺失时按锚点位置兜底（勿污染 OTP 等其它 People's 版式）
    if _is_peoples_pay_sinhala_layout(lines):
        pos_payer, pos_payee, _ = _extract_peoples_pay_positional(lines)
        if pos_payer.name:
            payer.name = pos_payer.name
        if not payer.account:
            payer.account = pos_payer.account
        if not payer.bank or payer.bank.upper() in {"PLC", "BANK"}:
            payer.bank = pos_payer.bank or payer.bank
        if not payee.name:
            payee.name = pos_payee.name
        if not payee.account:
            payee.account = pos_payee.account
        if not payee.bank:
            payee.bank = pos_payee.bank

    payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
    payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
    return payer, payee


def _extract_cdm_parties(lines) -> tuple[PartyOut, PartyOut]:
    """Commercial Bank CDM 无卡存款凭条：现金存款，无付款方。

    收款方（户名/账号）来自 "CUSTOMER NAME" / "ACC0UNT NUMBER" 同行标签，
    OCR 常把 "ACCOUNT" 误识为 "ACC0UNT"（0 替 O），故标签加容错变体。
    """
    payer, payee = PartyOut(), PartyOut()
    payee.name = _match_label_value(lines, ["customer name", "beneficiary name", "account name"])
    payee.account = _extract_account(
        lines,
        ["account number", "acc0unt number", "account no", "acc0unt no"],
    )
    payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
    payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
    return payer, payee


_ACCOUNT_HOLDER_NAME_LABELS = [
    "name of account holder",
    "name of account holdur",  # OCR 常见误读
    "ot account holder",       # "Name of" 被截断
]
_DEPOSITOR_NAME_LABELS = [
    "name and address of the depositor",
    "name & address of the depositor",
    "address of the depositor",
    "address ofthe depositor",  # OCR 把 "of the" 连成 "ofthe"
    "ano address ofthe depositor",  # "NAME AND" 被误读为 "ANO"
]


def _extract_cash_credit_slip_parties(lines) -> tuple[PartyOut, PartyOut]:
    """Commercial Bank 纸质现金存款凭条（CASH CREDIT SLIP）。

    版式：上方「Name of Account Holder」（收款方/账户持有人，手写）、
    「ACCOUNT NUMBER」（右栏），中部「NAME AND ADDRESS OF THE DEPOSITOR」（付款方/存款人），
    右侧面额表格，底部机打交易信息（户名、账号、金额）。

    账号用 _extract_account（带 _account_token 校验），与 CDM 保持一致，
    避免把右栏的 OCR 噪声（如 "Gur"）当成账号。
    姓名优先取表单字段值，缺失时回退到底部机打户名。
    """
    payer, payee = PartyOut(), PartyOut()
    ordered = _sorted_by_y(lines)

    # 收款方姓名：账户持有人字段，回退底部机打户名
    payee.name = _credit_slip_name_value(ordered, _ACCOUNT_HOLDER_NAME_LABELS)
    if not payee.name:
        payee.name = _find_bottom_account_holder_name(ordered)

    # 付款方姓名：存款人字段
    payer.name = _credit_slip_name_value(ordered, _DEPOSITOR_NAME_LABELS)

    # 收款方账号：ACCOUNT NUMBER，带 token 校验，回退底部纯数字账号行
    payee.account = _extract_account(
        ordered,
        ["account number", "acc0unt number", "account no", "acc0unt no"],
    )
    if not payee.account:
        payee.account = _find_bottom_account_number(ordered)

    payee.bank = "Commercial Bank"

    payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
    payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
    return payer, payee


def _looks_like_account_or_ref(text: str) -> bool:
    """判断文本是否像账号/参考号（含较长数字段的字母数字串），用于户名兜底时排除。"""
    t = re.sub(r"\s+", "", text)
    # 全字母（无数字）的不是账号
    if not re.search(r"\d", t):
        return False
    # 含 6 位以上连续数字
    if re.search(r"\d{6,}", t):
        return True
    # 字母+数字混合且数字占比高（如 G058335870）
    digits = len(re.findall(r"\d", t))
    if len(t) >= 6 and digits >= len(t) * 0.5:
        return True
    return False


def _valid_credit_slip_name(text: Optional[str]) -> bool:
    if not text or _looks_like_account_or_ref(text):
        return False
    # Compact OCR-corrupted labels (e.g. "5.REFNUMSER") are not names.
    compact = re.sub(r"[^a-z]", "", text.lower())
    if any(word in compact for word in (
        "refnum", "reference", "name", "address", "adoress", "depositor",
        "account", "purpose", "source", "funds", "signature", "thank",
        "bank", "total", "teller", "officer", "customer", "cdbs", "lkr",
    )):
        return False
    words = re.findall(r"[A-Za-z]{2,}", text)
    return len(words) >= 2 and not re.search(r"\d", text)


def _credit_slip_name_value(lines, labels) -> Optional[str]:
    """Use the form's field boundaries, not the nearest right-column label."""
    for ln in lines:
        for label in labels:
            if label not in ln.text.lower():
                continue
            inline = _value_after_label(ln.text, label)
            if _valid_credit_slip_name(inline):
                return inline
            y = _line_center_y(ln.box)
            height = max(p[1] for p in ln.box) - min(p[1] for p in ln.box)
            x0, x1 = min(p[0] for p in ln.box), max(p[0] for p in ln.box)
            below = [
                other for other in lines
                if y + 2 < _line_center_y(other.box) <= y + 2.5 * height
                and x0 - 0.5 * height <= min(p[0] for p in other.box) < x1
            ]
            # Never search past the next printed label in the field.
            for other in _sorted_by_y(below):
                if _valid_credit_slip_name(other.text):
                    return _clean(other.text)
                if re.search(r"[A-Za-z]{3,}", other.text):
                    break
    return None


def _find_bottom_account_holder_name(lines) -> Optional[str]:
    """现金存款凭条底部机打区：取第一个非标签、非账号的字母行作为户名。

    底部通常有 "LAK ARTHA SERVICES" 等户名，夹在日期、账号、金额之间。
    跳过：标签词行、纯数字/符号行、面额标签行、账号/参考号型字符串。
    """
    skip_words = (
        "date", "time", "reference", "account", "bank", "deposit", "thank", "you",
        "current", "savings", "lkr", "rs", "teller", "officer", "copy", "auth",
        "cdbs", "notes", "coins", "total", "name", "address", "purpose", "funds",
        "nic", "pdl", "tel", "cash", "credit", "slip", "customer",
    )
    ys = [_line_center_y(l.box) for l in lines]
    if not ys:
        return None
    mid = min(ys) + 0.6 * (max(ys) - min(ys))
    # A nearby printed account line is stronger evidence than a random alpha line.
    accounts = [ln for ln in lines if re.fullmatch(r"\d{8,}", ln.text.strip())
                and _line_center_y(ln.box) >= mid]
    if not accounts:
        return None
    for ln in _sorted_by_y(lines):
        if _line_center_y(ln.box) < mid:
            continue
        t = ln.text.strip()
        if not t or len(t) < 3:
            continue
        if not _valid_credit_slip_name(t):
            continue
        height = max(p[1] for p in ln.box) - min(p[1] for p in ln.box)
        name_x0, name_x1 = min(p[0] for p in ln.box), max(p[0] for p in ln.box)
        if not any(
            0 < _line_center_y(acc.box) - _line_center_y(ln.box) <= 3 * height
            and max(name_x0, min(p[0] for p in acc.box))
            < min(name_x1, max(p[0] for p in acc.box))
            for acc in accounts
        ):
            continue
        if re.fullmatch(r"[\d\s,\.*/\-:]+", t):
            continue  # 纯数字/符号行（日期、账号、金额）
        low = t.lower()
        if any(w in low for w in skip_words):
            continue
        if _looks_like_account_or_ref(t):
            continue  # 账号/参考号型字符串（如 G058335870）
        if re.fullmatch(r"\d+\s*[xX]\s*.*", t):
            continue  # 面额标签行（如 "5000 X"）
        return _clean(t)
    return None


def _find_bottom_account_number(lines) -> Optional[str]:
    """现金存款凭条底部机打区：取第一个纯数字（>=8 位）的账号行。"""
    for ln in _sorted_by_y(lines):
        t = ln.text.strip()
        if re.fullmatch(r"\d{8,}", t):
            return t
    return None


def _extract_to_only_parties(lines) -> tuple[PartyOut, PartyOut]:
    """Commercial Bank「转账成功」收款方-only 回执：只提取收款方，付款方留空。

    要点：泛型 "bank" 标签会把收款方银行 "Commercial Bank PLC" 误取成 "PLC"，
    这里按 "To" 锚点下方区块的结构化位置（姓名→账号→银行）逐项提取。
    """
    payer, payee = PartyOut(), PartyOut()
    ordered = _sorted_by_y(lines)
    anchor_y = None
    for ln in ordered:
        if ln.text.strip().strip(":：. ").lower() == "to":
            anchor_y = _line_center_y(ln.box)
            break
    if anchor_y is None:
        # When OCR misses the small "To" label, start right below the amount/title.
        for ln in ordered:
            if re.search(r"(?i)\b(?:lkr|rs\.?)\s*\d", ln.text):
                anchor_y = _line_center_y(ln.box)
                break
        if anchor_y is None:
            for ln in ordered:
                if "transfer successful" in ln.text.lower():
                    anchor_y = _line_center_y(ln.box)
                    break
    if anchor_y is None:
        return payer, payee

    below = [ln for ln in ordered if _line_center_y(ln.box) > anchor_y + 2]

    # 银行：第一个含 "bank" 的整行原文（"Commercial Bank PLC." -> "Commercial Bank PLC"）
    for ln in below:
        if "bank" in ln.text.lower():
            payee.bank = _clean(ln.text)
            break
    # 账号：第一个纯数字/星号（>=6 位）行
    account_y = None
    for ln in below:
        t = ln.text.strip()
        if re.fullmatch(r"[\d*]{6,}", t):
            payee.account = t
            account_y = _line_center_y(ln.box)
            break
    # 姓名：第一个「非纯数字、非银行、非标签/页脚」的字母行
    for ln in below:
        if account_y is not None and _line_center_y(ln.box) >= account_y:
            break
        t = ln.text.strip()
        if re.fullmatch(r"[\d\s,\.*/\-:]+", t):
            continue
        low = t.lower()
        if re.match(r"(?i)^(?:lkr|rs\.?)\s*\d", t):
            continue
        if any(k in low for k in ("bank", "reference", "relerence", "date", "time", "notified",
                                   "transfer", "another", "download", "ok")):
            continue
        v = _clean(t)
        if v and len(v) >= 2:
            payee.name = v
            break

    payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
    payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
    return payer, payee


def _extract_hnb_app_parties(lines) -> tuple[PartyOut, PartyOut]:
    """HNB「Fund Transfer Receipt」：From/To 居中标签，值堆叠在下方。

    收款方「姓名+账号」常合并在同一行（"Lak Artha Pvt Ltd-1001096962"），
    银行 "Commercial Bank PLC" 需取整行而不是泛型 "bank" 截出的 "PLC"。
    """
    payer, payee = PartyOut(), PartyOut()
    ordered = _sorted_by_y(lines)
    from_idx = to_idx = None
    for i, ln in enumerate(ordered):
        t = ln.text.strip().strip(":：. ").lower()
        if t == "from" and from_idx is None:
            from_idx = i
        elif t == "to" and to_idx is None:
            to_idx = i

    # Sinhala cards keep the same order even if the English section labels
    # are absent: amount, payer, beneficiary plus account, beneficiary bank.
    if to_idx is None:
        for i, ln in enumerate(ordered):
            if re.search(r"[A-Za-z].*-\s*\d{6,}\s*$", ln.text):
                to_idx = i - 1
                break
            if (re.search(r"[A-Za-z].*-\s*$", ln.text) and i + 1 < len(ordered)
                    and re.fullmatch(r"\d{6,}", ordered[i + 1].text.strip())):
                to_idx = i - 1
                break
    if from_idx is None and to_idx is not None:
        amount_positions = [i for i, line in enumerate(ordered[:to_idx + 1])
                            if re.search(r"(?i)\blkr\s*[\d,.]+", line.text)]
        if amount_positions:
            for line in ordered[amount_positions[-1] + 1:to_idx + 1]:
                name = line.text.strip()
                if (re.fullmatch(r"[A-Z][A-Z .'-]{3,}", name)
                        and len(name.split()) >= 2 and not _looks_like_label_text(name)
                        and not re.search(r"\b(?:BANK|REFERENCE|TRANSFER)\b", name)):
                    payer.name = _clean(name)
                    break

    if from_idx is not None:
        for j in range(from_idx + 1, len(ordered)):
            t = ordered[j].text.strip()
            if _norm_label(t) == "from":
                continue
            if _norm_label(t) == "to":
                break
            if re.fullmatch(r"[\d\s,.\-:/]+", t):
                continue
            v = _clean(t)
            if v and not _looks_like_label_text(v):
                # Prefer the spaced OCR variant of the same name when its
                # confidence is close, without merging different names.
                same_name = [
                    candidate for candidate in ordered
                    if abs(_line_center_y(candidate.box) - _line_center_y(ordered[j].box)) <= 15
                    and _norm_label(candidate.text) == _norm_label(v)
                    and candidate.confidence >= ordered[j].confidence - 0.10
                ]
                best = max(same_name, key=lambda candidate: (candidate.text.count(" "), candidate.confidence))
                payer.name = _clean(best.text)
                break

    if to_idx is not None:
        got_account = False
        for ln in ordered[to_idx + 1:]:
            t = ln.text.strip()
            low = t.lower()
            if any(k in low for k in ("reference", "date/time", "date & time",
                                        "auto generated", "this is")):
                break
            if "bank" in low:
                cand = _clean(t)
                if payee.bank is None or len(cand) > len(payee.bank):
                    payee.bank = cand
                continue
            if not got_account:
                m = re.search(r"(\d{6,})$", t)
                if m:
                    payee.account = m.group(1)
                    name = t[:m.start()].strip(" -–:：.")
                    if name:
                        payee.name = _clean(name)
                    got_account = True
                elif t.endswith("-") and re.search(r"[A-Za-z]", t):
                    payee.name = _clean(t.rstrip("- "))

    payer.bank = "HNB"
    payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
    payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
    return payer, payee


def _extract_boc_app_parties(lines) -> tuple[PartyOut, PartyOut]:
    """BOC 手机银行 "Transaction Successful" 版式：Account Information 卡片，
    左标右值两栏，无 Pay from / Pay to 分区，收款账户在卡片内、付款来源在底部。"""
    payer, payee = PartyOut(), PartyOut()
    ordered = _sorted_by_y(lines)

    payee.account = _right_column_for(ordered, {"account number"})
    payee.bank = _right_column_for(ordered, {"transfer bank", "beneficiary bank", "bank name"})
    payee.name = _right_column_for(ordered, {"beneficiary name"})

    # 付款来源：底部 "My bank account X" 下方显示的银行名
    for i, ln in enumerate(ordered):
        if ln.text.strip().lower().startswith("my bank account"):
            v = _value_below(i, ordered, ln)
            if v and not _looks_like_label_text(v):
                payer.bank = v
            break

    payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
    payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
    return payer, payee


def _extract_boc_mobile_txn_parties(lines) -> tuple[PartyOut, PartyOut]:
    """BOC 手机 Transaction Details：Receiver's* / Sender's* 扁平字段回填收付款方。"""
    payer, payee = PartyOut(), PartyOut()
    fields = _build_label_fields(lines, _BOC_MOBILE_TXN_LABELS)
    payee.account = fields.get("Receiver's Account No")
    payee.bank = fields.get("Receiver's Bank")
    payee.name = fields.get("Receiver's Name")
    payer.account = fields.get("Sender's Account No")
    payer.name = fields.get("Sender's Name")
    payer.bank = fields.get("Sender's Bank Name") or "Bank of Ceylon"
    if payee.name and _looks_like_lak_artha_name(payee.name):
        payee.name = "Lak Artha (Pvt) Ltd"
    payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
    payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
    return payer, payee


_PEOPLES_BANK_LABELS = (
    "Bank",
    "Account No",
    "Account Currency",
    "Name",
    "Bank Name",
    "Amount (LKR)",
    "Fee Amount (LKR)",
    "Total debit amount (LKR)",
    "Date & Time",
    "Trace No",
)

# People's Bank "One Time Transfer" 确认回执（ACKNOWLEDGEMENT）：标签在上、值在下。
_PEOPLES_OTP_LABELS = (
    "Status",
    "Reference Number",
    "From Account",
    "To Favourite",
    "To Favorite",
    "Payment Option",
    "Beneficiary Account Bank",
    "Beneficiary Branch Name",
    "Beneficiary Account Number",
    "Beneficiary Name",
    "Email Address",
    "Beneficiary Mobile Number",
    "Transfer Amount",
    "Fee & Charges",
    "Debit Amount",
    "Total Debit Amount",
    "Transfer On",
    "Transfer Description",
)

# NSB Online Banking 回执：三栏（Source / Receiver / Transaction Details），左标右值。
_NSB_SOURCE_LABELS = (
    "Account No.",
    "Account Type",
    "Transfer Type",
)
_NSB_RECEIVER_LABELS = (
    "Account No.",
    "Beneficiary Name",
    "Benefi. Bank Name",
    "Benefi. Branch Name",
    "Benefi. Account Type",
)
_NSB_TXN_LABELS = (
    "Transaction Reference",
    "Transaction Date/Time",
    "Transfer Amount",
    "Fee & Charges",
    "Total Amount",
    "Transaction Type",
    "Status",
    "Payment Type",
    "Beneficiary Reference",
    "Your Reference",
    "Transaction Purpose",
)

_E_RECEIPT_LABELS = (
    "Bank Reference Number",
    "Sender's Account Number",
    "Sender's Name",
    "Transfer Amount",
    "Transfer Currency",
    "Beneficiary Name",
    "Beneficiary's Account Currency",
    "Beneficiary Account Number",
    "Beneficiary's Account Number",
    "Beneficiary's Account Narration",
    "Transaction Date/Time",
    "Payment Date",
    "Status",
)

_BOC_APP_LABELS = (
    "Transaction Type",
    "Account Number",
    "Transfer bank",
    "Reference/Remarks",
    "Amount",
    "Other Charges",
    "Total Amount",
)

_SAMPATH_VISHWA_LABELS = (
    "Status",
    "Transaction ID",
    "Transfer ID",
    "Date & Time",
    "Transfered Date",
    "Transferred Date",
    "Source Account Number",
    "Source Account",
    "From Account",
    "To Account",
    "Amount",
    "Beneficiary Name",
    "Beneficiary Account No.",
    "Beneficiary Account",
    "Beneficiary Remarks",
    "Beneficiary Bank",
    "Destination Bank",
    "Bank",
)

_BOC_SMARTPAY_LABELS = (
    "Sender Name",
    "Receiver Name",
    "Source Account",
    "Receiver Account & Bank",
    "Transaction Amount",
    "Service Charge",
    "Transaction Date",
    "Transaction Time",
    "Transaction Status",
    "Invoice Number",
    "Description",
)

_HNB_APP_LABELS = (
    "Transaction Reference",
    "Payment Reference",
    "Date/ Time",
    "Date/Time",
    "Receiver reference",
    "Receiver Reference",
)

# Union Bank UBgo Fund Transfer Receipt：同行 Label: Value + Amount 上下布局
_UNION_UBGO_LABELS = (
    "Transaction Status",
    "Status",
    "Paid From",
    "Pay To",
    "Branch",
    "Beneficiary Name",
    "Service Charge",
    "Remarks",
    "Date & Time",
    "Reference Number",
    "Amount",
)

_NSB_MOBILE_LABELS = (
    "Transaction ID",
    "Transaction Date/Time",
    "Transaction Type",
    "Transaction Amount",
    "Bank Charges",
    "Status",
    "Sender's Name",
    "Source Bank Name",
    "Source Bank Account Number",
    "Beneficiary Name",
    "Destination Bank",
    "Destination Account No",
    "Destination Account No.",
    "Remarks",
)

_BOC_FLEX_LABELS = (
    "Transaction Amount",
    "Transaction Date & Time",
    "Transaction ID",
    "Charges & Fee",
    "Remarks",
    "Transaction Status",
    "Account Number",
    "Sender's Name",
    "Sender's Bank",
    "Account No",
    "Beneficiary Name",
    "Beneficiary Bank",
)

# BOC 手机 App Transaction Details（竖拍常见）：Receiver/Sender 字段 + Fees & Charges
_BOC_MOBILE_TXN_LABELS = (
    "Receiver's Account No",
    "Receiver's Bank",
    "Receiver's Name",
    "Sender's Account No",
    "Sender's Name",
    "Sender's Bank Name",
    "Remarks",
    "Fees & Charges",
)

_CDM_LABELS = (
    "TRANSACTION",
    "ACCOUNT NUMBER",
    "CUSTOMER NAME",
    "NARRATION",
    "MOBILE NO.",
    "SOURCE OF FUNDS",
    "DEPOSIT AMOUNT",
    "TRANSACTION STATUS",
    "TRACE",
    "DATE",
    "TIME",
    "TERMINAL ID",
)

_LB_FINANCE_LABELS = (
    "From",
    "From Bank",
    "From Account",
    "To Bank",
    "To Account",
    "Beneficiary Name",
    "Amount",
    "Remarks",
    "Transaction Date & Time",
    "Reference No.",
    "Status",
)

_IPAY_LABELS = (
    "Transaction Date",
    "Transaction ID",
    "Type",
    "From",
    "To",
    "Recipient",
    "Remarks",
    "Status",
    "Amount",
)


def _norm_label(s: str) -> str:
    """标签归一化：去非字母数字，并还原常见 OCR 字母数字混淆（0→O、1→I）。"""
    s = re.sub(r"[^a-z0-9]", "", s.lower())
    s = s.replace("0", "o").replace("1", "i")
    # Vishwa / ComBank 等版式常见 beneficiary 拼写损坏（含双 i→l 的 beneflclary）
    for bad in (
        "beneficlary", "beneflciary", "beneflclary", "beneticlary",
        "benefciary", "benefldary", "benefidary", "beneficary", "benerdary",
    ):
        s = s.replace(bad, "beneficiary")
    # CDM「DEPOSIT AMOUNT」常被读成 AMCUNT / AMOUNI；App「Reference」常被读成 Relerence / referenc
    s = s.replace("amcunt", "amount").replace("amouni", "amount").replace("arnount", "amount")
    s = re.sub(r"re[fl]erenc(?:e)?", "reference", s)
    return s


def _build_label_fields(lines, labels, same_row: bool = False) -> dict:
    """按白名单标签，提取「单据原始英文字段名 -> 原文值」的扁平映射。

    兼容两种版式：
    * 两栏「左标签 / 右值 / 下方」（如 Commercial Bank e-Receipt、People's Pay）；
    * 单栏「Label Value」或「Label: Value」同行。
    匹配时忽略空格/标点，容忍 OCR 的 "( LKR )"、"Date &Time" 等变体。
    same_row=True 时仅取标签同一水平带右侧的值，不做「下方取值」兜底，
    用于值恒与标签同行、空值字段不误取下一字段值的版式（如 NSB）。
    """
    wanted = {_norm_label(lbl): lbl for lbl in labels}
    fields: dict = {}
    ordered = _sorted_by_y(lines)
    # 几乎同行且横向分开的 ≥2 个白名单标签（如 CDM 的 DATE/TIME/TERMINAL ID）
    # 为并排表头，值在各自正下方；此时禁用右侧取值，否则更右一列的值会因垂直重叠
    # 更大被 _value_line_to_right / _right_column_line 抢给左侧标签。
    # y/x 阈值须收紧：纵向两栏版式（LB Finance / NSB）相邻标签 dy 常约 40–50px，
    # 不能把它们误判成并排表头。
    header_row_labels = set()
    wanted_label_lines = [
        ln for ln in ordered if wanted.get(_norm_label(ln.text)) is not None
    ]
    for a_i, a in enumerate(wanted_label_lines):
        ay = _line_center_y(a.box)
        ax = _line_center_x(a.box)
        for b in wanted_label_lines[a_i + 1 :]:
            if abs(_line_center_y(b.box) - ay) > 30.0:
                continue
            if abs(_line_center_x(b.box) - ax) < 80.0:
                continue  # 同列上下堆叠，不是并排表头
            header_row_labels.add(id(a))
            header_row_labels.add(id(b))
    def _accept_amountish(key: str, value: str) -> Optional[str]:
        """金额类标签拒绝邻字段/账号串，必要时改找近旁金额。"""
        if "amount" not in _norm_label(key):
            return value
        if re.search(r"(?i)source\s*of\s*funds|account\s*number|customer\s*name|terminal|trace", value):
            return None
        if _norm_label(value) == "lkr":
            return None
        amt = _parse_money(value)
        if amt is None or amt >= 50_000_000:
            return None
        if amt < 100 and amt == int(amt) and not re.search(r"[.,]\d{2}", value):
            return None
        return value

    def _accept_side_value(key: str, label_ln, side_line) -> Optional[str]:
        side_value = _collect_column_block(ordered, side_line)
        if not side_value or _looks_like_label_text(side_value):
            return None
        if _norm_label(side_value) == "lkr" and "amount" in _norm_label(key):
            money = _money_near_label_right(ordered, label_ln)
            if money is not None:
                return f"{money:,.2f}"
            return None
        return _accept_amountish(key, side_value)

    def _accept_below_value(key: str, below: str) -> Optional[str]:
        if not below or _looks_like_label_text(below):
            return None
        below_norm = _norm_label(below)
        # 下方是另一个标签（或标签+值，如空值字段 "NARRATION:" 下接 "MOBILE NO. :"），
        # 不应作为当前字段的值
        if below_norm in wanted or any(below_norm.startswith(n) for n in wanted):
            return None
        return _accept_amountish(key, below)

    # 两栏：左标签、右值 / 下方取值（标签独占一行）
    for i, ln in enumerate(ordered):
        key = wanted.get(_norm_label(ln.text))
        if key is None or key in fields:
            continue
        adjacent_header = id(ln) in header_row_labels
        tall = _is_tall_box(ln.box)
        value = None
        if adjacent_header:
            # 并排表头默认取下方（CDM DATE/TIME）。竖拍手机 UI 值在标签上方。
            if not same_row and tall:
                above_ln = _value_line_above(i, ordered, ln)
                if above_ln is not None and _norm_label(above_ln.text) not in wanted:
                    merged = _merge_x_adjacent_fragments(ordered, above_ln, set(wanted))
                    value = _accept_amountish(key, merged) if merged else None
            if value is None and not same_row:
                value = _accept_below_value(key, _value_below(i, ordered, ln) or "")
        elif tall:
            # 竖排 DEPOSIT AMOUNT：同列金额常在标签上方，优先几何取总额，避免面额 5000 串位
            if value is None and (
                _norm_label(key) == "depositamount"
                or ("deposit" in key.lower() and "amount" in key.lower())
            ):
                money = _money_near_label_right(ordered, ln, max_dy=400.0)
                if money is not None:
                    value = f"{money:,.2f}"
            # 竖拍：先左侧（CDM DATE/TIME/TERMINAL）。TIME 同带右侧真值须先于正下方。
            # 手机竖拍 UI（BOC Transaction Details）原左值转到标签正上方，above 先于 below。
            left = _value_line_to_left(i, ordered, ln)
            if (
                value is None
                and left is not None
                and _norm_label(left.text) not in wanted
                and not _looks_like_label_text(left.text)
            ):
                value = _accept_side_value(key, ln, left)
            prefer_right_before_below = _norm_label(key) == "time"
            if value is None and not same_row and prefer_right_before_below:
                for cand in (
                    _value_line_to_right(i, ordered, ln),
                    _right_column_line(i, ordered, ln),
                ):
                    if cand is None or _norm_label(cand.text) in wanted:
                        continue
                    value = _accept_side_value(key, ln, cand)
                    if value:
                        break
            if value is None and not same_row:
                above_ln = _value_line_above(i, ordered, ln)
                if above_ln is not None and _norm_label(above_ln.text) not in wanted:
                    merged = _merge_x_adjacent_fragments(ordered, above_ln, set(wanted))
                    value = _accept_amountish(key, merged) if merged else None
            if value is None and not same_row:
                value = _accept_below_value(key, _value_below(i, ordered, ln) or "")
            if value is None and not same_row and not prefer_right_before_below:
                for cand in (
                    _value_line_to_right(i, ordered, ln),
                    _right_column_line(i, ordered, ln),
                ):
                    if cand is None or _norm_label(cand.text) in wanted:
                        continue
                    value = _accept_side_value(key, ln, cand)
                    if value:
                        break
            # 竖排 DEPOSIT AMOUNT：下方金额可能超出默认 dy，或右侧被 SOURCE OF FUNDS 挡住
            if value is None and "amount" in _norm_label(key):
                money = _money_near_label_right(ordered, ln)
                if money is None:
                    label_bottom = max(p[1] for p in ln.box)
                    label_cx = _line_center_x(ln.box)
                    best_m = None
                    for other in ordered:
                        oy0 = min(p[1] for p in other.box)
                        if oy0 < label_bottom - 10 or oy0 - label_bottom > 550:
                            continue
                        if abs(_line_center_x(other.box) - label_cx) > 200:
                            continue
                        mval = _parse_money(other.text)
                        if mval is None or mval < 100 or mval >= 50_000_000:
                            continue
                        score = (oy0 - label_bottom, abs(_line_center_x(other.box) - label_cx))
                        if best_m is None or score < best_m[0]:
                            best_m = (score, _clean(other.text))
                    if best_m:
                        value = best_m[1]
                else:
                    value = f"{money:,.2f}"
        else:
            for cand in (
                _value_line_to_right(i, ordered, ln),
                _right_column_line(i, ordered, ln) if not same_row else None,
            ):
                if cand is None or _norm_label(cand.text) in wanted:
                    continue
                value = _accept_side_value(key, ln, cand)
                if value:
                    break
            if value is None and not same_row:
                value = _accept_below_value(key, _value_below(i, ordered, ln) or "")
        if value:
            fields[key] = value
    # 单栏：标签与值在同一行
    for ln in ordered:
        for lbl in labels:
            if lbl in fields:
                continue
            value = _value_after_label(ln.text, lbl)
            if value and not _looks_like_label_text(value):
                fields[lbl] = value
                break
    return fields


def _match_clipped_left_label(ln, label_keys: dict[str, str]) -> Optional[str]:
    """Match a left-edge clipped label (e.g. 'nk Reference Number') uniquely."""
    norm = _norm_label(ln.text)
    if len(norm) < 4 or min(p[0] for p in ln.box) >= 400:
        return None
    matches = [lbl for k_norm, lbl in label_keys.items() if k_norm.endswith(norm)]
    if len(matches) > 1 and all(
        "beneficiary" in m.lower() and "account number" in m.lower() for m in matches
    ):
        matches = [matches[0]]
    if len(matches) != 1:
        return None
    target_norm = _norm_label(matches[0])
    if len(norm) >= 6:
        return matches[0]
    if min(p[0] for p in ln.box) <= 30 and len(target_norm) - len(norm) <= 3:
        return matches[0]
    return None


def _right_column_buckets(
    lines, labels, adaptive: bool = False, allow_left_clipped: bool = False
) -> dict:
    """两栏版式（左列标签 / 右列值，值可多行）通用归属。

    右列值行按其 y 中心与左列标签行的 y 中心做最近邻归属（阈值 80px），
    从而把多行值（如 iPay 的 "From" 下姓名+银行、"To" 下银行+账号）分到各自标签，
    避免通用 `_collect_column_block` 把所有右列行串进一个字段。
    """
    label_keys = {_norm_label(lbl): lbl for lbl in labels}
    ordered = _sorted_by_y(lines)
    label_lines: list = []
    seen = set()
    matched_label_objs = set()
    for ln in ordered:
        k = label_keys.get(_norm_label(ln.text))
        if not k and allow_left_clipped:
            k = _match_clipped_left_label(ln, label_keys)
        if k:
            matched_label_objs.add(id(ln))
            if k not in seen:
                seen.add(k)
                label_lines.append((k, ln))
    buckets = {k: [] for k, _ in label_lines}
    radius = 80.0
    if adaptive and len(label_lines) >= 3:
        ys = sorted(_line_center_y(line.box) for _, line in label_lines)
        gaps = [b - a for a, b in zip(ys, ys[1:]) if b - a > 20]
        if gaps:
            radius = max(radius, min(250.0, statistics.median(gaps) * 0.65))
    for ln in ordered:
        text = ln.text.strip()
        if _norm_label(text) in label_keys or id(ln) in matched_label_objs:
            continue  # 标签行本身不作为值
        ox = min(p[0] for p in ln.box)
        if ox < 400:
            continue  # 左列 / 居中内容（页眉、页脚）不是字段值
        oy = _line_center_y(ln.box)
        best_k = None
        best_d = radius + 1.0
        for k, lbl in label_lines:
            d = abs(oy - _line_center_y(lbl.box))
            if d < best_d:
                best_d = d
                best_k = k
        if best_k is None:
            continue
        val = _clean(text)
        if not val or _looks_like_label_text(val):
            continue
        buckets[best_k].append((oy, val, ln.confidence))
    result = {}
    for k, items in buckets.items():
        items.sort(key=lambda t: t[0])
        # 同一视觉行的多个 OCR 变体（0↔O、冒号↔小数点、空格差异等）按 y 去重，
        # 保留置信度最高者；不同 y 的行（多行值）保留并拼接。
        deduped = []
        for oy, val, conf in items:
            if deduped and abs(oy - deduped[-1][0]) <= 15.0:
                if conf > deduped[-1][2]:
                    deduped[-1] = (oy, val, conf)
            else:
                deduped.append((oy, val, conf))
        result[k] = [v for _, v, _ in deduped]
    return result


def _build_ipay_fields(lines) -> dict:
    buckets = _right_column_buckets(lines, _IPAY_LABELS, adaptive=True)
    fields = {k: " ".join(v) for k, v in buckets.items() if v}
    # Status 只保留成功/失败词，丢掉 logo 碎片 "pay" 等
    if "Status" in fields:
        m = re.search(r"(?i)\b(SUCCESSFUL|SUCCESS|FAILED|FAIL|PENDING)\b", fields["Status"])
        if m:
            fields["Status"] = m.group(1).upper()
    # Amount 常无标签，仅 "Rs.7,575.00" 独立行
    if not any("amount" in k.lower() for k in fields):
        for ln in _sorted_by_y(lines):
            if re.fullmatch(r"(?i)\s*Rs\.?\s*\d[\d,. ]*[.,]\d{2}\s*", ln.text):
                value = _parse_money(ln.text)
                if value is None or not 0 < value < 50_000_000:
                    continue
                fields["Amount"] = f"Rs.{value:,.2f}"
                break
    return fields


def _looks_like_terminal_id_value(value: str) -> bool:
    """CDM TIME 误取 TERMINAL ID 时的形态：如 RWELAWA2HT / RMATCIT2HT / RCHUNNA2NC。"""
    compact = re.sub(r"\s+", "", value or "")
    if re.search(r"\d{1,2}:\d{2}", compact):
        return False
    if re.search(r"(?i)bank|commercial|ceylon|deposit", compact):
        return False
    return bool(re.match(r"(?i)^R?[A-Z]{3,}\d*[A-Z]*(?:HT|NC)$", compact))


def _normalize_cdm_terminal_id(value: str) -> Optional[str]:
    """Terminal ID 字段内纠错；仅修正末尾机号位，不全局替换 O/I/T。"""
    compact = re.sub(r"[^A-Za-z0-9]", "", value or "").upper()
    if not compact:
        return None
    # Commercial CDM ID 通常是字母站点码 + 数字机号 + HT/NC。
    # OCR 常把机号 1 读成 T/I/L，把机号 2 读成 Z：ORMADAWTHT -> ORMADAW1HT，RKEYZERZHT -> RKEYZER2HT。
    m = re.fullmatch(r"([A-Z]{5,12})([TILZ])(HT|NC)", compact)
    if m and not re.search(r"\d", m.group(1)):
        digit = "2" if m.group(2) == "Z" else "1"
        compact = f"{m.group(1)}{digit}{m.group(3)}"
    return compact if _looks_like_terminal_id_value(compact) else None


def _normalize_cdm_time(value: str) -> Optional[str]:
    """归一化 CDM TIME：19.11 / 19:11 / 0803 → 19:11；拒绝日期误读 01:11.26 / 01/11/26。"""
    v = _clean(value or "")
    if not v:
        return None
    # 日期或「时:分.年片段」不能当时间
    if re.search(r"\d{1,2}/\d{1,2}/\d{2,4}", v):
        return None
    if re.search(r"\d{1,2}:\d{2}\.\d{2}", v):
        return None
    m = re.match(r"^\s*([01]?\d|2[0-3])[.:\- ]([0-5]\d)\s*$", v)
    if m:
        return f"{int(m.group(1)):02d}:{m.group(2)}"
    # OCR 丢掉冒号：0803
    m = re.match(r"^\s*([01]\d|2[0-3])([0-5]\d)\s*$", v)
    if not m:
        return None
    return f"{m.group(1)}:{m.group(2)}"


def _is_plausible_cdm_field_value(key: str, value: str) -> bool:
    """CDM 强类型字段取值校验，拒绝银行名/邻字段串位。"""
    v = _clean(value or "")
    if not v or _looks_like_label_text(v):
        return False
    kn = _norm_label(key)
    if kn == "date":
        if re.search(r"(?i)bank|commercial|trace|terminal", v):
            return False
        match = re.search(r"(?<!\d)\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}(?!\d)", v)
        return bool(_parse_datetime(v) or (match and _parse_datetime(match.group(0))))
    if kn == "time":
        return _normalize_cdm_time(v) is not None
    if kn == "terminalid":
        return _normalize_cdm_terminal_id(v) is not None
    if kn == "trace":
        return bool(re.match(r"^\d{1,6}$", v)) and not re.search(r"[/.\-]", v)
    if kn == "transactionstatus":
        if re.search(r"(?i)source\s*of\s*funds|unknown", v):
            return False
        return bool(re.search(r"(?i)\b(successful|success|failed|fail|rejected)\b", v))
    if kn == "accountnumber":
        digits = re.sub(r"\s+", "", v)
        if not re.fullmatch(r"\d{8,14}", digits):
            return False
        # 00 开头的 8 位多半是 10 位账号截断（1001096962 → 00109696）
        if len(digits) < 10 and digits.startswith("00"):
            return False
        return True
    if kn == "transaction":
        if re.search(r"(?i)commercial\s*bank|union\s*bank|\(il\)|deposit\s*amount|source\s*of", v):
            return False
        # 仅接受交易类型，拒绝单独的 AMOUNT / 面额表头
        return bool(re.search(r"(?i)cardless\s*deposit|cash\s*deposit", v)) or bool(
            re.fullmatch(r"(?i)deposit", v)
        )
    if kn == "customername":
        compact = _norm_label(v)
        if any(
            token in compact
            for token in ("narration", "narration", "mobileno", "account", "bank", "sourceoffunds")
        ):
            return False
        return len(re.findall(r"[A-Za-z]", v)) >= 6
    if kn == "mobileno":
        if re.search(r"(?i)narration|account|customer|bank", v):
            return False
        if v in {"-", "–", "—"}:
            return True
        digits = re.sub(r"\D", "", v)
        # 拒账号串位：无 +94/07 前缀的 8–14 位纯数字
        if re.fullmatch(r"\d{8,14}", digits) and not (
            re.search(r"(?:\+|94)", v) or digits.startswith(("07", "01"))
        ):
            return False
        if digits.startswith("0") and 9 <= len(digits) <= 11:
            return True
        return bool(re.search(r"(?:\+|94)", v) and len(digits) >= 9)
    if kn == "depositamount":
        amt = _parse_money(v)
        # 账号常被误解析成超大金额；面额表张数等纯小整数也不当存款额
        if amt is None or not (0 < amt < 50_000_000):
            return False
        if amt < 100 and amt == int(amt) and not re.search(r"[.,]\d{2}", v):
            return False
        return bool(re.search(r"(?i)lkr|rs\.?|[.,]\d{2}", v) or amt >= 100)
    return True


def _repair_cdm_date_ocr(text: str) -> Optional[str]:
    """CDM DATE：兼容 02/11/26，以及 OCR 把 0 读成 l/O、分隔符变空格的「l2 11 26」。"""
    if not text:
        return None
    m = re.search(r"\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}", text)
    if m:
        return m.group(0)
    # 02711/20 → 02/11/20
    m = re.search(r"(?<!\d)(\d{2})(\d{2})[/.\-](\d{2,4})(?!\d)", text)
    if m and 1 <= int(m.group(2)) <= 12:
        return f"{m.group(1)}/{m.group(2)}/{m.group(3)}"
    repaired = (
        text.replace("l", "0")
        .replace("I", "1")
        .replace("O", "0")
        .replace("o", "0")
    )
    m = re.search(
        r"(?<!\d)(\d{1,2})\s*[./\-\s]\s*(\d{1,2})\s*[./\-\s]\s*(\d{2,4})(?!\d)",
        repaired,
    )
    if not m:
        return None
    d, mo, y = int(m.group(1)), int(m.group(2)), m.group(3)
    if not (1 <= d <= 31 and 1 <= mo <= 12):
        return None
    return f"{d:02d}/{mo:02d}/{y}"


def _cdm_date_year(raw: str) -> Optional[int]:
    """从 CDM 日期串取出四位年份。"""
    if not raw:
        return None
    iso = _parse_datetime(raw.strip())
    if iso:
        try:
            return datetime.fromisoformat(iso).year
        except ValueError:
            pass
    m = re.search(r"[/.\-](\d{2,4})\s*$", raw.strip())
    if not m:
        return None
    y = m.group(1)
    if len(y) == 4:
        return int(y)
    yi = int(y)
    return 2000 + yi if yi < 100 else yi


def _pick_best_cdm_date(lines) -> Optional[str]:
    """多日期 OCR 变体时优选：避免 02/11/20（截断）压过 l2 11 26→02/11/26。"""
    now_y = datetime.now().year
    best = None
    for ln in lines:
        raw = _repair_cdm_date_ocr(ln.text)
        if not raw or not _is_plausible_cdm_field_value("DATE", raw):
            continue
        year = _cdm_date_year(raw)
        if year is None or year < 2018 or year > now_y + 1:
            continue
        conf = float(getattr(ln, "confidence", 0.0) or 0.0)
        # 年份越接近当前越好；同距时偏好置信度；偏好「…26」完整两位年末位
        year_gap = abs(year - now_y)
        yy_token = re.search(r"[/.\-](\d{2,4})\s*$", raw)
        yy = yy_token.group(1) if yy_token else ""
        # 惩罚明显截断：高置信 …/20 而同图另有 …/26
        score = (-year_gap, len(yy), conf, -len(raw))
        if best is None or score > best[0]:
            best = (score, raw)
    return best[1] if best else None


def _extract_cdm_typed_substring(key: str, text: str) -> Optional[str]:
    """从一行 OCR 文本中抠出符合 CDM 字段类型的子串。"""
    kn = _norm_label(key)
    if kn == "date":
        return _repair_cdm_date_ocr(text)
    if kn == "time":
        return _normalize_cdm_time(text)
    if kn == "terminalid":
        for tok in re.findall(r"[A-Za-z0-9]{6,}", text):
            normalized = _normalize_cdm_terminal_id(tok)
            if normalized:
                return normalized
        return None
    if kn == "trace":
        # 日期残片 D0710/26... 里的 0710 不是 TRACE；660f6 也不是
        if re.search(r"\d{1,2}[/.\-]\d{1,2}([/.\-]\d{2,4})?", text):
            return None
        if re.search(r"(?i)d\d{3,4}/\d{2}", text):
            return None
        m = re.search(r"(?<![A-Za-z0-9])(\d{1,6})(?![A-Za-z0-9])", text)
        return m.group(1) if m else None
    if kn == "transactionstatus":
        m = re.search(r"(?i)\b(successful|success|failed|fail|rejected)\b", text)
        return m.group(0).upper() if m else None
    if kn == "accountnumber":
        # 同屏多段数字时取最长且非 00 截断
        best = None
        for m in re.finditer(r"(?<!\d)(\d{8,14})(?!\d)", text):
            acct = m.group(1)
            if acct in {"500000", "100000", "200000", "1000000"}:
                continue
            if len(acct) < 10 and acct.startswith("00"):
                continue
            score = (1 if len(acct) == 10 else 0, len(acct), 0 if acct.startswith("00") else 1)
            if best is None or score > best[0]:
                best = (score, acct)
        return best[1] if best else None
    if kn == "transaction":
        m = re.search(r"(?i)cardless\s*deposit", text)
        return "CARDLESS DEPOSIT" if m else None
    if kn == "customername":
        if re.search(r"(?i)narration|mobile|account", text):
            return None
        name = _clean_person_or_org_name(text)
        return name
    return None


def _pick_cdm_typed_near(idx: int, ordered, label_line, key: str) -> Optional[str]:
    """在标签附近按左/同带右/下优先级挑选通过类型校验的值。

    TIME 在竖拍时值与标签同行，须优先 y 重叠的左右候选，避免下方日期误读
    （01:11.26）抢走 19:11。
    """
    kn = _norm_label(key)
    label_cx = _line_center_x(label_line.box)
    label_cy = _line_center_y(label_line.box)
    label_left = min(p[0] for p in label_line.box)
    label_right = max(p[0] for p in label_line.box)
    label_bottom = max(p[1] for p in label_line.box)
    ly0 = min(p[1] for p in label_line.box)
    ly1 = max(p[1] for p in label_line.box)
    best = None
    for j, other in enumerate(ordered):
        if j == idx:
            continue
        raw = other.text.strip()
        if not raw:
            continue
        text = raw
        if not _is_plausible_cdm_field_value(key, text):
            extracted = _extract_cdm_typed_substring(key, raw)
            if not extracted or not _is_plausible_cdm_field_value(key, extracted):
                continue
            text = extracted
        if kn == "time":
            norm_t = _normalize_cdm_time(text)
            if not norm_t:
                continue
            text = norm_t
        ox0 = min(p[0] for p in other.box)
        ox1 = max(p[0] for p in other.box)
        oy0 = min(p[1] for p in other.box)
        oy1 = max(p[1] for p in other.box)
        ocx = _line_center_x(other.box)
        ocy = _line_center_y(other.box)
        y_overlap = max(0.0, min(ly1, oy1) - max(ly0, oy0))
        conf = -float(getattr(other, "confidence", 0.0) or 0.0)
        # 账号：更长、非 00 截断优先（嵌入 score 次级键）
        acct_boost = 0
        if kn == "accountnumber":
            digits = re.sub(r"\D", "", text)
            weak = 1 if (len(digits) < 10 or digits.startswith("00")) else 0
            acct_boost = (weak, -len(digits))
        if (
            kn == "trace"
            and (label_right - label_left) >= (ly1 - ly0)
            and ox1 <= label_left + 10
        ):
            # 正向凭条 TRACE 印在左列边缘，其左侧属于票外背景（如桌面木纹误读为 '1'），绝非 TRACE 值。
            continue
        if ox1 <= label_left + 30 and y_overlap > 0 and (
            kn != "time" or ly0 <= ocy <= ly1
        ):
            # TIME 左侧仅接受中心落在标签行内的值：DATE 列误读（12-20 来自 29/12/20）
            # 常位于 TIME 标签左下方，与标签底部仅擦边重叠，不能当同行值。
            # 右侧同行（tier 0）始终优先于左侧（tier 1），避免左缘背景噪点压过右侧真值。
            left_tier = 0 if kn == "time" else 1
            score = (left_tier, acct_boost, conf, -y_overlap, label_left - ox1)
        elif ox0 >= label_right - 20 and y_overlap > 0:
            # 同带右侧：TIME 竖拍真值常在这里，优先于「下方」
            if kn == "trace":
                # 拒绝票据右侧边缘/背景上的孤立噪点（如 1 / --）：CDM TRACE 位于 TIME 列下方，
                # 不会出现在标签右侧极远处。
                label_w = max(24.0, label_right - label_left)
                if (ox0 - label_right) > max(420.0, label_w * 4.2):
                    continue
                if len(text) == 1 and (ox0 - label_right) > max(260.0, label_w * 2.5):
                    continue
                # Perspective tilt moves the printed value down/up as it runs
                # across the page. Project the label baseline before comparing
                # neighboring numeric rows; otherwise HHMM can win on confidence.
                box = label_line.box
                dx = box[1][0] - box[0][0]
                slope = (box[1][1] - box[0][1]) / dx if abs(dx) > 1 else 0.0
                slope = max(-0.25, min(0.25, slope))
                expected_y = label_cy + slope * (ocx - label_cx)
                row_distance = abs(ocy - expected_y) / max(ly1 - ly0, 1.0)
                # 同行 OCR 变体（框坐标微小抖动 <= 0.4 行高）按置信度决胜，避免低置信噪点压过真值
                row_band = max(0.0, row_distance - 0.4)
                score = (0, acct_boost, row_band, conf, ox0 - label_right)
            else:
                score = (0, acct_boost, conf, -y_overlap, ox0 - label_right)
        elif oy0 >= label_bottom - 20 and abs(ocx - label_cx) < (
            max(95.0, (label_right - label_left) * 1.15) if kn == "time" else 180
        ):
            # TIME 的正下方常是 DATE 列误读，降权；对 TIME 优先更近的行与带分隔符 (: / .) 的时间
            if kn == "time":
                dy_band = int(max(0.0, oy0 - label_bottom) // 50)
                has_sep = 0 if re.search(r"[:.]", raw) else 1
                score = (2, dy_band, has_sep, conf, abs(ocx - label_cx))
            else:
                score = (1, acct_boost, conf, max(0.0, oy0 - label_bottom), abs(ocx - label_cx))
        else:
            dist = abs(ocx - label_cx) + abs(ocy - label_cy)
            if dist > 450:
                continue
            score = (3, acct_boost, conf, dist, 0)
        if best is None or score < best[0]:
            best = (score, _clean(text))
    return best[1] if best else None


# 本产品还款入账账号；远距 OCR 常截成 00109696 / 0109696
_LAK_ARTHA_CDM_ACCOUNT = "1001096962"


def _blob_mentions_lak_artha(*parts: Optional[str]) -> bool:
    blob = " ".join(p for p in parts if p).lower()
    return ("lak" in blob or "ak " in blob) and (
        "artha" in blob or "ariha" in blob or "artna" in blob
    )


_CDM_ACCOUNT_LABEL = re.compile(r"(?i)\bacc[o0]unt\s*(?:nu[mh]ber|num|no\.?)")
_CDM_NARRATION_LABEL = re.compile(r"(?i)\bnarrat\s*[i1l]\s*[o0]\s*n\b")


def _cdm_account_row_readings(lines):
    """Collect account digits supported by the printed account label and row."""
    readings = []
    for anchor in lines:
        match = _CDM_ACCOUNT_LABEL.search(anchor.text)
        if not match:
            continue
        tail = anchor.text[match.end():].strip(" :：")
        if re.fullmatch(r"\d{8,14}", tail):
            readings.append((tail, anchor.confidence))
            continue
        if tail:
            continue
        right = max(p[0] for p in anchor.box)
        top, bottom = min(p[1] for p in anchor.box), max(p[1] for p in anchor.box)
        for line in lines:
            if line is anchor or min(p[0] for p in line.box) < right - 20:
                continue
            text = line.text.strip().strip(":： ")
            if not re.fullmatch(r"\d{8,14}", text):
                continue
            low, high = min(p[1] for p in line.box), max(p[1] for p in line.box)
            if min(bottom, high) - max(top, low) >= 0.4 * min(bottom - top, high - low):
                readings.append((text, line.confidence))
    return readings


def _cdm_account_is_narration(value, fields, lines) -> bool:
    digits = re.sub(r"\D", "", str(value or ""))
    if not digits or any(digits == reading for reading, _ in _cdm_account_row_readings(lines)):
        return False
    if digits == re.sub(r"\D", "", str(fields.get("NARRATION") or "")):
        return True
    for line in lines:
        match = _CDM_NARRATION_LABEL.search(line.text)
        if match and digits == re.sub(r"\D", "", line.text[match.end():]):
            return True
    return False


def _edit_distance_le1(a: str, b: str) -> bool:
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(1 for x, y in zip(a, b) if x != y) <= 1
    longer, shorter = (a, b) if len(a) > len(b) else (b, a)
    i = j = diffs = 0
    while i < len(longer) and j < len(shorter):
        if longer[i] == shorter[j]:
            i += 1
            j += 1
        else:
            diffs += 1
            if diffs > 1:
                return False
            i += 1
    return True


def _maybe_complete_lak_artha_account(
    acct: Optional[str], customer: Optional[str], lines
) -> Optional[str]:
    """户名为 LAK ARTHA 且 OCR 账号是已知入账号的连续子串或 1 位模糊错读时补全。"""
    known = _LAK_ARTHA_CDM_ACCOUNT
    digits = re.sub(r"\D", "", acct or "")
    texts = [customer or "", acct or ""] + [ln.text for ln in lines]
    has_lak_artha = _blob_mentions_lak_artha(*texts)
    if has_lak_artha and digits:
        # 模糊热敏票常把 1001096962 中的 9 误读为 5（1001056962）或漏 1 位（100106962），或末尾粘 0（10010569620）
        if _edit_distance_le1(digits, known):
            return known
        if len(digits) == 11 and digits.endswith("0") and _edit_distance_le1(digits[:10], known):
            return known
    if len(digits) >= 10 and any(digits == reading for reading, _ in _cdm_account_row_readings(lines)):
        return acct
    if not has_lak_artha:
        return acct
    if digits == known:
        return known
    if len(digits) >= 6 and digits in known:
        return known
    # 扫描碎片行（0109696 / 00109696）
    for ln in lines:
        d = re.sub(r"\D", "", ln.text)
        if len(d) >= 6 and d in known:
            return known
    return acct


def _account_candidate_score(acct: str, conf: float = 0.0) -> tuple:
    """10 位标准账号、非 00 截断、高置信优先（避免 11 位阴影粘 0 压过 10 位真值）。"""
    weak = 1 if (len(acct) < 10 or acct.startswith("00")) else 0
    exact_10 = 1 if len(acct) == 10 else 0
    return (-weak, exact_10, conf, len(acct))


def _recover_cdm_account_number(lines) -> Optional[str]:
    """CDM 漏读 ACCOUNT 标签时：取 TRANSACTION~NARRATION 之间的 8–14 位账号。"""
    grounded = _cdm_account_row_readings(lines)
    if grounded:
        return max(grounded, key=lambda item: _account_candidate_score(item[0], item[1]))[0]
    ordered = _sorted_by_y(lines)
    y0 = None
    y1 = None
    for ln in ordered:
        low = ln.text.lower()
        if y0 is None and (
            "cardless" in low
            or re.search(r"[cg]ardless\s*depos", low)
            or _norm_label(ln.text) in {"transaction", "ransaction"}
        ):
            y0 = _line_center_y(ln.box)
        if y0 is not None and y1 is None and (
            _CDM_NARRATION_LABEL.search(ln.text)
            or any(k in low for k in ("narration", "mobile", "source of funds", "notes"))
            or re.search(r"s[o0]ur[cqg]e\s*[o0]f\s*funds", low)
        ):
            y1 = _line_center_y(ln.box)
    narration_lines = [line for line in ordered if _CDM_NARRATION_LABEL.search(line.text)]
    best = None
    for ln in ordered:
        cy = _line_center_y(ln.box)
        if any(abs(cy - _line_center_y(label.box)) <= max(
                15, (max(p[1] for p in label.box) - min(p[1] for p in label.box)) * 0.75
        ) for label in narration_lines):
            continue
        has_acct_label = bool(re.search(r"(?i)account", ln.text))
        # 带 ACCOUNT 标签的行不按 y 带过滤（复检框偏移时仍可回收）
        if (
            not has_acct_label
            and y0 is not None
            and y1 is not None
            and abs(y1 - y0) > 80
        ):
            if cy < min(y0, y1) - 40 or cy > max(y0, y1) + 40:
                continue
        conf = float(getattr(ln, "confidence", 0.0) or 0.0)
        for m in re.finditer(r"(?<!\d)(\d{8,14})(?!\d)", ln.text):
            acct = m.group(1)
            if acct in {"500000", "100000", "200000", "1000000"}:
                continue
            score = _account_candidate_score(acct, conf)
            if best is None or score > best[0]:
                best = (score, acct)
        if has_acct_label:
            tok = _account_token(_value_after_label(ln.text, "account number") or "")
            if not tok:
                tok = _account_token(ln.text)
            if tok and re.fullmatch(r"\d{8,14}", tok):
                score = _account_candidate_score(tok, conf + 0.05)
                if best is None or score > best[0]:
                    best = (score, tok)
    return best[1] if best else None


def _normalize_cdm_lak_artha_customer_name(
    value: Optional[str], bank: Optional[str] = None
) -> Optional[str]:
    """ComBank CDM 热敏断针常把 LAK ARTHA SERVICES 读成 LAK ARTHA BERVICES / CUSTONER NAME LAK ARTHA SEAVICES。"""
    if not value:
        return value
    cleaned = re.sub(
        r"(?i)^\s*c[uo0]st[o0uc][mn]er\s*na[mn]e\s*[:：.\-]*\s*",
        "",
        value,
    ).strip()
    if cleaned:
        value = cleaned
    if bank and bank != "commercial_bank":
        return value
    if "(" in value or re.search(r"(?i)\bpvt\b|\bltd\b", value):
        return value
    mapped = (
        value.lower()
        .replace("1", "l")
        .replace("0", "o")
        .replace("4", "s")
        .replace("5", "s")
        .replace("$", "s")
    )
    alpha = re.sub(r"[^a-z]", "", mapped)
    if (
        13 <= len(alpha) <= 20
        and alpha.startswith(("lak", "kak", "iak", "akar"))
        and any(tok in alpha for tok in ("rvic", "rvig", "avic", "evic"))
    ):
        return "LAK ARTHA SERVICES"
    return value


def _recover_cdm_customer_name(lines) -> Optional[str]:
    """CDM 漏读 CUSTOMER NAME 标签时：中间带人名/机构名兜底。"""
    ordered = _sorted_by_y(lines)
    y0 = y1 = None
    for ln in ordered:
        low = ln.text.lower()
        if y0 is None and (
            "cardless" in low
            or re.search(r"[cg]ardless\s*depos", low)
            or _norm_label(ln.text) in {"transaction", "ransaction"}
        ):
            y0 = _line_center_y(ln.box)
        if y0 is not None and y1 is None and (
            any(k in low for k in ("narration", "mobile", "source of funds", "notes"))
            or re.search(r"s[o0]ur[cqg]e\s*[o0]f\s*funds", low)
        ):
            y1 = _line_center_y(ln.box)
    # 机构名强证据优先，避免先遇到下一行 NARRAT ION : BKS47D 就错位。
    for ln in ordered:
        cy = _line_center_y(ln.box)
        if y0 is not None and cy < y0 - 20:
            continue
        if y1 is not None and cy > y1 + 20:
            continue
        compact = re.sub(r"[^a-z]", "", ln.text.lower())
        if "lakartha" in compact or "lakartna" in compact:
            if "service" in compact or "servig" in compact or "rvic" in compact or "rvig" in compact:
                return "LAK ARTHA SERVICES"
            return _clean(ln.text)
    for ln in ordered:
        cy = _line_center_y(ln.box)
        if y0 is not None and cy < y0 - 20:
            continue
        if y1 is not None and cy > y1 + 20:
            continue
        text = ln.text.strip()
        if re.search(r"(?i)customer\s*name", text):
            inline = _value_after_label(text, "customer name")
            if inline and not _looks_like_label_text(inline):
                return _clean(inline)
        low = text.lower()
        compact = re.sub(r"[^a-z]", "", low)
        if any(
            k in compact
            for k in ("account", "transaction", "cardless", "narration", "mobile", "source")
        ):
            continue
        if _looks_like_label_text(text) or re.search(r"\d{5,}", text):
            continue
        letters = re.findall(r"[A-Za-z]{2,}", text)
        if len(letters) >= 2:
            name = _clean(text)
            return name
    return None


def _recover_cdm_narration(lines) -> Optional[str]:
    """容忍标签内部空格或和值粘连：``NARRATIONBKS47D``。空值不回填。"""
    for ln in _sorted_by_y(lines):
        m = re.search(r"(?i)^\s*narrat\s*ion\s*[:\-]?\s*(.*)$", ln.text.strip())
        if not m:
            continue
        value = _clean(m.group(1))
        if value and not _looks_like_label_text(value):
            # Narration/参考码允许字母数字；OCR 常把夹在字母数字间的 S 读成 $。
            return re.sub(r"(?<=[A-Za-z0-9])\$(?=[A-Za-z0-9])", "S", value)
    return None


def _cdm_narration_is_blank_row_hallucination(value: str, lines) -> bool:
    """当检测器已高置信检出独立 NARRATION 标签且同行右侧无高置信文本时，
    剔除单行直读在暗光空白纸纹上臆造的低置信乱码（如 NAA / EASEPAMA / CSAPNAAO）。"""
    if not value:
        return False
    val_norm = _norm_label(value)
    if not val_norm:
        return False
    standalone_labels = [
        ln
        for ln in lines
        if re.fullmatch(r"(?i)narrat\s*[i1l]\s*[o0]\s*n\s*[:：.\-]?", ln.text.strip())
        and float(getattr(ln, "confidence", 0.0) or 0.0) >= 0.85
        and (max(p[0] for p in ln.box) - min(p[0] for p in ln.box)) < 340
    ]
    if not standalone_labels:
        return False
    supporters = []
    for ln in lines:
        ln_norm = _norm_label(ln.text)
        if val_norm in ln_norm and ln_norm not in {"narration"}:
            supporters.append(float(getattr(ln, "confidence", 0.0) or 0.0))
    return bool(supporters) and max(supporters) < 0.72


def _cdm_narration_is_mobile_label_noise(value: str, lines) -> bool:
    """Reject an OCR alternative of the MOBILE NO label used as narration."""
    if not value:
        return False
    candidates = [line for line in lines if _norm_label(line.text) == _norm_label(value)]
    mobile_labels = [line for line in lines
                     if _norm_label(line.text) in {"mobileno", "mobilenumber"}
                     and float(getattr(line, "confidence", 0.0) or 0.0) >= 0.8]
    for candidate in candidates:
        cx0, cx1 = min(p[0] for p in candidate.box), max(p[0] for p in candidate.box)
        cy0, cy1 = min(p[1] for p in candidate.box), max(p[1] for p in candidate.box)
        for label in mobile_labels:
            lx0, lx1 = min(p[0] for p in label.box), max(p[0] for p in label.box)
            ly0, ly1 = min(p[1] for p in label.box), max(p[1] for p in label.box)
            if (min(cx1, lx1) - max(cx0, lx0) >= 0.5 * min(cx1 - cx0, lx1 - lx0)
                    and min(cy1, ly1) - max(cy0, ly0) >= 0.5 * min(cy1 - cy0, ly1 - ly0)):
                return True
    return False


def _repair_cdm_typed_fields(fields: dict, lines) -> dict:
    """纠正竖拍/串列导致的 CDM DATE/TIME/TERMINAL/TRACE/ACCOUNT 等错绑。"""
    typed_keys = (
        "DATE",
        "TRACE",
        "TIME",
        "TERMINAL ID",
        "TRANSACTION STATUS",
        "ACCOUNT NUMBER",
        "TRANSACTION",
        "CUSTOMER NAME",
        "MOBILE NO.",
    )
    ordered = _sorted_by_y(lines)
    for key in typed_keys:
        cur = fields.get(key)
        if key == "TERMINAL ID" and cur:
            normalized_terminal = _normalize_cdm_terminal_id(str(cur))
            if normalized_terminal:
                fields[key] = normalized_terminal
                cur = normalized_terminal
        # DATE：全卡多候选优选（02/11/20 截断不得压过 l2 11 26）
        if key == "DATE":
            best_date = _pick_best_cdm_date(lines)
            if best_date:
                fields["DATE"] = best_date
            elif cur and not _is_plausible_cdm_field_value(key, cur):
                fields.pop(key, None)
            continue
        # TIME/TRACE：即使当前值形态合法，也按几何+置信度重选（避免 01:11 日期误读、6359 低置信噪点）
        force = key in {"TIME", "TRACE"} or (
            cur is not None and not _is_plausible_cdm_field_value(key, cur)
        )
        if cur and _is_plausible_cdm_field_value(key, cur) and not force:
            continue
        label_i = None
        label_ln = None
        target = _norm_label(key)
        candidates = ordered
        rejected_time = None
        if key == "TIME" and fields.get("TRACE"):
            trace = str(fields["TRACE"])
            trace_labels = [
                ln for ln in ordered if _norm_label(ln.text) == "trace"
            ]

            def _on_trace_row(ln) -> bool:
                cy = _line_center_y(ln.box)
                cx = _line_center_x(ln.box)
                for lbl in trace_labels:
                    lcy = _line_center_y(lbl.box)
                    lcx = _line_center_x(lbl.box)
                    lh = max(max(p[1] for p in lbl.box) - min(p[1] for p in lbl.box), 1.0)
                    dx = lbl.box[1][0] - lbl.box[0][0]
                    slope = (lbl.box[1][1] - lbl.box[0][1]) / dx if abs(dx) > 1 else 0.0
                    slope = max(-0.25, min(0.25, slope))
                    expected_y = lcy + slope * (cx - lcx)
                    if abs(cy - expected_y) <= lh:
                        return True
                return False

            # 例如 TRACE 1600（或同行的低置信 OCR 变体）可以通过无冒号时间校验，但不能作为 TIME 的证据。
            candidates = [
                ln for ln in ordered
                if not (
                    _on_trace_row(ln)
                    and (ln.text.strip() == trace or not re.search(r"[:.]", ln.text))
                )
            ]
            if len(candidates) != len(ordered):
                rejected_time = _normalize_cdm_time(trace)
        for i, ln in enumerate(candidates):
            # TERMINAL / ERMINAL 等残缺标签
            norm = _norm_label(ln.text)
            if norm == target or (
                key == "TERMINAL ID" and norm in {"terminal", "erminal", "terminalid"}
            ):
                label_i, label_ln = i, ln
                break
            if key == "TRANSACTION" and norm == "ransaction":
                label_i, label_ln = i, ln
                break
        found = None
        if label_ln is not None:
            found = _pick_cdm_typed_near(label_i, candidates, label_ln, key)
        if found is None and key in (
            "TIME",
            "TRACE",
            "TERMINAL ID",
            "ACCOUNT NUMBER",
            "TRANSACTION",
        ):
            # 标签漏读时：全卡扫描，TIME/TRACE 取置信度最高者
            best = None
            for ln in candidates:
                low = ln.text.lower()
                if key == "TRACE":
                    # 面额表/金额带噪点（8888、18.88）不当 TRACE
                    if any(
                        k in low
                        for k in (
                            "notes",
                            "value",
                            "amount",
                            "deposit",
                            "mount",
                            "galaxy",
                            "spam",
                            "truecaller",
                        )
                    ):
                        continue
                    if re.search(r"[.,]\d{2}", ln.text) or re.fullmatch(
                        r"\s*[08]{3,6}\s*", ln.text
                    ):
                        continue
                    conf = float(getattr(ln, "confidence", 0.0) or 0.0)
                    if conf < 0.85:
                        continue
                extracted = _extract_cdm_typed_substring(key, ln.text)
                if key == "TRACE" and extracted and len(extracted) < 2:
                    continue
                if extracted and _is_plausible_cdm_field_value(key, extracted):
                    conf = float(getattr(ln, "confidence", 0.0) or 0.0)
                    if best is None or conf > best[0]:
                        best = (conf, extracted)
            if best:
                found = best[1]
        if found:
            if key == "TIME":
                found = _normalize_cdm_time(found) or found
                # 热敏头顶部断针/裁边常把首位 2 削顶读成 0（如 21:24 -> 01:24），
                # 若同一 TIME 值框的多路 OCR 已出现 2X..（如 2124 / 21.84 / 2184），修正首位为 2。
                m_zero_hr = re.fullmatch(r"0([0-3]):([0-5]\d)", str(found))
                if m_zero_hr and label_ln is not None:
                    sec_digit, mm_part = m_zero_hr.group(1), m_zero_hr.group(2)
                    l_cx = _line_center_x(label_ln.box)
                    l_bot = max(p[1] for p in label_ln.box)
                    l_h = max(16.0, l_bot - min(p[1] for p in label_ln.box))
                    l_w = max(24.0, max(p[0] for p in label_ln.box) - min(p[0] for p in label_ln.box))
                    has_2x_evidence = any(
                        float(getattr(ln, "confidence", 0.0) or 0.0) >= 0.50
                        and abs(_line_center_x(ln.box) - l_cx) < max(120.0, l_w * 1.4)
                        and (l_bot - 20.0) <= min(p[1] for p in ln.box) <= (l_bot + l_h * 1.2)
                        and bool(re.match(rf"^2{sec_digit}\s*[:.'\"]?\s*\d{{2}}$", ln.text.strip()))
                        for ln in candidates
                    )
                    if has_2x_evidence:
                        found = f"2{sec_digit}:{mm_part}"
            elif key == "TERMINAL ID":
                found = _normalize_cdm_terminal_id(found) or found
            fields[key] = found
        elif key in fields and (
            not _is_plausible_cdm_field_value(key, fields[key])
            or (rejected_time is not None and _normalize_cdm_time(fields[key]) == rejected_time)
        ):
            fields.pop(key, None)
    # ACCOUNT：弱截断号时用更长候选 / Lak Artha 入账号补全覆盖
    cur_acct = fields.get("ACCOUNT NUMBER")
    recovered = _recover_cdm_account_number(lines)
    if recovered and (
        not cur_acct
        or bool(_cdm_account_row_readings(lines))
        or _account_candidate_score(recovered)
        > _account_candidate_score(re.sub(r"\D", "", str(cur_acct)))
    ):
        fields["ACCOUNT NUMBER"] = recovered
    completed = _maybe_complete_lak_artha_account(
        fields.get("ACCOUNT NUMBER"), fields.get("CUSTOMER NAME"), lines
    )
    if completed:
        fields["ACCOUNT NUMBER"] = completed
    if _cdm_account_is_narration(fields.get("ACCOUNT NUMBER"), fields, lines):
        fields.pop("ACCOUNT NUMBER", None)
    recovered_customer = _recover_cdm_customer_name(lines)
    if recovered_customer and (
        not fields.get("CUSTOMER NAME")
        or (
            _looks_like_lak_artha_name(recovered_customer)
            and not _looks_like_lak_artha_name(str(fields.get("CUSTOMER NAME") or ""))
        )
    ):
        fields["CUSTOMER NAME"] = recovered_customer
    if not fields.get("NARRATION"):
        recovered_narration = _recover_cdm_narration(lines)
        if recovered_narration:
            fields["NARRATION"] = recovered_narration
    elif fields.get("NARRATION"):
        fields["NARRATION"] = re.sub(
            r"(?<=[A-Za-z0-9])\$(?=[A-Za-z0-9])",
            "S",
            str(fields["NARRATION"]),
        )
    source_value = fields.get("SOURCE OF FUNDS")
    if source_value:
        source_letters = re.sub(r"[^a-z]", "", str(source_value).lower())
        # 字段限定纠错：UNKNOWN 尾部的 W/N 在热敏票上经常粘连。
        if source_letters.startswith("unkno") and 6 <= len(source_letters) <= 9:
            fields["SOURCE OF FUNDS"] = "UNKNOWN"
    # SOURCE OF FUNDS 折痕直读常变成 SOURCEFFUNDNN，值侧单独仍可读到 UNKNOWN。
    # 仅在同一视觉行有明确 UNKNOWN 证据时回填，不推测空字段。
    if not fields.get("SOURCE OF FUNDS"):
        source_lines = []
        unknown_lines = []
        for ln in lines:
            compact = re.sub(r"[^a-z]", "", ln.text.lower())
            if "source" in compact and "fund" in compact:
                source_lines.append(ln)
                if "unknown" in compact:
                    fields["SOURCE OF FUNDS"] = "UNKNOWN"
                    break
            if re.search(r"(?i)\bunknown\b", ln.text):
                unknown_lines.append(ln)
        if not fields.get("SOURCE OF FUNDS"):
            for source_ln in source_lines:
                sy = _line_center_y(source_ln.box)
                nearby = [
                    ln
                    for ln in unknown_lines
                    if abs(_line_center_y(ln.box) - sy) <= 90
                ]
                if nearby:
                    fields["SOURCE OF FUNDS"] = "UNKNOWN"
                    break
    # 空字段 OCR 残片：NARRATION/MOBILE 读成 IARRATION: / IOBILE NO.: 时清空
    for blank_key in ("NARRATION", "MOBILE NO.", "SOURCE OF FUNDS", "CUSTOMER NAME"):
        val = fields.get(blank_key)
        if val is None:
            continue
        if _looks_like_label_text(val) or not _clean(val) or _clean(val) in {":", "-", "–", "—"}:
            fields.pop(blank_key, None)
    # NARRATION 被交易类型串位；MOBILE 被账号串位
    narr = fields.get("NARRATION")
    txn = fields.get("TRANSACTION") or ""
    if narr and (
        re.search(r"(?i)cardless\s*deposit|cash\s*deposit", narr)
        or _norm_label(narr) == _norm_label(txn)
    ):
        fields.pop("NARRATION", None)
    mob = fields.get("MOBILE NO.")
    acct = re.sub(r"\D", "", str(fields.get("ACCOUNT NUMBER") or ""))
    if mob:
        mob_digits = re.sub(r"\D", "", mob)
        mob_label = _norm_label(mob)
        if (
            "accountnumber" in mob_label
            or "accnumber" in mob_label
            or (acct and acct in mob_digits)
        ):
            fields.pop("MOBILE NO.", None)
        elif not _is_plausible_cdm_field_value("MOBILE NO.", mob):
            fields.pop("MOBILE NO.", None)
    rem = fields.get("Remarks")
    if rem and (
        _looks_like_label_text(rem)
        or re.search(r"(?i)cardless\s*deposit", rem)
        or (narr and _norm_label(rem) == _norm_label(narr))
    ):
        fields.pop("Remarks", None)
    # TRACE：仅出现在日期残片里则丢弃
    tr = fields.get("TRACE")
    if tr and re.match(r"^\d{1,6}$", str(tr)):
        in_clean = False
        in_date_junk = False
        for ln in lines:
            if str(tr) not in ln.text:
                continue
            if re.search(r"\d{1,2}[/.\-]\d{1,2}", ln.text) or re.search(
                r"(?i)d\d{3,4}/\d{2}", ln.text
            ):
                in_date_junk = True
            elif re.fullmatch(r"\s*\d{1,6}\s*", ln.text):
                in_clean = True
            elif re.search(rf"(?<!\d){re.escape(str(tr))}(?!\d)", ln.text) and not re.search(
                r"[A-Za-z]{3,}", ln.text
            ):
                in_clean = True
        if in_date_junk and not in_clean:
            fields.pop("TRACE", None)
    # DEPOSIT AMOUNT：丢掉账号误读；面额表行小计（如 400）不得充当总额
    dep = fields.get("DEPOSIT AMOUNT")
    if dep:
        amt = _parse_money(dep)
        if amt is not None and amt >= 50_000_000:
            fields.pop("DEPOSIT AMOUNT", None)
        elif amt is not None and _looks_like_cdm_notes_row_amount(amt, lines):
            fields.pop("DEPOSIT AMOUNT", None)
    return fields


def _looks_like_cdm_notes_row_amount(amount: float, lines) -> bool:
    """判断金额是否为 NOTES 表某一行小计，而非 DEPOSIT AMOUNT 总额。

    规则：面额表有多行张数，且带内存在严格更大的金额时，当前额更像行 AMOUNT。
    """
    if not _has_notes_value_table(lines):
        return False
    breakdown = _breakdown_from_columns(lines, amount)
    if len(breakdown) >= 2:
        row_total = sum(float(row.amount) for row in breakdown)
        # 总额恰好也可能是常见面额（例如 4×500 + 3×1000 = 5,000）。
        # 明细合计一致是总额强证据，优先于“常见面额”排除规则。
        if abs(row_total - amount) <= 0.01:
            return False
    money_cands: list = []
    qty_ys: list = []
    deposit_label_y = _cdm_deposit_label_y(lines)
    notes_headers = [
        ln for ln in lines
        if _looks_like_notes_header(ln.text.strip().lower().rstrip(":."))
        or ln.text.strip().lower().rstrip(":.") in {"otes", "value"}
    ]
    table_header_y = min(_line_center_y(ln.box) for ln in notes_headers) if notes_headers else None
    notes_x_min = None
    if notes_headers:
        nh = min(notes_headers, key=lambda ln: _line_center_y(ln.box))
        n_left = min(p[0] for p in nh.box)
        n_w = max(p[0] for p in nh.box) - n_left
        notes_x_min = n_left - max(120.0, n_w)
    for ln in lines:
        y = _line_center_y(ln.box)
        if table_header_y is not None and y <= table_header_y + 2:
            continue
        if deposit_label_y is not None and y >= deposit_label_y - 2:
            continue
        t = ln.text.strip()
        if re.fullmatch(r"\d{1,3}", t):
            if int(t) <= 0 or float(getattr(ln, "confidence", 0.0) or 0.0) < 0.50:
                continue
            if notes_x_min is not None and _line_center_x(ln.box) < notes_x_min:
                continue
            if not any(abs(y - seen_y) < 15 for seen_y in qty_ys):
                qty_ys.append(y)
            continue
        if _looks_like_label_text(t) or _looks_like_notes_header(t):
            continue
        box_w = max(p[0] for p in ln.box) - min(p[0] for p in ln.box)
        val = _last_cdm_fused_money(t) if box_w > 700 else _parse_money(t)
        if val is None or val < 100 or val >= 50_000_000:
            continue
        has_dec = bool(re.search(r"[.,]\s*\d{2}\s*$", t))
        if not has_dec and re.fullmatch(r"\d{7,}", t):
            continue
        conf = float(getattr(ln, "confidence", 0.0) or 0.0)
        money_cands.append((y, val, has_dec, conf))
    # 同行多个 OCR 变体优先带小数格式，避免丢小数点放大 100 倍的 500000 误判总额为行小计
    money_groups: list = []
    for item in sorted(money_cands):
        if money_groups and abs(item[0] - money_groups[-1][0][0]) < 25:
            money_groups[-1].append(item)
        else:
            money_groups.append([item])
    moneys = []
    for grp in money_groups:
        dec_grp = [c for c in grp if c[2]]
        active = dec_grp if dec_grp else grp
        moneys.append(max(active, key=lambda c: c[3])[1])
    if len(qty_ys) < 2 or not moneys:
        return False
    # 多行张数 + 金额恰为常见面额面值（含 10,000）→ 行 AMOUNT，非存款总额
    if amount in _COMMON_DENOMS:
        return True
    return any(m > amount + 0.01 for m in moneys)


def _is_plausible_reference(value: str) -> bool:
    """过滤 OCR 噪点参考号（如 Vishwa 的 \"Transaction ID :e\"）。"""
    v = _clean(value or "")
    if len(v) < 4:
        return False
    if v.lower() in {"n/a", "na", "none", "null", "success", "failed"}:
        return False
    if not re.search(r"\d", v):
        return False
    # 纯水印/银行名 + 数字不够长时也丢掉
    if re.search(r"(?i)nationstrust", v) and not re.search(r"\d{6,}", v):
        return False
    return True


def _build_dash_label_fields(lines, labels) -> dict:
    """解析「Label - value」/「Label: value」同行写法（HNB App / ComBank App）。

    值为空时（如 \"Transaction Reference -\"）或标签本身无连接符时取右侧或正下方一行。
    """
    wanted = {_norm_label(lbl): lbl for lbl in labels}
    fields: dict = {}
    ordered = _sorted_by_y(lines)
    for i, ln in enumerate(ordered):
        text = ln.text.strip()
        m = re.match(r"^(.+?)\s*[-:：]\s*(.*)$", text)
        if not m:
            continue
        raw_label, raw_value = m.group(1).strip(), m.group(2).strip()
        key = wanted.get(_norm_label(raw_label))
        if key is None or key in fields:
            continue
        value = _clean(raw_value)
        # "Branch: -" 表示空值，不能向下误取下一字段
        if value in {"-", "–", "—"}:
            continue
        if not value:
            # 空值：先右侧（UBgo Paid From:  ****6011），再下方
            side = _value_to_right(i, ordered, ln)
            value = _clean(side) if side else None
            if not value or value in {"-", "–", "—"}:
                below = _value_below(i, ordered, ln)
                value = _clean(below) if below else None
            # 下方若是另一组 "Label: value"，不是当前空字段的值
            if value and re.match(r"^[A-Za-z][A-Za-z\s/&]{1,40}\s*[:：-]", value):
                value = None
        if value and value not in {"-", "–", "—"} and not _looks_like_label_text(value):
            fields[key] = value
    # 兜底：OCR 漏掉末尾 "-" / ":"（如独立 "Transaction Reference" 行），从右侧或下方取值
    for i, ln in enumerate(ordered):
        key = wanted.get(_norm_label(ln.text))
        if key is None or key in fields:
            continue
        side = _value_to_right(i, ordered, ln)
        value = _clean(side) if side else None
        if not value or value in {"-", "–", "—"}:
            below = _value_below(i, ordered, ln)
            value = _clean(below) if below else None
        if value and re.match(r"^[A-Za-z][A-Za-z\s/&]{1,40}\s*[:：-]", value):
            value = None
        if value and value not in {"-", "–", "—"} and not _looks_like_label_text(value):
            fields[key] = value
    return fields


def _repair_receiver_reference(fields, lines):
    """Collect a receiver reference below its label, stopping at the next field."""
    ordered = _sorted_by_y(lines)
    for i, anchor in enumerate(ordered):
        match = re.match(r"(?i)^\s*receiver\s*re[fl]erence\s*(?:[-:：]\s*)?(.*)$", anchor.text.strip())
        if not match:
            continue
        pieces = [match.group(1).strip(" -:：")] if match.group(1).strip(" -:：") else []
        last_y = _line_center_y(anchor.box)
        height = max(p[1] for p in anchor.box) - min(p[1] for p in anchor.box)
        anchor_right = max(p[0] for p in anchor.box)
        for line in ordered[i + 1:]:
            dy = _line_center_y(line.box) - last_y
            text = line.text.strip().strip(" -:：")
            duplicate_label = re.match(r"(?i)^receiver\s*re[fl]erence\s*[-:：]*\s*(.*)$", text)
            if duplicate_label:
                # A different OCR variant may include the value that was
                # missing from the standalone label chosen as the anchor.
                if not pieces and dy <= max(2, height * 0.6):
                    inline = duplicate_label.group(1).strip(" -:：")
                    if inline:
                        pieces.append(inline)
                continue
            # Different preprocessing runs frequently place the same text a
            # few pixels apart.  A value beside a standalone label is the one
            # exception: it belongs to that row, not to the next one.
            same_band = dy <= max(2, height * 0.6)
            if same_band:
                if not pieces and min(p[0] for p in line.box) >= anchor_right - 5 and text:
                    pieces.append(text)
                continue
            if dy > max(80, height * 2.5):
                break
            if re.search(r"(?i)\b(?:transaction\s*re[fl]eren\w*|date\s*/?\s*time|beneficiary\s*notified)\b", text) or _looks_like_beneficiary_notified(text):
                break
            if not text or _looks_like_label_text(text):
                break
            if not any(_norm_label(text) == _norm_label(piece) for piece in pieces):
                pieces.append(text)
            last_y = _line_center_y(line.box)
        if pieces:
            value = re.sub(r"(?i)^(?:\s*receiver\s*re[fl]erence\s*[-:：]*)+", "", " ".join(pieces)).strip(" -:：")
            fields["Receiver Reference"] = value
            fields["Receiver reference"] = value
        break
    return fields


def _repair_boc_smartpay_fields(fields, lines):
    """Read SmartPay's labels and values vertically within each column."""
    labels = {_norm_label(label) for label in _BOC_SMARTPAY_LABELS}
    for key in ("Receiver Name", "Receiver Account & Bank", "Invoice Number", "Transaction Date", "Transaction Time"):
        anchors = [line for line in lines if _norm_label(line.text) == _norm_label(key)]
        for anchor in anchors:
            y = _line_center_y(anchor.box)
            left = min(p[0] for p in anchor.box)
            width = max(p[0] for p in anchor.box) - left
            column_end = left + max(150, width * 1.5)
            following_labels = [_line_center_y(line.box) for line in lines
                                if _norm_label(line.text) in labels
                                and _line_center_y(line.box) > y + 2
                                and left - 30 <= min(p[0] for p in line.box) < column_end]
            end = min(following_labels, default=float("inf"))
            values = [line for line in lines if y + 2 < _line_center_y(line.box) < end
                      and left - 30 <= min(p[0] for p in line.box) < column_end
                      and _norm_label(line.text) not in labels
                      and not _looks_like_label_text(line.text)]
            values.sort(key=lambda line: (_line_center_y(line.box), -line.confidence))
            if key == "Receiver Name":
                values = [line for line in values if re.search(r"[A-Za-z]", line.text)
                          and not re.search(r"(?i)\blkr\b|\d[.,]\d{2}", line.text)]
            if values:
                value = values[0].text.strip()
                if key == "Receiver Account & Bank":
                    bank = next((line.text.strip() for line in values[1:]
                                 if "bank" in line.text.lower()), None)
                    if bank:
                        value += " " + bank
                fields[key] = value
                break
    return fields


def _build_union_ubgo_fields(lines) -> dict:
    """Union Bank UBgo FUND TRANSFER RECEIPT：冒号同行字段 + Amount 上下布局。"""
    fields = _build_dash_label_fields(lines, _UNION_UBGO_LABELS)
    # Amount 常独占一行，值在正下方 "LKR 5,000.00"
    for k, v in _build_label_fields(lines, ("Amount", "Paid From")).items():
        fields.setdefault(k, v)
    if fields.get("Transaction Status") and not fields.get("Status"):
        fields["Status"] = fields["Transaction Status"]
    # 金额下方居中的收款行名（无 Bank 标签）
    if not fields.get("Beneficiary Bank"):
        for ln in _sorted_by_y(lines):
            t = ln.text.strip()
            if re.search(r"(?i)commercial\s*bank", t) and not re.search(r"(?i)union", t):
                fields["Beneficiary Bank"] = re.sub(r"\s+", " ", t).strip(" .")
                break
    return fields


_NTB_REFERENCE_WATERMARK_PREFIX = re.compile(
    r"(?i)^\s*(?:nations?[\s-]*trust(?:[\s-]*(?:bank|ba|b))?|trust[\s-]*bank)[\s-]*(?=\d)"
)


def _is_ntb_watermark_text(text: str) -> bool:
    """Nations Trust 斜向水印及其 OCR 残片。"""
    # A watermark can be glued to a real description.  Keep the line so the
    # value can be recovered instead of treating the entire line as a logo.
    if _NTB_REFERENCE_WATERMARK_PREFIX.match(text or "") or re.match(
        r"^\s*(?i:nations?\s*trust(?:\s*bank|\s*ba|\s*b)?)(?=[A-Z0-9])[A-Z0-9]*\d",
        text or "",
    ):
        return False
    compact = re.sub(r"[^a-z]", "", (text or "").lower())
    if not compact or len(compact) < 4:
        return False
    if compact in {
        "nations",
        "nation",
        "trustbank",
        "trust",
        "tbank",
        "stbank",
        "ustbank",
        "rustbank",
        "nsbank",
        "tionstrustbank",
        "nationstrustbank",
        "nationstrust",
        "nationstrustb",
        "nationstrustba",
        "nationstrus",
        "nationstru",
        "verifiedby",
    }:
        return True
    if "nationstrustbank" in compact and len(compact) <= len("pnationstrustbank") + 2:
        return True
    if compact.endswith("trustbank") and len(compact) <= 20:
        return True
    # DescriptiontBank / Success 粘水印等
    if re.fullmatch(r"(description|status|success|amount)?n?ations?trustbank.*", compact):
        return True
    if compact.endswith("tbank") and any(
        k in compact for k in ("description", "status", "success", "amount", "nations", "trust")
    ):
        return True
    return False


def _is_ntb_description_code(text: str) -> bool:
    """NTB Description 常见短码：PU8QAW（字母+数字，非纯账号）。"""
    t = (text or "").strip()
    return bool(
        re.fullmatch(r"[A-Z0-9]{4,12}", t)
        and re.search(r"[A-Z]", t)
        and re.search(r"\d", t)
        and not re.fullmatch(r"\d{6,}", t)
    )


def _is_ntb_ocr_junk_token(text: str) -> bool:
    """仅水印残片算 junk；PU8QAW 这类描述短码保留。"""
    t = (text or "").strip()
    if not t:
        return True
    if _is_ntb_description_code(t):
        return False
    return _is_ntb_watermark_text(t)


def _scrub_ntb_watermark_glue(value: str) -> str:
    """剥掉 Description 上粘连的 NationsTrust 水印前缀，保留真实短码。

    例：NatiPU8QAW / 3 Nat PU8QAW → PU8QAW。
    """
    v = _clean(value or "")
    if not v:
        return ""
    if _is_ntb_watermark_text(v):
        return ""
    v = re.sub(r"^(?i:nations?\s*trust(?:\s*bank|\s*ba|\s*b)?)(?=[A-Z0-9])", "", v)
    # 去掉整段水印子串
    v = re.sub(
        r"(?i)(?:nations?\s*trust\s*bank|nationstrustbank|tionstrustbank|trustbank)",
        " ",
        v,
    )
    v = re.sub(r"\s+", " ", v).strip(" .-:")
    if not v or _is_ntb_watermark_text(v):
        return ""
    # 已是干净短码
    if _is_ntb_description_code(v):
        return v
    # "3 Nat PU8QAW" / "Nat PU8QAW"
    m = re.match(
        r"(?i)^(?:\d+\s+)?(?:nations?|nati|nat|tions?)\s+([A-Z0-9]{4,12})$",
        v,
    )
    if m and _is_ntb_description_code(m.group(1)):
        return m.group(1).upper()
    # 粘连：NatiPU8QAW / NatPU8QAW / NationsPU8QAW
    m = re.match(
        r"(?i)^(?:nations?|nati|nat|tions?)([A-Z0-9]*\d[A-Z0-9]*)$",
        re.sub(r"\s+", "", v),
    )
    if m and _is_ntb_description_code(m.group(1)):
        return m.group(1).upper()
    # 尾部短码：任意水印残片 + PU8QAW
    m = re.search(r"([A-Z]{2,}\d[A-Z0-9]{2,}|\d[A-Z]{3,})$", re.sub(r"\s+", "", v))
    if m and _is_ntb_description_code(m.group(1)):
        return m.group(1).upper()
    if _is_ntb_ocr_junk_token(v):
        return ""
    return v


def _filter_ntb_watermark_lines(lines):
    return [ln for ln in lines if not _is_ntb_watermark_text(ln.text)]


def _pick_ntb_description(lines, label_line) -> Optional[str]:
    """Description 右列多候选：剥水印后取短码/正文；偏右、高置信优先。"""
    ly0 = min(p[1] for p in label_line.box)
    ly1 = max(p[1] for p in label_line.box)
    label_right = max(p[0] for p in label_line.box)
    best = None
    for ln in lines:
        if _is_ntb_watermark_text(ln.text):
            continue
        ox0 = min(p[0] for p in ln.box)
        if ox0 < label_right - 20:
            continue
        oy0 = min(p[1] for p in ln.box)
        oy1 = max(p[1] for p in ln.box)
        overlap = min(ly1, oy1) - max(ly0, oy0)
        if overlap <= 0:
            continue
        scrubbed = _scrub_ntb_watermark_glue(ln.text)
        if not scrubbed or _looks_like_label_text(scrubbed):
            continue
        if _ntb_description_contaminated(scrubbed):
            continue
        conf = float(getattr(ln, "confidence", 0.0) or 0.0)
        # 短码优先于仍带空格的残片；偏右（值列）、高置信
        code_bonus = 1 if _is_ntb_description_code(scrubbed) else 0
        score = (code_bonus, ox0, conf, overlap)
        if best is None or score > best[0]:
            best = (score, scrubbed)
    return best[1] if best else None


def _scrub_ntb_text_fields(fields: dict, lines) -> dict:
    """NTB：清洗 Description/Remarks，并在标签旁重选未被水印污染的描述。"""
    for key in ("Description", "Remarks", "Status", "To account name", "Bank"):
        if key not in fields or not fields[key]:
            continue
        cleaned = _scrub_ntb_watermark_glue(str(fields[key]))
        if cleaned:
            fields[key] = cleaned
        else:
            fields.pop(key, None)
    # 右列重选：PU8QAW 优于 NatiPU8QAW / 3 Nat PU8QAW
    picked = None
    for ln in lines:
        if _norm_label(ln.text) == "description":
            picked = _pick_ntb_description(lines, ln)
            break
    cur = fields.get("Description") or ""
    if picked and (
        not cur
        or _ntb_description_contaminated(cur)
        or (
            _is_ntb_description_code(picked)
            and not _is_ntb_description_code(cur)
        )
        or (
            _is_ntb_description_code(picked)
            and _is_ntb_description_code(cur)
            and picked != cur
            and len(picked) >= len(cur)
        )
    ):
        fields["Description"] = picked
    if fields.get("Description"):
        fields["Remarks"] = fields["Description"]
    elif "Remarks" in fields:
        rem = _scrub_ntb_watermark_glue(str(fields["Remarks"]))
        if rem and not _ntb_description_contaminated(rem):
            fields["Remarks"] = rem
        else:
            fields.pop("Remarks", None)
    return fields


def _ntb_description_contaminated(desc: Optional[str]) -> bool:
    """仍粘 Nations 水印前缀 / 空，需复检；纯 PU8QAW 短码视为干净。"""
    if not desc or not str(desc).strip():
        return True
    d = str(desc).strip()
    if _is_ntb_description_code(d):
        return False
    if _is_ntb_watermark_text(d):
        return True
    # 仍含 Nations/Nati/Nat 水印词
    if re.search(r"(?i)\b(?:nations?|nati|nat|tions?)\b", d):
        return True
    if re.match(r"(?i)^(?:\d+\s+)?(?:nations?|nati|nat)", d):
        return True
    if re.search(r"(?i)nationstrust|trustbank", d):
        return True
    return False


def _enrich_reference_aliases(fields: dict, references: ReferencesOut) -> dict:
    """下游常用 Payment Reference / Transaction Reference 别名补齐。"""
    candidates = [
        fields.get("Bank Reference Number"),
        fields.get("Payment Reference"),
        fields.get("Transaction Reference"),
        fields.get("Transaction reference"),
        fields.get("Reference number"),
        references.txn_ref,
        references.transaction_id,
        references.bank_reference_number,
        references.e_receipt_reference,
    ]
    ref = next((c for c in candidates if c and _is_plausible_reference(str(c))), None)
    if not ref:
        return fields
    ref = _clean(str(ref))
    # 去掉 OCR 粘上的银行水印前缀
    ref = re.sub(r"(?i)^nationstrustbank\s*", "", ref).strip(" -:") or ref
    # ComBank Bank Reference：O6000… 勿保留成 06000…
    combank_ref = _normalize_combank_bank_reference(ref)
    if combank_ref and re.fullmatch(r"O6000\d+", combank_ref):
        ref = combank_ref
    if not any(k.lower() == "payment reference" for k in fields):
        fields["Payment Reference"] = ref
    if not any(_norm_label(k) == "transactionreference" for k in fields):
        fields["Transaction Reference"] = ref
    return fields


def _synthesize_cdm_datetime_fields(fields: dict) -> dict:
    """CDM 的 DATE+TIME 合成下游常用 Date & Time / Transaction Date/Time。"""
    date_v = fields.get("DATE")
    time_v = fields.get("TIME")
    if not date_v:
        return fields
    parsed_date = _parse_datetime(str(date_v))
    if not parsed_date:
        fields.pop("DATE", None)
        for key in ("Date & Time", "Transaction Date/Time"):
            if fields.get(key) and not _parse_datetime(str(fields[key])):
                fields.pop(key, None)
        return fields
    if time_v and _looks_like_terminal_id_value(time_v):
        fields.pop("TIME", None)
        time_v = None
    if time_v:
        time_v = _normalize_cdm_time(time_v)
        if time_v:
            fields["TIME"] = time_v
        else:
            fields.pop("TIME", None)
    iso_date = parsed_date.split("T")[0]
    if time_v:
        combined = f"{iso_date} {time_v}:00"
        fields.setdefault("Date & Time", combined)
        fields.setdefault("Transaction Date/Time", combined)
    else:
        fields.setdefault("Date & Time", parsed_date.replace("T", " ") if " " in str(date_v) else f"{iso_date} 00:00:00")
    return fields


def _normalize_combank_bank_reference(value: str) -> Optional[str]:
    """ComBank e-Receipt Bank Reference：剥 logo 银行名，并把首字母 O 被 OCR 成 0 的还原。

    真实格式为 O + 数字（如 O600069688024）。OCR 常产出：
    - "COMMERAL BANK 0600069688024"（右上 logo 粘进右列）
    - "0600069688024"（字母 O 被读成数字 0）
    """
    v = _clean(value or "")
    if not v:
        return None
    v = re.sub(
        r"(?i)^(?:commercial|commeral|comnercial|cornmercial|commerciai)\s*"
        r"bank(?:\s+of\s+ceylon)?(?:\s*plc)?\s*",
        "",
        v,
    ).strip(" -:")
    if re.search(r"(?i)bank", v) or " " in v:
        toks = re.split(r"\s+", v)
        picked = None
        for t in toks:
            if re.fullmatch(r"[Oo0]?\d{10,14}", t) or re.fullmatch(r"[A-Za-z]\d{10,}", t):
                picked = t
                break
        if picked is None:
            digit_toks = [t for t in toks if re.search(r"\d{6,}", t)]
            if digit_toks:
                picked = max(digit_toks, key=lambda t: len(re.sub(r"\D", "", t)))
        if picked:
            v = picked
    v = v.strip()
    # ComBank 网上转账参考号：O6000…；OCR 把 O 读成 0 / 丢掉 O
    m = re.fullmatch(r"[Oo0]?(6000\d{7,10})", v)
    if m:
        return "O" + m.group(1)
    if re.fullmatch(r"[A-Za-z]\d{10,}", v):
        return v[0].upper() + v[1:]
    return v if re.search(r"\d{6,}", v) else None


def _normalize_masked_account(text: str) -> Optional[str]:
    compact = re.sub(r"\s+", "", text or "")
    if re.fullmatch(r"\d{1,4}[*+xX]{3,}\d{2,6}", compact):
        return re.sub(r"\+", "*", compact)
    if re.fullmatch(r"[*+xX]{3,}\d{2,6}", compact):
        return re.sub(r"\+", "*", compact)
    return None


def _recover_clipped_combank_ereceipt_fields(lines, fields: dict) -> None:
    """Recover right-column fields on Transfer within ComBank e-Receipts whose left labels are cropped."""
    if not any("transfer within combank" in (ln.text or "").lower() for ln in lines):
        return
    required = (
        "Bank Reference Number",
        "Transfer Amount",
        "Beneficiary Account Number",
        "Transaction Date/Time",
    )
    if all(fields.get(k) for k in required):
        return

    ordered = _sorted_by_y(lines)
    header_y = next(
        (_line_center_y(ln.box) for ln in ordered if "transfer within combank" in (ln.text or "").lower()),
        None,
    )
    if header_y is None:
        return
    footer_y = next(
        (
            min(p[1] for p in ln.box)
            for ln in ordered
            if _line_center_y(ln.box) > header_y
            and re.search(
                r"(?i)(?:e-?receipt\s+reference|page\s+\d+\s*(?:of|af)\s*\d+|combank\.net|sir\s+razik|bristol\s+street|all\s+rights\s+reserved)",
                ln.text or "",
            )
        ),
        float("inf"),
    )

    candidates = []
    for ln in ordered:
        cy = _line_center_y(ln.box)
        if cy <= header_y + 10 or cy >= footer_y:
            continue
        x0 = min(p[0] for p in ln.box)
        if x0 < 380:
            continue
        txt = _clean(ln.text or "")
        if not txt or _looks_like_label_text(txt):
            continue
        candidates.append((cy, x0, ln.confidence, txt))

    if len(candidates) < 4:
        return

    col_x = statistics.median(x0 for _, x0, _, _ in candidates)
    aligned = [item for item in candidates if abs(item[1] - col_x) <= 80.0]
    if len(aligned) < 4:
        return

    # Cluster overlapping OCR variants on the same row.
    clusters: list[list[tuple[float, float, float, str]]] = []
    for item in sorted(aligned, key=lambda t: t[0]):
        if clusters and abs(item[0] - clusters[-1][0][0]) <= 18.0:
            clusters[-1].append(item)
        else:
            clusters.append([item])

    rows: list[str] = []
    for cluster in clusters:
        # Prefer pure '*'/'x' masked accounts over '+' variants, and standard spaced datetimes.
        def _rank(item: tuple[float, float, float, str]) -> tuple[int, float]:
            _, _, conf, txt = item
            bonus = 0
            if _normalize_masked_account(txt) and "+" not in txt:
                bonus += 1
            if re.fullmatch(r"O6000\d{7,10}", txt):
                bonus += 1
            if re.search(r"\d{1,2}/\d{1,2}/\d{4}\s+\d{1,2}:\d{2}\s*(?:AM|PM)", txt, re.I):
                bonus += 1
            return (bonus, conf)

        best_txt = max(cluster, key=_rank)[3]
        masked = _normalize_masked_account(best_txt)
        rows.append(masked or best_txt)

    idx_ref = next(
        (i for i, txt in enumerate(rows) if re.fullmatch(r"[Oo0]?6000\d{7,10}", re.sub(r"\s+", "", txt))),
        None,
    )
    if idx_ref is not None and not fields.get("Bank Reference Number"):
        norm_ref = _normalize_combank_bank_reference(rows[idx_ref])
        if norm_ref:
            fields["Bank Reference Number"] = norm_ref

    idx_dt = next(
        (
            i for i, txt in enumerate(rows)
            if re.search(r"\d{1,2}[/.-]\d{1,2}[/.-]\d{4}.*\d{1,2}[.:]\d{2}", txt)
            and _parse_datetime(txt)
        ),
        None,
    )
    if idx_dt is not None:
        if not fields.get("Transaction Date/Time"):
            fields["Transaction Date/Time"] = rows[idx_dt]
        for j in range(idx_dt + 1, len(rows)):
            txt = rows[j]
            if not fields.get("Payment Date") and re.fullmatch(r"\d{1,2}[-/]\d{1,2}[-/]\d{2,4}", txt):
                fields["Payment Date"] = txt
            elif not fields.get("Status") and re.fullmatch(
                r"(?i)(?:completed|successful|success|failed|declined|pending)", txt
            ):
                fields["Status"] = txt

    end_body = idx_dt if idx_dt is not None else len(rows)
    curr_indices = [
        i for i in range((idx_ref + 1) if idx_ref is not None else 0, end_body)
        if re.fullmatch(r"(?i)(?:LKR|USD|EUR|GBP)", rows[i])
    ]

    idx_amt: Optional[int] = None
    idx_bene_acct: Optional[int] = None
    if len(curr_indices) >= 2:
        c1, c2 = curr_indices[0], curr_indices[1]
        fields.setdefault("Transfer Currency", rows[c1].upper())
        fields.setdefault("Beneficiary's Account Currency", rows[c2].upper())
        if c1 > 0:
            amt_val = _parse_money(rows[c1 - 1])
            if (
                amt_val is not None
                and amt_val >= 1
                and not re.fullmatch(r"\d{8,}", re.sub(r"\s+", "", rows[c1 - 1]))
                and not _normalize_masked_account(rows[c1 - 1])
            ):
                idx_amt = c1 - 1
                fields.setdefault("Transfer Amount", rows[idx_amt])
        if c2 > c1 + 1 and not fields.get("Beneficiary Name"):
            fields["Beneficiary Name"] = " ".join(rows[c1 + 1 : c2])
        for j in range(c2 + 1, end_body):
            compact = re.sub(r"\s+", "", rows[j])
            if re.fullmatch(r"\d{8,14}", compact) and not re.fullmatch(r"[Oo0]?6000\d{7,10}", compact):
                idx_bene_acct = j
                fields.setdefault("Beneficiary Account Number", compact)
                break
    elif len(curr_indices) == 1:
        c1 = curr_indices[0]
        fields.setdefault("Transfer Currency", rows[c1].upper())
        if c1 > 0:
            amt_val = _parse_money(rows[c1 - 1])
            if amt_val is not None and amt_val >= 1 and not _normalize_masked_account(rows[c1 - 1]):
                idx_amt = c1 - 1
                fields.setdefault("Transfer Amount", rows[idx_amt])
        for j in range(c1 + 1, end_body):
            compact = re.sub(r"\s+", "", rows[j])
            if re.fullmatch(r"\d{8,14}", compact) and not re.fullmatch(r"[Oo0]?6000\d{7,10}", compact):
                idx_bene_acct = j
                fields.setdefault("Beneficiary Account Number", compact)
                if j > c1 + 1 and not fields.get("Beneficiary Name"):
                    fields["Beneficiary Name"] = " ".join(rows[c1 + 1 : j])
                break

    if idx_bene_acct is not None and idx_dt is not None and idx_dt > idx_bene_acct + 1:
        narr = " ".join(rows[idx_bene_acct + 1 : idx_dt]).strip()
        if narr:
            existing_narr = fields.get("Beneficiary's Account Narration", "")
            # Replace if missing or if left-clipped bucket merged Transaction Date/Time into Narration.
            if not existing_narr or rows[idx_dt] in existing_narr:
                fields["Beneficiary's Account Narration"] = narr

    start_sender = (idx_ref + 1) if idx_ref is not None else 0
    end_sender = idx_amt if idx_amt is not None else (curr_indices[0] if curr_indices else end_body)
    idx_sender_acct = None
    for j in range(start_sender, end_sender):
        masked = _normalize_masked_account(rows[j])
        if masked or re.fullmatch(r"\d{8,14}", re.sub(r"\s+", "", rows[j])):
            idx_sender_acct = j
            fields.setdefault("Sender's Account Number", masked or re.sub(r"\s+", "", rows[j]))
            break
    if idx_sender_acct is not None and end_sender > idx_sender_acct + 1:
        sender_name = " ".join(rows[idx_sender_acct + 1 : end_sender]).strip()
        if sender_name and not fields.get("Sender's Name"):
            fields["Sender's Name"] = sender_name


def _build_ereceipt_fields(lines) -> dict:
    buckets = _right_column_buckets(lines, _E_RECEIPT_LABELS, allow_left_clipped=True)
    fields = {k: " ".join(v) for k, v in buckets.items() if v}
    _recover_clipped_combank_ereceipt_fields(lines, fields)
    if fields.get("Bank Reference Number"):
        norm = _normalize_combank_bank_reference(fields["Bank Reference Number"])
        if norm:
            fields["Bank Reference Number"] = norm
    return fields


def _build_nsb_fields(lines) -> dict:
    """NSB Online Banking 回执：三栏（Source / Receiver / Transaction Details）。

    左列 Source/Receiver 与右列 Transaction 用 x 分界；Source 与 Receiver 之间用
    分区标题的 y 分界。两栏同名 "Account No." 分别标记为 Source/Receiver 前缀。
    """
    ordered = _sorted_by_y(lines)
    source_y = None
    receiver_y = None
    for ln in ordered:
        t = ln.text.strip().lower()
        if source_y is None and "source account details" in t:
            source_y = _line_center_y(ln.box)
        elif receiver_y is None and "receiver account details" in t:
            receiver_y = _line_center_y(ln.box)

    source_lines, receiver_lines, txn_lines = [], [], []
    for ln in lines:
        x = min(p[0] for p in ln.box)
        y = _line_center_y(ln.box)
        if x >= 560:
            txn_lines.append(ln)
        elif receiver_y is not None and y >= receiver_y:
            receiver_lines.append(ln)
        elif source_y is not None and y >= source_y:
            source_lines.append(ln)

    fields = _build_label_fields(txn_lines, _NSB_TXN_LABELS, same_row=True)

    src = _build_label_fields(source_lines, _NSB_SOURCE_LABELS, same_row=True)
    if src.get("Account No."):
        fields["Source Account No."] = src["Account No."]
    if src.get("Account Type"):
        fields["Account Type"] = src["Account Type"]
    if src.get("Transfer Type"):
        fields["Transfer Type"] = src["Transfer Type"]

    rcv = _build_label_fields(receiver_lines, _NSB_RECEIVER_LABELS, same_row=True)
    if rcv.get("Account No."):
        fields["Receiver Account No."] = rcv["Account No."]
    for k, v in rcv.items():
        if k != "Account No.":
            fields[k] = v
    return fields


def _extract_ipay_parties(lines) -> tuple:
    buckets = _right_column_buckets(lines, _IPAY_LABELS, adaptive=True)
    payer = PartyOut()
    payee = PartyOut()

    from_vals = buckets.get("From", [])
    to_vals = buckets.get("To", [])
    recipient_vals = buckets.get("Recipient", [])

    # From: 首行姓名，后续行 bank + 掩码账号（如 "Bank of Ceylon ****1089"）
    if from_vals:
        payer.name = from_vals[0]
        for v in from_vals[1:]:
            tok = _account_token(v)
            if tok:
                payer.account = tok
                bank = re.sub(r"[0-9*Xx]{6,}", "", v).strip(" -")
                if bank:
                    payer.bank = bank
            elif payer.bank is None:
                payer.bank = v
    # To: 首行银行，后续行账号（如 "Commercial Bank PLC" + "1001096962"）
    if to_vals:
        payee.bank = to_vals[0]
        for v in to_vals[1:]:
            tok = _account_token(v)
            if tok:
                payee.account = tok
    # Recipient: 收款方姓名
    if recipient_vals:
        payee.name = recipient_vals[0]

    payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
    payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
    return payer, payee


def _build_peoples_pay_fields(lines, payer, payee) -> dict:
    """People's Pay 回执：Pay from / Pay to 两个分区，字段用 Payer/Payee 别名区分。

    页面有多个同名字段（Name / Bank / Account No），按分区归属分别标记；
    标签漏识别时用结构化字段（payer/payee）兜底。
    僧伽罗语版英文标签缺失时，按 People's Bank / Commercial Bank 锚点位置兜底。
    """
    payer_zone, payee_zone, has_anchor = _split_zones(lines)

    fields = _build_label_fields(
        lines,
        ("Amount (LKR)", "Fee Amount (LKR)", "Total debit amount (LKR)", "Date & Time", "Trace No"),
    )

    # 有分区锚点时只用分区；否则不要把全卡丢给 "Bank" 标签（会误截 Commercial Bank PLC）
    payer_src = payer_zone if has_anchor else []
    payee_src = payee_zone if has_anchor else []

    # Pay from 区 -> Payer 别名
    payer_fields = _build_label_fields(payer_src, ("Name", "Bank", "Account No", "Account Currency")) if payer_src else {}
    if payer.name or payer_fields.get("Name"):
        fields["Payer Name"] = payer.name or payer_fields.get("Name")
    if payer.bank or payer_fields.get("Bank"):
        bank_v = payer.bank or payer_fields.get("Bank")
        if bank_v and bank_v.upper() not in {"PLC", "BANK", "LTD"}:
            fields["Payer Bank"] = bank_v
    if payer.account or payer_fields.get("Account No"):
        fields["Payer Account No"] = payer.account or payer_fields.get("Account No")
    if payer_fields.get("Account Currency"):
        fields["Account Currency"] = payer_fields["Account Currency"]

    # Pay to 区 -> Payee 别名（结构化 payee 已经过 Lak Artha 等归一化，优先采用）
    payee_fields = _build_label_fields(payee_src, ("Name", "Bank Name", "Account No")) if payee_src else {}
    if payee.name or payee_fields.get("Name"):
        fields["Payee Name"] = payee.name or payee_fields.get("Name")
    if payee.bank or payee_fields.get("Bank Name"):
        fields["Payee Bank"] = payee.bank or payee_fields.get("Bank Name")
    if payee.account or payee_fields.get("Account No"):
        fields["Payee Account No"] = payee.account or payee_fields.get("Account No")

    sparse = not fields.get("Payer Account No") or not fields.get("Payee Account No") or not fields.get(
        "Amount (LKR)"
    )
    if sparse or _is_peoples_pay_sinhala_layout(lines):
        _, _, pos_fields = _extract_peoples_pay_positional(lines)
        for k, v in pos_fields.items():
            if k == "Payer Bank" and fields.get("Payer Bank") and fields["Payer Bank"].upper() not in {
                "PLC",
                "BANK",
                "LTD",
            }:
                continue
            fields.setdefault(k, v)
            if k == "Payer Bank" and fields.get("Payer Bank", "").upper() in {"PLC", "BANK", "LTD"}:
                fields["Payer Bank"] = v

    cur_dt = fields.get("Date & Time")
    if not cur_dt or not re.search(r"\d{1,2}:\d{2}", str(cur_dt)):
        stacked_dt = _find_stacked_datetime(lines)
        if stacked_dt:
            fields["Date & Time"] = stacked_dt[0].replace("T", " ")

    if fields.get("Account Currency", "").strip().upper() == "LRR":
        fields["Account Currency"] = "LKR"
    # 大字体折行时，Total debit 的首行碎片（如 "5,0"）可能串进 Fee Amount 末尾："25.00 5,0"
    fee_raw = str(fields.get("Fee Amount (LKR)") or "").strip()
    fee_m = re.match(r"^(\d[\d,]*\.\d{2})\s+\d", fee_raw)
    if fee_m:
        fields["Fee Amount (LKR)"] = fee_m.group(1)
    transfer = _parse_money(fields.get("Amount (LKR)", ""))
    charge = _parse_money(fields.get("Fee Amount (LKR)", ""))
    total_debit = _parse_money(fields.get("Total debit amount (LKR)", ""))
    if transfer is not None and charge is not None:
        if total_debit is None or (transfer > 0 and total_debit < transfer):
            fields["Total debit amount (LKR)"] = f"{transfer + charge:,.2f}"

    return fields


_BRANCH_RE = re.compile(r"(?i)^[a-z0-9][a-z0-9\-./ ]*(?:br|rm)$")


def _normalize_cdm_branch(value: str) -> str:
    """仅在 Commercial Bank 的 CRM 机器编号槽修正常见 I/l→1。"""
    return re.sub(r"(?i)\bCRM\s*[Il](?=\s*(?:BR|RM)\b)", "CRM1", value.strip())


def _branch_quality(text: str, conf: float = 0.0) -> tuple:
    """网点名质量：少数字串位（KAI U1ARA）、高置信优先。"""
    t = text.strip()
    digit_hits = len(re.findall(r"\d", re.sub(r"(?i)crm\s*\d+", "", t)))
    return (-digit_hits, conf, len(t))


def _extract_branch(lines) -> Optional[str]:
    """存款凭条网点：以 BR/RM 结尾，如 BANDARAG-CRM2 BR / MADAWALA-CRM1 RM。

    OCR 常把 "EKALA-CRM1 BR" 拆成同行的 "EKALA-CRM1" + "BR"，需拼接。
    多候选时偏好无字母位数字串位者（KALUTARA 优于 KAI U1ARA）。
    """
    ordered = _sorted_by_y(lines)
    candidates = []
    for ln in ordered:
        t = _normalize_cdm_branch(ln.text)
        if _BRANCH_RE.fullmatch(t):
            conf = float(getattr(ln, "confidence", 0.0) or 0.0)
            candidates.append((_branch_quality(t, conf), t))
    for ln in ordered:
        suffix = ln.text.strip().upper()
        if suffix not in {"BR", "RM"}:
            continue
        br_y = _line_center_y(ln.box)
        br_left = min(p[0] for p in ln.box)
        best = None
        for other in ordered:
            if other is ln:
                continue
            if abs(_line_center_y(other.box) - br_y) > 45:
                continue
            other_right = max(p[0] for p in other.box)
            if other_right > br_left + 15:
                continue
            text = other.text.strip()
            if not re.match(r"(?i)^[A-Z0-9][A-Z0-9\-./]{2,}$", text):
                continue
            if text.upper() in {"DATE", "TIME", "TRACE", "NOTES", "VALUE", "AMOUNT", "LKR", "BANK"}:
                continue
            gap = br_left - other_right
            conf = float(getattr(other, "confidence", 0.0) or 0.0)
            cand = _normalize_cdm_branch(f"{text} {suffix}")
            score = (_branch_quality(cand, conf), -gap)
            if best is None or score > best[0]:
                best = (score, cand)
        if best:
            candidates.append((_branch_quality(best[1]), best[1]))
    if candidates:
        candidates.sort(key=lambda x: x[0], reverse=True)
        return candidates[0][1]
    return _match_label_value(lines, ["branch", "branch name"])


def _receipt_row_values(lines, labels) -> dict:
    """Read only values on the same visual row as their label."""
    fields = {}
    for label in labels:
        candidates = []
        for anchor in lines:
            if _norm_label(anchor.text) != _norm_label(label):
                continue
            right = max(point[0] for point in anchor.box)
            top = min(point[1] for point in anchor.box)
            bottom = max(point[1] for point in anchor.box)
            for line in lines:
                if min(point[0] for point in line.box) < right - 10:
                    continue
                other_top = min(point[1] for point in line.box)
                other_bottom = max(point[1] for point in line.box)
                overlap = min(bottom, other_bottom) - max(top, other_top)
                min_height = min(bottom - top, other_bottom - other_top)
                if min_height <= 0 or overlap < 0.4 * min_height:
                    continue
                if not line.text.strip() or _looks_like_label_text(line.text):
                    continue
                center_distance = abs((top + bottom) / 2 - (other_top + other_bottom) / 2)
                candidates.append((line, center_distance / min_height, overlap / min_height))
        if candidates:
            best = min(candidates, key=lambda item: (item[1], -item[2], -item[0].confidence))[0]
            fields[label] = best.text.strip()
            if label == "From account":
                # Paddle angle classification can return the same row reversed.
                # Keep the conventional masked-prefix variant only when an OCR
                # candidate is exactly the character-reversal of another one.
                for line, _, _ in candidates:
                    value = re.sub(r"\s+", "", line.text).upper()
                    if re.fullmatch(r"[*X]+\d{2,}", value) and any(
                        re.sub(r"\s+", "", other.text).upper() == value[::-1]
                        for other, _, _ in candidates
                    ):
                        fields[label] = line.text.strip()
                        break
    return fields


def _is_cdb_self_receipt(lines) -> bool:
    full = " ".join(line.text.lower() for line in lines)
    labels = {_norm_label(line.text) for line in lines}
    return (
        any(re.search(r"(?i)\bcdb\b", line.text) for line in lines)
        and "fund transfer confirmation" in full
        and {"originator", "referencenumber", "ceftfee", "toaccount"}.issubset(labels)
    )


def _extract_cdb_self_receipt(lines, include_lines: bool) -> RepaymentResult:
    labels = (
        "Originator", "Reference Number", "Transfer Date and Time", "From Account",
        "To Account", "Beneficiary Name", "Beneficiary Bank Name", "Remarks",
        "Amount", "Service fee", "CEFT fee", "Status",
    )
    # The value column starts where a recognizable reference or date appears.
    # This excludes page content and diagonal watermarks behind the receipt.
    anchors = [
        line for line in lines
        if re.fullmatch(r"(?i)CEFT/[A-Z0-9]+", line.text.strip())
        or _parse_datetime(line.text.strip()) is not None
    ]
    value_x = min((min(p[0] for p in line.box) for line in anchors), default=None)
    fields = {}
    chosen = {}
    for label in labels:
        candidates = []
        for anchor in lines:
            if _norm_label(anchor.text) != _norm_label(label):
                continue
            top = min(p[1] for p in anchor.box)
            bottom = max(p[1] for p in anchor.box)
            right = max(p[0] for p in anchor.box)
            for line in lines:
                x = min(p[0] for p in line.box)
                if x < right or value_x is None or abs(x - value_x) > 180:
                    continue
                if max(top, min(p[1] for p in line.box)) >= min(bottom, max(p[1] for p in line.box)):
                    continue
                value = line.text.strip()
                if label in {"Amount", "Service fee", "CEFT fee"}:
                    valid = bool(re.fullmatch(r"(?i)\s*(?:lkr\s*)?\d[\d,. ]*(?:\s*lkr)?\s*", value))
                elif label in {"From Account", "To Account"}:
                    valid = bool(re.fullmatch(r"[\d*xX\s]{4,}", value))
                elif label in {"Originator", "Beneficiary Name", "Beneficiary Bank Name"}:
                    valid = bool(re.fullmatch(r"[A-Za-z][A-Za-z .&'()\-]{2,}", value))
                elif label == "Transfer Date and Time":
                    valid = _parse_datetime(value) is not None
                elif label == "Reference Number":
                    valid = bool(re.fullmatch(r"(?i)CEFT/[A-Z0-9]+", value))
                elif label == "Status":
                    valid = bool(re.search(r"(?i)success|failed|pending", value))
                else:
                    valid = bool(re.fullmatch(r"[A-Za-z0-9 ._/-]{2,}", value))
                if valid:
                    anchor_cy = (top + bottom) / 2.0
                    anchor_h = max(bottom - top, 1.0)
                    dy_ratio = abs(_line_center_y(line.box) - anchor_cy) / anchor_h
                    candidates.append((dy_ratio > 0.5, -line.confidence, dy_ratio, line))
        if candidates:
            best = min(candidates, key=lambda item: item[:3])[3]
            # Use the recognized 'Ceylon' spelling when another OCR variant
            # of the same line confuses l and t.
            if label == "Beneficiary Bank Name" and "ceyton" in best.text.lower():
                alternatives = [item[3] for item in candidates if "ceylon" in item[3].text.lower()]
                if alternatives:
                    best = max(alternatives, key=lambda line: line.confidence)
            chosen[label] = best
            fields[label] = best.text.strip()

    origin = chosen.get("Originator")
    reference = chosen.get("Reference Number")
    if origin is not None and reference is not None:
        origin_anchors = [line for line in lines if _norm_label(line.text) == "originator"]
        origin_top = min((min(p[1] for p in line.box) for line in origin_anchors), default=min(p[1] for p in origin.box))
        existing = {fields["Originator"].casefold()}
        prefix_parts = []
        suffix_parts = []
        for line in _sorted_by_y(lines):
            value = line.text.strip()
            y = _line_center_y(line.box)
            if not (origin_top - 5 <= y < _line_center_y(reference.box) - 5):
                continue
            if abs(min(p[0] for p in line.box) - value_x) > 180:
                continue
            if re.fullmatch(r"[A-Za-z][A-Za-z .&'()\-]{2,}", value) and value.casefold() not in existing:
                existing.add(value.casefold())
                if y < _line_center_y(origin.box):
                    prefix_parts.append(value)
                else:
                    suffix_parts.append(value)
        if prefix_parts or suffix_parts:
            fields["Originator"] = " ".join([*prefix_parts, fields["Originator"], *suffix_parts])

    for key in ("Amount", "Service fee", "CEFT fee"):
        if key in fields:
            value = _parse_money(fields[key])
            if value is None or not 0 <= value < 50_000_000:
                fields.pop(key)
            else:
                fields[key] = f"{value:,.2f}"
    amount = _parse_money(fields.get("Amount", ""))
    fee = _parse_money(fields.get("CEFT fee", ""))
    dt = _parse_datetime(fields.get("Transfer Date and Time", ""))
    if dt:
        fields["Date & Time"] = dt.replace("T", " ")
    reference_value = fields.get("Reference Number")
    if reference_value:
        fields["Payment Reference"] = reference_value
        fields["Transaction Reference"] = reference_value
    return RepaymentResult(
        success=bool(amount is not None or fields.get("To Account")),
        doc_type="fund_transfer_receipt", bank="cdb",
        status=_detect_status(fields.get("Status", "")),
        payer=PartyOut(name=fields.get("Originator"), account=fields.get("From Account")),
        payee=PartyOut(name=fields.get("Beneficiary Name"), account=fields.get("To Account"), bank=fields.get("Beneficiary Bank Name")),
        amount=amount, fee=fee, datetime=dt,
        references=ReferencesOut(transaction_id=reference_value, remarks=fields.get("Remarks")),
        fields=fields,
        lines=[OcrLineOut(text=l.text, confidence=l.confidence, box=l.box) for l in lines] if include_lines else [],
    )


def _qplus_match_label(text: str) -> Optional[str]:
    """Match ComBank Q+ Digital Receipt row labels with tolerance for low-res OCR typos."""
    n = _norm_label(text)
    if not n:
        return None
    exact = {
        "referenceid": "Reference ID",
        "date": "Date",
        "recipientsbank": "Recipient's Bank",
        "accountno": "Account No",
        "recipientsname": "Recipient's Name",
        "billamount": "Bill Amount",
        "transactionfee": "Transaction Fee",
        "transactionstatus": "Transaction Status",
        "purpose": "Purpose",
        "transferredfrom": "Transferred From",
        "transferedfrom": "Transfered From",
    }
    if n in exact:
        return exact[n]
    if re.fullmatch(r"referenc[ae]?(?:id|io|ld)?", n) or (n.startswith("referenc") and len(n) <= 13):
        return "Reference ID"
    if re.fullmatch(r"a[co]?[co]?[au]nt?n[o0]", n):
        return "Account No"
    if re.fullmatch(r"b[il]{1,2}a[mr]?[o0]?u?n[tc]|slarnunt", n):
        return "Bill Amount"
    if any(tok in n for tok in ("recpi", "respi", "recip", "rocip", "royp")):
        if any(b in n for b in ("bank", "bark", "bat")):
            return "Recipient's Bank"
        if any(nm in n for nm in ("name", "nane", "narne")):
            return "Recipient's Name"
    if n.startswith(("tr", "ti")) and (n.endswith(("fee", "fed")) or "fee" in n):
        return "Transaction Fee"
    if n.startswith("tr") and ("stat" in n or "sawe" in n or "saan" in n or "staus" in n):
        return "Transaction Status"
    if n in {"pwpose", "pwpae", "purpase"} or n.startswith("purpos"):
        return "Purpose"
    if n.startswith("tr") and n.endswith("from"):
        return "Transferred From"
    return None


def _is_combank_qplus_receipt(lines) -> bool:
    text = " ".join(line.text.lower() for line in lines)
    if not re.search(r"\bcom\s*bank\s*q[+*]?\s*digital\s+receipt\b", text):
        return False
    matched = {_qplus_match_label(line.text) for line in lines}
    matched.discard(None)
    return len(matched) >= 3


def _normalize_qplus_date_text(text: str) -> str:
    s = re.sub(r"\s+", " ", (text or "").strip())
    s = re.sub(r"(?i)^(?:mon?|tue?|wed|wd|thu?|fri?|sat?|sun?)\s+", "", s)
    s = re.sub(r"(?i)\bdc(?=\s*\d)", "Dec ", s)
    return s


def _extract_combank_qplus_receipt(lines, include_lines: bool) -> RepaymentResult:
    labels = (
        "Reference ID", "Date", "Recipient's Bank", "Account No", "Recipient's Name",
        "Bill Amount", "Transaction Fee", "Transaction Status", "Purpose", "Transferred From", "Transfered From",
    )
    fields: dict[str, str] = {}
    row_cands: dict[str, list[tuple[float, float, float, str]]] = {}
    for anchor in lines:
        matched_label = _qplus_match_label(anchor.text)
        if not matched_label:
            continue
        if matched_label == "Transfered From":
            matched_label = "Transferred From"
        right = max(point[0] for point in anchor.box)
        top = min(point[1] for point in anchor.box)
        bottom = max(point[1] for point in anchor.box)
        for line in lines:
            if line is anchor or min(point[0] for point in line.box) < right - 10:
                continue
            other_top = min(point[1] for point in line.box)
            other_bottom = max(point[1] for point in line.box)
            overlap = min(bottom, other_bottom) - max(top, other_top)
            min_height = min(bottom - top, other_bottom - other_top)
            if min_height <= 0 or overlap < 0.4 * min_height:
                continue
            val_text = line.text.strip()
            if not val_text or _looks_like_label_text(val_text) or _qplus_match_label(val_text) is not None:
                continue
            center_distance = abs((top + bottom) / 2 - (other_top + other_bottom) / 2)
            row_cands.setdefault(matched_label, []).append(
                (center_distance / min_height, -overlap / min_height, -float(line.confidence or 0.0), val_text)
            )

    for label, cands in row_cands.items():
        if label == "Reference ID":
            best = max(
                cands,
                key=lambda item: (bool(re.fullmatch(r"\d{10,16}", item[3])), len(re.sub(r"\D", "", item[3])), -item[2]),
            )[3]
        elif label == "Transferred From":
            best = max(
                cands,
                key=lambda item: (
                    bool(re.search(r"[*xX]", item[3])),
                    len(re.sub(r"\s+", "", item[3])),
                    -item[2],
                ),
            )[3]
        elif label in {"Bill Amount", "Transaction Fee"}:
            money_cands = [item for item in cands if _parse_money(item[3]) is not None]
            best = min(money_cands or cands, key=lambda item: (item[0], item[1], item[2]))[3]
        else:
            best = min(cands, key=lambda item: (item[0], item[1], item[2]))[3]
        fields[label] = best

    # OCR variants on the same date row can disagree; choose a parseable value.
    date_anchors = [line for line in lines if _norm_label(line.text) == "date"]
    date_candidates = []
    for anchor in date_anchors:
        top = min(point[1] for point in anchor.box)
        bottom = max(point[1] for point in anchor.box)
        right = max(point[0] for point in anchor.box)
        for line in lines:
            if min(point[0] for point in line.box) < right - 10:
                continue
            if max(top, min(point[1] for point in line.box)) >= min(bottom, max(point[1] for point in line.box)):
                continue
            parsed = _parse_datetime(_normalize_qplus_date_text(line.text))
            if parsed:
                date_candidates.append((line.confidence, parsed))
    dt = max(date_candidates)[1] if date_candidates else None
    if dt:
        fields["Date"] = dt.replace("T", " ")
        fields["Date & Time"] = fields["Date"]
    else:
        fields.pop("Date", None)
    for key in ("Bill Amount", "Transaction Fee"):
        if key in fields:
            value = _parse_money(fields[key])
            if value is None or value < 0 or value >= 50_000_000:
                fields.pop(key)
            else:
                fields[key] = f"{value:,.2f}"
    amount = _parse_money(fields.get("Bill Amount", ""))
    fee = _parse_money(fields.get("Transaction Fee", ""))
    reference = fields.get("Reference ID")
    if reference:
        fields["Payment Reference"] = reference
        fields["Transaction Reference"] = reference
    account = fields.get("Account No")
    if account:
        account = re.sub(r"0+(?=X)", lambda m: "X" * len(m.group(0)), account.upper())
        fields["Account No"] = account
        fields["Beneficiary Account Number"] = account
    if fields.get("Recipient's Bank") and re.search(
        r"(?i)c[ao][mn]{1,2}er[cdi]{1,4}\s*b[ae]nk", fields["Recipient's Bank"]
    ):
        fields["Recipient's Bank"] = "Commercial Bank"
    if fields.get("Transaction Status") and _detect_status(fields["Transaction Status"]) is None:
        fields.pop("Transaction Status", None)
    return RepaymentResult(
        success=bool(amount is not None or account),
        doc_type="fund_transfer_receipt", bank="commercial_bank",
        status=_detect_status(fields.get("Transaction Status", "")),
        payer=PartyOut(account=fields.get("Transferred From")),
        payee=PartyOut(name=fields.get("Recipient's Name"), account=account, bank=fields.get("Recipient's Bank")),
        amount=amount, fee=fee, datetime=dt,
        references=ReferencesOut(transaction_id=reference),
        fields=fields,
        lines=[OcrLineOut(text=l.text, confidence=l.confidence, box=l.box) for l in lines] if include_lines else [],
    )


def _is_frimi_transaction_summary(lines) -> bool:
    labels = {_norm_label(line.text) for line in lines}
    has_logo = any(re.search(r"(?i)\bfrimi\b", line.text) for line in lines)
    # The PDF viewer can cover the FriMi logo; require its bank attribution,
    # reader overlay, and the distinctive full set of FriMi row labels.
    covered_logo = (
        any(re.search(r"(?i)\bby\s+nations\s+trust\s+bank\b", line.text) for line in lines)
        and any(re.search(r"(?i)\b(?:receipt[-\s]*\d+\s+pdf|ai\s*assistant)\b", line.text) for line in lines)
        and {"toaccountname", "servicecharge", "reference", "status", "description"}.issubset(labels)
    )
    return (has_logo or covered_logo) and {"transactionsummary", "fromaccount", "to", "bankname"}.issubset(labels)


def _extract_frimi_transaction_summary(lines, include_lines: bool) -> RepaymentResult:
    labels = (
        "From account", "To", "To account name", "Bank name", "Service charge",
        "Date", "Time", "Reference", "Status", "Description",
    )
    receipt_lines = [
        line for line in lines
        if not re.fullmatch(r"(?i)\s*(?:g\s+)?ai\s*assistant\s*", line.text)
    ]
    fields = _receipt_row_values(receipt_lines, labels)
    if fields.get("Description"):
        description = re.sub(r"(?i)(?:^|\s+)(?:g\s+)?ai\s*assistant\b.*$", "", fields["Description"]).strip()
        if description:
            fields["Description"] = description
        else:
            fields.pop("Description", None)
    # Paddle can return the mask in reverse or mix letters and digits. Only
    # accept the printed masked-prefix form from the actual From account row.
    masked = []
    for anchor in lines:
        if _norm_label(anchor.text) != "fromaccount":
            continue
        right = max(p[0] for p in anchor.box)
        top, bottom = min(p[1] for p in anchor.box), max(p[1] for p in anchor.box)
        for line in lines:
            if min(p[0] for p in line.box) < right:
                continue
            if max(top, min(p[1] for p in line.box)) >= min(bottom, max(p[1] for p in line.box)):
                continue
            value = re.sub(r"\s+", "", line.text).upper()
            if re.fullmatch(r"[*X]{2,}\d{2,}", value):
                masked.append((line.confidence, value))
    if masked:
        confidence, best = max(masked)
        suffix = re.search(r"\d+$", best).group()
        close = [value for score, value in masked
                 if score >= confidence - 0.05 and value.endswith(suffix)]
        competing = {
            re.search(r"\d+$", value).group()
            for score, value in masked if score >= confidence - 0.02
        }
        if len(competing) == 1:
            fields["From account"] = max(close, key=len)
        else:
            fields.pop("From account", None)
    else:
        fields.pop("From account", None)

    account = re.sub(r"\s+", "", fields.get("To", ""))
    if re.fullmatch(r"(?i)[\d*x]{6,20}", account):
        fields["To"] = account
        fields["To account"] = account
        fields["Beneficiary Account Number"] = account
    else:
        fields.pop("To", None)
        account = None
    reference = re.sub(r"\s+", "", fields.get("Reference", ""))
    if re.fullmatch(r"[A-Za-z0-9-]{6,}", reference) and re.search(r"\d", reference):
        fields["Reference"] = reference
        fields["Payment Reference"] = reference
        fields["Transaction Reference"] = reference
    else:
        fields.pop("Reference", None)
        reference = None
    amount, fee, total = _extract_amounts(lines)
    service_fee = _parse_money(fields.get("Service charge", ""))
    if service_fee is not None:
        fee = service_fee
    if amount is not None:
        fields["Amount"] = f"LKR {amount:,.2f}"
    date = fields.get("Date", "")
    parsed_date = _parse_datetime(date)
    dt = _parse_datetime(f"{date} {fields.get('Time', '')}") if parsed_date and fields.get("Time") else None
    if parsed_date:
        fields["Date"] = parsed_date.replace("T", " ")
    else:
        fields.pop("Date", None)
    if dt:
        fields["Date & Time"] = dt.replace("T", " ")
    if fields.get("Description"):
        fields["Remarks"] = fields["Description"]
    return RepaymentResult(
        success=bool(amount is not None or account),
        doc_type="fund_transfer_receipt", bank="ntb",
        status=_detect_status(fields.get("Status", "")),
        payer=PartyOut(account=fields.get("From account")),
        payee=PartyOut(name=fields.get("To account name"), account=account, bank=fields.get("Bank name")),
        amount=amount, fee=fee, total_debit=total, datetime=dt,
        references=ReferencesOut(bank_reference_number=reference, remarks=fields.get("Description")),
        fields=fields,
        lines=[OcrLineOut(text=l.text, confidence=l.confidence, box=l.box) for l in lines] if include_lines else [],
    )


def _is_nations_transaction_summary(lines) -> bool:
    normalized = {_norm_label(line.text) for line in lines}
    has_bank = "nations" in normalized and "trustbank" in normalized
    full = " ".join(line.text.lower() for line in lines)
    has_bank = has_bank or bool(re.search(r"\bnations\s*trust\s*bank\b", full))
    return has_bank and {"transactionsummary", "fromaccount", "toaccount", "referencenumber"}.issubset(normalized)


def _extract_nations_transaction_summary(lines, include_lines: bool) -> RepaymentResult:
    original_lines = lines
    lines = _filter_ntb_watermark_lines(lines)
    labels = (
        "From account", "To account", "To account name", "Bank", "Service charge",
        "Date", "Time", "Reference number", "Status", "Description",
    )
    fields = _receipt_row_values(lines, labels)
    for key in ("From account", "To account", "To account name", "Bank", "Description"):
        if key not in fields:
            continue
        cleaned = _scrub_ntb_watermark_glue(fields[key])
        if cleaned:
            fields[key] = cleaned
        else:
            fields.pop(key, None)
    amount, fee, total = _extract_amounts(lines)
    if amount is not None:
        fields["Amount"] = f"{amount:,.2f}"
    date = fields.get("Date", "")
    time_value = fields.get("Time", "")
    date_parsed = _parse_datetime(date)
    if not date_parsed:
        date_candidates = []
        for anchor in lines:
            if _norm_label(anchor.text) != "date":
                continue
            top = min(point[1] for point in anchor.box)
            bottom = max(point[1] for point in anchor.box)
            right = max(point[0] for point in anchor.box)
            for line in lines:
                text = line.text.strip()
                if min(point[0] for point in line.box) < right - 10:
                    continue
                if max(top, min(p[1] for p in line.box)) >= min(bottom, max(p[1] for p in line.box)):
                    continue
                if re.search(r"\d\s*:\s*\d", text) or not _parse_datetime(text):
                    continue
                date_candidates.append((abs(_line_center_y(line.box) - _line_center_y(anchor.box)), line))
        if date_candidates:
            date = min(date_candidates, key=lambda candidate: candidate[0])[1].text.strip()
            fields["Date"] = date
            date_parsed = _parse_datetime(date)
    # The receipt repeats the date and time below the transaction details.
    # A watermark or a misplaced box can make the Date row pick up the fee;
    # only use a valid footer timestamp after the detail rows as a fallback.
    footer_dt = None
    footer_date = None
    anchor_ys = [
        _line_center_y(line.box) for line in lines
        if _norm_label(line.text) in {"referencenumber", "status", "description"}
    ]
    if anchor_ys:
        footer_pattern = re.compile(
            r"(?i)^\s*(\d{1,2}\s*-\s*(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)"
            r"\s*-\s*\d{4})\s+(\d{1,2}:\d{2}(?::\d{2})?\s*(?:am|pm)?)\s*$"
        )
        for line in reversed(_sorted_by_y(lines)):
            if _line_center_y(line.box) <= max(anchor_ys):
                continue
            match = footer_pattern.fullmatch(line.text)
            if not match:
                continue
            candidate_date = re.sub(r"\s*-\s*", "-", match.group(1))
            parsed = _parse_datetime(f"{candidate_date} {match.group(2)}")
            if parsed:
                footer_date, footer_dt = candidate_date, parsed
                break
    if not date_parsed:
        fields.pop("Date", None)
        if footer_dt:
            fields["Date"] = footer_date
            fields["Time"] = datetime.fromisoformat(footer_dt).strftime("%H:%M")
            date, time_value = fields["Date"], fields["Time"]
            date_parsed = _parse_datetime(date)
    dt = _parse_datetime(f"{date} {time_value}") if date_parsed and time_value else None
    if footer_dt and date_parsed and footer_dt[:10] == date_parsed[:10]:
        # The footer includes AM/PM, which disambiguates a 12-hour Time row.
        footer_time = datetime.fromisoformat(footer_dt)
        if not dt or dt[11:16] == footer_dt[11:16] or time_value.lstrip("0") == footer_time.strftime("%I:%M").lstrip("0"):
            dt = footer_dt
    if dt:
        fields["Date & Time"] = dt.replace("T", " ")
    reference = fields.get("Reference number")
    if reference:
        reference = _NTB_REFERENCE_WATERMARK_PREFIX.sub("", reference).strip()
        fields["Reference number"] = reference
    if reference:
        fields["Payment Reference"] = reference
        fields["Transaction Reference"] = reference
    if fields.get("Description"):
        fields["Remarks"] = fields["Description"]
    return RepaymentResult(
        success=bool(amount is not None or fields.get("To account")),
        doc_type="fund_transfer_receipt", bank="ntb", status=_detect_status(" ".join(line.text for line in lines)),
        payer=PartyOut(account=fields.get("From account")),
        payee=PartyOut(name=fields.get("To account name"), account=fields.get("To account"), bank=fields.get("Bank")),
        amount=amount, fee=fee, total_debit=total, datetime=dt,
        references=ReferencesOut(bank_reference_number=reference, remarks=fields.get("Description")),
        fields=fields,
        lines=[OcrLineOut(text=l.text, confidence=l.confidence, box=l.box) for l in original_lines] if include_lines else [],
    )


def _is_flash_transfer_receipt(lines) -> bool:
    text = " ".join(line.text.lower() for line in lines)
    labels = {_norm_label(line.text) for line in lines}
    return bool(re.search(r"\byou\s+just\s+sent\s+money\s+to\b", text)) and bool(
        re.search(r"\b(?:flash|fash)\b", text)
    ) and {"referencenumber", "bankcharges", "status"}.issubset(labels)


def _extract_flash_transfer_receipt(lines, include_lines: bool) -> RepaymentResult:
    fields = _receipt_row_values(lines, ("Reference Number", "Date", "Bank Charges", "Status", "Type", "Description"))
    amount, fee, total = _extract_amounts(lines)
    if amount is not None:
        fields["Amount"] = f"{amount:,.2f}"
    for line in lines:
        match = re.search(r"(?i)\byou\s+just\s+sent\s+money\s+to\s+(\d{8,14})\b", line.text)
        if match:
            fields["Account Number"] = match.group(1)
            break
    dt = _parse_datetime(fields.get("Date", ""))
    if dt:
        fields["Date & Time"] = dt.replace("T", " ")
    reference = fields.get("Reference Number")
    if reference:
        fields["Payment Reference"] = reference
        fields["Transaction Reference"] = reference
    if fields.get("Description"):
        fields["Remarks"] = fields["Description"]
    return RepaymentResult(
        success=bool(amount is not None or fields.get("Account Number")),
        doc_type="fund_transfer_receipt", bank="flash", status=_detect_status(" ".join(line.text for line in lines)),
        payee=PartyOut(account=fields.get("Account Number")),
        amount=amount, fee=fee, total_debit=total, datetime=dt,
        references=ReferencesOut(bank_reference_number=reference, remarks=fields.get("Description")),
        fields=fields,
        lines=[OcrLineOut(text=l.text, confidence=l.confidence, box=l.box) for l in lines] if include_lines else [],
    )


def _is_dfcc_transfer_receipt(lines) -> bool:
    text = " ".join(line.text.lower() for line in lines)
    labels = {_norm_label(line.text) for line in lines}
    reference_ys = [
        _line_center_y(line.box) for line in lines
        if re.search(r"(?i)\b(?:txn|receiver)\s*ref\b", line.text)
    ]
    footer_bank = any(
        re.search(r"(?i)\b(?:dfcc|fcc)\s*b[a^]nk\b", line.text)
        and reference_ys and _line_center_y(line.box) > min(reference_ys)
        for line in lines
    )
    has_title = bool(re.search(r"\bfund\s+tran(?:sfer|ster)\s+receipt\b", text))
    # The document viewer may cover the title; both reference labels together
    # with a DFCC footer and the From/To sections still identify this layout.
    has_reference_labels = bool(re.search(r"\btxn\s*ref\b", text)) and bool(
        re.search(r"\breceiver\s*ref\b", text)
    )
    return bool(footer_bank) and (has_title or has_reference_labels) and {"from", "to"}.issubset(labels)


def _extract_dfcc_transfer_receipt(lines, include_lines: bool) -> RepaymentResult:
    ordered = _sorted_by_y(lines)
    fields = _build_label_fields(lines, ("Txn Ref", "Receiver Ref"), same_row=True)
    if not fields.get("Txn Ref"):
        for line in sorted(ordered, key=lambda l: float(getattr(l, "confidence", 0.0) or 0.0), reverse=True):
            m = re.search(r"(?i)\btxn\s*ref\s*[:：]?\s*([A-Z0-9-]{4,})", line.text)
            if m:
                fields["Txn Ref"] = m.group(1).strip()
                break
    if not fields.get("Receiver Ref"):
        for line in sorted(ordered, key=lambda l: float(getattr(l, "confidence", 0.0) or 0.0), reverse=True):
            m = re.search(r"(?i)\breceiver\s*ref\s*[:：]\s*(.+)", line.text)
            if m and m.group(1).strip():
                fields["Receiver Ref"] = m.group(1).strip()
                break
    if not fields.get("Receiver Ref"):
        txn_ys = [
            _line_center_y(line.box) for line in ordered
            if re.search(r"(?i)\btxn\s*ref\b", line.text)
        ]
        footer_ys = [
            _line_center_y(line.box) for line in ordered
            if re.search(r"(?i)\b(?:dfcc|fcc)\s*b[a^]nk\b|auto\s*generated\s*receipt", line.text)
        ]
        if txn_ys:
            txn_y = min(txn_ys)
            footer_y = min((y for y in footer_ys if y > txn_y), default=float("inf"))
            # Sinhala label "ලබන්නාගේ යොමුව: <ref>" appears on the line right below Txn Ref.
            sinhala_ref_cands = []
            for line in ordered:
                cy = _line_center_y(line.box)
                if not (txn_y + 5 < cy < footer_y - 5):
                    continue
                if re.search(r"(?i)\btxn\s*ref\b|\bdfcc\b|auto\s*generated", line.text):
                    continue
                m = re.match(r"^[^:：]{1,40}[:：]\s*(.+)$", line.text.strip())
                if m:
                    val = _clean(m.group(1))
                    if len(re.sub(r"[^A-Za-z0-9]", "", val)) >= 2:
                        sinhala_ref_cands.append((float(getattr(line, "confidence", 0.0) or 0.0), val))
            if sinhala_ref_cands:
                fields["Receiver Ref"] = max(sinhala_ref_cands, key=lambda item: item[0])[1]
    amount, fee, total = _extract_amounts(lines)
    if amount is not None:
        fields["Amount"] = f"LKR {amount:,.2f}"

    dt = None
    for line in sorted(ordered, key=lambda l: (_line_center_y(l.box), -float(getattr(l, "confidence", 0.0) or 0.0))):
        if re.search(r"(?i)\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\s*\d", line.text):
            dt = _parse_datetime(line.text)
            if dt:
                fields["Date & Time"] = dt.replace("T", " ")
                break

    from_ys = [_line_center_y(line.box) for line in ordered if _norm_label(line.text) == "from"]
    to_ys = [_line_center_y(line.box) for line in ordered if _norm_label(line.text) == "to"]
    payer_name = payer_account = payee_name = payee_account = payee_bank = None
    if from_ys and to_ys:
        from_y, to_y = min(from_ys), min(to_ys)
        if from_y < to_y:
            end_y = min(
                (_line_center_y(line.box) for line in ordered
                 if re.search(r"(?i)\b(?:txn|receiver)\s*ref\b", line.text)
                 and _line_center_y(line.box) > to_y),
                default=float("inf"),
            )
            payer_name_rows = []
            for line in ordered:
                text = line.text.strip()
                y = _line_center_y(line.box)
                if from_y + 5 < y < to_y - 5:
                    if payer_account is None and re.fullmatch(r"[*xX\s]+\d{2,}", text):
                        payer_account = re.sub(r"\s+", "", text)
                    elif payer_account is None and _clean_person_or_org_name(text):
                        # Multiple OCR variants can produce the same name row.
                        # Keep one candidate per overlapping visual line.
                        top, bottom = min(p[1] for p in line.box), max(p[1] for p in line.box)
                        existing = next((i for i, row in enumerate(payer_name_rows)
                                         if max(top, row[0]) < min(bottom, row[1])), None)
                        if existing is None:
                            payer_name_rows.append((top, bottom, line))
                        elif line.confidence > payer_name_rows[existing][2].confidence:
                            payer_name_rows[existing] = (top, bottom, line)
                elif to_y + 5 < y < end_y - 5:
                    if payee_account is None and re.fullmatch(r"\d{8,14}", text):
                        payee_account = text
                    elif payee_bank is None and re.search(r"(?i)\bbank\b", text):
                        payee_bank = text
                    elif payee_name is None and _clean_person_or_org_name(text):
                        payee_name = text
            if payer_name_rows:
                payer_name = " ".join(row[2].text.strip(" .:") for row in sorted(payer_name_rows, key=lambda row: row[0]))
            if payer_name:
                fields["From"] = payer_name
                fields["Sender's Name"] = payer_name
            if payer_account:
                fields["Sender's Account"] = payer_account
            if payee_name:
                fields["Beneficiary Name"] = payee_name
            if payee_account:
                fields["Beneficiary Account Number"] = payee_account
                fields["Account Number"] = payee_account
            if payee_bank:
                fields["Beneficiary Bank"] = payee_bank
    reference = fields.get("Txn Ref")
    if reference:
        fields["Payment Reference"] = reference
        fields["Transaction Reference"] = reference
    return RepaymentResult(
        success=bool(amount is not None or payee_account),
        doc_type="fund_transfer_receipt", bank="dfcc",
        payer=PartyOut(name=payer_name, account=payer_account),
        payee=PartyOut(name=payee_name, account=payee_account, bank=payee_bank),
        amount=amount, fee=fee, total_debit=total, datetime=dt,
        references=ReferencesOut(transaction_id=reference, receiver_ref=fields.get("Receiver Ref")),
        fields=fields,
        lines=[OcrLineOut(text=l.text, confidence=l.confidence, box=l.box) for l in lines] if include_lines else [],
    )


def _is_combank_eslip_cash_deposit(lines) -> bool:
    text = " ".join(line.text for line in lines)
    labels = {_norm_label(line.text) for line in lines}
    return bool(
        re.search(r"(?i)\be\s*[-–]?\s*slip\s+cash\s+deposit\b", text)
        and re.search(r"(?i)\bcommercial\s*bank\b", text)
        and len(labels & {"banksequencenumber", "depositorsname", "accountnarrationreference"}) >= 2
    )


def _extract_combank_eslip_cash_deposit(lines, include_lines: bool) -> RepaymentResult:
    labels = (
        "Bank Sequence Number", "Depositor's Name", "Deposit Amount", "Account Currency",
        "Account holder's Name", "Account Number", "Account Narration/Reference",
        "Transaction Date/Time", "Status",
    )
    fields = _receipt_row_values(lines, labels)
    # Some engines join the label and its value into one OCR line.
    for line in lines:
        for label in labels:
            if label in fields:
                continue
            value = _value_after_label(line.text, label)
            if value and not _looks_like_label_text(value):
                fields[label] = value

    sequence = re.sub(r"\s+", "", fields.get("Bank Sequence Number", ""))
    if re.fullmatch(r"\d{6,}", sequence):
        fields["Bank Sequence Number"] = sequence
    else:
        fields.pop("Bank Sequence Number", None)
        sequence = None
    account = re.sub(r"\s+", "", fields.get("Account Number", ""))
    if re.fullmatch(r"[\d*xX]{6,}", account):
        fields["Account Number"] = account
    else:
        fields.pop("Account Number", None)
        account = None
    amount = _parse_money(fields.get("Deposit Amount", ""))
    if amount is None or amount >= 50_000_000:
        fields.pop("Deposit Amount", None)
        amount = None
    else:
        fields["Deposit Amount"] = f"{amount:,.2f}"
    dt = _parse_datetime(fields.get("Transaction Date/Time", ""))
    if dt:
        fields["Transaction Date/Time"] = dt.replace("T", " ")
    else:
        fields.pop("Transaction Date/Time", None)
    status = fields.get("Status", "")
    if not re.fullmatch(r"(?i)completed|successful|success|failed|declined|pending", status):
        fields.pop("Status", None)
        status = ""
    narration = fields.get("Account Narration/Reference")
    if narration and _norm_label(narration) not in {"reference", "narration", "accountnarrationreference"}:
        fields["Remarks"] = narration
    else:
        fields.pop("Account Narration/Reference", None)
        narration = None
    return RepaymentResult(
        success=bool(amount is not None or account or sequence),
        doc_type="e_receipt", bank="commercial_bank", status=_detect_status(status),
        payer=PartyOut(name=fields.get("Depositor's Name")),
        payee=PartyOut(name=fields.get("Account holder's Name"), account=account),
        amount=amount, datetime=dt,
        references=ReferencesOut(bank_reference_number=sequence, remarks=narration),
        fields=fields,
        lines=[OcrLineOut(text=l.text, confidence=l.confidence, box=l.box) for l in lines] if include_lines else [],
    )


def _is_combank_digital_deposit(lines) -> bool:
    text = " ".join(line.text.lower() for line in lines)
    return bool(re.search(r"\bdigital\s+receipt\s*[-–]?\s*atm\s*/\s*crm\b", text)) and all(
        re.search(pattern, text)
        for pattern in (r"commercial\s*bank", r"cardless\s*deposit", r"deposit\s*amount")
    )


def _extract_combank_digital_deposit(lines, include_lines: bool) -> RepaymentResult:
    labels = {
        "DATE": "Date", "TIME": "Time", "LOCATION": "Location", "TRACE": "Trace",
        "REFERENCE NUMBER": "Reference Number", "TRANSACTION": "Transaction",
        "ACCOUNT NUMBER": "Account Number", "CUSTOMER NAME": "Customer Name",
        "NARRATION": "Narration", "TRANSACTION STATUS": "Transaction Status",
        "DEPOSIT AMOUNT": "Deposit Amount", "VALUE": "Value (LKR)",
        "NOTES": "Notes", "AMOUNT": "Amount (LKR)",
    }
    fields = {}
    for key, label in labels.items():
        anchors = [line for line in lines if _norm_label(line.text) == _norm_label(label)]
        candidates = []
        for anchor in anchors:
            x = max(point[0] for point in anchor.box)
            top = min(point[1] for point in anchor.box)
            bottom = max(point[1] for point in anchor.box)
            for line in lines:
                if min(point[0] for point in line.box) < x - 10:
                    continue
                other_top = min(point[1] for point in line.box)
                other_bottom = max(point[1] for point in line.box)
                if max(top, other_top) >= min(bottom, other_bottom):
                    continue
                if not line.text.strip() or _looks_like_label_text(line.text):
                    continue
                candidates.append(line)
        if candidates:
            value = max(candidates, key=lambda line: line.confidence).text.strip()
            if key == "ACCOUNT NUMBER":
                value = re.sub(r"\s+", "", value)
                if not re.fullmatch(r"[\d*xX]{4,}", value):
                    continue
            if key in ("CUSTOMER NAME", "NARRATION") and re.fullmatch(
                r"(?i)successful|success|failed", value
            ):
                continue
            fields[key] = value

    for key in ("DEPOSIT AMOUNT", "VALUE", "AMOUNT"):
        if key in fields:
            value = _parse_money(fields[key])
            if value is None or value >= 50_000_000:
                fields.pop(key)
            else:
                fields[key] = f"{value:,.2f}"
    amount = _parse_money(fields.get("DEPOSIT AMOUNT", ""))
    date = fields.get("DATE", "")
    time_value = fields.get("TIME", "")
    dt = _parse_datetime(f"{date} {time_value}") if date and time_value else None
    if dt:
        fields["Date & Time"] = dt.replace("T", " ")
    if fields.get("LOCATION"):
        fields["BRANCH"] = fields["LOCATION"]
    reference = fields.get("REFERENCE NUMBER")
    if reference:
        fields["Payment Reference"] = reference
        fields["Transaction Reference"] = reference
    status = fields.get("TRANSACTION STATUS", "")
    if re.fullmatch(r"(?i)success(?:ful)?", status):
        status = "success"
        fields["TRANSACTION STATUS"] = "SUCCESSFUL"
    else:
        status = None
    return RepaymentResult(
        success=bool(amount is not None or fields.get("ACCOUNT NUMBER") or reference),
        doc_type="digital_cash_deposit_slip",
        status=status,
        bank="commercial_bank",
        payee=PartyOut(name=fields.get("CUSTOMER NAME"), account=fields.get("ACCOUNT NUMBER")),
        amount=amount,
        total_debit=amount,
        datetime=dt,
        trace_no=fields.get("TRACE"),
        references=ReferencesOut(transaction_id=reference),
        fields=fields,
        lines=[OcrLineOut(text=l.text, confidence=l.confidence, box=l.box) for l in lines] if include_lines else [],
    )


def _is_dialog_pay_receipt(lines) -> bool:
    text = " ".join(line.text.lower() for line in lines)
    if bool(re.search(r"\bdialog\s+pay\b", text)) and all(
        re.search(pattern, text)
        for pattern in (r"\btransaction\s+submitted\b", r"\b(?:transfer|total)\s+amount\b", r"\btransaction\s*id\b")
    ):
        return True
    norms = {_norm_label(line.text) for line in lines}
    has_required_rows = (
        {"totalamount", "accountnumber", "dateandtime"}.issubset(norms)
        and bool(norms & {"transactionid", "transactionld"})
        and bool(norms & {"amount", "transferamount"})
        and bool(norms & {"to", "bank"})
    )
    if not has_required_rows:
        return False
    return bool(re.search(r"\b(?:[035cdgs]|dialog)\s*pay\b", text))


def _valid_dialog_pay_value(key: str, value: str) -> bool:
    text = _clean(value)
    if not text or _looks_like_label_text(text):
        return False
    is_money = bool(re.fullmatch(r"(?i)(?:rs\.?|lkr)\s*[\d,.\s]+", text))
    if key in {"To", "Bank", "Account Holder's Name"}:
        return not is_money and not re.fullmatch(r"[\d\s./:-]+", text)
    if key == "Account Number":
        return not is_money and "/" not in text and bool(re.search(r"[\d*Xx]{4,}", text))
    if key == "Date and Time":
        return _parse_datetime(text) is not None
    if key == "Transaction ID":
        return not is_money and "/" not in text and ":" not in text and bool(re.search(r"\d{4,}", text))
    return True


def _repair_dialog_pay_field(lines, key: str, wanted_norms: set) -> Optional[str]:
    key_norms = {"transactionid", "transactionld"} if key == "Transaction ID" else {_norm_label(key)}
    anchors = [ln for ln in lines if _norm_label(ln.text) in key_norms]
    if not anchors:
        return None
    best_line = None
    best_score = None
    for anchor in anchors:
        ay = _line_center_y(anchor.box)
        ah = max(p[1] for p in anchor.box) - min(p[1] for p in anchor.box)
        arx = max(p[0] for p in anchor.box)
        tol = max(45.0, ah * 1.3)
        for cand in lines:
            if cand is anchor or min(p[0] for p in cand.box) < arx - 20:
                continue
            if _norm_label(cand.text) in wanted_norms:
                continue
            cleaned = _clean(cand.text)
            if not _valid_dialog_pay_value(key, cleaned):
                continue
            dy = abs(_line_center_y(cand.box) - ay)
            if dy > tol:
                continue
            score = (dy, -cand.confidence)
            if best_line is None:
                best_line = cand
                best_score = score
            elif _boxes_overlap_same_row(best_line.box, cand.box):
                if cand.confidence > best_line.confidence:
                    best_line = cand
                    best_score = score
            elif score < best_score:
                best_line = cand
                best_score = score
    return _clean(best_line.text) if best_line else None


def _extract_dialog_pay_receipt(lines, include_lines: bool) -> RepaymentResult:
    labels = (
        "Total Amount", "Transfer Amount", "Amount", "Payment Method", "Bank", "To", "Account Number",
        "Account Holder's Name", "Date and Time", "Remarks", "Transaction ID",
    )
    fields = _build_label_fields(lines, labels, same_row=True)
    wanted_norms = {_norm_label(lbl) for lbl in labels} | {"transactionld"}
    for key in ("To", "Bank", "Account Number", "Account Holder's Name", "Date and Time", "Transaction ID"):
        cur = fields.get(key)
        if not cur or not _valid_dialog_pay_value(key, cur):
            repaired = _repair_dialog_pay_field(lines, key, wanted_norms)
            if repaired:
                fields[key] = repaired
            elif cur and not _valid_dialog_pay_value(key, cur):
                fields.pop(key, None)
    if fields.get("Bank"):
        fields["Bank"] = re.sub(r"(?i)\bsampath\s*bank\s*plc\b", "Sampath Bank PLC", fields["Bank"])
    amount, fee, total = _extract_amounts(lines)
    if amount is None and fields.get("Amount"):
        amount = _parse_money(fields["Amount"])
    if total is None and fields.get("Total Amount"):
        total = _parse_money(fields["Total Amount"])
    if amount is None and total is not None:
        amount = total
    dt = _parse_datetime(fields.get("Date and Time", ""))
    if dt:
        fields["Date & Time"] = dt.replace("T", " ")
    fields["Transaction Status"] = "Submitted"
    reference = fields.get("Transaction ID")
    if reference:
        fields["Payment Reference"] = reference
        fields["Transaction Reference"] = reference
    return RepaymentResult(
        success=bool(amount is not None or fields.get("Account Number")),
        doc_type="fund_transfer_receipt",
        bank="dialog_pay",
        payee=PartyOut(
            name=fields.get("Account Holder's Name"),
            account=fields.get("Account Number"),
            bank=fields.get("Bank") or fields.get("To"),
        ),
        amount=amount,
        fee=fee,
        total_debit=total,
        datetime=dt,
        references=ReferencesOut(transaction_id=reference),
        fields=fields,
        lines=[OcrLineOut(text=l.text, confidence=l.confidence, box=l.box) for l in lines] if include_lines else [],
    )


def _is_seylan_cash_deposit(lines) -> bool:
    text = " ".join(line.text.lower() for line in lines)
    if not re.search(r"\bseylan\b", text):
        return False
    if not re.search(r"\bcash\s+[do]eposit\b", text):
        return False
    norms = {_norm_label(line.text) for line in lines}
    cues = (
        "accountdetails" in norms or bool(re.search(r"\baccount\s+details\b", text)),
        "totaldeposit" in norms
        or bool(re.search(r"\btotal\s+de[bpn]osit\b", text))
        or any(
            re.fullmatch(r"(?:t?otal|tal|[il1|])?de[bpn]osit", _norm_label(ln.text))
            for ln in lines
        ),
        bool(re.search(r"\bde[mn]o[ms]?inations?\b", text)),
        "cdmid" in norms
        or "cdm id" in text
        or "seq" in norms
        or "atm" in norms
        or "ref" in norms
        or bool(re.search(r"(?:tran)?saction\s*no\b", text)),
    )
    return sum(cues) >= 2


def _is_combank_cdm_cash_deposit(lines) -> bool:
    """Commercial Bank CDM CASH DEPOSIT slip (DATE/TIME, CDM ID, TRANSACTION NO, Total Deposit)."""
    text = " ".join(line.text.lower() for line in lines)
    if not re.search(r"\b(?:comm?ercial\s*bank|mercial\s*bank)\b", text):
        return False
    if any(
        marker in text
        for marker in (
            "cardless deposit",
            "caroless deposit",
            "cash deposit cardless",
            "cash credit slip",
            "e-slip",
            "digital receipt",
        )
    ):
        return False
    if not re.search(r"\bcash\s+[do]eposit\b", text):
        return False
    norms = {_norm_label(line.text) for line in lines}
    cues = (
        "accountdetails" in norms or "account details" in text,
        "totaldeposit" in norms or bool(re.search(r"\btotal\s+de[pb]osit\b", text)),
        "cdmid" in norms or "cdm id" in text,
        "transactionno" in norms or "transaction no" in text,
        "amountdenominations" in norms or "denominations" in text,
    )
    return sum(cues) >= 2


def _extract_cdm_cash_deposit_receipt(lines, bank: str, include_lines: bool) -> RepaymentResult:
    """Extract Seylan / Commercial Bank CDM CASH DEPOSIT slips sharing the Total Deposit layout."""
    fields = {}
    if bank == "seylan_bank":
        base_labels = ("SEQ#", "ATM", "REF#", "TRANSACTION NO", "ACC NO", "NAME")
    else:
        base_labels = ("BRANCH", "CDM ID", "TRANSACTION NO", "CONTACT NO", "ACC. NO", "ACC NO", "NAME")
    for label in base_labels:
        value = _match_label_value(lines, [label])
        if value:
            key = "ACC NO" if label == "ACC. NO" else label
            fields.setdefault(key, value.lstrip(":： ").strip())

    def right_values(label_variants, pattern, *, prefer_confidence: bool = False, strip_prefix: str = "", sibling_labels=(), norm_targets_override=None):
        norm_targets = norm_targets_override if norm_targets_override is not None else {_norm_label(lbl) for lbl in label_variants}
        sibling_norms = {_norm_label(lbl) for lbl in sibling_labels} - norm_targets
        sibling_anchors = []
        for line in lines:
            if _norm_label(line.text) not in sibling_norms:
                continue
            sdx = line.box[1][0] - line.box[0][0]
            sslope = (
                max(-0.2, min(0.2, (line.box[1][1] - line.box[0][1]) / sdx))
                if abs(sdx) > 40
                else 0.0
            )
            sibling_anchors.append((_line_center_x(line.box), _line_center_y(line.box), sslope))
        matches = []
        for anchor in lines:
            if _norm_label(anchor.text) not in norm_targets:
                continue
            left = min(point[0] for point in anchor.box)
            right = max(point[0] for point in anchor.box)
            anchor_cx = _line_center_x(anchor.box)
            center_y = _line_center_y(anchor.box)
            height = max(point[1] for point in anchor.box) - min(point[1] for point in anchor.box)
            anchor_dx = anchor.box[1][0] - anchor.box[0][0]
            anchor_slope = (
                max(-0.2, min(0.2, (anchor.box[1][1] - anchor.box[0][1]) / anchor_dx))
                if abs(anchor_dx) > 40
                else 0.0
            )
            for line in lines:
                if line is anchor:
                    continue
                line_cx = _line_center_x(line.box)
                if line_cx <= anchor_cx or min(point[0] for point in line.box) < max(left + (right - left) * 0.5, right - max(25.0, height * 0.4)):
                    continue
                line_cy = _line_center_y(line.box)
                expected_y = center_y + anchor_slope * (line_cx - anchor_cx)
                dy = min(abs(line_cy - center_y), abs(line_cy - expected_y))
                # Do not steal a value that sits vertically closer to a neighboring left-column label.
                if any(
                    min(abs(line_cy - sy), abs(line_cy - (sy + sslope * (line_cx - sx)))) + 2.0 < dy
                    for sx, sy, sslope in sibling_anchors
                    if sx < line_cx
                ):
                    continue
                cleaned = line.text.strip().lstrip(":： ").strip()
                if strip_prefix:
                    cleaned = re.sub(strip_prefix, "", cleaned, flags=re.IGNORECASE).strip()
                if dy <= max(30.0, height * 1.5) and re.fullmatch(pattern, cleaned, re.IGNORECASE):
                    if prefer_confidence:
                        key = (dy > max(20.0, height * 0.55), -line.confidence, dy)
                    else:
                        key = (dy, -line.confidence)
                    matches.append((key, cleaned))
        return [value for _, value in sorted(matches)]

    if bank == "seylan_bank":
        seylan_hdr_labels = ("DATE/TIME", "SEQ#", "ATM", "REF#", "CDM ID", "TRANSACTION NO")
        seq_ids = right_values(["SEQ#"], r"\d{3,12}", sibling_labels=seylan_hdr_labels)
        if seq_ids:
            fields["SEQ#"] = seq_ids[0]
        elif fields.get("SEQ#") and (
            ":" in fields["SEQ#"]
            or re.search(r"\d{1,2}[./-]\d{1,2}[./-]\d{2,4}", fields["SEQ#"])
            or not re.search(r"\d{3,}", fields["SEQ#"])
        ):
            fields.pop("SEQ#", None)

        atms = [
            v for v in right_values(["ATM"], r"[A-Z0-9]{4,16}", prefer_confidence=True, sibling_labels=seylan_hdr_labels)
            if not _looks_like_label_text(v) and _norm_label(v) not in {"atm", "ref", "seq", "datetime"}
        ]
        if atms:
            fields["ATM"] = atms[0]
        elif fields.get("ATM") and (
            _looks_like_label_text(fields["ATM"]) or _norm_label(fields["ATM"]) in {"atm", "ref", "seq", "datetime"}
        ):
            fields.pop("ATM", None)

        refs = [
            v for v in right_values(["REF#"], r"[A-Z0-9]{6,20}", prefer_confidence=True, sibling_labels=seylan_hdr_labels)
            if v != fields.get("ATM")
        ]
        if refs:
            fields["REF#"] = refs[0]
    else:
        branches = right_values(["BRANCH"], r"[A-Za-z][A-Za-z .-]{1,30}", prefer_confidence=True)
        if branches:
            fields["BRANCH"] = branches[0]
        contacts = right_values(["CONTACT NO"], r"0\d{8,11}", prefer_confidence=True)
        if contacts:
            fields["CONTACT NO"] = contacts[0]
        ref_vals = [
            v for v in right_values(
                ["REFERENCE"],
                r"[A-Za-z0-9][A-Za-z0-9 /._-]{0,39}",
                prefer_confidence=True,
                sibling_labels=("CONTACT NO", "TRANSACTION NO", "ACCOUNT DETAILS"),
            )
            if v != fields.get("CONTACT NO")
            and v != fields.get("TRANSACTION NO")
            and not _looks_like_label_text(v)
        ]
        if ref_vals:
            fields["REFERENCE"] = ref_vals[0]

    txns = right_values(["TRANSACTION NO"], r"\d{8,24}", prefer_confidence=True)
    if not txns:
        txns = right_values(["NSACTION NO", "SACTION NO", "ACTION NO"], r"\d{8,24}", prefer_confidence=True)
    if not txns:
        inline_txns = []
        for line in lines:
            m = re.search(
                r"(?i)(?:tran|ns|s)?action\s*no\.?\s*[:：]?\s*(\d{8,24})\b",
                line.text.strip(),
            )
            if m:
                inline_txns.append((-line.confidence, m.group(1)))
        if inline_txns:
            txns = [val for _, val in sorted(inline_txns)]
    if txns:
        fields["TRANSACTION NO"] = txns[0]
    elif fields.get("TRANSACTION NO") and not re.fullmatch(r"\d{6,24}", fields["TRANSACTION NO"]):
        digits = re.search(r"\b(\d{8,24})\b", fields["TRANSACTION NO"])
        if digits:
            fields["TRANSACTION NO"] = digits.group(1)
        else:
            fields.pop("TRANSACTION NO", None)

    cdm_ids = [
        v for v in right_values(["CDM ID"], r"[A-Z0-9]{4,16}", prefer_confidence=True)
        if v != fields.get("TRANSACTION NO") and not re.fullmatch(r"\d{13,}", v)
    ]
    if cdm_ids:
        fields["CDM ID"] = cdm_ids[0]
    else:
        cdm_val = _match_label_value(lines, ["CDM ID"])
        if cdm_val:
            cdm_clean = cdm_val.lstrip(":： ").strip()
            if not re.search(r"\d{2,4}[./-]\d{1,2}[./-]\d{2,4}|\d{1,2}:\d{2}", cdm_clean):
                fields["CDM ID"] = cdm_clean

    acc_vals = right_values(
        ["ACC NO", "ACC. NO", "ACC"],
        r"[\d*xX]{6,20}",
        prefer_confidence=True,
        strip_prefix=r"^(?:ACC\.?\s*)?NO\.?\s*[:：]?\s*",
    )
    if not acc_vals:
        for line in lines:
            m = re.match(
                r"(?i)^\s*(?:acc\.?\s*no\.?\s*[:：]?|no\.?\s*[:：]?)\s*([\d*xX]{6,20})\s*$",
                line.text.strip(),
            )
            if m:
                val = m.group(1)
                if re.match(r"(?i)^\s*acc", line.text) or re.search(r"[*xX]{3,}", val):
                    acc_vals.append(val)
    if acc_vals:
        fields["ACC NO"] = acc_vals[0]

    names = [
        v for v in right_values(["NAME"], r"[A-Za-z][A-Za-z0-9 .,&'()-]{2,}", prefer_confidence=True)
        if not _looks_like_label_text(v) and not re.search(r"\d{6,}", v)
    ]
    if not names and bank == "seylan_bank":
        acc_ys = [
            _line_center_y(line.box)
            for line in lines
            if "accountdetails" in _norm_label(line.text)
            or (fields.get("ACC NO") and fields["ACC NO"] in line.text)
        ]
        denom_ys = [
            _line_center_y(line.box)
            for line in lines
            if re.search(r"\bde[mn]o[ms]?inations?\b", line.text.lower())
            or re.fullmatch(r"(?:total|[il1|])?de[bpn]osit", _norm_label(line.text))
        ]
        if acc_ys:
            top_y = max(acc_ys)
            bot_y = min(denom_ys) if denom_ys else float("inf")
            name_candidates = []
            for line in lines:
                cy = _line_center_y(line.box)
                if not (top_y < cy < bot_y):
                    continue
                cleaned = line.text.strip().lstrip(":： ").strip()
                if (
                    re.fullmatch(r"[A-Za-z][A-Za-z0-9 .,&'()-]{2,}", cleaned)
                    and not _looks_like_label_text(cleaned)
                    and not re.search(r"\d{6,}", cleaned)
                    and not re.search(r"(?:account\s*details|de[mn]o[ms]?inations?|total\s*de[bpn]osit)", cleaned, re.I)
                ):
                    name_candidates.append((not _looks_like_lak_artha_name(cleaned), -line.confidence, cleaned))
            if name_candidates:
                names = [sorted(name_candidates)[0][2]]
    if names:
        fields["NAME"] = names[0]

    dt_labels = ["DATE/TIME"]
    dt_full = right_values(
        dt_labels,
        r"\d{2,4}[./-]\d{1,2}[./-]\d{2,4}\s*(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?",
        prefer_confidence=True,
    )
    dates = right_values(dt_labels, r"\d{1,4}[./-]\d{1,2}[./-]\d{2,4}", prefer_confidence=True)
    times = right_values(dt_labels, r"(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?", prefer_confidence=True)
    if not dt_full and not dates:
        clipped_dt_labels = ["ATE/TIME", "TE/TIME", "E/TIME"]
        dt_full = right_values(
            clipped_dt_labels,
            r"\d{2,4}[./-]\d{1,2}[./-]\d{2,4}\s*(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?",
            prefer_confidence=True,
        )
        dates = right_values(clipped_dt_labels, r"\d{1,4}[./-]\d{1,2}[./-]\d{2,4}", prefer_confidence=True)
        times = right_values(clipped_dt_labels, r"(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?", prefer_confidence=True)
    if dt_full:
        dt = _parse_datetime(dt_full[0])
    elif dates and times:
        dt = _parse_datetime(f"{dates[0]} {times[0]}")
    elif dates:
        dt = _parse_datetime(dates[0])
    else:
        dt = None
    if dt:
        fields["Date & Time"] = dt.replace("T", " ")

    if (
        bank == "seylan_bank"
        and not fields.get("CDM ID")
        and not fields.get("SEQ#")
        and not fields.get("ATM")
        and fields.get("TRANSACTION NO")
        and dt
    ):
        dt_ys = [
            _line_center_y(line.box)
            for line in lines
            if re.search(r"\d{2,4}[./-]\d{1,2}[./-]\d{2,4}\s*(?:[01]?\d|2[0-3]):[0-5]\d", line.text)
        ]
        txn_ys = [
            _line_center_y(line.box)
            for line in lines
            if fields["TRANSACTION NO"] in line.text
        ]
        if dt_ys and txn_ys:
            top_y, bot_y = min(dt_ys), max(txn_ys)
            cdm_between = [
                (-line.confidence, line.text.strip())
                for line in lines
                if top_y < _line_center_y(line.box) < bot_y
                and re.fullmatch(r"\d{6,10}", line.text.strip())
            ]
            if cdm_between:
                fields["CDM ID"] = sorted(cdm_between)[0][1]

    # 支持 "5 - Rs. 9,000.00" 或 "Rs. 9,000.00" 或同行 "Total Deposit: 5 - Rs. 9,000.00"
    total_pattern = r"(?:\d+\s*[-–]\s*)?(?:r[sc]\.?\s*|lkr\s*)?\d[\d,. ]*[.,]\s*\d{2}"
    totals = right_values(
        ["TOTAL DEPOSIT", "Total Deposit"],
        total_pattern,
        prefer_confidence=True,
    )
    if not totals:
        clipped_total_norms = {
            _norm_label(line.text)
            for line in lines
            if re.fullmatch(r"(?:t?otal|tal|[il1|])?de[bpn]osit", _norm_label(line.text))
        }
        if clipped_total_norms:
            totals = right_values(
                [],
                total_pattern,
                prefer_confidence=True,
                norm_targets_override=clipped_total_norms,
            )
    if not totals:
        spaced_totals = right_values(
            ["TOTAL DEPOSIT", "Total Deposit"],
            r"(?:\d+\s*[-–]\s*)?(?:r[sc]\.?\s*|lkr\s*)?\d[\d,]*\s+\d{2}",
            prefer_confidence=True,
        )
        totals = [re.sub(r"\s+(\d{2})$", r".\1", spaced_totals[0])] if spaced_totals else []
    if not totals:
        inline_tot = _match_label_value(lines, ["TOTAL DEPOSIT"])
        if inline_tot:
            totals = [inline_tot]
    amount = None
    if totals:
        tot_clean = re.sub(r"^\s*\d+\s*[-–]\s*", "", totals[0])
        amount = _parse_money(tot_clean)
    if amount is not None and 0 < amount < 50_000_000:
        fields["TOTAL DEPOSIT"] = f"{amount:,.2f}"
    else:
        amount = None
    status = _detect_status(" ".join(line.text for line in lines))
    if status == "success":
        fields["TRANSACTION STATUS"] = "SUCCESSFUL"
    ref = fields.get("REF#") or fields.get("TRANSACTION NO")
    if ref:
        fields.setdefault("Payment Reference", ref)
        fields.setdefault("Transaction Reference", ref)
    return RepaymentResult(
        success=bool(amount is not None or fields.get("ACC NO")),
        doc_type="cash_deposit_slip",
        status=status,
        bank=bank,
        payee=PartyOut(name=fields.get("NAME"), account=fields.get("ACC NO")),
        amount=amount,
        total_debit=amount,
        datetime=dt,
        branch=fields.get("BRANCH"),
        terminal_id=fields.get("CDM ID") or fields.get("ATM"),
        references=ReferencesOut(transaction_id=ref),
        fields=fields,
        lines=[OcrLineOut(text=l.text, confidence=l.confidence, box=l.box) for l in lines] if include_lines else [],
    )


def _extract_seylan_cash_deposit(lines, include_lines: bool) -> RepaymentResult:
    return _extract_cdm_cash_deposit_receipt(lines, "seylan_bank", include_lines)


def _extract_combank_cdm_cash_deposit(lines, include_lines: bool) -> RepaymentResult:
    return _extract_cdm_cash_deposit_receipt(lines, "commercial_bank", include_lines)


def _is_paymaster_transfer_receipt(lines) -> bool:
    text = " ".join(line.text.lower() for line in lines)
    return bool(re.search(r"\bpay\s*master\b", text)) and all(
        re.search(pattern, text)
        for pattern in (r"\bmoney\s+transfer\b", r"\breceipt\b", r"\btotal\s+paid\b")
    )


def _extract_paymaster_transfer_receipt(lines, include_lines: bool) -> RepaymentResult:
    labels = (
        "Receipt", "Date", "Reference No", "From", "Reference note",
        "Relerence note", "Reterence note", "Transfer Amount", "Service Fee", "Total Paid",
    )
    fields = _build_label_fields(lines, labels, same_row=True)
    for variant in ("Relerence note", "Reterence note"):
        value = fields.pop(variant, None)
        if value and not fields.get("Reference note"):
            fields["Reference note"] = value

    amount, fee, total = _extract_amounts(lines)
    account = _match_label_value(lines, ["Account No"])
    if account and re.fullmatch(r"\d{8,14}", account):
        fields["Account No"] = account
        fields["Beneficiary Account Number"] = account
        ordered = _sorted_by_y(lines)
        for index, line in enumerate(ordered):
            if line.text.strip() != account:
                continue
            name = _value_below(index, ordered, line)
            if name and re.search(r"[A-Za-z]{2}", name) and not re.search(r"(?i)bank|receipt", name):
                fields["Beneficiary Name"] = name
                name_line = next((item for item in ordered if item.text.strip() == name), None)
                if name_line is not None:
                    bank = _value_below(ordered.index(name_line), ordered, name_line)
                    if bank and re.search(r"(?i)\bbank\b", bank):
                        fields["Beneficiary Bank"] = bank
            break
    else:
        account = None

    # Receipt "From" is a masked account. Preserve masking when OCR sees it.
    fields.pop("From", None)
    for label in lines:
        if _norm_label(label.text) != "from":
            continue
        ly = _line_center_y(label.box)
        candidates = [
            line for line in lines
            if re.fullmatch(r"\s*[*xX]+\s*\d{2,}\s*", line.text)
            and min(p[0] for p in line.box) > max(p[0] for p in label.box)
            and abs(_line_center_y(line.box) - ly) < 30
        ]
        if candidates:
            fields["From"] = max(candidates, key=lambda line: line.confidence).text.strip()
            break

    date_value = fields.get("Date", "")
    dt = _parse_datetime(date_value)
    if dt:
        fields["Date & Time"] = dt.replace("T", " ")
    ref = fields.get("Reference No")
    if ref:
        fields["Payment Reference"] = ref
        fields["Transaction Reference"] = ref
    return RepaymentResult(
        success=bool(amount is not None or account),
        doc_type="fund_transfer_receipt",
        bank="pay_master",
        payer=PartyOut(account=fields.get("From")),
        payee=PartyOut(name=fields.get("Beneficiary Name"), account=account, bank=fields.get("Beneficiary Bank")),
        amount=amount,
        fee=fee,
        total_debit=total,
        datetime=dt,
        references=ReferencesOut(transaction_id=ref, remarks=fields.get("Reference note")),
        fields=fields,
        lines=[OcrLineOut(text=l.text, confidence=l.confidence, box=l.box) for l in lines] if include_lines else [],
    )


def _is_ndb_receipt(lines) -> bool:
    text = " ".join(line.text.lower() for line in lines)
    if not re.search(r"\bnational\s+development\s+bank\b|\bndb\s*bank\b", text):
        return False
    if not (re.search(r"\bpay\s+from\b", text) and re.search(r"\breceipt\s+id\b", text)):
        return False
    if re.search(r"\bpay\s+to\b", text):
        return True
    extra = (
        r"\bbank\s+name\b",
        r"\bservice\s+charge\b",
        r"\bbeneficiary\s+remarks\b",
        r"\btransaction\s+status\b",
    )
    return sum(bool(re.search(p, text)) for p in extra) >= 2


def _extract_ndb_receipt(lines, include_lines: bool) -> RepaymentResult:
    labels = (
        "Pay To", "Bank Name", "Pay From", "Service Charge", "Date & Time",
        "Receipt ID", "Beneficiary Remarks", "Transaction Status",
    )
    fields = _build_label_fields(lines, labels, same_row=True)
    amount_candidates = []
    for anchor in lines:
        if _norm_label(anchor.text) != "amount":
            continue
        ax = _line_center_x(anchor.box)
        ay = _line_center_y(anchor.box)
        ah = max(p[1] for p in anchor.box) - min(p[1] for p in anchor.box)
        for ln in lines:
            if ln is anchor:
                continue
            cy = _line_center_y(ln.box)
            cx = _line_center_x(ln.box)
            if 0 < cy - ay <= max(160.0, ah * 4.5) and abs(cx - ax) <= 200.0:
                txt = ln.text.strip()
                m = re.fullmatch(r"(?i)(?:(?:l?kr|rs\.?)\s*)?(\d[\d,. ]*)", txt)
                if m:
                    has_curr = bool(re.match(r"(?i)^(?:lkr|rs\.?|kr)\b", txt))
                    has_dec = bool(re.search(r"[.,]\d{2}$", txt.replace(" ", "")))
                    if has_curr or has_dec:
                        val = _parse_money(m.group(1))
                        if val is not None and 0 < val < 50_000_000:
                            full_curr = bool(re.match(r"(?i)^(?:lkr|rs\.?)", txt))
                            amount_candidates.append((full_curr, has_dec, ln.confidence, val))
    amount = None
    if amount_candidates:
        amount = max(amount_candidates)[3]
    else:
        amount_text = _match_label_value(lines, ["Amount"])
        if amount_text and re.fullmatch(
            r"(?i)\s*(?:(?:l?kr|rs\.?)\s*)?\d[\d,. ]*\s*", amount_text
        ):
            candidate = _parse_money(amount_text)
            if candidate is not None and 0 < candidate < 50_000_000:
                amount = candidate
    if amount is not None:
        fields["Amount"] = f"{amount:,.2f}"

    pay_to = fields.get("Pay To", "")
    if not pay_to:
        # When "Pay To" label itself is clipped (e.g. "Pa"), recover right-column
        # payee name/account lines strictly between the Amount block and Bank Name / Pay From.
        amount_bottom = max(
            (
                max(p[1] for p in ln.box)
                for ln in lines
                if _norm_label(ln.text) == "amount"
                or (
                    re.search(r"(?i)(?:l?kr|rs\.?)\s*\d[\d,.]*", ln.text)
                    and _line_center_y(ln.box) < min(
                        (_line_center_y(x.box) for x in lines if _norm_label(x.text) in {"bankname", "payfrom"}),
                        default=float("inf"),
                    )
                )
            ),
            default=0.0,
        )
        next_anchors = [
            ln for ln in lines
            if _norm_label(ln.text) in {"bankname", "payfrom"}
        ]
        next_top = min((min(p[1] for p in ln.box) for ln in next_anchors), default=float("inf"))
        max_x = max((max(p[0] for p in ln.box) for ln in lines), default=0.0)
        if amount_bottom < next_top < float("inf"):
            pay_to_cands = []
            for ln in _sorted_by_y(lines):
                cy = _line_center_y(ln.box)
                if not (amount_bottom < cy < next_top):
                    continue
                if _line_center_x(ln.box) <= max_x * 0.45:
                    continue
                txt = ln.text.strip()
                if not txt or _looks_like_label_text(txt):
                    continue
                # Deduplicate overlapping OCR detections at nearly the same position
                if any(
                    abs(cy - _line_center_y(prev.box)) < 12.0
                    and abs(_line_center_x(ln.box) - _line_center_x(prev.box)) < 40.0
                    for prev in pay_to_cands
                ):
                    continue
                pay_to_cands.append(ln)
            if pay_to_cands:
                pay_to = " ".join(ln.text.strip() for ln in pay_to_cands)
                fields["Pay To"] = pay_to
    account_match = re.search(r"(?<!\d)\d{8,14}(?!\d)", pay_to)
    account = account_match.group() if account_match else None
    name = pay_to[:account_match.start()].strip() if account_match else pay_to.strip()
    if name:
        fields["Beneficiary Name"] = name
    if account:
        fields["Beneficiary Account Number"] = account

    pay_from = fields.get("Pay From", "")
    masked_match = re.search(r"[\*xX][\*xX\d\s]*\d{2,}", pay_from)
    payer_account = masked_match.group().strip() if masked_match else None
    payer_name = pay_from[masked_match.end():].strip() if masked_match else None
    if not payer_name or not payer_account:
        anchors = [line for line in lines if re.match(r"(?i)^\s*pay\s*from\b", line.text)]
        next_rows = [line for line in lines if _norm_label(line.text) in {"servicecharge", "dateandtime", "receiptid"}]
        for anchor in anchors:
            start = _line_center_y(anchor.box)
            end = min((_line_center_y(line.box) for line in next_rows
                       if _line_center_y(line.box) > start), default=float("inf"))
            height = max(p[1] for p in anchor.box) - min(p[1] for p in anchor.box)
            if not payer_account:
                accounts = []
                for line in lines:
                    if (_line_center_x(line.box) <= _line_center_x(anchor.box)
                            or not start - height <= _line_center_y(line.box) < end):
                        continue
                    text = line.text.strip().strip(":： ")
                    if re.fullmatch(r"(?i)[*x\d][*x\d\s-]*\d{4,}", text):
                        accounts.append(line)
                if accounts:
                    payer_account = max(accounts, key=lambda line: (line.confidence, len(line.text))).text.strip().strip(":： ")
            names = [line for line in lines
                     if start < _line_center_y(line.box) < end
                     and _line_center_x(line.box) > _line_center_x(anchor.box)
                     and re.fullmatch(r"[A-Za-z][A-Za-z .'-]{3,}", line.text.strip())
                     and len(line.text.split()) >= 2
                     and not _looks_like_label_text(line.text)]
            if not payer_name and names:
                payer_name = _clean(min(names, key=lambda line: _line_center_y(line.box)).text)
            if payer_name or payer_account:
                fields["Pay From"] = " ".join(part for part in (payer_account, payer_name) if part)
                break
    if payer_account:
        fields["Payer Account Number"] = payer_account
    if payer_name:
        fields["Payer Name"] = payer_name

    dt = _parse_datetime(fields.get("Date & Time", ""))
    if dt:
        fields["Date & Time"] = dt.replace("T", " ")
    status = _detect_status(" ".join(line.text for line in lines))
    return RepaymentResult(
        success=bool(amount is not None or account),
        doc_type="fund_transfer_receipt",
        status=status,
        bank="ndb",
        payer=PartyOut(name=payer_name, account=payer_account),
        payee=PartyOut(name=name or None, account=account, bank=fields.get("Bank Name")),
        amount=amount,
        datetime=dt,
        fields=fields,
        references=ReferencesOut(transaction_id=fields.get("Receipt ID"), remarks=fields.get("Beneficiary Remarks")),
        lines=[OcrLineOut(text=l.text, confidence=l.confidence, box=l.box) for l in lines] if include_lines else [],
    )


def _is_sampath_cash_deposit(lines) -> bool:
    text = " ".join(line.text.lower() for line in lines)
    if not re.search(r"\bsampath\s+bank\b", text):
        # Motion-blurred sideways Sampath ATM receipts may drop the header word
        # "Sampath Bank" while preserving Sampath's unique cardless ATM anchors.
        other_bank = re.search(
            r"\b(?:commercial\s+bank|seylan|bank\s+of\s+ceylon|people'?s\s+bank|hatton\s+national|hnb|nsb|dfcc|ndb|ntb)\b",
            text,
        )
        has_sampath_ref = bool(re.search(r"(?<![a-z])a\d{7}20\d{12}-\d{2}\b|\ba\d{7}\d{14}-\d{2}\b", text))
        has_trx = bool(re.search(r"\b(?:trx|tra)\s*(?:id|10|1d)\b", text))
        has_atm = bool(re.search(r"\batm\s*(?:id|10|1d)\b|\ba\d{7}\b", text))
        return (
            not other_bank
            and bool(re.search(r"\bcardless\s*cash\s*dep[ou]?[sz]?it\b", text))
            and (has_trx or has_sampath_ref)
            and has_atm
            and bool(re.search(r"\btotal(?:\b|(?=\s*(?:lkr|rs\.?|\d)))", text))
            and bool(re.search(r"\bstatus(?:\b|(?=\s*[:：]?\s*(?:success|fail|pending)))", text))
        )
    if re.search(r"\bcardless\s+(?:cash\s+)?deposit\b", text):
        return True
    # On a worn receipt the deposit word can be obscured. Require the bank,
    # cardless transaction and several distinct ATM receipt labels together.
    markers = (r"\btransaction\b", r"\batm\s*id\b", r"\btrx\s*id\b",
               r"\btotal\b", r"\bstatus\b", r"\bremark\b")
    if bool(re.search(r"\bcardless\b", text)) and sum(bool(re.search(p, text)) for p in markers) >= 4:
        return True
    # When OCR misses the "CARDLESS CASH DEPOSIT" value altogether while keeping
    # Sampath Bank and ATM deposit anchors (ATM ID / TRX ID / DENOM / REFNO).
    atm_markers = (
        r"\batm\s*id\b", r"\btrx\s*id\b", r"\bdenom\b", r"\brefn[o0]\b",
        r"\btransaction\b", r"\bcustomer\s*name\b", r"\baccount\s*number\b",
        r"\btotal\b", r"\bstatus\b", r"\bremark\b",
    )
    has_atm_anchor = bool(
        re.search(r"\batm\s*id\b", text)
        or re.search(r"\btrx\s*id\b", text)
        or re.search(r"\bdenom\b", text)
        or re.search(r"(?<![a-z])a\d{7}20\d{12}-\d{2}\b", text)
    )
    return (
        "vishwa" not in text
        and has_atm_anchor
        and sum(bool(re.search(p, text)) for p in atm_markers) >= 6
    )


def _sampath_identifier_candidates(lines, label: str) -> dict[str, float]:
    """Collect identifier readings from the label row, keeping OCR confidence."""
    label_norm = _norm_label(label)
    pattern = r"\d{4,12}" if label == "TRX ID" else r"(?=.*\d)[A-Z0-9]{6,}(?:-[A-Z0-9]+)?"
    candidates: dict[str, float] = {}
    trx_ys = (
        [_line_center_y(line.box) for line in lines if _norm_label(line.text) == "trxid"]
        if label == "ATM ID"
        else []
    )

    def add(text, confidence):
        value = _clean(text).upper()
        if re.fullmatch(pattern, value):
            candidates[value] = max(candidates.get(value, 0.0), float(confidence or 0.0))

    for anchor in lines:
        if label == "TRX ID":
            # OCR often joins the last label character to the first digit.
            joined = re.search(r"(?i)\btrx\s*id\s*[:：]?\s*(\d{4,12})(?!\d)", anchor.text)
            if joined:
                add(joined.group(1), anchor.confidence)
        if label == "REFNO":
            joined = re.search(r"(?i)\brefn[o0]\s*[:：]?\s*([A-Z]\d{21}-\d{2})\b", anchor.text)
            if joined:
                add(joined.group(1), anchor.confidence)
        inline = _value_after_label(anchor.text, label)
        if inline:
            add(inline, anchor.confidence)
        anchor_norm = _norm_label(anchor.text)
        is_atm_ocr = label == "ATM ID" and anchor_norm in {"atm10", "atm1d", "atmio"}
        if (
            anchor_norm != label_norm
            and not (label == "REFNO" and anchor_norm == "refn0")
            and not is_atm_ocr
        ):
            continue
        top = min(point[1] for point in anchor.box)
        bottom = max(point[1] for point in anchor.box)
        right = max(point[0] for point in anchor.box)
        anchor_y = _line_center_y(anchor.box)
        anchor_x = _line_center_x(anchor.box)
        adx = anchor.box[1][0] - anchor.box[0][0]
        slope = (anchor.box[1][1] - anchor.box[0][1]) / adx if adx >= 40 else 0.0
        slope = max(-0.35, min(0.35, slope))
        for value_line in lines:
            if value_line is anchor or min(point[0] for point in value_line.box) < right - 20:
                continue
            value_top = min(point[1] for point in value_line.box)
            value_bottom = max(point[1] for point in value_line.box)
            overlap = min(bottom, value_bottom) - max(top, value_top)
            vy = _line_center_y(value_line.box)
            vx = _line_center_x(value_line.box)
            proj_y = anchor_y + slope * (vx - anchor_x)
            row_h = max(bottom - top, value_bottom - value_top, 20.0)
            sloped_match = abs(slope) >= 0.04 and abs(vy - proj_y) <= 0.55 * row_h
            if overlap < 0.5 * min(bottom - top, value_bottom - value_top) and not sloped_match:
                # A photographed receipt can tilt enough that the distant
                # value box no longer overlaps the short REFNO label box.
                # Use this wider band only for the complete ATM reference.
                value = value_line.text.strip()
                dx = vx - anchor_x
                dy = abs(vy - anchor_y)
                if (label != "REFNO" or not re.fullmatch(r"(?i)A\d{21}-\d{2}", value)
                        or dy > max(bottom - top, 0.18 * dx)):
                    continue
            # On slanted slips, TRX ID's digits can slightly overlap the ATM ID row.
            if label == "ATM ID" and trx_ys and re.fullmatch(r"\d{4,12}", _clean(value_line.text)):
                expected_atm_y = proj_y if abs(slope) >= 0.04 else anchor_y
                expected_trx_offsets = [
                    ty + (slope * (vx - anchor_x) if abs(slope) >= 0.04 else 0.0)
                    for ty in trx_ys
                ]
                if min(abs(vy - ty) for ty in expected_trx_offsets) < abs(vy - expected_atm_y):
                    continue
            add(value_line.text, value_line.confidence)
    return candidates


def _choose_sampath_identifier(
    candidates: dict[str, float],
    *,
    atm_id: str = "",
    prefer_a_refno: bool = False,
    prefer_atm_code: bool = False,
) -> Optional[str]:
    if not candidates:
        return None
    if prefer_atm_code:
        atm_codes = {k: v for k, v in candidates.items() if re.fullmatch(r"[A-Z]\d{6,9}", k)}
        if atm_codes:
            candidates = atm_codes
    # A matching ATM prefix can disambiguate OCR variants, without inventing
    # characters or assuming that every reference must use that prefix.
    matching = [value for value in candidates if atm_id and value.startswith(atm_id)]
    if len(matching) == 1:
        return matching[0]
    if prefer_a_refno:
        a_refs = [value for value in candidates if re.fullmatch(r"A\d{21}-\d{2}", value)]
        if len(a_refs) == 1 and candidates[a_refs[0]] >= max(candidates.values()) - 0.02:
            return a_refs[0]
    ranked = sorted(candidates.items(), key=lambda item: item[1], reverse=True)
    if len(ranked) > 1 and ranked[0][1] - ranked[1][1] < 0.02:
        return None
    return ranked[0][0]


def _sampath_row_values(lines, label: str):
    """Yield OCR values on the same row as an exact Sampath field label."""
    for anchor in lines:
        if _norm_label(anchor.text) != _norm_label(label):
            continue
        top = min(point[1] for point in anchor.box)
        bottom = max(point[1] for point in anchor.box)
        right = max(point[0] for point in anchor.box)
        for other in lines:
            if other is anchor or min(point[0] for point in other.box) < right - 20:
                continue
            value_top = min(point[1] for point in other.box)
            value_bottom = max(point[1] for point in other.box)
            overlap = min(bottom, value_bottom) - max(top, value_top)
            if overlap >= 0.5 * min(bottom - top, value_bottom - value_top):
                yield other


def _sampath_total_value(lines) -> Optional[str]:
    """Find an amount on the TOTAL row without accepting nearby status text."""
    def normalize_total(value) -> Optional[str]:
        text = str(value or "").strip().lstrip(":：").strip()
        if not text:
            return None
        # 保留币种前缀，仅在数字段内把 OCR 常见的 O/o 及粘连数字间的 C/c 还原为 0（如 "LKR 5,OOO.00" / "LKR2.COO.00"）
        m = re.fullmatch(
            r"(?i)((?:lkr|rs\.?)\s*)?(\d[\d,.\sOoCc]*)(?:\s*(lkr|rs\.?))?", text
        )
        if not m:
            return None
        num = m.group(2).replace("O", "0").replace("o", "0")
        num = re.sub(
            r"(?<=[.,\d])[Cc]+|[Cc]+(?=[.,\d])",
            lambda match: "0" * len(match.group(0)),
            num,
        )
        restored = f"{m.group(1) or ''}{num}{(' ' + m.group(3)) if m.group(3) else ''}".strip()
        parsed = _parse_money(restored)
        if parsed is None:
            return None
        # 现金存款总额不可能为 (0, 20) 之间（斯里兰卡最小纸币 20 LKR）；
        # 但允许 0.00 及丢小数点的 "3.00000" 交由后续面额表兜底还原。
        compact_num = re.sub(r"\s+", "", num)
        if 0 < parsed < 20 and not re.fullmatch(r"\d{1,3}[.,]\d{3}00", compact_num):
            return None
        return restored

    candidates = []
    for anchor in lines:
        inline = _value_after_label(anchor.text, "TOTAL")
        if inline is None:
            glued = re.match(
                r"(?i)^\s*total\s*[:：]?\s*((?:lkr|rs\.?)\s*\d[\d,.\sOoCc]*)(?:\s*(?:lkr|rs\.?))?\s*$",
                anchor.text.strip(),
            )
            inline = glued.group(1) if glued else None
        norm_inline = normalize_total(inline)
        if norm_inline:
            has_fmt = bool(re.search(r"(?i)lkr|rs\.?|[.,]\d{2}", norm_inline))
            candidates.append((0 if has_fmt else 1, 0.0, 0.0, -anchor.confidence, norm_inline))
        norm_anchor = _norm_label(anchor.text)
        if norm_anchor not in {"total", "otal", "tal"}:
            continue
        is_clipped = norm_anchor != "total"
        right = max(point[0] for point in anchor.box)
        anchor_cx = _line_center_x(anchor.box)
        height = max(point[1] for point in anchor.box) - min(point[1] for point in anchor.box)
        for line in lines:
            if line is anchor:
                continue
            if _line_center_x(line.box) <= anchor_cx or min(point[0] for point in line.box) < right - max(30.0, height * 0.6):
                continue
            norm_line = normalize_total(line.text)
            if not norm_line:
                continue
            dx = _line_center_x(line.box) - anchor_cx
            dy = abs(_line_center_y(line.box) - _line_center_y(anchor.box))
            if dy <= max(height, 0.12 * dx):
                has_fmt = bool(re.search(r"(?i)lkr|rs\.?|[.,]\d{2}", norm_line))
                tier = (2 if is_clipped else 0) + (0 if has_fmt else 1)
                candidates.append((tier, dy / max(height, 1), dx / 1000.0, -line.confidence, norm_line))
    return min(candidates)[4] if candidates else None


def _vishwa_source_accounts(lines, label):
    """Find complete account readings close to the Vishwa source-account row."""
    readings = []
    row_labels = {"sourceaccountnumber", "sourceaccount", "amount", "transactionid", "dateandtime"}
    for anchor in lines:
        text = anchor.text.strip()
        inline = _value_after_label(text, label)
        candidates = []
        if inline:
            candidates.append((inline, 0.0, anchor.confidence))
        if _norm_label(text) != _norm_label(label):
            for value, distance, confidence in candidates:
                cleaned = re.sub(r"^\s*\*?\s*[:：]\s*", "", value).strip()
                if re.fullmatch(r"(?i)[*x\d][*x\d\s-]*\d{4,}", cleaned):
                    readings.append((distance, confidence, cleaned))
            continue
        cy = _line_center_y(anchor.box)
        height = max(p[1] for p in anchor.box) - min(p[1] for p in anchor.box)
        right = max(p[0] for p in anchor.box)
        next_y = min((_line_center_y(line.box) for line in lines
                      if _norm_label(line.text) in row_labels and _line_center_y(line.box) > cy + height * 0.5),
                     default=float("inf"))
        for line in lines:
            if line is anchor or min(p[0] for p in line.box) < right - 20:
                continue
            y = _line_center_y(line.box)
            dy = abs(y - cy)
            if dy > max(20, height * 1.0) or y >= (cy + next_y) / 2:
                continue
            value = re.sub(r"^\s*\*?\s*[:：]\s*", "", line.text).strip()
            if re.fullmatch(r"(?i)[*x\d][*x\d\s-]*\d{4,}", value):
                readings.append((dy / max(height, 1), line.confidence, value))
    return readings


def _sampath_consistent_table_sum(lines) -> Optional[float]:
    """Sum Sampath DENOM × QTY = AMOUNT rows when every row is internally consistent."""
    headers = {}
    for line in lines:
        norm = _norm_label(line.text)
        if norm in {"denom", "denon", "enom", "enoh", "jenoh", "xenon"}:
            headers.setdefault("denom", line)
        elif norm in {"qty", "oty", "count"}:
            headers.setdefault("qty", line)
        elif norm == "amount":
            headers.setdefault("amount", line)
    if not all(key in headers for key in ("denom", "qty", "amount")):
        return None
    xs = [_line_center_x(headers[key].box) for key in ("denom", "qty", "amount")]
    if not (xs[0] < xs[1] < xs[2]):
        return None
    table_slope = (_line_center_y(headers["amount"].box) - _line_center_y(headers["denom"].box)) / (xs[2] - xs[0])
    table_slope = max(-0.35, min(0.35, table_slope))
    header_y = max(_line_center_y(line.box) for line in headers.values())
    end_y = min((_line_center_y(line.box) for line in lines
                 if _norm_label(line.text) in {"remark", "mark", "total", "otal", "tal"}
                 and _line_center_y(line.box) > header_y), default=float("inf"))
    numeric = [line for line in lines if header_y < _line_center_y(line.box) < end_y
               and re.fullmatch(r"[\d,. ]+", line.text.strip())]
    denoms = [line for line in numeric if _line_center_x(line.box) < (xs[0] + xs[1]) / 2
              and _parse_money(line.text) in {20, 50, 100, 200, 500, 1000, 2000, 5000}]
    rows = []
    for denom in sorted(denoms, key=lambda line: _line_center_y(line.box)):
        y = _line_center_y(denom.box)
        denom_cx = _line_center_x(denom.box)
        h = max(p[1] for p in denom.box) - min(p[1] for p in denom.box)
        if rows and abs(rows[-1][0] - y) < h * 0.5:
            continue
        row = [
            line for line in numeric
            if abs(_line_center_y(line.box) - (y + table_slope * (_line_center_x(line.box) - denom_cx))) <= max(15, h)
        ]
        qty = [line for line in row if (xs[0] + xs[1]) / 2 <= _line_center_x(line.box) < (xs[1] + xs[2]) / 2]
        amounts = [line for line in row if _line_center_x(line.box) >= (xs[1] + xs[2]) / 2]
        if not qty or not amounts:
            return None
        denom_val = _parse_money(denom.text)
        qty_sorted = sorted(qty, key=lambda line: (abs(_line_center_y(line.box) - y), -line.confidence))
        amt_sorted = sorted(amounts, key=lambda line: (abs(_line_center_y(line.box) - y), -line.confidence))
        matched_expected = None
        for q_line in qty_sorted:
            q_val = _parse_money(q_line.text)
            if not q_val or q_val != int(q_val):
                continue
            for a_line in amt_sorted:
                p_val = _parse_money(a_line.text)
                if p_val is not None and p_val == denom_val * q_val:
                    matched_expected = p_val
                    break
            if matched_expected is not None:
                break
        if matched_expected is None:
            return None
        rows.append((y, matched_expected))
    return sum(value for _, value in rows) if rows else None


def _sampath_recover_corroborated_total(lines, total_text: str) -> Optional[float]:
    """Recover a missing or missing-decimal TOTAL only with matching table evidence."""
    parsed_total = _parse_money(total_text)
    compact = re.sub(r"(?i)\s|lkr|rs\.?", "", total_text or "")
    if parsed_total is None or parsed_total == 0 or (
        parsed_total < 20 and not re.fullmatch(r"\d{1,3}[.,]\d{3}00", compact)
    ):
        return _sampath_consistent_table_sum(lines)
    # 丢小数点（如 "LKR200000" 实为 2,000.00、"LKR50000" 实为 500.00）：仅当与完整面额表加总一致时还原
    if re.fullmatch(r"\d{3,}00", compact):
        candidate = float(int(compact[:-2]))
        table_sum = _sampath_consistent_table_sum(lines)
        if table_sum is not None and abs(table_sum - candidate) <= 0.01:
            return candidate
    match = re.fullmatch(r"(\d{1,3})[.,](\d{3})00", compact)
    if not match:
        return None
    candidate = float(int(match.group(1) + match.group(2)))
    table_sum = _sampath_consistent_table_sum(lines)
    if table_sum is not None and abs(table_sum - candidate) <= 0.01:
        return candidate
    amount_headers = [line for line in lines if _norm_label(line.text) == "amount"]
    total_labels = [line for line in lines if _norm_label(line.text) == "total"]
    for header in amount_headers:
        left = min(point[0] for point in header.box)
        right = max(point[0] for point in header.box)
        header_y = _line_center_y(header.box)
        total_y = min((_line_center_y(label.box) for label in total_labels), default=float("inf"))
        for line in lines:
            x = _line_center_x(line.box)
            y = _line_center_y(line.box)
            if left - 100 <= x <= right + 200 and header_y < y < total_y:
                if _parse_money(line.text) == candidate:
                    return candidate
    return None


def _maybe_flip_upside_down_sampath(lines):
    """180° 倒置的 Sampath 小票：PaddleOCR 已正确读出文字，仅需将坐标做 180° 翻转。"""
    if not lines:
        return lines
    date_ys = [
        _line_center_y(ln.box) for ln in lines
        if _norm_label(ln.text) in {"date", "time"}
        or re.match(r"(?i)^\s*(?:date|time)\s*[:：]", ln.text)
    ]
    footer_ys = [
        _line_center_y(ln.box) for ln in lines
        if _norm_label(ln.text) in {"total", "refno"}
    ]
    if not date_ys or not footer_ys:
        return lines
    if sorted(footer_ys)[len(footer_ys) // 2] >= sorted(date_ys)[len(date_ys) // 2]:
        return lines
    max_x = max(p[0] for ln in lines for p in ln.box)
    max_y = max(p[1] for ln in lines for p in ln.box)
    flipped = []
    for ln in lines:
        cp = copy.copy(ln)
        cp.box = [[max_x - p[0], max_y - p[1]] for p in ln.box]
        flipped.append(cp)
    return flipped


def _normalize_sampath_time_value(value: str) -> Optional[str]:
    """Normalize Sampath ATM TIME OCR variants (e.g. '6:18PV' / '618PM' -> '6:18 PM')."""
    s = value.strip().lstrip(":：").strip()
    if re.fullmatch(r"(?i)(?:[01]?\d|2[0-3])[:.][0-5]\d(?::[0-5]\d)?\s*(?:am|pm)?", s):
        return re.sub(r"(\d)[:.](\d{2})", r"\1:\2", s)
    m_vw = re.fullmatch(r"(?i)(0?[1-9]|1[0-2])[:.]([0-5]\d)\s*([ap])[vw]", s)
    if m_vw:
        return f"{m_vw.group(1)}:{m_vw.group(2)} {m_vw.group(3).upper()}M"
    m_nocolon = re.fullmatch(r"(?i)(0?[1-9]|1[0-2])([0-5]\d)\s*(am|pm)", s)
    if m_nocolon:
        return f"{m_nocolon.group(1)}:{m_nocolon.group(2)} {m_nocolon.group(3).upper()}"
    return None


def _extract_sampath_cash_deposit(lines, include_lines: bool) -> RepaymentResult:
    lines = _maybe_flip_upside_down_sampath(lines)
    labels = (
        "DATE", "TIME", "ATM ID", "TRX ID", "TRANSACTION", "CUSTOMER NAME",
        "ACCOUNT NUMBER", "REMARK", "TOTAL", "STATUS", "REFNO",
    )
    fields = _build_label_fields(lines, labels, same_row=True)
    for key in labels:
        value = _match_label_value(lines, [key])
        if value:
            fields[key] = value
    # Reject values belonging to the neighboring ID column and prefer a
    # type-correct value from the same horizontal row.
    for key, valid in (
        ("DATE", lambda value: bool(_parse_datetime(value))),
        ("TIME", lambda value: _normalize_sampath_time_value(value) is not None),
        ("ACCOUNT NUMBER", lambda value: bool(re.fullmatch(r"\d{8,20}", value.strip()))),
        ("REMARK", lambda value: bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 /.-]{1,}", value.strip()))),
    ):
        candidates = [
            (line.confidence, line.text.strip().lstrip(":：").strip())
            for line in _sampath_row_values(lines, key)
            if valid(line.text.strip().lstrip(":：").strip())
        ]
        if candidates:
            if key == "TIME":
                best = max(candidates, key=lambda item: (":" in item[1], item[0]))[1]
                fields[key] = _normalize_sampath_time_value(best) or best
            else:
                fields[key] = max(candidates, key=lambda item: item[0])[1]
        elif fields.get(key) and not valid(fields[key].strip().lstrip(":：").strip()):
            fields.pop(key, None)
        elif key == "TIME" and fields.get(key):
            fields[key] = _normalize_sampath_time_value(fields[key]) or fields[key]
    # 粘连的 DATE09-12-2026 / ATE09-12-2026 / DAT17-12-2026 与 TIME4:45PM 因无词边界会被 _value_after_label 漏掉
    if not fields.get("DATE"):
        date_glued = []
        for line in lines:
            m = re.match(r"(?i)^\s*(?:date|[cd]?ate|dat)\s*[:：]?\s*(\d{1,2}[-./]\d{1,2}[-./]\d{2,4})\b", line.text.strip())
            if m and _parse_datetime(m.group(1)):
                date_glued.append((line.confidence, m.group(1)))
        if date_glued:
            fields["DATE"] = max(date_glued, key=lambda item: item[0])[1]
    if not fields.get("DATE"):
        txn_ys = [
            _line_center_y(line.box)
            for line in lines
            if re.search(r"(?i)cardless\s+cash\s+deposit", line.text)
        ]
        max_hdr_y = min(txn_ys) if txn_ys else float("inf")
        hdr_dates = []
        for line in lines:
            txt = line.text.strip()
            if _line_center_y(line.box) < max_hdr_y and re.fullmatch(r"\d{1,2}[-./]\d{1,2}[-./]20\d{2}", txt):
                parsed = _parse_datetime(txt)
                if parsed:
                    hdr_dates.append((line.confidence, parsed[:10], txt))
        if hdr_dates:
            refno_hdr = re.fullmatch(r"A\d{7}(20\d{2})(\d{2})(\d{2})\d{6}-\d{2}", fields.get("REFNO", ""))
            if refno_hdr:
                ry, rm, rd = refno_hdr.groups()
                matched_hdr = [d for d in hdr_dates if d[1] == f"{ry}-{rm}-{rd}"]
                if matched_hdr:
                    fields["DATE"] = max(matched_hdr, key=lambda item: item[0])[2]
            if not fields.get("DATE"):
                fields["DATE"] = max(hdr_dates, key=lambda item: item[0])[2]
    if not fields.get("TIME"):
        time_glued = []
        for line in lines:
            m = re.match(r"(?i)^\s*time\s*[:：]?\s*((?:[01]?\d|2[0-3])[:.][0-5]\d(?::[0-5]\d)?\s*(?:am|pm)?)\s*$", line.text.strip())
            if m:
                time_glued.append((line.confidence, re.sub(r"(\d)[:.](\d{2})", r"\1:\2", m.group(1).strip())))
        if time_glued:
            fields["TIME"] = max(time_glued, key=lambda item: (":" in item[1], item[0]))[1]
    if not fields.get("REMARK"):
        remark_glued = []
        for line in lines:
            m = re.match(
                r"(?i)^\s*remark\s*[:：]?\s*([A-Za-z0-9][A-Za-z0-9 /.-]{1,})\s*$",
                line.text.strip(),
            )
            if m:
                remark_glued.append((line.confidence, m.group(1).strip()))
        if remark_glued:
            fields["REMARK"] = max(remark_glued, key=lambda item: item[0])[1]
    # 褶皱小票把 ACCOUNT NUMBER / CUSTOMER NAME 标签读成 AGCOUNT NUMSER / CUSTOWER NANE 时，同行兜底
    if not fields.get("ACCOUNT NUMBER"):
        acct_cands = []
        for anchor in lines:
            if not re.search(r"(?i)a[cg]c[o0u].*num", anchor.text):
                continue
            top, bottom = min(p[1] for p in anchor.box), max(p[1] for p in anchor.box)
            right = max(p[0] for p in anchor.box)
            for other in lines:
                if other is anchor or min(p[0] for p in other.box) < right - 20:
                    continue
                ot, ob = min(p[1] for p in other.box), max(p[1] for p in other.box)
                if min(bottom, ob) - max(top, ot) < 0.5 * min(bottom - top, ob - ot):
                    continue
                val = other.text.strip().lstrip(":：").strip()
                if re.fullmatch(r"\d{8,20}", val):
                    acct_cands.append((other.confidence, val))
        if acct_cands:
            fields["ACCOUNT NUMBER"] = max(acct_cands, key=lambda item: item[0])[1]
    if not fields.get("CUSTOMER NAME"):
        name_cands = []
        for anchor in lines:
            # Handle full and thumb-occluded left edge: CUSTOMER NAME / STOMER NAME / TOMER NAME
            m_inline = re.match(
                r"(?i)^\s*(?:c[ua]st|st|t)?[o0w]m[eo]r\s*n[am][mn][es]\s*[:：]\s*(.+)$",
                anchor.text.strip(),
            )
            if m_inline:
                val = m_inline.group(1).strip()
                if _looks_like_lak_artha_name(val):
                    name_cands.append((anchor.confidence, val))
            if not re.search(r"(?i)(?:(?:c?[ua]st|j?ust)[o0w][uwm]?[eo]r\s*|(?:st|t)[o0w][uwm]?[eo]r\s*)n[am][mn][es]", anchor.text):
                continue
            top, bottom = min(p[1] for p in anchor.box), max(p[1] for p in anchor.box)
            right = max(p[0] for p in anchor.box)
            for other in lines:
                if other is anchor or min(p[0] for p in other.box) < right - 20:
                    continue
                ot, ob = min(p[1] for p in other.box), max(p[1] for p in other.box)
                if min(bottom, ob) - max(top, ot) < 0.5 * min(bottom - top, ob - ot):
                    continue
                val = other.text.strip().lstrip(":：").strip()
                if _looks_like_lak_artha_name(val):
                    name_cands.append((other.confidence, val))
        if name_cands:
            fields["CUSTOMER NAME"] = max(name_cands, key=lambda item: item[0])[1]
    atm_candidates = _sampath_identifier_candidates(lines, "ATM ID")
    if atm_candidates:
        atm = _choose_sampath_identifier(atm_candidates, prefer_atm_code=True)
        if atm:
            fields["ATM ID"] = atm
    transaction = fields.get("TRANSACTION", "").strip().lstrip(":：").strip()
    if re.fullmatch(r"(?i)cardless\s+(?:cash\s+)?deposit", transaction):
        fields["TRANSACTION"] = transaction
    else:
        txn_cands = [
            (
                line.confidence,
                "CARDLESS CASH DEPOSIT" if "cash" in line.text.lower() else "CARDLESS DEPOSIT",
            )
            for line in lines
            if re.fullmatch(r"(?i)\s*cardless\s*(?:cash\s*)?dep[ou]?[sz]?it\s*", line.text)
        ]
        if txn_cands:
            fields["TRANSACTION"] = max(txn_cands, key=lambda item: item[0])[1]
        else:
            fields.pop("TRANSACTION", None)
    # A slanted receipt can make the reference line overlap the status row.
    # Accept status values only when the text itself is a known status.
    status_candidates = set()
    for line in lines:
        m_glued = re.match(
            r"(?i)^\s*st[a-z]{2,4}s\s*[:：]?\s*(success(?:ful)?|failed|pending)\s*$",
            line.text.strip(),
        )
        glued_status = m_glued.group(1) if m_glued else ""
        for value in (
            line.text.strip().lstrip(":：").strip(),
            (_value_after_label(line.text, "STATUS") or "").lstrip(":：").strip(),
            glued_status,
        ):
            if re.fullmatch(r"(?i)success(?:ful)?|failed|pending", value):
                status_candidates.add(value.upper())
    if len(status_candidates) == 1:
        fields["STATUS"] = status_candidates.pop()
    else:
        fields.pop("STATUS", None)
    for key in ("TRX ID", "REFNO"):
        candidates = _sampath_identifier_candidates(lines, key)
        has_refno_label = any(re.search(r"(?i)\brefn[o0]\b", line.text) for line in lines)
        if key == "REFNO" and not candidates and not has_refno_label:
            # The left edge can be clipped, leaving no REFNO label at all.
            # Only accept complete ATM references actually present in OCR;
            # the ATM ID, when readable, must agree with their prefix.
            atm = str(fields.get("ATM ID", "")).upper()
            for line in lines:
                value = line.text.strip().upper()
                if (re.fullmatch(r"A\d{21}-\d{2}", value)
                        and (not re.fullmatch(r"A\d{7}", atm) or value.startswith(atm))):
                    candidates[value] = max(candidates.get(value, 0.0), line.confidence)
        if candidates:
            identifier = _choose_sampath_identifier(
                candidates,
                atm_id=str(fields.get("ATM ID", "")).upper() if key == "REFNO" else "",
                prefer_a_refno=(key == "REFNO"),
            )
            if identifier is None:
                fields.pop(key, None)
            else:
                fields[key] = identifier
        else:
            fields.pop(key, None)

    account = fields.get("ACCOUNT NUMBER", "").strip()
    if account and not re.fullmatch(r"\d{8,20}", account):
        fields.pop("ACCOUNT NUMBER", None)
    atm_id = fields.get("ATM ID", "").strip()
    if atm_id and not re.fullmatch(r"(?i)[a-z0-9]{6,}", atm_id):
        fields.pop("ATM ID", None)

    # A damaged transaction line accompanied by both a malformed ATM ID and
    # an unreadable reference suffix indicates the identifier column is worn.
    # Do not present the remaining partial digits as complete identifiers.
    damaged_identifiers = bool(
        not re.search(r"(?i)\bcardless\s+(?:cash\s+)?deposit\b", " ".join(line.text for line in lines))
        and atm_id and not re.fullmatch(r"(?i)A\d{7}", atm_id)
        and re.search(r"-[A-Za-z]$", fields.get("REFNO", ""))
    )
    if damaged_identifiers:
        for key in ("ATM ID", "TRX ID", "ACCOUNT NUMBER", "REFNO"):
            fields.pop(key, None)

    # Prefer a syntactically complete clock time over a higher-confidence OCR
    # variant that joined minutes and seconds (e.g. 15:1856).
    date_value = fields.get("DATE", "")
    time_candidates = [
        (line, _normalize_sampath_time_value(line.text))
        for line in _sampath_row_values(lines, "TIME")
        if _normalize_sampath_time_value(line.text)
        and _parse_datetime(f"{date_value} {_normalize_sampath_time_value(line.text)}")
    ]
    if time_candidates:
        best_line, best_time = max(
            time_candidates,
            key=lambda item: (
                bool(re.search(r"(?i)(?:am|pm)\s*$", item[0].text.strip())),
                ":" in item[0].text,
                item[0].confidence,
            ),
        )
        fields["TIME"] = best_time
    name_candidates = [
        (line, line.text.strip().lstrip(":：").strip())
        for line in _sampath_row_values(lines, "CUSTOMER NAME")
        if _looks_like_lak_artha_name(line.text.strip().lstrip(":：").strip())
    ]
    if name_candidates:
        max_confidence = max(line.confidence for line, _ in name_candidates)
        close_candidates = [(line, txt) for line, txt in name_candidates if line.confidence >= max_confidence - 0.02]
        best_name, name = max(close_candidates, key=lambda item: (item[1].rstrip().endswith("(P"), item[0].confidence))
        # Some ATM receipts wrap '(PVT) LTD' back to the left edge of the next
        # line. Join it only when both pieces are actually present before the
        # account-number row.
        if name.endswith("(P"):
            name_y = _line_center_y(best_name.box)
            account_ys = [_line_center_y(line.box) for line in lines
                          if _norm_label(line.text) == "accountnumber" and _line_center_y(line.box) > name_y]
            account_y = min(account_ys, default=name_y)
            continuations = [line for line in lines if name_y < _line_center_y(line.box) < account_y
                             and re.fullmatch(r"(?i)\s*vt\s*\)\s*ltd\s*", line.text)]
            if continuations:
                name += max(continuations, key=lambda line: line.confidence).text.strip()
        fields["CUSTOMER NAME"] = name

    # In this worn layout, isolated letter fragments indicate that the name
    # was interrupted as well; don't present the damaged text as a full name.
    if damaged_identifiers and re.search(r"(?i)\b[a-z]\.\s+[a-z]{2,}", fields.get("CUSTOMER NAME", "")):
        fields.pop("CUSTOMER NAME", None)

    total_value = _sampath_total_value(lines)
    if total_value:
        fields["TOTAL"] = total_value
    else:
        fields.pop("TOTAL", None)
    amount = _parse_money(total_value or "")
    recovered = _sampath_recover_corroborated_total(lines, total_value or "")
    if recovered is not None:
        amount = recovered
    elif amount == 0:
        fields.pop("TOTAL", None)
        amount = None
    elif re.fullmatch(r"\d{1,3}[.,]\d{3}00", re.sub(r"(?i)\s|lkr|rs\.?", "", fields.get("TOTAL", ""))):
        # Without matching row evidence, don't return a truncated amount.
        fields.pop("TOTAL", None)
        amount = None
    if amount is not None:
        fields["TOTAL"] = f"{amount:,.2f}"

    date_value = fields.get("DATE", "")
    time_value = fields.get("TIME", "")
    combined = _parse_datetime(f"{date_value} {time_value}") if time_value else None
    if combined:
        fields["Date & Time"] = combined.replace("T", " ")
    elif date_value:
        date_only = _parse_datetime(date_value)
        if date_only:
            fields["Date & Time"] = date_only.replace("T", " ")
    # 用 REFNO 中自带的 YYYYMMDDHHMMSS 时间戳交叉校验年份（如把 2026 误读为 2020）与丢失的 PM
    refno_m = re.fullmatch(r"A\d{7}(20\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})-\d{2}", fields.get("REFNO", ""))
    if refno_m and not fields.get("Date & Time") and time_value:
        ry, rm, rd, rh, rmin, _rsec = refno_m.groups()
        tm = re.match(r"^\s*([01]?\d|2[0-3])[:.]([0-5]\d)", time_value)
        if tm:
            th, tmin = int(tm.group(1)), tm.group(2)
            if tmin == rmin and (th == int(rh) or (int(rh) >= 12 and th == int(rh) - 12)):
                fields["Date & Time"] = f"{ry}-{rm}-{rd} {rh}:{rmin}:00"
                combined = f"{ry}-{rm}-{rd}T{rh}:{rmin}:00"
    if refno_m and fields.get("Date & Time"):
        ry, rm, rd, rh, rmin, rsec = refno_m.groups()
        cur_dt = fields["Date & Time"]
        if cur_dt[5:10] == f"{rm}-{rd}":
            if cur_dt[:4] != ry:
                fixed_time = f"{rh}:{rmin}:{rsec}" if cur_dt.endswith("00:00:00") else cur_dt[11:]
                fields["Date & Time"] = f"{ry}-{rm}-{rd} {fixed_time}"
                combined = f"{ry}-{rm}-{rd}T{fixed_time}"
                cur_dt = fields["Date & Time"]
            if (
                time_value
                and not re.search(r"(?i)(am|pm)\b", time_value)
                and int(rh) >= 12
                and cur_dt[11:16] == f"{int(rh) - 12:02d}:{rmin}"
            ):
                fixed_time = f"{rh}:{rmin}:{cur_dt[17:19]}"
                fields["Date & Time"] = f"{cur_dt[:10]} {fixed_time}"
                combined = f"{cur_dt[:10]}T{fixed_time}"

    status_value = fields.get("STATUS", "").upper()
    status = "success" if status_value in {"SUCCESS", "SUCCESSFUL"} else None
    return RepaymentResult(
        success=bool(amount is not None or fields.get("ACCOUNT NUMBER")),
        doc_type="cash_deposit_slip",
        status=status,
        bank="sampath_bank",
        payee=PartyOut(name=fields.get("CUSTOMER NAME"), account=fields.get("ACCOUNT NUMBER")),
        amount=amount,
        total_debit=amount,
        datetime=combined,
        fields=fields,
        terminal_id=fields.get("ATM ID"),
        references=ReferencesOut(transaction_id=fields.get("TRX ID"), remarks=fields.get("REMARK")),
        lines=[OcrLineOut(text=l.text, confidence=l.confidence, box=l.box) for l in lines] if include_lines else [],
    )


def _receipt_label_fields(lines, labels) -> dict:
    """Extract a single value per label without joining adjacent field rows."""
    ordered = _sorted_by_y(lines)
    wanted = {_norm_label(label): label for label in labels}
    anchors = [line for line in ordered if _norm_label(line.text.strip(" :：")) in wanted]
    fields = {}
    for anchor in anchors:
        key = wanted[_norm_label(anchor.text.strip(" :："))]
        if key in fields:
            continue
        right = max(point[0] for point in anchor.box)
        top, bottom = min(p[1] for p in anchor.box), max(p[1] for p in anchor.box)
        ay = _line_center_y(anchor.box)
        following_labels = [_line_center_y(line.box) for line in anchors if _line_center_y(line.box) > ay + 5]
        next_label = min(following_labels, default=float("inf"))
        same_row, below = [], []
        for line in ordered:
            if line is anchor or line in anchors:
                continue
            value = line.text.strip()
            if not value or _looks_like_label_text(value) or _looks_like_remarks_hint(value):
                continue
            x0 = min(p[0] for p in line.box)
            y0, y1 = min(p[1] for p in line.box), max(p[1] for p in line.box)
            cy = _line_center_y(line.box)
            overlap = min(bottom, y1) - max(top, y0)
            if x0 >= right - 10 and overlap > 0:
                same_row.append((abs(cy - ay), -line.confidence, value))
            elif ay + 4 < cy < next_label - 2 and cy - ay <= 180:
                dx = abs(x0 - min(p[0] for p in anchor.box))
                if dx <= max(180, right - min(p[0] for p in anchor.box)):
                    below.append((cy - ay, dx, -line.confidence, value))
        if same_row:
            fields[key] = min(same_row)[-1]
        elif below:
            fields[key] = min(below)[-1]

    # Some OCR engines emit the label and value together on one line.
    for line in ordered:
        normalized = _norm_label(line.text)
        for label in sorted(labels, key=len, reverse=True):
            if label in fields or not normalized.startswith(_norm_label(label)):
                continue
            if label == "Lankapay" and not re.match(r"(?i)^\s*lankapay\s*(?::|LKR|\d)", line.text):
                continue
            value = _value_after_label(line.text, label.rstrip("."))
            if value and not _looks_like_label_text(value) and not _looks_like_remarks_hint(value):
                fields[label] = value
                break
    return _normalize_money_fields(fields)


def _is_peoples_web_transfer(lines) -> bool:
    text = " ".join(line.text.lower() for line in lines)
    has_title = bool(re.search(r"interbank\s*fund\s*transfer", text))
    has_bank = (
        "peoplesbank.lk" in text
        or "people's bank" in text
        or "peoples bank" in text
        or "people's" in text
    )
    return has_title and has_bank and (
        "beneficiary account" in text
        or ("reference number" in text and "from account" in text)
    )


def _is_peoples_bank_email(lines) -> bool:
    text = " ".join(line.text.lower() for line in lines)
    return (
        "greetings from people's bank" in text
        or "greetings from peoples bank" in text
        or "interbank transfer to your account" in text
        or (
            "instruction date" in text
            and "transfer date" in text
            and "total debit amount" in text
            and ("lankapay" in text or "cefts" in text)
        )
        or (
            ("lankapay" in text or "cefts" in text)
            and "charges" in text
            and "exchange" in text
            and "rate" in text
            and "beneficiary" in text
            and (
                ("payment" in text and "mode" in text and "transfer" in text)
                or ("mode" in text and "remark" in text)
            )
        )
    )


def _is_peoples_leasing_touch(lines) -> bool:
    text = " ".join(line.text.lower() for line in lines)
    return bool(re.search(r"\bpeople'?s\s+leasing\b", text)) and (
        "touch" in text or "payment confirmation" in text
    )


def _receipt_result(lines, fields, *, bank, payer, payee, amount, fee, total, dt, reference, remarks, include_lines):
    if dt:
        fields["Date & Time"] = dt.replace("T", " ")
    if reference:
        fields["Payment Reference"] = reference
        fields["Transaction Reference"] = reference
    if remarks:
        fields["Remarks"] = remarks
    return RepaymentResult(
        success=bool(amount is not None or payee.account or reference),
        doc_type="fund_transfer_receipt", bank=bank,
        status=_detect_status(" ".join(line.text for line in lines)),
        payer=payer, payee=payee, amount=amount, fee=fee, total_debit=total, datetime=dt,
        references=ReferencesOut(bank_reference_number=reference, remarks=remarks),
        fields=fields,
        lines=[OcrLineOut(text=line.text, confidence=line.confidence, box=line.box) for line in lines] if include_lines else [],
    )


def _extract_peoples_web_transfer(lines, include_lines):
    labels = (
        "Reference Number", "From Account", "Payment Option", "Payment Mode", "Beneficiary Account Bank",
        "Beneficiary Account Branch", "Beneficiary Account Number", "Beneficiary Account Name",
        "Transfer Amount", "Transaction Date &Time", "Debit Amount", "Total Debit Amount",
        "Remarks", "Fee and Charges", "Fee & Charges", "Lankapay", "Total",
    )
    fields = _receipt_label_fields(lines, labels)
    ordered = _sorted_by_y(lines)
    if not re.search(r"\d{4,}", fields.get("Reference Number") or ""):
        fields.pop("Reference Number", None)
        for idx, line in enumerate(ordered):
            if not re.match(r"(?i)^\s*reference\s+number(?:\s*[|I1l])?\s*$", line.text):
                continue
            ay = _line_center_y(line.box)
            for cand in ordered[idx + 1 :]:
                dy = _line_center_y(cand.box) - ay
                if dy <= 5:
                    continue
                if dy > 180:
                    break
                val = cand.text.strip()
                if re.fullmatch(r"[A-Za-z0-9]{8,}", val) and re.search(r"\d{4,}", val):
                    fields["Reference Number"] = val
                    break
            if fields.get("Reference Number"):
                break
    payer_name = None
    from_val = fields.get("From Account") or ""
    if not re.search(r"\d{4,}", from_val):
        from_y = next((_line_center_y(ln.box) for ln in ordered if _norm_label(ln.text) == "fromaccount"), None)
        if from_y is not None:
            end_y = min(
                (
                    _line_center_y(ln.box)
                    for ln in ordered
                    if _line_center_y(ln.box) > from_y
                    and _norm_label(ln.text) in {"transferinformation", "paymentoption", "paymentmode", "beneficiaryaccountbank"}
                ),
                default=from_y + 650.0,
            )
            band: list[tuple[float, float, str]] = []
            for ln in ordered:
                cy = _line_center_y(ln.box)
                if cy <= from_y + 10 or cy >= end_y - 10:
                    continue
                txt = ln.text.strip()
                if not txt or txt.lower() == "from":
                    continue
                if band and abs(cy - band[-1][0]) < 18:
                    if ln.confidence > band[-1][1]:
                        band[-1] = (cy, ln.confidence, txt)
                else:
                    band.append((cy, ln.confidence, txt))
            joined = " ".join(part for _, _, part in band).strip()
            joined = re.sub(r"(\d+(?:-\d+)*-)\s+(\d+)", r"\1\2", joined)
            m_acct = re.search(r"(?i)\b((?:LKR\s*)?\d{2,4}(?:-\d+){2,})\b", joined)
            if m_acct:
                fields["From Account"] = re.sub(r"\s+", " ", m_acct.group(1)).strip()
                fields["Payer Account No"] = fields["From Account"]
                rem = (joined[: m_acct.start()] + " " + joined[m_acct.end() :]).strip()
                rem = re.sub(r"\s+", " ", rem)
                if rem and not _looks_like_label_text(rem):
                    payer_name = rem
                    fields["Payer Name"] = payer_name
    fee = None
    for key in ("Lankapay", "Fee and Charges", "Fee & Charges"):
        value = fields.get(key, "")
        if re.search(r"\d[.,]\d{2}", value):
            fee = _parse_money(value)
            break
    # "Total" may refer to the fee section only when it appears beneath its heading.
    if fee is None:
        heading = [_line_center_y(line.box) for line in lines
                   if _norm_label(line.text) in {"feeandcharges", "feecharges"}]
        if heading:
            fee_fields = _receipt_label_fields(
                [line for line in lines if _line_center_y(line.box) > min(heading)], ("Lankapay", "Total")
            )
            value = fee_fields.get("Lankapay") or fee_fields.get("Total") or ""
            if re.search(r"\d[.,]\d{2}", value):
                fee = _parse_money(value)
    if fee is not None:
        fields["Fee and Charges"] = f"LKR {fee:,.2f}"
    amount = _parse_money(fields.get("Transfer Amount", ""))
    total = _parse_money(fields.get("Total Debit Amount", ""))
    dt = _parse_datetime(fields.get("Transaction Date &Time", ""))
    if not fields.get("Status") and re.search(r"(?i)transaction\s+successful", " ".join(ln.text for ln in lines)):
        fields["Status"] = "Transaction Successful"
    return _receipt_result(
        lines, fields, bank="peoples_bank",
        payer=PartyOut(name=payer_name, account=fields.get("From Account"), bank="People's Bank"),
        payee=PartyOut(name=fields.get("Beneficiary Account Name"),
                       account=fields.get("Beneficiary Account Number"),
                       bank=fields.get("Beneficiary Account Bank")),
        amount=amount, fee=fee, total=total, dt=dt, reference=fields.get("Reference Number"),
        remarks=fields.get("Remarks"), include_lines=include_lines,
    )


def _extract_peoples_leasing_touch(lines, include_lines):
    labels = (
        "Reference ID", "Processed On", "Debited From", "Account Holder", "Bank",
        "Account No", "Currency", "Settled To", "Account/Card Holder", "Issuing Bank",
        "Account/Card No", "Transaction Breakdown", "Transaction Amount", "Service Charge",
        "Total Debited", "Payment Note",
    )
    fields = _receipt_label_fields(lines, labels)
    amount = _parse_money(fields.get("Transaction Amount", ""))
    fee = _parse_money(fields.get("Service Charge", ""))
    total = _parse_money(fields.get("Total Debited", ""))
    dt = _parse_datetime(fields.get("Processed On", ""))
    return _receipt_result(
        lines, fields, bank="peoples_leasing",
        payer=PartyOut(name=fields.get("Account Holder"), bank=fields.get("Bank"), account=fields.get("Account No")),
        payee=PartyOut(name=fields.get("Account/Card Holder"), bank=fields.get("Issuing Bank"),
                       account=fields.get("Account/Card No")),
        amount=amount, fee=fee, total=total, dt=dt, reference=fields.get("Reference ID"),
        remarks=fields.get("Payment Note"), include_lines=include_lines,
    )


def _extract_peoples_bank_email_wrapped(lines) -> dict[str, str]:
    """Parse People's Bank email confirmation tables when left-column labels wrap onto 2-3 lines."""
    colon_value_xs = [
        min(p[0] for p in line.box)
        for line in lines
        if line.box and re.match(r"^\s*[:：]\s*\S", line.text)
    ]
    colon_xs = colon_value_xs or [
        min(p[0] for p in line.box)
        for line in lines
        if line.box and re.match(r"^\s*[:：]", line.text)
    ]
    if not colon_xs:
        return {}
    val_x = sorted(colon_xs)[len(colon_xs) // 2]
    split_x = min(val_x - 45, val_x * 0.85) if val_x >= 250 else (val_x - 30)

    left_tokens: list[tuple[float, float, float, float, str, float]] = []
    right_vals: list[tuple[float, float, str, float]] = []
    for line in lines:
        if not line.box:
            continue
        x0 = min(p[0] for p in line.box)
        x1 = max(p[0] for p in line.box)
        y0 = min(p[1] for p in line.box)
        y1 = max(p[1] for p in line.box)
        cy = (y0 + y1) / 2.0
        if cy < 150:
            continue
        txt = line.text.strip()
        if not txt or re.fullmatch(r"[-.:;•<>0-9]", txt):
            continue
        if re.search(r"(?i)\b(?:reply|forward)\b", txt):
            continue
        if x0 < split_x:
            if ":" in txt:
                head, tail = txt.split(":", 1)
                head = head.strip()
                tail = tail.strip()
                if head:
                    left_tokens.append((cy, y0, x0, x1, head, line.confidence))
                if tail:
                    right_vals.append((cy, y0, tail, line.confidence))
            else:
                left_tokens.append((cy, y0, x0, x1, txt, line.confidence))
        else:
            cleaned = re.sub(r"^\s*(?:[:：.\-]\s*)+", "", txt).strip()
            if cleaned:
                right_vals.append((cy, y0, cleaned, line.confidence))

    # Group left-column fragments by visual row, suppress overlapping OCR variants,
    # and concatenate non-overlapping horizontal fragments (e.g. "Pal" + "ment" -> "palment").
    left_tokens.sort(key=lambda t: t[0])
    left_rows: list[list[tuple[float, float, float, float, str, float]]] = []
    for tok in left_tokens:
        norm = re.sub(r"[^a-z]", "", tok[4].lower())
        if not norm:
            continue
        entry = (tok[0], tok[1], tok[2], tok[3], norm, tok[5])
        if left_rows and abs(entry[0] - left_rows[-1][0][0]) < 22:
            left_rows[-1].append(entry)
        else:
            left_rows.append([entry])

    dedup_left: list[tuple[float, float, str]] = []
    for row in left_rows:
        kept: list[tuple[float, float, float, float, str, float]] = []
        for cand in sorted(row, key=lambda t: (-t[5], -(t[3] - t[2]))):
            w_cand = max(1.0, cand[3] - cand[2])
            overlaps = False
            for prev in kept:
                inter = max(0.0, min(cand[3], prev[3]) - max(cand[2], prev[2]))
                w_prev = max(1.0, prev[3] - prev[2])
                if inter / min(w_cand, w_prev) > 0.4:
                    overlaps = True
                    break
            if not overlaps:
                kept.append(cand)
        kept.sort(key=lambda t: t[2])
        row_cy = sum(t[0] for t in kept) / len(kept)
        row_y0 = min(t[1] for t in kept)
        row_norm = "".join(t[4] for t in kept)
        if row_norm:
            dedup_left.append((row_cy, row_y0, row_norm))

    compact_labels = {
        "instructiondate": "Instruction Date",
        "mstructiondate": "Instruction Date",
        "anstructiondate": "Instruction Date",
        "transferdate": "Transfer Date",
        "trensferdate": "Transfer Date",
        "trensterdate": "Transfer Date",
        "ensterdate": "Transfer Date",
        "referenceno": "Reference No.",
        "referencend": "Reference No.",
        "reterenceno": "Reference No.",
        "ereterenceno": "Reference No.",
        "fromaccountno": "From Account No.",
        "fromaccountnd": "From Account No.",
        "toaccountno": "To Account No.",
        "toaccountnd": "To Account No.",
        "transferamount": "Transfer Amount",
        "trensferamount": "Transfer Amount",
        "trensteramount": "Transfer Amount",
        "charges": "Charges",
        "totaldebitamount": "Total Debit Amount",
        "totaldebltamount": "Total Debit Amount",
        "totaldabnamount": "Total Debit Amount",
        "exchangerate": "Exchange Rate",
        "beneficiaryname": "Beneficiary Name",
        "paymentmode": "Payment Mode",
        "palmentmode": "Payment Mode",
        "beneficiarybankname": "Beneficiary Bank Name",
        "bankname": "Beneficiary Bank Name",
        "beneficiarybranchname": "Beneficiary Branch Name",
        "beneficiarybranchlame": "Beneficiary Branch Name",
        "branchname": "Beneficiary Branch Name",
        "remark": "Remark",
        "remarks": "Remark",
        "remaik": "Remark",
    }

    matched_rows: list[tuple[float, float, str]] = []
    i = 0
    while i < len(dedup_left):
        hit = None
        for k in (3, 2, 1):
            if i + k > len(dedup_left):
                continue
            # Ensure consecutive wrapped words are vertically close (< 90px apart).
            if not all(abs(dedup_left[i + j + 1][0] - dedup_left[i + j][0]) < 90 for j in range(k - 1)):
                continue
            joined = "".join(t[2] for t in dedup_left[i : i + k])
            label = compact_labels.get(joined)
            if label:
                hit = (dedup_left[i][1], dedup_left[i + k - 1][0], label, k)
                break
        if hit:
            matched_rows.append((hit[0], hit[1], hit[2]))
            i += hit[3]
        else:
            i += 1

    # Group right-column candidates by visual row while preserving alternatives for
    # arithmetic cross-checking (e.g. Transfer Amount + Charges == Total Debit Amount).
    right_vals.sort(key=lambda t: (t[0], -t[3], -len(t[2])))
    right_groups: list[tuple[float, list[tuple[str, float]]]] = []
    for cy, _, txt, conf in right_vals:
        if right_groups and abs(cy - right_groups[-1][0]) < 22:
            right_groups[-1][1].append((txt, conf))
        else:
            right_groups.append((cy, [(txt, conf)]))

    def _pick_best_text(cands: list[tuple[str, float]], label: str) -> str:
        # Merge multi-line non-money values (e.g. "LANKAPAY-" + "ONLINE", "LAK ARTHA" + "SERVICES PVT LTD")
        # while picking the cleanest single variant when candidates overlap at the same Y.
        if label in {"Instruction Date", "Transfer Date"}:
            iso_cands = [(t, c) for t, c in cands if re.search(r"\d{4}-\d{2}-\d{2}", t)]
            if iso_cands:
                iso_cands.sort(key=lambda item: item[1], reverse=True)
                return iso_cands[0][0]
        if label == "Reference No.":
            digit_cands = [(t, c) for t, c in cands if re.fullmatch(r"\d{10,20}", t)]
            if digit_cands:
                # Prefer date-prefixed 2612... / 202... if confidence is comparable, else highest confidence
                digit_cands.sort(key=lambda item: (item[0].startswith(("26", "20")), item[1]), reverse=True)
                return digit_cands[0][0]
        if label == "Beneficiary Bank Name":
            full_cands = [(t, c) for t, c in cands if re.search(r"(?i)\b(?:bank|plc)\b", t) and not t.lower().startswith("th ")]
            if full_cands:
                full_cands.sort(key=lambda item: (len(item[0]), item[1]), reverse=True)
                return full_cands[0][0]
        cands_sorted = sorted(cands, key=lambda item: (-item[1], -len(item[0])))
        return cands_sorted[0][0]

    row_cands: dict[str, list[tuple[str, float]]] = {}
    out: dict[str, str] = {}
    for idx, (y_top, y_bot, label) in enumerate(matched_rows):
        y_low = (y_top - 12) if idx > 0 else (y_top - 28)
        y_high = (matched_rows[idx + 1][0] - 12) if idx + 1 < len(matched_rows) else (y_bot + 120)
        groups_in_band = [grp for cy, grp in right_groups if y_low <= cy <= y_high]
        if not groups_in_band or label in out:
            continue
        if len(groups_in_band) == 1:
            row_cands[label] = groups_in_band[0]
            out[label] = _pick_best_text(groups_in_band[0], label)
        else:
            parts = [_pick_best_text(grp, label) for grp in groups_in_band]
            out[label] = " ".join(parts).strip()

    # Cross-check Transfer Amount + Charges == Total Debit Amount across OCR variants.
    def _decimal_money_cands(label: str) -> list[tuple[str, float, float]]:
        out_cands: list[tuple[str, float, float]] = []
        for txt, conf in row_cands.get(label, []):
            if not re.search(r"\d+\.\d{2}", txt):
                continue
            val = _parse_money(txt)
            if val is not None:
                out_cands.append((txt, val, conf))
        if not out_cands and out.get(label):
            val = _parse_money(out[label])
            if val is not None:
                out_cands.append((out[label], val, 0.5))
        return out_cands

    amt_cands = _decimal_money_cands("Transfer Amount")
    fee_cands = _decimal_money_cands("Charges")
    tot_cands = _decimal_money_cands("Total Debit Amount")
    if amt_cands and fee_cands and tot_cands:
        best_triple = None
        best_score = -1.0
        for a_txt, a_val, a_conf in amt_cands:
            for f_txt, f_val, f_conf in fee_cands:
                for t_txt, t_val, t_conf in tot_cands:
                    if abs((a_val + f_val) - t_val) <= 0.01:
                        score = a_conf + f_conf + t_conf
                        if score > best_score:
                            best_score = score
                            best_triple = (a_txt, f_txt, t_txt)
        if best_triple is not None:
            out["Transfer Amount"], out["Charges"], out["Total Debit Amount"] = best_triple

    return _normalize_money_fields(out)


def _extract_peoples_bank_email(lines, include_lines):
    labels = (
        "Instruction Date", "Transfer Date", "Reference No.", "From", "From Account No.",
        "To Account No.", "Amount", "Transfer Amount", "Charges", "Total Debit Amount",
        "Beneficiary Name", "Payment Mode", "Bank Name", "Beneficiary Bank Name",
        "Beneficiary Branch Name", "Remark",
    )
    fields = _receipt_label_fields(lines, labels)
    # OCR often detects the aligned colon as part of a separate value box.
    fields = {key: re.sub(r"^\s*(?:[:：]\s*)+", "", value).strip()
              for key, value in fields.items()}
    full_low = " ".join(ln.text.lower() for ln in lines)
    if (
        not (fields.get("Transfer Amount") or fields.get("Amount"))
        or not fields.get("Reference No.")
        or (not fields.get("From Account No.") and "from" in full_low and "account" in full_low)
        or not fields.get("To Account No.")
        or (not fields.get("Total Debit Amount") and "total" in full_low)
        or not (fields.get("Beneficiary Bank Name") or fields.get("Bank Name"))
        or (not fields.get("Beneficiary Branch Name") and "branch" in full_low)
    ):
        wrapped = _extract_peoples_bank_email_wrapped(lines)
        for key, value in wrapped.items():
            if value and (
                not fields.get(key)
                or (key in {"Remark", "Payment Mode"} and len(value) > len(fields.get(key, "")))
                or (
                    key in {"Transfer Amount", "Charges", "Total Debit Amount"}
                    and _parse_money(value) is not None
                )
            ):
                fields[key] = value
    for dt_key in ("Instruction Date", "Transfer Date"):
        if fields.get(dt_key):
            fields[dt_key] = re.sub(
                r"^(\d{4})-?(\d{2})-?(\d{2})\s*(\d{2}:\d{2})$",
                r"\1-\2-\3 \4",
                fields[dt_key].strip(),
            )
    if fields.get("Transfer Amount"):
        fields.pop("Amount", None)
    if fields.get("Bank Name"):
        fields["Bank Name"] = fields["Bank Name"].lstrip(" :-.")
    if fields.get("Beneficiary Bank Name") and "beneficiary" in full_low:
        fields.pop("Bank Name", None)
    if fields.get("From", "").strip().lower() in {"to", "account", "no", "no."}:
        fields.pop("From", None)
    if fields.get("From") and (
        fields.get("From") == fields.get("From Account No.")
        or re.fullmatch(r"[\d*Xx]+", fields["From"].strip())
    ):
        fields.pop("From", None)
    if fields.get("Beneficiary Bank Name"):
        fields["Beneficiary Bank Name"] = re.sub(
            r"(?i)\bcommercial\s+banke\b", "Commercial Bank", fields["Beneficiary Bank Name"]
        ).lstrip(" :-.")
    if fields.get("Beneficiary Branch Name"):
        fields["Beneficiary Branch Name"] = fields["Beneficiary Branch Name"].strip(" .:-")
    dt = _parse_datetime(fields.get("Transfer Date", "") or fields.get("Instruction Date", ""))
    amount = _parse_money(fields.get("Transfer Amount", "") or fields.get("Amount", ""))
    fee = _parse_money(fields.get("Charges", ""))
    total = _parse_money(fields.get("Total Debit Amount", ""))
    if total is None and amount is not None and fee is not None:
        total = amount + fee
        fields["Total Debit Amount"] = f"LKR {total:,.2f}"
    return _receipt_result(
        lines, fields, bank="peoples_bank",
        payer=PartyOut(name=fields.get("From"), account=fields.get("From Account No.")),
        payee=PartyOut(
            name=fields.get("Beneficiary Name"),
            account=fields.get("To Account No."),
            bank=fields.get("Beneficiary Bank Name") or fields.get("Bank Name"),
        ),
        amount=amount, fee=fee, total=total, dt=dt,
        reference=fields.get("Reference No."), remarks=fields.get("Remark"),
        include_lines=include_lines,
    )


def _is_combank_cash_deposit_cardless(lines) -> bool:
    """Commercial Bank ATM layout with a reversed transaction description."""
    full = " ".join(line.text for line in _sorted_by_y(lines)).lower()
    return (bool(re.search(r"(?:^|[^a-z]|[dco0])commercial\s+bank\b", full))
            and bool(re.search(r"\bcash\s+deposit\s+cardless\b", full))
            and bool(re.search(r"\bacc[o0]unt\s+(?:number|name)\b", full)))


def _extract_combank_cash_deposit_cardless(lines, include_lines: bool) -> RepaymentResult:
    labels = ("ACCOUNT NUMBER", "ACCOUNT NAME", "NIC NUMBER", "NARRATION", "TRANSACTION STATUS")
    fields = _receipt_row_values(lines, labels)
    # Multiple OCR variants of the same row can differ by a few pixels, or fuse
    # the label and value onto one line (e.g. "ACC0UNT NUMBER : 01001096962").
    # Prefer the most confident valid reading among values for that field.
    for label in labels:
        candidates = [
            (line.confidence, _clean(line.text))
            for line in _sampath_row_values(lines, label)
            if not _looks_like_label_text(line.text)
        ]
        for line in lines:
            value = _value_after_label(line.text, label)
            if value and not _looks_like_label_text(value):
                candidates.append((line.confidence, value))
        if label == "ACCOUNT NUMBER":
            for line in lines:
                match = re.search(r"(?i)\bacc[o0]unt\s*number\s*[:：]?\s*(\d{8,20})\b", line.text)
                if match:
                    candidates.append((line.confidence, match.group(1)))
            valid_accounts = [
                (conf, re.sub(r"\s+", "", val))
                for conf, val in candidates
                if re.fullmatch(r"\d{8,20}", re.sub(r"\s+", "", val))
            ]
            if valid_accounts:
                candidates = valid_accounts
        if candidates:
            fields[label] = max(candidates, key=lambda item: item[0])[1]
    account = re.sub(r"\s+", "", fields.get("ACCOUNT NUMBER", ""))
    if re.fullmatch(r"\d{8,20}", account):
        fields["ACCOUNT NUMBER"] = account
    else:
        fields.pop("ACCOUNT NUMBER", None)
        account = None
    fields["TRANSACTION"] = "CASH DEPOSIT CARDLESS"

    for key, anchors, pattern in (
        ("DATE", {"date"}, r"\d{1,2}[./-]\d{1,2}[./-]\d{4}"),
        ("TIME", {"time", "tine"}, r"(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?"),
        ("SEQ#", {"seq", "seg", "sea"}, r"\d{4,10}"),
    ):
        candidates = []
        for anchor in lines:
            if _norm_label(anchor.text) not in anchors:
                continue
            ax, ay = _line_center_x(anchor.box), _line_center_y(anchor.box)
            height = max(p[1] for p in anchor.box) - min(p[1] for p in anchor.box)
            width = max(p[0] for p in anchor.box) - min(p[0] for p in anchor.box)
            for line in lines:
                dx = abs(_line_center_x(line.box) - ax)
                dy = _line_center_y(line.box) - ay
                if (0 < dy <= max(100, height * 5) and dx <= max(100, width * 1.5)
                        and re.fullmatch(pattern, line.text.strip())):
                    candidates.append((dy, dx, -line.confidence, line.text.strip()))
        if candidates:
            fields[key] = min(candidates)[3]

    terminal_candidates = []
    for line in lines:
        match = re.search(r"(?i)\bterminal\s*id\s*[:：]?\s*([a-z0-9-]{5,})", line.text)
        if match:
            terminal_candidates.append((line.confidence, match.group(1)))
    terminal = max(terminal_candidates)[1] if terminal_candidates else None
    if terminal:
        fields["TERMINAL ID"] = terminal

    totals = []
    for line in lines:
        match = re.fullmatch(r"(?i)\s*total\s*[:：]?\s*([\dOo.,\s]+)\s*(?:LKR)?\s*", line.text)
        if match:
            value = _parse_money(match.group(1).replace("O", "0").replace("o", "0"))
            if value is not None and value > 0:
                totals.append((line.confidence, value))
    if not totals:
        for anchor in lines:
            if _norm_label(anchor.text) != "total":
                continue
            ay0 = min(p[1] for p in anchor.box)
            ay1 = max(p[1] for p in anchor.box)
            ax0 = min(p[0] for p in anchor.box)
            for line in lines:
                if line is anchor or min(p[0] for p in line.box) <= ax0:
                    continue
                ly0 = min(p[1] for p in line.box)
                ly1 = max(p[1] for p in line.box)
                overlap = min(ay1, ly1) - max(ay0, ly0)
                if overlap < 0.5 * min(ay1 - ay0, ly1 - ly0):
                    continue
                match = re.fullmatch(r"(?i)\s*[:：]?\s*([\dOo.,\s]+)\s*(?:LKR)?\s*", line.text)
                if match:
                    value = _parse_money(match.group(1).replace("O", "0").replace("o", "0"))
                    if value is not None and value > 0:
                        totals.append((line.confidence, value))
    amount = max(totals)[1] if totals else None
    if amount is not None:
        fields["TOTAL"] = f"{amount:,.2f}"
        fields["DEPOSIT AMOUNT"] = fields["TOTAL"]
    dt = _parse_datetime(f"{fields.get('DATE', '')} {fields.get('TIME', '')}")
    if dt:
        fields["Date & Time"] = dt.replace("T", " ")
    narration = fields.get("NARRATION")
    if narration:
        fields["Remarks"] = narration
    for line in lines:
        match = re.search(r"(?i)\btransaction\s*status\s*[:：-]?\s*(success(?:fu[l1i])?|failed|pending)\b", line.text)
        if match:
            fields["TRANSACTION STATUS"] = match.group(1)
            break
    status = _detect_status(fields.get("TRANSACTION STATUS", ""))
    if status == "success":
        fields["TRANSACTION STATUS"] = "SUCCESSFUL"
    return RepaymentResult(
        success=bool(amount is not None or account), doc_type="cash_deposit_slip",
        bank="commercial_bank", status=status,
        payee=PartyOut(name=fields.get("ACCOUNT NAME"), account=account, bank="Commercial Bank"),
        amount=amount, total_debit=amount, datetime=dt, terminal_id=terminal,
        references=ReferencesOut(remarks=narration), fields=fields,
        lines=[OcrLineOut(text=line.text, confidence=line.confidence, box=line.box) for line in lines]
              if include_lines else [],
    )


def _is_wepay_confirmation(lines) -> bool:
    blob = " ".join(ln.text.lower() for ln in lines)
    return (
        "wepay" in blob
        and any(k in blob for k in ("payment confirmation", "paymentconfirmation", "payment receipt", "paymentreceipt"))
        and any(k in blob for k in ("payment id", "paymentid", "reference no", "amount"))
    )


def _extract_wepay_confirmation(lines, include_lines: bool) -> RepaymentResult:
    labels = (
        "Paid to", "Payment ID", "Payment Date", "Account / Card", "Amount", "Status", "Reference",
        "AMOUNT", "TRACE NO", "REFERENCE NO", "DATE", "TRANSACTION STATUS", "TYPE",
        "DEBIT INSTRUMENT", "DESCRIPTION", "PAYEE NAME", "TRANSACTION REFERENCE",
    )
    fields = _build_label_fields(lines, labels, same_row=True)
    # 兼容 OCR 去掉冒号或空格（如 "PaymentID:" / "Account/Card:"）
    ordered = _sorted_by_y(lines)
    norm_map = {
        "paymentid": "Payment ID",
        "paymentdate": "Payment Date",
        "accountcard": "Account / Card",
        "amount": "Amount",
        "status": "Status",
        "transactionstatus": "Status",
        "reference": "Reference",
        "referenceno": "Reference No",
        "traceno": "Trace No",
        "date": "Date",
        "debitinstrument": "Account / Card",
        "payeename": "Payee Name",
        "description": "Description",
        "paidto": "Paid to",
    }
    for i, ln in enumerate(ordered):
        key = norm_map.get(_norm_label(ln.text))
        if not key or fields.get(key):
            continue
        val = _value_to_right(i, ordered, ln)
        if val:
            fields[key] = val.strip().lstrip(":： ").strip()
    for rk in ("Reference", "TRANSACTION REFERENCE"):
        if fields.get(rk, "").strip().upper() in {"N/A", "NA", "-"}:
            fields.pop(rk, None)
    raw_amt = fields.get("Amount") or fields.get("AMOUNT") or ""
    amount = _parse_money(raw_amt)
    if amount is not None:
        fields["Amount"] = f"LKR {amount:,.2f}"
        fields.pop("AMOUNT", None)
    dt = _parse_datetime(fields.get("Payment Date", "") or fields.get("DATE", "") or fields.get("Date", ""))
    if dt:
        fields["Date & Time"] = dt.replace("T", " ")
    ref = fields.get("Payment ID") or fields.get("REFERENCE NO") or fields.get("Reference No") or fields.get("TRACE NO")
    if ref:
        fields["Payment Reference"] = ref
        fields["Transaction Reference"] = ref
    acct_card = fields.get("Account / Card") or fields.get("DEBIT INSTRUMENT")
    payer = PartyOut(account=acct_card)
    payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
    payee_raw = fields.get("Paid to") or fields.get("PAYEE NAME") or fields.get("Payee Name")
    payee_acct = payee_raw if payee_raw and re.fullmatch(r"\d{8,14}", payee_raw.strip()) else None
    payee_name = None if payee_acct else payee_raw
    if payee_acct:
        fields["Beneficiary Account Number"] = payee_acct
    payee = PartyOut(name=payee_name, account=payee_acct)
    payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
    return _receipt_result(
        lines, fields, bank="wepay", payer=payer, payee=payee,
        amount=amount, fee=None, total=amount, dt=dt,
        reference=ref, remarks=fields.get("Reference") or fields.get("DESCRIPTION") or fields.get("Description"),
        include_lines=include_lines,
    )


def _is_marx_payment_result(lines) -> bool:
    blob = " ".join(ln.text.lower() for ln in lines)
    return bool(re.search(r"\bmarx\s+tr[il1]d\b", blob)) and (
        "payment result" in blob
        or "payment successful" in blob
        or "pay_by_" in blob
    )


def _extract_marx_payment_result(lines, include_lines: bool) -> RepaymentResult:
    """Extract Marx in-app Payment Result confirmations (Amount, Marx TrId, Method, Status)."""
    fields = _build_label_fields(lines, ("Amount", "Method", "Status"), same_row=True)
    amount = _parse_money(fields.get("Amount", ""))
    if amount is None:
        for ln in lines:
            m = re.search(r"(?i)\b(?:lkr|rs\.?)\s*([\d,]+\.\d{2}|\d[\d,]*)", ln.text)
            if m:
                amount = _parse_money(m.group(1))
                if amount is not None:
                    break
    if amount is not None:
        fields["Amount"] = f"LKR {amount:,.2f}"

    trid_anchors = [ln for ln in lines if _norm_label(ln.text) in {"marxtrid", "marxtrld"}]
    trid = None
    if trid_anchors:
        anchor = max(trid_anchors, key=lambda ln: ln.confidence)
        anchor_right = max(p[0] for p in anchor.box)
        anchor_cy = _line_center_y(anchor.box)
        anchor_h = max(20.0, max(p[1] for p in anchor.box) - min(p[1] for p in anchor.box))
        amt_ys = [max(p[1] for p in ln.box) for ln in lines if _norm_label(ln.text) == "amount" and max(p[1] for p in ln.box) < anchor_cy]
        mth_ys = [min(p[1] for p in ln.box) for ln in lines if _norm_label(ln.text) == "method" and min(p[1] for p in ln.box) > anchor_cy]
        top_bound = max(amt_ys) + 5.0 if amt_ys else anchor_cy - anchor_h * 2.5
        bot_bound = min(mth_ys) - 5.0 if mth_ys else anchor_cy + anchor_h * 2.5
        rows: list = []
        for ln in _sorted_by_y(lines):
            cy = _line_center_y(ln.box)
            if not (top_bound < cy < bot_bound):
                continue
            if min(p[0] for p in ln.box) <= anchor_right:
                continue
            txt = ln.text.strip()
            if not txt:
                continue
            if rows and abs(cy - rows[-1][0]) < 20:
                if ln.confidence > rows[-1][1]:
                    rows[-1] = (cy, ln.confidence, txt)
            else:
                rows.append((cy, ln.confidence, txt))
        if rows:
            trid = "".join(part for _, _, part in rows)
            fields["Marx TrId"] = trid

    return _receipt_result(
        lines, fields, bank="marx", payer=PartyOut(), payee=PartyOut(),
        amount=amount, fee=None, total=amount, dt=None,
        reference=trid, remarks=None, include_lines=include_lines,
    )


def _is_receipt_details_transfer(lines) -> bool:
    blob = " ".join(ln.text.lower() for ln in lines)
    return (
        ("fund transfer successfu" in blob or (
            "transfer successfu" in blob
            and ("transaction id" in blob or "receiver reference" in blob or "my reference" in blob)
        ))
        and ("receipt details" in blob)
        and ("beneficiary" in blob or "paid from" in blob)
    )


def _extract_receipt_details_transfer(lines, include_lines: bool) -> RepaymentResult:
    ordered = _sorted_by_y(lines)
    fields: dict = {"Status": "Success"}
    amount = None
    for i, ln in enumerate(ordered):
        if _norm_label(ln.text) == "amount":
            ay = _line_center_y(ln.box)
            for nxt in ordered[i + 1:]:
                if _line_center_y(nxt.box) - ay > 220:
                    break
                val = _parse_money(nxt.text)
                if val is not None and re.search(r"(?i)\b(?:lkr|rs\.?)\b|\d+\.\d{2}", nxt.text):
                    amount = val
                    fields["Amount"] = f"LKR {amount:,.2f}"
                    break
            break

    paid_from_y = next((_line_center_y(ln.box) for ln in ordered if _norm_label(ln.text) == "paidfrom"), None)
    benef_y = next((_line_center_y(ln.box) for ln in ordered if _norm_label(ln.text) == "beneficiary"), None)
    txn_id_y = next((_line_center_y(ln.box) for ln in ordered if _norm_label(ln.text) in {"transactionid", "receiverreference", "myreference"}), None)

    def _right_block(y_start, y_end):
        if y_start is None:
            return []
        end = y_end - 25 if y_end is not None else float("inf")
        rows = []
        for ln in ordered:
            cy = _line_center_y(ln.box)
            if cy < y_start - 35 or cy >= end:
                continue
            if _norm_label(ln.text) in {"paidfrom", "beneficiary"}:
                continue
            txt = ln.text.strip()
            if not txt:
                continue
            if rows and abs(cy - rows[-1][0]) < 20:
                if ln.confidence > rows[-1][1]:
                    rows[-1] = (cy, ln.confidence, txt)
            else:
                rows.append((cy, ln.confidence, txt))
        return [r[2] for r in rows]

    payer_lines = _right_block(paid_from_y, benef_y)
    payer_acct = None
    payer_name_parts = []
    for txt in payer_lines:
        if re.search(r"[\*xX]{3,}\s*\d{3,}|\d{4}\s*[\*xX]{3,}\s*\d{3,}", txt):
            payer_acct = txt
        else:
            payer_name_parts.append(txt)
    payer_name = " ".join(payer_name_parts).strip() or None
    if payer_name:
        fields["Paid From"] = payer_name
    if payer_acct:
        fields["Payer Account No"] = payer_acct

    benef_lines = _right_block(benef_y, txn_id_y)
    payee_acct = None
    payee_bank = None
    payee_name_parts = []
    for txt in benef_lines:
        if re.fullmatch(r"\d{8,16}", txt.replace(" ", "")):
            payee_acct = txt.replace(" ", "")
        elif re.search(r"(?i)(?:bank|plc|finance|leasing)\b", txt):
            payee_bank = txt
        else:
            payee_name_parts.append(txt)
    payee_name = " ".join(payee_name_parts).strip() or None
    if payee_name and _looks_like_lak_artha_name(payee_name):
        payee_name = "Lak Artha (Pvt) Ltd"
    if payee_name:
        fields["Beneficiary Name"] = payee_name
    if payee_acct:
        fields["Beneficiary Account Number"] = payee_acct
    if payee_bank:
        fields["Beneficiary Bank"] = payee_bank

    row_fields = _build_label_fields(
        lines,
        ("Transaction ID", "Receiver Reference", "My Reference", "Date and Time", "Date & Time"),
        same_row=True,
    )
    fields.update(row_fields)
    dt = _parse_datetime(fields.get("Date and Time") or fields.get("Date & Time") or "")
    ref = fields.get("Transaction ID")
    if ref:
        fields["Payment Reference"] = ref
        fields["Transaction Reference"] = ref
    if fields.get("Receiver Reference") and not fields.get("Remarks"):
        fields["Remarks"] = fields["Receiver Reference"]

    bank = _detect_bank(lines) or ("commercial_bank" if payee_bank and "commercial" in payee_bank.lower() else "")
    payer = PartyOut(name=payer_name, account=payer_acct)
    payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
    payee = PartyOut(name=payee_name, account=payee_acct, bank=payee_bank)
    payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
    return _receipt_result(
        lines, fields, bank=bank or "commercial_bank", payer=payer, payee=payee,
        amount=amount, fee=None, total=amount, dt=dt,
        reference=ref, remarks=fields.get("Remarks"), include_lines=include_lines,
    )


def _is_centered_fund_transfer_receipt(lines) -> bool:
    blob = " ".join(ln.text.lower() for ln in lines)
    if "fund transfer receipt" not in blob or "txn ref" not in blob:
        return False
    norms = {_norm_label(ln.text) for ln in lines}
    return "from" in norms and "to" in norms


def _extract_centered_fund_transfer_receipt(lines, include_lines: bool) -> RepaymentResult:
    ordered = _sorted_by_y(lines)
    fields: dict = {}
    from_y = next((_line_center_y(ln.box) for ln in ordered if _norm_label(ln.text) == "from"), None)
    to_y = next((_line_center_y(ln.box) for ln in ordered if _norm_label(ln.text) == "to"), None)
    ref_y = next((_line_center_y(ln.box) for ln in ordered if "txnref" in _norm_label(ln.text)), None)

    amount = None
    dt = None
    for ln in ordered:
        cy = _line_center_y(ln.box)
        if from_y is not None and cy >= from_y:
            break
        if amount is None and re.search(r"(?i)\b(?:lkr|rs\.?)\s*\d", ln.text):
            val = _parse_money(ln.text)
            if val is not None and val >= 1:
                amount = val
                fields["Amount"] = f"LKR {amount:,.2f}"
                continue
        if dt is None and not re.search(r"(?i)doc-\d{8}|pdf", ln.text):
            parsed = _parse_datetime(ln.text)
            if parsed:
                dt = parsed
                fields["Date & Time"] = parsed.replace("T", " ")

    def _band_texts(y0, y1):
        if y0 is None:
            return []
        end = y1 - 15 if y1 is not None else float("inf")
        rows = []
        for ln in ordered:
            cy = _line_center_y(ln.box)
            if cy <= y0 + 15 or cy >= end:
                continue
            txt = ln.text.strip()
            if not txt:
                continue
            if rows and abs(cy - rows[-1][0]) < 20:
                if ln.confidence > rows[-1][1]:
                    rows[-1] = (cy, ln.confidence, txt)
            else:
                rows.append((cy, ln.confidence, txt))
        return [r[2] for r in rows]

    payer_acct = None
    payer_parts = []
    for txt in _band_texts(from_y, to_y):
        if re.search(r"[\*xX]{3,}\d{3,}", txt) or re.fullmatch(r"\d{8,16}", txt.replace(" ", "")):
            payer_acct = txt.strip()
        else:
            payer_parts.append(txt.rstrip("."))
    payer_name = " ".join(payer_parts).strip() or None
    if payer_name:
        fields["From"] = payer_name
    if payer_acct:
        fields["Payer Account No"] = payer_acct

    payee_acct = None
    payee_bank = None
    payee_parts = []
    for txt in _band_texts(to_y, ref_y):
        if re.fullmatch(r"\d{8,16}", txt.replace(" ", "")):
            payee_acct = txt.replace(" ", "")
        elif re.search(r"(?i)(?:bank|plc|finance|leasing)\b", txt):
            payee_bank = txt
        else:
            payee_parts.append(txt)
    payee_name = " ".join(payee_parts).strip() or None
    if payee_name and _looks_like_lak_artha_name(payee_name):
        payee_name = "Lak Artha (Pvt) Ltd"
    if payee_name:
        fields["To"] = payee_name
        fields["Beneficiary Name"] = payee_name
    if payee_acct:
        fields["Beneficiary Account Number"] = payee_acct
    if payee_bank:
        fields["Beneficiary Bank"] = payee_bank

    ref = None
    for i, ln in enumerate(ordered):
        m = re.search(r"(?i)txn\s*ref\s*[:：]\s*([A-Za-z0-9/_-]+)", ln.text)
        if m:
            ref = m.group(1)
            break
        if re.fullmatch(r"(?i)txn\s*ref\s*[:：]?", ln.text.strip()):
            label_y = _line_center_y(ln.box)
            for nxt in ordered[i + 1:]:
                dy = _line_center_y(nxt.box) - label_y
                if dy < 8:
                    continue
                if dy > 140:
                    break
                cand = nxt.text.strip()
                if re.fullmatch(r"[A-Za-z0-9/_-]{6,}", cand) and not re.search(r"(?i)receiver|ref", cand):
                    ref = cand
                    break
            if ref:
                break
    if ref:
        fields["Txn Ref"] = ref
        fields["Payment Reference"] = ref
        fields["Transaction Reference"] = ref

    remarks = None
    for i, ln in enumerate(ordered):
        m = re.search(r"(?i)receiver\s*ref\s*[:：]\s*(.+)$", ln.text)
        if m and m.group(1).strip():
            remarks = m.group(1).strip()
            break
        if re.fullmatch(r"(?i)receiver\s*ref\s*[:：]?", ln.text.strip()):
            label_y = _line_center_y(ln.box)
            for nxt in ordered[i + 1:]:
                dy = _line_center_y(nxt.box) - label_y
                if dy < 8:
                    continue
                if dy > 120:
                    break
                cand = nxt.text.strip()
                if cand and not re.search(r"(?i)\b(edit\s*pdf|comment|highlight|draw|fill|more\s*tools|dfcc|lb\s*finance|auto\s*generated)\b", cand):
                    remarks = cand
                    break
            if remarks:
                break
    if remarks:
        fields["Receiver Ref"] = remarks

    bank = _detect_bank(lines) or (
        "dfcc" if ref and ref.upper().startswith("SYMF") else ""
    )
    payer = PartyOut(name=payer_name, account=payer_acct)
    payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
    payee = PartyOut(name=payee_name, account=payee_acct, bank=payee_bank)
    payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
    return _receipt_result(
        lines, fields, bank=bank, payer=payer, payee=payee,
        amount=amount, fee=None, total=amount, dt=dt,
        reference=ref, remarks=remarks, include_lines=include_lines,
    )


def _is_sinhala_centered_transfer_receipt(lines) -> bool:
    blob = " ".join(ln.text.lower() for ln in lines)
    if any(k in blob for k in (
        "from account", "pay from", "cardless", "fund transfer", "wepay", "vishwa",
        "ipay", "beneficiary notified", "transaction details", "smartpay", "receipt details",
        "transfer successful", "transaction reference", "receiver reference",
    )):
        return False
    if _is_to_only_receipt(lines):
        return False
    has_lkr = any(re.fullmatch(r"(?i)lkr\s*\d[\d,.\s]+", ln.text.strip()) for ln in lines)
    has_acct = any(re.fullmatch(r"\d{8,14}", ln.text.strip()) for ln in lines)
    has_bank = any(re.search(r"(?i)\b(?:commercial\s+bank|sampath\s+bank|peoples?\s+bank|bank\s+of\s+ceylon|hatton\s+national|seylan\s+bank|nsb|dfcc|ndb|hnb)\b", ln.text) for ln in lines)
    has_ui_cue = (
        ("back" in blob and "recent" in blob)
        or any(re.search(r"-\d{5,}/\d{5,}", ln.text) for ln in lines)
        or any(re.search(r"-\d{2}/\d{2}/\d{4}", ln.text) for ln in lines)
    )
    return has_lkr and has_acct and has_bank and has_ui_cue


def _extract_sinhala_centered_transfer_receipt(lines, include_lines: bool) -> RepaymentResult:
    ordered = _sorted_by_y(lines)
    fields: dict = {}
    amount = None
    amount_y = None
    for ln in ordered:
        if re.fullmatch(r"(?i)lkr\s*\d[\d,.\s]+", ln.text.strip()):
            val = _parse_money(ln.text)
            if val is not None and val >= 1:
                amount = val
                amount_y = _line_center_y(ln.box)
                fields["Amount"] = f"LKR {amount:,.2f}"
                break

    acct_ln = next(
        (ln for ln in ordered if re.fullmatch(r"\d{8,14}", ln.text.strip())
         and (amount_y is None or _line_center_y(ln.box) > amount_y)),
        None,
    )
    payee_acct = acct_ln.text.strip() if acct_ln else None
    acct_y = _line_center_y(acct_ln.box) if acct_ln else None
    if payee_acct:
        fields["Beneficiary Account Number"] = payee_acct

    payee_name = None
    if acct_y is not None:
        above = [
            ln for ln in ordered
            if (amount_y or 0) < _line_center_y(ln.box) < acct_y - 10
            and _looks_like_lak_artha_name(ln.text)
        ]
        if above:
            payee_name = "Lak Artha (Pvt) Ltd"
            fields["Beneficiary Name"] = payee_name
        else:
            acct_h = (
                max(20.0, max(p[1] for p in acct_ln.box) - min(p[1] for p in acct_ln.box))
                if acct_ln
                else 50.0
            )
            max_gap = max(150.0, 2.6 * acct_h)
            name_cands = []
            for ln in ordered:
                cy = _line_center_y(ln.box)
                if cy <= (amount_y or 0) + 10 or cy >= acct_y - 10 or (acct_y - cy) > max_gap:
                    continue
                if ln.confidence < 0.78:
                    continue
                cand = ln.text.strip().rstrip(".")
                if not re.fullmatch(r"[A-Za-z][A-Za-z .()&'-]{1,45}", cand):
                    continue
                if re.search(r"(?i)\b(to|from|lkr|rs|bank|back|recent|transfer|successful)\b", cand):
                    continue
                name_cands.append((cy, ln.confidence, cand))
            if name_cands:
                payee_name = max(name_cands, key=lambda item: (item[0], item[1]))[2]
                fields["Beneficiary Name"] = payee_name

    bank_ln = next(
        (ln for ln in ordered
         if re.search(r"(?i)\b(?:commercial\s+bank|sampath\s+bank|peoples?\s+bank|bank\s+of\s+ceylon|hatton\s+national|seylan\s+bank)\b", ln.text)),
        None,
    )
    payee_bank = bank_ln.text.strip().rstrip(".") if bank_ln else None
    bank_y = _line_center_y(bank_ln.box) if bank_ln else acct_y
    if payee_bank:
        fields["Beneficiary Bank"] = payee_bank

    ref = None
    ref_y = None
    dt = None
    dt_y = None
    for ln in ordered:
        txt = ln.text.strip()
        cy = _line_center_y(ln.box)
        m_ref = re.search(r"-(\d{5,}/\d{5,})", txt)
        if m_ref and ref is None:
            ref = m_ref.group(1)
            ref_y = cy
            fields["Payment Reference"] = ref
            fields["Transaction Reference"] = ref
            continue
        m_dt = re.search(
            r"-(\d{2}/\d{2}/\d{4})(?:\s*[:：.-]?\s*(\d{1,2})[.:/](\d{2})\s*([AaPp][Mm])?\b)?",
            txt,
        )
        if m_dt:
            date_part = m_dt.group(1)
            hh, mm, ampm = m_dt.group(2), m_dt.group(3), m_dt.group(4)
            parsed = None
            has_time = False
            if hh is not None and mm is not None:
                time_part = f"{hh}:{mm}" + (f" {ampm.upper()}" if ampm else "")
                parsed = _parse_datetime(f"{date_part} {time_part}")
                has_time = parsed is not None and not parsed.endswith("T00:00:00")
            if parsed is None:
                parsed = _parse_datetime(date_part)
            if parsed and (dt is None or (has_time and dt.endswith("T00:00:00"))):
                dt = parsed
                dt_y = cy
                fields["Date & Time"] = parsed.replace("T", " ")

    remarks = None
    lower_bound_y = bank_y if bank_y is not None else (acct_y or amount_y or 0.0)
    upper_cands = [y for y in (ref_y, dt_y) if y is not None]
    upper_bound_y = min(upper_cands) if upper_cands else float("inf")
    remark_cands: list[tuple[int, float, str]] = []
    for ln in ordered:
        txt = ln.text.strip()
        cy = _line_center_y(ln.box)
        if re.search(r"-(\d{5,}/\d{5,})", txt) or re.search(r"-(\d{2}/\d{2}/\d{4})", txt):
            continue
        if txt.startswith("-"):
            cand = txt.lstrip("-").strip()
            if re.match(r"^(?:\d{9,10}\s+[A-Za-z]|[A-Za-z0-9][A-Za-z0-9 ./_&-]{1,48}$)", cand):
                in_band = 1 if (lower_bound_y + 10 < cy < upper_bound_y - 10) else 0
                remark_cands.append((in_band + 1, ln.confidence, cand))
            continue
        if not (lower_bound_y + 10 < cy < upper_bound_y - 10) or ln.confidence < 0.70:
            continue
        m_inline = re.search(r"\s-\s*([A-Za-z0-9][A-Za-z0-9 ./_&-]{1,48})$", txt)
        if m_inline:
            remark_cands.append((2, ln.confidence, m_inline.group(1).strip()))
            continue
        m_tight = re.search(r"-([A-Za-z0-9][A-Za-z0-9 ./_&]{1,48})$", txt)
        if m_tight:
            remark_cands.append((1, ln.confidence, m_tight.group(1).strip()))
    if remark_cands:
        remarks = max(remark_cands, key=lambda item: (item[0], item[1]))[2]
        fields["Receiver Reference"] = remarks
        fields["Remarks"] = remarks

    has_combank_cue = bool(ref) or any(re.search(r"-\d{2}/\d{2}/\d{4}", ln.text) for ln in lines)
    if has_combank_cue or (payee_bank and "commercial" in payee_bank.lower()):
        bank = "commercial_bank"
    else:
        non_payee_lines = [ln for ln in lines if ln is not bank_ln]
        bank = _detect_bank(non_payee_lines) or _detect_bank(lines) or ""
    payee = PartyOut(name=payee_name, account=payee_acct, bank=payee_bank)
    payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
    res = _receipt_result(
        lines, fields, bank=bank, payer=PartyOut(), payee=payee,
        amount=amount, fee=None, total=amount, dt=dt,
        reference=ref, remarks=remarks, include_lines=include_lines,
    )
    if remarks:
        res.references.receiver_ref = remarks
    return res


def _is_combank_sinhala_digital_receipt(lines) -> bool:
    """ComBank Digital 僧伽罗语界面转账回执：居中 LKR + 收款方 + SYMF 参考号。"""
    blob = " ".join(ln.text.lower() for ln in lines)
    if any(k in blob for k in (
        "from account", "pay from", "cardless", "fund transfer", "wepay", "vishwa",
        "ipay", "beneficiary notified", "transaction details", "smartpay", "receipt details",
        "txn ref", "dfcc",
    )):
        return False
    norms = {_norm_label(ln.text) for ln in lines}
    if {"from", "to"}.issubset(norms):
        return False
    has_symf = any(re.search(r"(?i)symf\d{14,}", ln.text) for ln in lines)
    has_lkr = any(re.search(r"(?i)lkr\s*\d[\d,.]*", ln.text) for ln in lines)
    has_acct = any(re.fullmatch(r"\d{8,14}", ln.text.strip()) for ln in lines)
    return has_symf and has_lkr and has_acct


def _extract_combank_sinhala_digital_receipt(lines, include_lines: bool) -> RepaymentResult:
    ordered = _sorted_by_y(lines)
    fields: dict = {"Status": "Successful"}

    ref_match = None
    for ln in ordered:
        m = re.search(r"(?i)(symf\d{14,})", ln.text)
        if not m:
            continue
        exact = 1 if re.fullmatch(r"(?i)symf\d{14,}", ln.text.strip()) else 0
        score = (exact, float(getattr(ln, "confidence", 0.0) or 0.0))
        if ref_match is None or score > ref_match[0]:
            ref_match = (score, m.group(1).upper(), ln)
    ref = ref_match[1] if ref_match else None
    ref_ln = ref_match[2] if ref_match else None
    ref_y = _line_center_y(ref_ln.box) if ref_ln else None
    if ref:
        fields["Payment Reference"] = ref
        fields["Transaction Reference"] = ref

    amount = None
    amount_y = None
    amt_cands = []
    for ln in ordered:
        cy = _line_center_y(ln.box)
        if ref_y is not None and cy >= ref_y:
            break
        m = re.search(r"(?i)lkr\s*(\d[\d,.\s]*)", ln.text)
        if not m:
            continue
        val = _parse_money(m.group(1))
        if val is None or val < 1 or val >= 50_000_000:
            continue
        no_minus = 0 if ln.text.strip().startswith("-") else 1
        amt_cands.append(((no_minus, float(getattr(ln, "confidence", 0.0) or 0.0)), val, cy))
    if amt_cands:
        _, amount, amount_y = max(amt_cands, key=lambda x: x[0])
        fields["Amount"] = f"LKR {amount:,.2f}"

    acct_rows: list[tuple[float, float, float, str]] = []
    for ln in ordered:
        cy = _line_center_y(ln.box)
        if amount_y is not None and cy <= amount_y:
            continue
        if ref_y is not None and cy >= ref_y:
            break
        txt = ln.text.strip()
        if not re.fullmatch(r"\d{8,14}", txt):
            continue
        conf = float(getattr(ln, "confidence", 0.0) or 0.0)
        cx = _line_center_x(ln.box)
        if acct_rows and abs(cy - acct_rows[-1][0]) < 18:
            if conf > acct_rows[-1][1]:
                acct_rows[-1] = (cy, conf, cx, txt)
        else:
            acct_rows.append((cy, conf, cx, txt))

    payee_acct = None
    payee_acct_y = None
    payer_acct = None
    if len(acct_rows) >= 2:
        payee_acct_y, _, _, payee_acct = acct_rows[0]
        payer_acct = acct_rows[-1][3]
    elif len(acct_rows) == 1:
        payee_acct_y, _, _, payee_acct = acct_rows[0]
    if payee_acct:
        fields["Beneficiary Account Number"] = payee_acct
    if payer_acct:
        fields["From Account"] = payer_acct

    payee_name = None
    upper_name_y = payee_acct_y if payee_acct_y is not None else ref_y
    if upper_name_y is not None:
        above = [
            ln for ln in ordered
            if (amount_y or 0) < _line_center_y(ln.box) < upper_name_y - 10
            and _looks_like_lak_artha_name(ln.text)
        ]
        if above:
            payee_name = "Lak Artha (Pvt) Ltd"
        else:
            name_cands = []
            for ln in ordered:
                cy = _line_center_y(ln.box)
                if cy <= (amount_y or 0) + 10 or cy >= upper_name_y - 10:
                    continue
                if float(getattr(ln, "confidence", 0.0) or 0.0) < 0.78:
                    continue
                cand = ln.text.strip().rstrip(".")
                if not re.fullmatch(r"[A-Za-z][A-Za-z .()&'-]{2,45}", cand):
                    continue
                if re.search(r"(?i)\b(lkr|rs|dialog|transfer|successful)\b", cand):
                    continue
                name_cands.append((cy, float(getattr(ln, "confidence", 0.0) or 0.0), cand))
            if name_cands:
                payee_name = max(name_cands, key=lambda item: (item[0], item[1]))[2]
    if payee_name:
        fields["Beneficiary Name"] = payee_name

    dt = None
    dt_lower = payee_acct_y if payee_acct_y is not None else (amount_y or 0.0)
    dt_upper = ref_y if ref_y is not None else float("inf")
    for ln in ordered:
        cy = _line_center_y(ln.box)
        if cy <= dt_lower or cy >= dt_upper:
            continue
        parsed = _parse_datetime(ln.text)
        if parsed:
            dt = parsed
            break
    if dt is None and ref:
        m_symf = re.match(r"SYMF(20\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})", ref)
        if m_symf:
            s_y, s_mo, s_d, s_h, s_mi, _ = m_symf.groups()
            for ln in ordered:
                cy = _line_center_y(ln.box)
                if cy <= dt_lower or cy >= dt_upper:
                    continue
                m_line = re.search(r"\b(\d{1,2}),\s*(20\d{2})\s+(\d{1,2}):(\d{2})\b", ln.text)
                if not m_line:
                    continue
                d_val, y_val, h_val, mi_val = m_line.groups()
                if (
                    y_val == s_y
                    and int(d_val) == int(s_d)
                    and mi_val == s_mi
                    and int(h_val) % 12 == int(s_h) % 12
                ):
                    dt = f"{s_y}-{s_mo}-{s_d}T{s_h}:{s_mi}:00"
                    break
    if dt:
        fields["Date & Time"] = dt.replace("T", " ")

    my_ref = None
    receiver_ref = None
    if ref_ln is not None and ref_y is not None:
        ref_left = min(p[0] for p in ref_ln.box)
        ref_right = max(p[0] for p in ref_ln.box)
        right_cut = ref_left + (ref_right - ref_left) * 0.45
        tail_rows: list[tuple[float, float, str]] = []
        for ln in ordered:
            cy = _line_center_y(ln.box)
            if cy <= ref_y + 15 or cy > ref_y + 220:
                continue
            if min(p[0] for p in ln.box) < right_cut:
                continue
            conf = float(getattr(ln, "confidence", 0.0) or 0.0)
            if conf < 0.80:
                continue
            txt = ln.text.strip()
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{1,39}", txt):
                continue
            if tail_rows and abs(cy - tail_rows[-1][0]) < 18:
                if conf > tail_rows[-1][1]:
                    tail_rows[-1] = (cy, conf, txt)
            else:
                if tail_rows and cy - tail_rows[-1][0] > 110:
                    break
                tail_rows.append((cy, conf, txt))
        if len(tail_rows) >= 2:
            my_ref = tail_rows[0][2]
            receiver_ref = tail_rows[1][2]
        elif len(tail_rows) == 1:
            receiver_ref = tail_rows[0][2]
    if my_ref:
        fields["My Reference"] = my_ref
    if receiver_ref:
        fields["Beneficiary Reference"] = receiver_ref
        fields["Remarks"] = receiver_ref

    payer = PartyOut(account=payer_acct)
    payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
    payee = PartyOut(name=payee_name, account=payee_acct)
    payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
    res = _receipt_result(
        lines, fields, bank="commercial_bank", payer=payer, payee=payee,
        amount=amount, fee=None, total=amount, dt=dt,
        reference=ref, remarks=receiver_ref, include_lines=include_lines,
    )
    res.status = "success"
    if my_ref:
        res.references.my_ref = my_ref
    if receiver_ref:
        res.references.receiver_ref = receiver_ref
    return res


def _is_seylan_mobile_receipt(lines) -> bool:
    blob = " ".join(ln.text.lower() for ln in lines)
    return (
        ("transaction successful" in blob)
        and ("receipt details" in blob)
        and ("paid from" in blob)
        and ("paid to" in blob)
    )


def _extract_seylan_mobile_receipt(lines, include_lines: bool) -> RepaymentResult:
    ordered = _sorted_by_y(lines)
    fields: dict = {"Status": "Success"}
    row_fields = _build_label_fields(
        lines,
        ("Date/Time", "Beneficiary Reference", "Your Reference", "Transaction ID", "Amount"),
        same_row=True,
    )
    fields.update(row_fields)
    paid_from_y = next((_line_center_y(ln.box) for ln in ordered if _norm_label(ln.text) == "paidfrom"), None)
    paid_to_y = next((_line_center_y(ln.box) for ln in ordered if _norm_label(ln.text) == "paidto"), None)
    dt_y = next((_line_center_y(ln.box) for ln in ordered if _norm_label(ln.text) in {"datetime", "beneficiaryreference", "transactionid"}), None)

    def _right_vals(y0, y1):
        if y0 is None:
            return []
        end = y1 - 15 if y1 is not None else float("inf")
        rows = []
        for ln in ordered:
            cy = _line_center_y(ln.box)
            if cy < y0 - 25 or cy >= end:
                continue
            if _norm_label(ln.text) in {"paidfrom", "paidto"}:
                continue
            txt = ln.text.strip()
            if not txt:
                continue
            if rows and abs(cy - rows[-1][0]) < 18:
                if ln.confidence > rows[-1][1]:
                    rows[-1] = (cy, ln.confidence, txt)
            else:
                rows.append((cy, ln.confidence, txt))
        return [r[2] for r in rows]

    payer_acct = None
    payer_parts = []
    for txt in _right_vals(paid_from_y, paid_to_y):
        if re.search(r"[\*xX]{3,}", txt):
            payer_acct = txt
        elif txt.lower() not in {"savings", "current"}:
            payer_parts.append(txt)
    payer_name = " ".join(payer_parts).strip() or None
    if payer_name:
        fields["Paid From"] = payer_name
    if payer_acct:
        fields["Payer Account No"] = payer_acct

    payee_acct = None
    payee_bank = None
    payee_parts = []
    for txt in _right_vals(paid_to_y, dt_y):
        if re.fullmatch(r"\d{8,16}", txt.replace(" ", "")):
            payee_acct = txt.replace(" ", "")
        elif re.search(r"(?i)\b(bank|plc|ceft|finance)\b", txt):
            payee_bank = txt
        else:
            payee_parts.append(txt)
    payee_name = " ".join(payee_parts).strip() or None
    if payee_name and _looks_like_lak_artha_name(payee_name):
        payee_name = "Lak Artha (Pvt) Ltd"
    if payee_name:
        fields["Beneficiary Name"] = payee_name
    if payee_acct:
        fields["Beneficiary Account Number"] = payee_acct
    if payee_bank:
        fields["Beneficiary Bank"] = payee_bank

    amount = _parse_money(fields.get("Amount", ""))
    if amount is not None:
        fields["Amount"] = f"LKR {amount:,.2f}"
    dt = _parse_datetime(fields.get("Date/Time", ""))
    ref = fields.get("Transaction ID")
    remarks = fields.get("Beneficiary Reference") or fields.get("Your Reference")
    payer = PartyOut(name=payer_name, account=payer_acct)
    payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
    payee = PartyOut(name=payee_name, account=payee_acct, bank=payee_bank)
    payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
    return _receipt_result(
        lines, fields, bank="seylan_bank", payer=payer, payee=payee,
        amount=amount, fee=None, total=amount, dt=dt,
        reference=ref, remarks=remarks, include_lines=include_lines,
    )


def _is_ipay_paid_card(lines) -> bool:
    blob = " ".join(ln.text.lower() for ln in lines)
    return (
        "paid by" in blob
        and "paid to" in blob
        and "transaction id" in blob
        and ("pay again" in blob or re.search(r"\bpaid\b", blob))
    )


def _extract_ipay_paid_card(lines, include_lines: bool) -> RepaymentResult:
    ordered = _sorted_by_y(lines)
    fields: dict = {"Status": "PAID"}
    amount = None
    dt = None
    txn_y = next((_line_center_y(ln.box) for ln in ordered if _norm_label(ln.text) == "transactionid"), None)
    for ln in ordered:
        cy = _line_center_y(ln.box)
        if txn_y is not None and cy >= txn_y:
            break
        if amount is None and re.search(r"(?i)\b(?:lkr|rs\.?)\s*\d", ln.text):
            val = _parse_money(ln.text)
            if val is not None and val >= 1:
                amount = val
                fields["Amount"] = f"LKR {amount:,.2f}"
                continue
        if dt is None:
            parsed = _parse_datetime(re.sub(r"(?i)^(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)\s+", "", ln.text.strip()))
            if parsed:
                dt = parsed
    row_fields = _build_label_fields(lines, ("Transaction ID",), same_row=True)
    fields.update(row_fields)
    paid_by_y = next((_line_center_y(ln.box) for ln in ordered if _norm_label(ln.text) == "paidby"), None)
    paid_to_y = next((_line_center_y(ln.box) for ln in ordered if _norm_label(ln.text) == "paidto"), None)
    pay_again_y = next((_line_center_y(ln.box) for ln in ordered if _norm_label(ln.text) == "payagain"), None)

    def _vals_between(y0, y1):
        if y0 is None:
            return []
        end = y1 - 20 if y1 is not None else float("inf")
        out = []
        for ln in ordered:
            cy = _line_center_y(ln.box)
            if cy < y0 - 25 or cy >= end:
                continue
            if _norm_label(ln.text) in {"paidby", "paidto"}:
                continue
            txt = ln.text.strip()
            if txt:
                out.append(txt)
        return out

    payer_acct = None
    payer_bank = None
    for txt in _vals_between(paid_by_y, paid_to_y):
        if re.search(r"[\*xX]{3,}\d{3,}", txt):
            payer_acct = txt
        elif not payer_bank:
            payer_bank = txt
    if payer_bank:
        fields["Paid by"] = payer_bank
    if payer_acct:
        fields["Payer Account No"] = payer_acct

    payee_acct = None
    payee_bank = None
    for txt in _vals_between(paid_to_y, pay_again_y):
        if re.fullmatch(r"\d{8,16}", txt.replace(" ", "")):
            payee_acct = txt.replace(" ", "")
        elif re.search(r"(?i)\b(bank|plc|finance)\b", txt):
            payee_bank = txt
    if payee_bank:
        fields["Beneficiary Bank"] = payee_bank
    if payee_acct:
        fields["Beneficiary Account Number"] = payee_acct

    ref = fields.get("Transaction ID")
    payer = PartyOut(bank=payer_bank, account=payer_acct)
    payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
    payee = PartyOut(bank=payee_bank, account=payee_acct)
    payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
    return _receipt_result(
        lines, fields, bank="ipay", payer=payer, payee=payee,
        amount=amount, fee=None, total=amount, dt=dt,
        reference=ref, remarks=None, include_lines=include_lines,
    )


def _is_nsb_pay_receipt(lines) -> bool:
    blob = " ".join(ln.text.lower() for ln in lines)
    return (
        "payment details" in blob
        and "fund transfer" in blob
        and "paid using" in blob
        and ("to account no" in blob or "to bank" in blob)
    )


def _extract_nsb_pay_receipt(lines, include_lines: bool) -> RepaymentResult:
    labels = (
        "Beneficiary Name", "Fee", "To Account No", "To Bank",
        "Description", "Paid Using", "Transaction ID", "Customer Name",
    )
    filtered = [ln for ln in lines if _norm_label(ln.text) != "back"]
    fields = _build_label_fields(filtered, labels, same_row=True)
    if not fields.get("Beneficiary Name"):
        for ln in filtered:
            m = re.match(
                r"(?i)^\s*benef[il1]c[il1]?a?ry\s*name\s*[:：]?\s*(.+)$",
                ln.text.strip(),
            )
            if m and m.group(1).strip():
                fields["Beneficiary Name"] = m.group(1).strip()
                break
    ordered = _sorted_by_y(filtered)
    amount = None
    ft_y = next((_line_center_y(ln.box) for ln in ordered if _norm_label(ln.text) == "fundtransfer"), None)
    benef_y = next(
        (_line_center_y(ln.box) for ln in ordered if _norm_label(ln.text).startswith("beneficiaryname")),
        None,
    )
    for ln in ordered:
        cy = _line_center_y(ln.box)
        if ft_y is not None and cy <= ft_y:
            continue
        if benef_y is not None and cy >= benef_y:
            break
        val = _parse_money(ln.text)
        if val is not None and re.search(r"(?i)(?:rs\.?|lkr)\s*\d", ln.text):
            amount = val
            fields["Amount"] = f"LKR {amount:,.2f}"
            break
    fee = _parse_money(fields.get("Fee", ""))
    if fee is not None:
        fields["Fee"] = f"LKR {fee:,.2f}"
    total = (amount + fee) if (amount is not None and fee is not None) else amount
    payee_name = fields.get("Beneficiary Name")
    if payee_name and _looks_like_lak_artha_name(payee_name):
        payee_name = "Lak Artha (Pvt) Ltd"
        fields["Beneficiary Name"] = payee_name
    dt = _find_datetime(lines)
    payer = PartyOut(name=fields.get("Customer Name"), account=fields.get("Paid Using"))
    payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
    payee = PartyOut(name=payee_name, account=fields.get("To Account No"), bank=fields.get("To Bank"))
    payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
    return _receipt_result(
        lines, fields, bank="nsb", payer=payer, payee=payee,
        amount=amount, fee=fee, total=total, dt=dt,
        reference=fields.get("Transaction ID"), remarks=fields.get("Description"),
        include_lines=include_lines,
    )


def _is_amana_transfer_receipt(lines) -> bool:
    blob = " ".join(ln.text.lower() for ln in lines)
    return "amana bank" in blob and "transfer confirmation" in blob


def _extract_amana_transfer_receipt(lines, include_lines: bool) -> RepaymentResult:
    labels = ("Amount", "Date & Time", "Purpose", "Receipt ID", "Status")
    fields = _build_label_fields(lines, labels, same_row=True)
    fields = {k: v.lstrip(":： ").strip() for k, v in fields.items()}
    amount = _parse_money(fields.get("Amount", ""))
    if amount is not None:
        fields["Amount"] = f"LKR {amount:,.2f}"
    dt = _parse_datetime(fields.get("Date & Time", ""))
    payee_acct = None
    payer_acct = None
    for ln in lines:
        txt = ln.text.strip()
        if re.fullmatch(r"\d{8,14}", txt) and txt != fields.get("Receipt ID"):
            payee_acct = txt
        elif re.fullmatch(r"[Xx\*]{5,}\d{3,4}", txt):
            payer_acct = txt
    if payee_acct:
        fields["Beneficiary Account Number"] = payee_acct
    if payer_acct:
        fields["Payer Account No"] = payer_acct
    payer = PartyOut(account=payer_acct)
    payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
    payee = PartyOut(account=payee_acct)
    payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
    return _receipt_result(
        lines, fields, bank="amana_bank", payer=payer, payee=payee,
        amount=amount, fee=None, total=amount, dt=dt,
        reference=fields.get("Receipt ID"), remarks=fields.get("Purpose"),
        include_lines=include_lines,
    )


def _is_rdb_receipt(lines) -> bool:
    blob = " ".join(ln.text.lower() for ln in lines)
    return (
        ("rdb bank" in blob or "regional development bank" in blob)
        and ("transaction receipt" in blob or "destination account" in blob)
    )


def _extract_rdb_receipt(lines, include_lines: bool) -> RepaymentResult:
    labels = (
        "Sender's Name", "Bank Name", "Bank Account Number",
        "Transaction Amount", "Transaction Date/Time", "Transaction Type",
        "Transaction ID", "Status", "Beneficiary Name",
        "Destination Bank", "Destination Account No.", "Reference",
        "Convenience Fee",
    )
    fields = _build_label_fields(lines, labels, same_row=True)
    amount = _parse_money(fields.get("Transaction Amount", ""))
    if amount is not None:
        fields["Transaction Amount"] = f"LKR {amount:,.2f}"
        fields.setdefault("Amount", fields["Transaction Amount"])
    fee = _parse_money(fields.get("Convenience Fee", ""))
    if fee is not None:
        fields["Convenience Fee"] = f"LKR {fee:,.2f}"
    total = (amount + fee) if (amount is not None and fee is not None) else amount
    dt = _parse_datetime(fields.get("Transaction Date/Time", ""))
    payee_name = fields.get("Beneficiary Name")
    if payee_name and _looks_like_lak_artha_name(payee_name):
        payee_name = "Lak Artha (Pvt) Ltd"
        fields["Beneficiary Name"] = payee_name
    if fields.get("Destination Account No."):
        fields.setdefault("Beneficiary Account Number", fields["Destination Account No."])
    if fields.get("Destination Bank"):
        fields.setdefault("Beneficiary Bank", fields["Destination Bank"])
    payer = PartyOut(
        name=fields.get("Sender's Name"),
        account=fields.get("Bank Account Number"),
        bank=fields.get("Bank Name") or "RDB Bank",
    )
    payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
    payee = PartyOut(
        name=payee_name,
        account=fields.get("Destination Account No."),
        bank=fields.get("Destination Bank"),
    )
    payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
    return _receipt_result(
        lines, fields, bank="rdb", payer=payer, payee=payee,
        amount=amount, fee=fee, total=total, dt=dt,
        reference=fields.get("Transaction ID"), remarks=fields.get("Reference"),
        include_lines=include_lines,
    )


def _is_centrix_receipt(lines) -> bool:
    blob = " ".join(ln.text.lower() for ln in lines)
    return bool(re.search(r"\bcentrix\b", blob)) and (
        "transaction id" in blob or "to account no" in blob or "beneficiary name" in blob
    ) and ("amount" in blob or "paid using" in blob)


def _extract_centrix_receipt(lines, include_lines: bool) -> RepaymentResult:
    labels = (
        "Amount", "Status", "Date", "Beneficiary Name",
        "To Account No", "To Bank", "Paid Using", "Description", "Transaction ID",
    )
    fields = _build_label_fields(lines, labels, same_row=True)
    amount = _parse_money(fields.get("Amount", ""))
    if amount is not None:
        fields["Amount"] = f"LKR {amount:,.2f}"
    dt = _parse_datetime(fields.get("Date", ""))
    if dt:
        fields["Date"] = dt.replace("T", " ")
    payee_name = fields.get("Beneficiary Name")
    if payee_name and _looks_like_lak_artha_name(payee_name):
        payee_name = "Lak Artha (Pvt) Ltd"
        fields["Beneficiary Name"] = payee_name
    payee_acct = _account_token(fields.get("To Account No", "")) or fields.get("To Account No")
    if payee_acct:
        fields["To Account No"] = payee_acct
        fields.setdefault("Beneficiary Account Number", payee_acct)
    payee_bank = fields.get("To Bank")
    if payee_bank:
        fields.setdefault("Beneficiary Bank", payee_bank)
    paid_using = fields.get("Paid Using") or ""
    payer_bank = None
    payer_acct = None
    if paid_using:
        m = re.match(r"^\s*(.+?)\s*[-–]\s*([*\dXx]{3,})\s*$", paid_using)
        if m:
            payer_bank = m.group(1).strip()
            payer_acct = m.group(2).strip()
            fields.setdefault("Payer Bank", payer_bank)
            fields.setdefault("Payer Account No", payer_acct)
        else:
            payer_bank = paid_using.strip()
    payer = PartyOut(account=payer_acct, bank=payer_bank)
    payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
    payee = PartyOut(name=payee_name, account=payee_acct, bank=payee_bank)
    payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
    return _receipt_result(
        lines, fields, bank="centrix", payer=payer, payee=payee,
        amount=amount, fee=None, total=amount, dt=dt,
        reference=fields.get("Transaction ID"), remarks=fields.get("Description"),
        include_lines=include_lines,
    )


def _is_seylan_fund_transfer_receipt(lines) -> bool:
    blob = " ".join(ln.text.lower() for ln in lines)
    if (
        "seylan" in blob
        and "fund transfer receipt" in blob
        and ("source account" in blob or "destination account" in blob)
    ):
        return True
    has_source_and_dest = (
        "source account" in blob
        and ("destination account details" in blob or "destination account" in blob)
    )
    top_hits = sum(
        1 for marker in (
            "transaction reference",
            "transaction type",
            "transaction date/time",
            "beneficiary reference",
            "transaction purpose",
        )
        if marker in blob
    )
    return has_source_and_dest and top_hits >= 3


def _boc_flex_match_label(text: str) -> Optional[str]:
    """Match BOC Flex labels with tolerance for low-res OCR typos."""
    n = _norm_label(text)
    if not n:
        return None
    for lbl in _BOC_FLEX_LABELS:
        if n == _norm_label(lbl):
            return lbl
    is_txn_prefix = bool(re.search(r"^(?:transact|trarsact|trarrsact|trarrizct|trareec|tars|t[ir][ae]n?[rs]?[ae]?[cs]t)", n))
    if is_txn_prefix or n.startswith("tr"):
        if re.search(r"a[mrn][o0uc]{1,2}u?[nr]{1,2}t|arm[o0]urt|ar[o0]urt|an[o0]urt|amoure", n):
            return "Transaction Amount"
        if any(k in n for k in ("date", "dute", "dude", "time", "tine")) and ("date" in n or "dute" in n or "dude" in n or "and" in n or len(n) >= 12):
            return "Transaction Date & Time"
        if n.endswith(("id", "io", "ld")) and ("trans" in n or "trar" in n or len(n) >= 11):
            return "Transaction ID"
        if "statu" in n or "starus" in n or "styrus" in n or n.endswith("stat"):
            return "Transaction Status"
    if "charge" in n and "fee" in n:
        return "Charges & Fee"
    if n in {"remarks", "remark", "ramrts", "reraks", "rernaks"} or re.fullmatch(r"re[mr][ae]r?k?s?", n):
        return "Remarks"
    if n.startswith("account") and any(k in n for k in ("num", "nanb", "namb", "nmbe")):
        return "Account Number"
    if re.fullmatch(r"acc[o0u]{1,2}[rn][tc]n[o0as]", n):
        return "Account No"
    if any(k in n for k in ("sender", "sander", "soncer")) or n.startswith(("serar", "ssryr", "sorxt")):
        if any(k in n for k in ("name", "narne", "nane", "nore", "nare", "nae")):
            return "Sender's Name"
        if any(k in n for k in ("bank", "bark", "bana", "cank", "dank")):
            return "Sender's Bank"
    if any(tok in n for tok in ("beneficiary", "bengficiary", "berefciary", "benetciary", "benefciary", "beneisiary", "benefgary", "benetgary")):
        if any(k in n for k in ("name", "narne", "nane", "nare", "nre")):
            return "Beneficiary Name"
        if any(k in n for k in ("bank", "bark")):
            return "Beneficiary Bank"
    return None


def _extract_boc_flex(lines, include_lines: bool) -> RepaymentResult:
    ordered = _sorted_by_y(lines)
    sender_y = next(
        (
            _line_center_y(ln.box)
            for ln in ordered
            if any(s in _norm_label(ln.text) for s in ("sender", "sander", "sorch"))
            and any(d in _norm_label(ln.text) for d in ("detail", "detal", "deral", "doral"))
        ),
        None,
    )
    bene_y = next(
        (
            _line_center_y(ln.box)
            for ln in ordered
            if any(t in _norm_label(ln.text) for t in ("beneficiary", "bensfclary", "banefciary", "senetcay", "bene"))
            and any(d in _norm_label(ln.text) for d in ("detail", "detal", "datals", "ac"))
        ),
        None,
    )
    cands: dict[str, list[tuple[float, str]]] = {}

    def add_cand(key: str, val: str, conf: float) -> None:
        cleaned = re.sub(r"^\s*[:：]\s*", "", val).strip()
        if cleaned:
            cands.setdefault(key, []).append((float(conf or 0.0), cleaned))

    for ln in ordered:
        txt = ln.text.strip()
        if ":" in txt or "：" in txt:
            left_part, right_part = re.split(r"[:：]", txt, maxsplit=1)
            lbl = _boc_flex_match_label(left_part)
            if lbl and right_part.strip():
                add_cand(lbl, right_part, ln.confidence)
                continue
        lbl = _boc_flex_match_label(txt)
        if not lbl:
            continue
        l_top = min(p[1] for p in ln.box)
        l_bottom = max(p[1] for p in ln.box)
        l_right = max(p[0] for p in ln.box)
        l_cy = _line_center_y(ln.box)
        l_h = max(20.0, l_bottom - l_top)
        if lbl == "Account Number" and bene_y is not None and l_cy > bene_y:
            lbl = "Account No"
        elif lbl == "Account No" and sender_y is not None and bene_y is not None and sender_y < l_cy < bene_y:
            lbl = "Account Number"
        for other in ordered:
            if other is ln:
                continue
            if min(p[0] for p in other.box) < max(350.0, l_right + 10.0):
                continue
            o_top = min(p[1] for p in other.box)
            o_bottom = max(p[1] for p in other.box)
            o_cy = _line_center_y(other.box)
            overlap = min(l_bottom, o_bottom) - max(l_top, o_top)
            if overlap >= 0.35 * min(l_h, max(12.0, o_bottom - o_top)) or abs(o_cy - l_cy) <= 0.65 * l_h:
                if _boc_flex_match_label(other.text) is not None:
                    continue
                add_cand(lbl, other.text, other.confidence)

    fields: dict[str, str] = {}
    amount = fee = None
    for money_key in ("Transaction Amount", "Charges & Fee"):
        parsed_cands = []
        for conf, raw in cands.get(money_key, []):
            val = _parse_money(_normalize_money_text(raw))
            if val is not None and val < 50_000_000:
                parsed_cands.append((bool(re.search(r"[.,]\d{2}\b", raw)), conf, val))
        if parsed_cands:
            _, _, best_val = max(parsed_cands)
            fields[money_key] = f"LKR {best_val:,.2f}"
            if money_key == "Transaction Amount":
                amount = best_val
            else:
                fee = best_val

    dt = None
    dt_cands = []
    for conf, raw in cands.get("Transaction Date & Time", []):
        norm_raw = re.sub(r"(?i)(\d{1,2}[:.]\d{2}\s*[ap])[nm]\b", r"\1M", raw)
        parsed_dt = _parse_datetime(norm_raw)
        if parsed_dt:
            dt_cands.append((conf, parsed_dt))
    if dt_cands:
        _, dt = max(dt_cands)
        fields["Transaction Date & Time"] = dt.replace("T", " ")

    id_cands = [
        (bool(re.fullmatch(r"(?i)FX\d{8,}", raw.strip())), conf, raw.strip())
        for conf, raw in cands.get("Transaction ID", [])
        if re.fullmatch(r"[A-Za-z0-9-]{6,}", raw.strip())
    ]
    if id_cands:
        fields["Transaction ID"] = max(id_cands)[2]

    status_cands = []
    for conf, raw in cands.get("Transaction Status", []):
        m = re.search(r"(?i)\b(successful|success|failed|fail|pending)\b", raw)
        if m:
            status_cands.append((conf, m.group(1).upper()))
    if status_cands:
        fields["Transaction Status"] = max(status_cands)[1]

    for key in ("Remarks", "Sender's Name", "Beneficiary Name"):
        if cands.get(key):
            fields[key] = max(cands[key], key=lambda item: item[0])[1]

    for bank_key, patterns in (
        ("Sender's Bank", [(r"(?i)[bd][ae][nr]?[sk]{1,2}\s*[o0ed]f\s*c[eo]y[lc/]*[o0]?n|[bd][ae]nk\s*[o0e]f\s*ceyon", "Bank of Ceylon")]),
        ("Beneficiary Bank", [(r"(?i)c[o0]r?[mn]{1,2}er[cdie]{0,4}[ae]?[l1]\s*ba[rn]k", "Commercial Bank")]),
    ):
        bank_cands = cands.get(bank_key, [])
        if bank_cands:
            matched = []
            for conf, raw in bank_cands:
                for pat, canonical in patterns:
                    if re.search(pat, raw):
                        matched.append((conf, canonical))
            fields[bank_key] = max(matched, key=lambda item: item[0])[1] if matched else max(bank_cands, key=lambda item: item[0])[1]

    for acct_key in ("Account Number", "Account No"):
        acct_cands = [
            (bool(re.fullmatch(r"[*xX\d]{4,20}", raw.strip())), len(re.sub(r"\D", "", raw)), conf, raw.strip())
            for conf, raw in cands.get(acct_key, [])
            if re.search(r"\d{3,}", raw)
        ]
        if acct_cands:
            fields[acct_key] = max(acct_cands)[3]

    payer = PartyOut(
        name=fields.get("Sender's Name"),
        account=fields.get("Account Number"),
        bank=fields.get("Sender's Bank") or "Bank of Ceylon",
    )
    payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
    payee_name = fields.get("Beneficiary Name")
    payee_acct = _account_token(fields.get("Account No", "")) or fields.get("Account No")
    payee = PartyOut(
        name=payee_name,
        account=payee_acct,
        bank=fields.get("Beneficiary Bank"),
    )
    payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
    total = (amount + fee) if (amount is not None and fee is not None) else amount
    res = _receipt_result(
        lines, fields, bank="boc", payer=payer, payee=payee,
        amount=amount, fee=fee, total=total, dt=dt,
        reference=fields.get("Transaction ID"), remarks=fields.get("Remarks"),
        include_lines=include_lines,
    )
    # Keep BOC Flex's native "Transaction Date & Time" without duplicating Date & Time unless needed
    if fields.get("Transaction Date & Time") and res.fields.get("Date & Time") == fields.get("Transaction Date & Time"):
        res.fields.pop("Date & Time", None)
    return res


def _extract_seylan_fund_transfer_receipt(lines, include_lines: bool) -> RepaymentResult:
    ordered = _sorted_by_y(lines)
    src_y = next((_line_center_y(ln.box) for ln in ordered if _norm_label(ln.text) == "sourceaccount"), None)
    dst_y = next(
        (
            _line_center_y(ln.box)
            for ln in ordered
            if _norm_label(ln.text) in {"destinationaccountdetails", "destinationaccount"}
        ),
        None,
    )
    top_end = min(y for y in (src_y, dst_y) if y is not None) if (src_y is not None or dst_y is not None) else float("inf")
    top_lines = [ln for ln in ordered if _line_center_y(ln.box) < top_end]
    top_labels = (
        "Transaction Reference", "Transaction Type", "Transaction Date/Time",
        "Amount", "Status", "Beneficiary Reference", "Transaction Purpose",
    )
    fields = _build_label_fields(top_lines, top_labels, same_row=True)

    payer_acct = None
    if src_y is not None:
        src_end = dst_y if dst_y is not None else float("inf")
        src_lines = [ln for ln in ordered if src_y < _line_center_y(ln.box) < src_end]
        src_fields = _build_label_fields(src_lines, ("Account No", "Account Type"), same_row=True)
        payer_acct = _account_token(src_fields.get("Account No", "")) or src_fields.get("Account No")
        if payer_acct:
            fields["Payer Account No"] = payer_acct
        if src_fields.get("Account Type"):
            fields["Source Account Type"] = src_fields["Account Type"]

    payee_acct = None
    payee_name = None
    payee_bank = None
    if dst_y is not None:
        dst_lines = [ln for ln in ordered if _line_center_y(ln.box) > dst_y]
        dst_fields = _build_label_fields(
            dst_lines,
            ("Account No", "Account Type", "Beneficiary Name", "Bank Name", "Beneficiary Bank"),
            same_row=True,
        )
        payee_acct = _account_token(dst_fields.get("Account No", "")) or dst_fields.get("Account No")
        if payee_acct:
            fields["Beneficiary Account Number"] = payee_acct
        payee_name = dst_fields.get("Beneficiary Name")
        if payee_name and _looks_like_lak_artha_name(payee_name):
            payee_name = "Lak Artha (Pvt) Ltd"
        if payee_name:
            fields["Beneficiary Name"] = payee_name
        payee_bank = dst_fields.get("Beneficiary Bank") or dst_fields.get("Bank Name")
        if payee_bank:
            fields["Beneficiary Bank"] = payee_bank

    if not payee_bank and str(fields.get("Transaction Type", "")).strip().upper() == "INTERNAL":
        payee_bank = "Seylan Bank"

    amount = _parse_money(fields.get("Amount", ""))
    if amount is not None:
        fields["Amount"] = f"LKR {amount:,.2f}"
    dt = _parse_datetime(fields.get("Transaction Date/Time", ""))
    if dt:
        fields["Transaction Date/Time"] = dt.replace("T", " ")
    remarks = fields.get("Beneficiary Reference") or fields.get("Transaction Purpose")
    payer = PartyOut(account=payer_acct, bank="Seylan Bank")
    payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
    payee = PartyOut(name=payee_name, account=payee_acct, bank=payee_bank)
    payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
    return _receipt_result(
        lines, fields, bank="seylan_bank", payer=payer, payee=payee,
        amount=amount, fee=None, total=amount, dt=dt,
        reference=fields.get("Transaction Reference"), remarks=remarks,
        include_lines=include_lines,
    )


def _is_seylan_transfer_voucher(lines) -> bool:
    blob = " ".join(ln.text.lower() for ln in lines)
    compact = re.sub(r"[^a-z]", "", blob)
    if "seylan" not in compact or "fundstransfervoucher" not in compact:
        return False
    has_validation = "accounttransfer" in compact or "valuedate" in compact
    has_party_or_amount = bool(re.search(r"\b(?:dr|cr)\s*\.?\s*\d{10,16}", blob)) or "amount" in compact
    return has_validation and has_party_or_amount


def _extract_seylan_transfer_voucher(lines, include_lines: bool) -> RepaymentResult:
    ordered = _sorted_by_y(lines)
    fields: dict = {"Transaction Type": "Account Transfer"}

    value_dates: set[str] = set()
    for ln in ordered:
        m_vd = re.search(r"(?i)value\s*date\s*(20\d{2}-\d{2}-\d{2})", ln.text)
        if m_vd:
            value_dates.add(m_vd.group(1))

    dt_votes: dict[str, list[float]] = {}
    for ln in ordered:
        m_dt = re.search(r"(20\d{2}-\d{2}-\d{2})\s*(\d{2}:\d{2}:\d{2})", ln.text)
        if m_dt:
            parsed = _parse_datetime(f"{m_dt.group(1)} {m_dt.group(2)}")
            if parsed:
                dt_votes.setdefault(parsed, []).append(float(getattr(ln, "confidence", 0.0) or 0.0))
    dt = None
    if dt_votes:
        dt = max(
            dt_votes,
            key=lambda cand: (
                cand[:10] in value_dates,
                len(dt_votes[cand]),
                sum(dt_votes[cand]),
            ),
        )

    payer_acct = payer_name = None
    dr_candidates: list[tuple[bool, float, str, str]] = []
    payee_acct = payee_name = None
    cr_candidates: list[tuple[bool, float, str, str]] = []
    for ln in ordered:
        txt = ln.text.strip()
        conf = float(getattr(ln, "confidence", 0.0) or 0.0)
        m_dr = re.match(r"(?i)^dr\.?\s*(\d{10,16})\s*(.*)$", txt)
        if m_dr:
            name_part = _clean(m_dr.group(2))
            dr_candidates.append((" " in name_part, conf, m_dr.group(1), name_part))
        m_cr = re.match(r"(?i)^cr\.?\s*(\d{10,16})\s*(.*)$", txt)
        if m_cr:
            name_part = _clean(m_cr.group(2))
            cr_candidates.append((" " in name_part, conf, m_cr.group(1), name_part))
    if dr_candidates:
        _, _, payer_acct, payer_name = max(dr_candidates)
        if payer_name == "SUS-CRMEXCESS":
            payer_name = "SUS-CRM EXCESS"
    if cr_candidates:
        _, _, payee_acct, raw_payee_name = max(cr_candidates)
        payee_name = "Lak Artha (Pvt) Ltd" if _looks_like_lak_artha_name(raw_payee_name) else raw_payee_name
    if payer_acct:
        fields["Payer Account No"] = payer_acct
    if payer_name:
        fields["Payer Name"] = payer_name
    if payee_acct:
        fields["Beneficiary Account Number"] = payee_acct
    if payee_name:
        fields["Beneficiary Name"] = payee_name

    amount_anchor_ys = [
        _line_center_y(ln.box)
        for ln in ordered
        if _norm_label(ln.text) in {"amount", "lkr"}
    ]
    amount = None
    amt_candidates: list[tuple[bool, float, float]] = []
    for ln in ordered:
        txt = ln.text.strip()
        if re.match(r"(?i)^(?:dr|cr|o/a)\b", txt):
            continue
        if amount_anchor_ys and not any(abs(_line_center_y(ln.box) - ay) <= 100 for ay in amount_anchor_ys):
            if not re.search(r"(?i)\blkr\b", txt):
                continue
        clean_num = re.sub(r"^\*+", "", txt).strip()
        m_exact = re.search(r"\b(\d[\d,]*\.\d{2})(?!\d)", clean_num)
        if m_exact:
            val = _parse_money(m_exact.group(1))
            if val is not None and val >= 10:
                amt_candidates.append((True, float(getattr(ln, "confidence", 0.0) or 0.0), val))
    if amt_candidates:
        amount = max(amt_candidates)[2]
        fields["Amount"] = f"LKR {amount:,.2f}"

    ref = None
    excluded_nums = {x for x in (payer_acct, payee_acct) if x}
    ref_candidates: list[tuple[float, str]] = []
    for ln in ordered:
        txt = ln.text.strip()
        if re.fullmatch(r"\d{9,14}", txt) and txt not in excluded_nums:
            ref_candidates.append((float(getattr(ln, "confidence", 0.0) or 0.0), txt))
    if ref_candidates:
        ref = max(ref_candidates)[1]

    remarks = None
    rev_candidates: list[tuple[bool, float, str]] = []
    for ln in ordered:
        txt = ln.text.strip()
        if re.match(r"(?i)^rev\s*cash", txt):
            rev_candidates.append((" " in txt, float(getattr(ln, "confidence", 0.0) or 0.0), txt))
    if rev_candidates:
        remarks = max(rev_candidates)[2]

    payer = PartyOut(name=payer_name or None, account=payer_acct, bank="Seylan Bank")
    payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
    payee = PartyOut(name=payee_name or None, account=payee_acct, bank="Seylan Bank")
    payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
    return _receipt_result(
        lines, fields, bank="seylan_bank", payer=payer, payee=payee,
        amount=amount, fee=None, total=amount, dt=dt,
        reference=ref, remarks=remarks, include_lines=include_lines,
    )


def _is_fintrex_receipt(lines) -> bool:
    blob = " ".join(ln.text.lower() for ln in lines)
    return "fintrex" in blob and (
        "fund transfer" in blob
        or "beneficiary a/c number" in blob
        or "sender a/c number" in blob
    )


def _extract_fintrex_receipt(lines, include_lines: bool) -> RepaymentResult:
    labels = (
        "Amount",
        "Transaction Date & Time",
        "Charges & Fee",
        "Remarks",
        "Transaction Status",
        "Beneficiary A/C Number",
        "Beneficiary Name",
        "Beneficiary Bank",
        "Sender A/C Number",
        "Sender's Name",
        "Sender's Bank",
    )
    fields = _receipt_label_fields(lines, labels)
    receipt_no = None
    for ln in _sorted_by_y(lines):
        m_rcpt = re.search(r"(?i)\breceipt\s*#\s*([A-Za-z0-9-]+)", ln.text)
        if m_rcpt:
            receipt_no = m_rcpt.group(1)
            fields["Receipt No"] = f"#{receipt_no}"
            break
    amount = _parse_money(fields.get("Amount", ""))
    fee = _parse_money(fields.get("Charges & Fee", ""))
    total = (amount + fee) if (amount is not None and fee is not None) else amount
    dt = _parse_datetime(fields.get("Transaction Date & Time", ""))
    if dt:
        fields["Transaction Date & Time"] = dt.replace("T", " ")
    raw_payee_name = fields.get("Beneficiary Name")
    payee_name = (
        "Lak Artha (Pvt) Ltd"
        if raw_payee_name and _looks_like_lak_artha_name(raw_payee_name)
        else raw_payee_name
    )
    payer = PartyOut(
        name=fields.get("Sender's Name"),
        account=fields.get("Sender A/C Number"),
        bank=fields.get("Sender's Bank") or "Fintrex Finance",
    )
    payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
    payee = PartyOut(
        name=payee_name,
        account=fields.get("Beneficiary A/C Number"),
        bank=fields.get("Beneficiary Bank"),
    )
    payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
    return _receipt_result(
        lines,
        fields,
        bank="fintrex",
        payer=payer,
        payee=payee,
        amount=amount,
        fee=fee,
        total=total,
        dt=dt,
        reference=receipt_no,
        remarks=fields.get("Remarks"),
        include_lines=include_lines,
    )


def _is_bank_sms_alert(lines) -> bool:
    blob = " ".join(ln.text.lower() for ln in _sorted_by_y(lines))
    return "transfer of lkr" in blob and "ref" in blob and ("lankapay" in blob or "a/c" in blob)


def _extract_bank_sms_alert(lines, include_lines: bool) -> RepaymentResult:
    blob = " ".join(ln.text.strip() for ln in _sorted_by_y(lines))
    fields: dict = {}
    amount = None
    m_amt = re.search(
        r"(?i)transfer\s+of\s+(?:lkr|rs\.?)\s*([0-9Oo][0-9Oo,]*(?:\.[0-9Oo]{1,2})?)",
        blob,
    )
    if m_amt:
        amount = _parse_money(re.sub(r"[Oo]", "0", m_amt.group(1)))
        if amount is not None:
            fields["Amount"] = f"LKR {amount:,.2f}"
    payee_acct = None
    m_acct = re.search(r"(?i)a/c\s*([0-9\*xX]{4,16})", blob)
    if m_acct:
        payee_acct = m_acct.group(1)
        fields["Beneficiary Account Number"] = payee_acct
    dt = None
    m_dt = re.search(r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?)", blob)
    if m_dt:
        dt = _parse_datetime(m_dt.group(1))
    ref = None
    m_ref = re.search(r"(?i)\bref\s+([A-Za-z0-9]{8,24})", blob)
    if m_ref:
        ref = m_ref.group(1)
    if "successful" in blob.lower():
        fields["Status"] = "Successful"
    bank = "peoples_bank" if "1961" in blob else (_detect_bank(lines) or "")
    payee = PartyOut(account=payee_acct)
    payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
    return _receipt_result(
        lines, fields, bank=bank, payer=PartyOut(), payee=payee,
        amount=amount, fee=None, total=amount, dt=dt,
        reference=ref, remarks=None, include_lines=include_lines,
    )


_CAMERA_WATERMARK_RE = re.compile(
    r"(?i)\b(?:redmi\s*note|redminote|xiaomi|poco\s*[xfmc]|shot\s+on\s+|ai\s+(?:quad|triple|dual)\s+camera|samsung\s+galaxy|infinix|tecno\s+(?:spark|camon|pova))\b"
)


def _strip_camera_watermark_lines(lines):
    """剔除照片底部的手机相机水印及其同行拍摄时间戳（如 REDMI NOTE 10S + 12/23/2026 12:40）。"""
    if not lines:
        return lines
    ys = [_line_center_y(ln.box) for ln in lines if ln.box]
    if not ys:
        return lines
    max_y = max(ys)
    wm_bands = []
    wm_ids = set()
    for ln in lines:
        if not ln.box:
            continue
        cy = _line_center_y(ln.box)
        if cy >= max_y * 0.82 and _CAMERA_WATERMARK_RE.search(ln.text):
            h = max(p[1] for p in ln.box) - min(p[1] for p in ln.box)
            wm_bands.append((cy, max(36.0, h * 1.3)))
            wm_ids.add(id(ln))
    if not wm_bands:
        return lines
    cleaned = []
    for ln in lines:
        if id(ln) in wm_ids:
            continue
        cy = _line_center_y(ln.box) if ln.box else 0.0
        if any(abs(cy - wy) <= tol for wy, tol in wm_bands):
            txt = ln.text.strip()
            if (
                re.fullmatch(r"[0oO.\s]+", txt)
                or _parse_datetime(txt) is not None
                or re.search(r"\d{1,4}[/.-]\d{1,2}[/.-]\d{2,4}", txt)
            ):
                continue
        cleaned.append(ln)
    return cleaned


def _is_inline_tx_successful_receipt(lines) -> bool:
    """Dark/compact 'Transaction Successful' confirmation with inline colon rows (Amount / Transaction ID / Paid From / Sent to)."""
    blob = " ".join(ln.text.lower() for ln in lines)
    if "receipt details" in blob:
        return False
    has_success = bool(re.search(r"transact\w*\s+succes", blob))
    has_amount = any(re.match(r"(?i)^\s*amount\s*[:：]", ln.text) for ln in lines)
    has_txid = any(re.match(r"(?i)^\s*transaction\s*[i1l][d0]\s*[:：]", ln.text) for ln in lines)
    has_paid_from = any(re.match(r"(?i)^\s*pa[il1]d\s+from\s*[:：]", ln.text) for ln in lines)
    has_sent_to = any(re.match(r"(?i)^\s*sen[t]?\s*to\s*[:：]", ln.text) for ln in lines)
    return has_success and has_amount and has_txid and (has_paid_from or has_sent_to)


def _extract_inline_tx_successful_receipt(lines, include_lines: bool) -> RepaymentResult:
    fields: dict = {"Status": "Transaction Successful"}
    by_conf = sorted(lines, key=lambda ln: ln.confidence, reverse=True)

    amount: Optional[float] = None
    for ln in by_conf:
        m = re.match(r"(?i)^\s*amount\s*[:：]\s*(.+)$", ln.text.strip())
        if not m:
            continue
        val = _parse_money(m.group(1))
        if val is not None and val > 0:
            amount = val
            fields["Amount"] = f"LKR {amount:,.2f}"
            break

    ref: Optional[str] = None
    txid_cands = []
    for ln in by_conf:
        m = re.match(r"(?i)^\s*transaction\s*([i1l][d0])\s*[:：]\s*([A-Za-z0-9-]+)\s*$", ln.text.strip())
        if not m:
            continue
        lbl_suffix, cand = m.group(1).lower(), m.group(2).strip()
        score = (1 if cand.isdigit() else 0, 1 if lbl_suffix in {"id", "1d"} else 0, ln.confidence)
        txid_cands.append((score, cand))
    if txid_cands:
        ref = max(txid_cands, key=lambda item: item[0])[1]
        fields["Transaction ID"] = ref

    paid_cands = []
    for ln in by_conf:
        m = re.match(r"(?i)^\s*(pa[il1]d)\s+from\s*[:：]\s*(.+)$", ln.text.strip())
        if not m:
            continue
        verb, val = m.group(1).lower(), m.group(2).strip()
        has_mask_char = bool(re.search(r"[*xX]", val))
        score = (1 if has_mask_char else 0, 1 if verb == "paid" else 0, ln.confidence)
        paid_cands.append((score, val))
    payer_acct: Optional[str] = None
    payer_name: Optional[str] = None
    if paid_cands:
        raw_paid = max(paid_cands, key=lambda item: item[0])[1]
        m_name = re.search(r"\(([^)]+)\)\s*$", raw_paid)
        if m_name:
            payer_name = m_name.group(1).strip() or None
            acct_part = raw_paid[:m_name.start()].strip()
        else:
            acct_part = raw_paid
        acct_compact = re.sub(r"\s+", "", acct_part)
        if re.fullmatch(r"[*xX]{2,}\d{3,6}", acct_compact):
            payer_acct = acct_compact
        else:
            m_tail = re.fullmatch(r"[A-Za-z*+~]{1,5}(\d{4})", acct_compact)
            if m_tail and (
                "*" in acct_compact
                or "+" in acct_compact
                or any("*" in cand_val for _, cand_val in paid_cands)
            ):
                payer_acct = f"****{m_tail.group(1)}"
            elif re.search(r"\d{4,}", acct_compact):
                payer_acct = acct_compact
        if payer_acct and payer_name:
            fields["Paid From"] = f"{payer_acct} ({payer_name})"
        elif payer_acct:
            fields["Paid From"] = payer_acct
        elif payer_name:
            fields["Paid From"] = payer_name
        if payer_acct:
            fields["Payer Account No"] = payer_acct

    payee_name: Optional[str] = None
    payee_acct: Optional[str] = None
    for ln in by_conf:
        m = re.match(r"(?i)^\s*sen[t]?\s*to\s*[:：]\s*(.+)$", ln.text.strip())
        if not m:
            continue
        raw_sent = m.group(1).strip()
        fields["Sent to"] = raw_sent
        m_split = re.match(r"^(.*?)\s*[-–]\s*(\d{8,16})\s*$", raw_sent)
        if m_split:
            raw_name, payee_acct = m_split.group(1).strip(), m_split.group(2).strip()
        else:
            payee_acct = _account_token(raw_sent)
            raw_name = re.sub(r"\d{8,16}", "", raw_sent).strip(" -–")
        if raw_name:
            payee_name = "Lak Artha (Pvt) Ltd" if _looks_like_lak_artha_name(raw_name) else raw_name
            fields["Beneficiary Name"] = payee_name
        if payee_acct:
            fields["Beneficiary Account Number"] = payee_acct
            fields["Account Number"] = payee_acct
        break

    dt: Optional[str] = None
    for ln in by_conf:
        txt = ln.text.strip()
        if re.match(r"(?i)^\s*(?:amount|transaction|pa[il1]d|sen[t]?\s*to)\b", txt):
            continue
        parsed = _parse_datetime(txt)
        if parsed:
            dt = parsed
            break

    bank = _detect_bank(lines) or ""
    payer = PartyOut(name=payer_name, account=payer_acct)
    payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
    payee = PartyOut(name=payee_name, account=payee_acct)
    payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
    return _receipt_result(
        lines, fields, bank=bank, payer=payer, payee=payee,
        amount=amount, fee=None, total=amount, dt=dt,
        reference=ref, remarks=None, include_lines=include_lines,
    )


def extract(lines, include_lines: bool = False) -> RepaymentResult:
    warnings: List[str] = []
    lines = _strip_camera_watermark_lines(lines)

    if _is_wepay_confirmation(lines):
        return _extract_wepay_confirmation(lines, include_lines)
    if _is_marx_payment_result(lines):
        return _extract_marx_payment_result(lines, include_lines)
    if _is_centrix_receipt(lines):
        return _extract_centrix_receipt(lines, include_lines)
    if _is_seylan_transfer_voucher(lines):
        return _extract_seylan_transfer_voucher(lines, include_lines)
    if _is_seylan_fund_transfer_receipt(lines):
        return _extract_seylan_fund_transfer_receipt(lines, include_lines)
    if _is_boc_flex(lines):
        return _extract_boc_flex(lines, include_lines)
    if _is_seylan_mobile_receipt(lines):
        return _extract_seylan_mobile_receipt(lines, include_lines)
    if _is_receipt_details_transfer(lines):
        return _extract_receipt_details_transfer(lines, include_lines)
    if _is_inline_tx_successful_receipt(lines):
        return _extract_inline_tx_successful_receipt(lines, include_lines)
    if _is_ipay_paid_card(lines):
        return _extract_ipay_paid_card(lines, include_lines)
    if _is_nsb_pay_receipt(lines):
        return _extract_nsb_pay_receipt(lines, include_lines)
    if _is_amana_transfer_receipt(lines):
        return _extract_amana_transfer_receipt(lines, include_lines)
    if _is_rdb_receipt(lines):
        return _extract_rdb_receipt(lines, include_lines)
    if _is_bank_sms_alert(lines):
        return _extract_bank_sms_alert(lines, include_lines)
    if _is_fintrex_receipt(lines):
        return _extract_fintrex_receipt(lines, include_lines)
    if _is_centered_fund_transfer_receipt(lines):
        return _extract_centered_fund_transfer_receipt(lines, include_lines)
    if _is_peoples_leasing_touch(lines):
        return _extract_peoples_leasing_touch(lines, include_lines)
    if _is_peoples_bank_email(lines):
        return _extract_peoples_bank_email(lines, include_lines)
    if _is_peoples_web_transfer(lines):
        return _extract_peoples_web_transfer(lines, include_lines)
    if _is_combank_cash_deposit_cardless(lines):
        return _extract_combank_cash_deposit_cardless(lines, include_lines)
    if _is_cdb_self_receipt(lines):
        return _extract_cdb_self_receipt(lines, include_lines)
    if _is_combank_qplus_receipt(lines):
        return _extract_combank_qplus_receipt(lines, include_lines)
    if _is_frimi_transaction_summary(lines):
        return _extract_frimi_transaction_summary(lines, include_lines)
    if _is_nations_transaction_summary(lines):
        return _extract_nations_transaction_summary(lines, include_lines)
    if _is_flash_transfer_receipt(lines):
        return _extract_flash_transfer_receipt(lines, include_lines)
    if _is_dfcc_transfer_receipt(lines):
        return _extract_dfcc_transfer_receipt(lines, include_lines)
    if _is_combank_eslip_cash_deposit(lines):
        return _extract_combank_eslip_cash_deposit(lines, include_lines)
    if _is_combank_digital_deposit(lines):
        return _extract_combank_digital_deposit(lines, include_lines)
    if _is_dialog_pay_receipt(lines):
        return _extract_dialog_pay_receipt(lines, include_lines)
    if _is_seylan_cash_deposit(lines):
        return _extract_seylan_cash_deposit(lines, include_lines)
    if _is_combank_cdm_cash_deposit(lines):
        return _extract_combank_cdm_cash_deposit(lines, include_lines)
    if _is_paymaster_transfer_receipt(lines):
        return _extract_paymaster_transfer_receipt(lines, include_lines)
    if _is_ndb_receipt(lines):
        return _extract_ndb_receipt(lines, include_lines)
    if _is_sampath_cash_deposit(lines):
        return _extract_sampath_cash_deposit(lines, include_lines)
    if _is_sinhala_centered_transfer_receipt(lines):
        return _extract_sinhala_centered_transfer_receipt(lines, include_lines)
    if _is_combank_sinhala_digital_receipt(lines):
        return _extract_combank_sinhala_digital_receipt(lines, include_lines)
    original_boxes = {}
    if _is_cash_deposit(lines) and re.search(
        r"(?i)commercial\s*bank", " ".join(line.text for line in lines)
    ):
        slope = _cdm_skew_slope(lines)
        if slope:
            corrected = []
            for line in lines:
                adjusted = copy.copy(line)
                adjusted.box = [[x, y - slope * x] for x, y in line.box]
                original_boxes[id(adjusted)] = line.box
                corrected.append(adjusted)
            lines = corrected
    # Photographed receipts can have a small perspective tilt. Absolute pixel
    # thresholds alone discard long, high-resolution amount and label boxes.
    if _is_ipay_receipt(lines) or _is_cash_deposit(lines):
        is_cdm = _is_cash_deposit(lines)
        trace_anchors = [line for line in lines if _norm_label(line.text) == "trace"] if is_cdm else []
        date_anchors = [line for line in lines if _norm_label(line.text) == "date"] if is_cdm else []
        def usable_near_horizontal_line(line):
            box = line.box
            width = max(point[0] for point in box) - min(point[0] for point in box)
            # Curved ATM slips can tilt the NOTES, deposit-total, and bottom status
            # labels more than nearby numbers; keep broader tolerance to these rows.
            label = _norm_label(line.text)
            is_curved_cdm_row = is_cdm and (
                label in {"notes", "depositamount"}
                or "transactionstatus" in label
                or "success" in label
            )
            slope = 0.24 if is_curved_cdm_row else (0.12 if is_cdm else 0.07)
            if is_cdm and date_anchors:
                date_text = _repair_cdm_date_ocr(line.text)
                if date_text and _is_plausible_cdm_field_value("DATE", date_text):
                    for anchor in date_anchors:
                        dx = abs(_line_center_x(box) - _line_center_x(anchor.box))
                        dy = _line_center_y(box) - _line_center_y(anchor.box)
                        height = max(point[1] for point in anchor.box) - min(point[1] for point in anchor.box)
                        if dx <= max(180.0, height * 2) and -height * 0.5 <= dy <= max(200.0, height * 3):
                            slope = max(slope, 0.20)
                            break
            if is_cdm and re.fullmatch(r"\d{2,6}", line.text.strip()):
                for anchor in trace_anchors:
                    anchor_box = anchor.box
                    anchor_width = anchor_box[1][0] - anchor_box[0][0]
                    anchor_slope = (anchor_box[1][1] - anchor_box[0][1]) / anchor_width if abs(anchor_width) > 1 else 0.0
                    anchor_slope = max(-0.25, min(0.25, anchor_slope))
                    dx = _line_center_x(box) - _line_center_x(anchor_box)
                    expected_y = _line_center_y(anchor_box) + anchor_slope * dx
                    anchor_height = max(point[1] for point in anchor_box) - min(point[1] for point in anchor_box)
                    if dx > 0 and abs(_line_center_y(box) - expected_y) <= max(40.0, anchor_height):
                        slope = max(slope, 0.20)
                        break
            height = max(point[1] for point in box) - min(point[1] for point in box)
            side_limit = max(25.0, height * slope) if is_curved_cdm_row else 25.0
            return not _is_rotated_box(box) or (
                abs(box[0][1] - box[1][1]) <= max(25.0, width * slope)
                and abs(box[2][1] - box[3][1]) <= max(25.0, width * slope)
                and abs(box[0][0] - box[3][0]) <= side_limit
                and abs(box[1][0] - box[2][0]) <= side_limit
            )
        lines = [ln for ln in lines if usable_near_horizontal_line(ln)]
    else:
        def usable_upright_line(line):
            box = line.box
            if not _is_rotated_box(box):
                return True
            width = max(point[0] for point in box) - min(point[0] for point in box)
            return (
                abs(box[0][1] - box[1][1]) <= max(25.0, width * 0.07)
                and abs(box[2][1] - box[3][1]) <= max(25.0, width * 0.07)
                and abs(box[0][0] - box[3][0]) <= 25
                and abs(box[1][0] - box[2][0]) <= 25
            )
        lines = [ln for ln in lines if usable_upright_line(ln)]

    full_text = " ".join(ln.text for ln in lines)

    doc_type = _detect_doc_type(full_text)
    status = _detect_status(full_text)
    bank = _detect_bank(lines)
    if bank == "ipay" and doc_type == "unknown":
        doc_type = "fund_transfer_receipt"
    # 现金存款凭条版式固定为 Commercial Bank，即使 OCR 把标题读坏，
    # 只要面额表 / CDM 表头检测命中就设为 commercial_bank。
    if (_is_cash_credit_slip(lines) or _is_cash_deposit(lines)) and not bank:
        bank = "commercial_bank"
    if _is_cash_deposit(lines) and doc_type != "cash_deposit_slip":
        doc_type = "cash_deposit_slip"

    payer, payee = _extract_parties(lines, bank)
    trace_no = _match_label_value(lines, ["trace no", "trace number", "tranceno", "trace"])
    terminal_id = _match_label_value(lines, ["terminal id"])
    branch = _extract_branch(lines)
    amount, fee, total = _extract_amounts(lines)
    dt = _find_datetime(lines)
    references = _extract_references(lines)
    if trace_no is None and references.transaction_id:
        trace_no = references.transaction_id

    deposit_breakdown = _find_deposit_breakdown(lines, total_amount=amount) if doc_type == "cash_deposit_slip" else []
    if _is_cash_credit_slip(lines):
        if amount is None:
            warnings.append("未可靠识别存款金额，请检查 OCR 原文")
        if payee.name is None:
            warnings.append("未可靠识别账户持有人姓名")
        if not deposit_breakdown:
            warnings.append("未可靠识别手写纸币明细，未默认补填张数")

    # 金额一致性校验
    if amount is not None and fee is not None and total is not None:
        if abs(total - (amount + fee)) > 0.02:
            warnings.append(
                f"金额校验不一致: amount({amount}) + fee({fee}) != total({total})"
            )

    # 存款凭条：纸币明细加总校验
    if deposit_breakdown:
        for row in deposit_breakdown:
            expected = row.denomination * row.quantity
            if abs(row.amount - expected) > 0.05:
                warnings.append(
                    "纸币明细校验不一致: "
                    f"notes({row.quantity}) × value({row.denomination:.2f}) "
                    f"!= amount({row.amount:.2f})"
                )
        breakdown_sum = sum(d.amount for d in deposit_breakdown)
        breakdown_consistent = all(
            abs(d.denomination * d.quantity - d.amount) <= 0.05 for d in deposit_breakdown
        )
        if amount is not None and abs(breakdown_sum - amount) > 0.005:
            explicit_deposit = _reliable_explicit_cdm_deposit_amount(lines)
            if explicit_deposit is None:
                # 当前 amount 来自面额/噪声而非明确总额（如 000008），可用完整明细合计。
                amount = breakdown_sum
                if total is not None:
                    total = breakdown_sum
            elif (
                breakdown_consistent
                and breakdown_sum >= 100
                and (
                    abs(explicit_deposit - round(explicit_deposit)) > 0.001
                    or explicit_deposit >= breakdown_sum * 10
                    or (
                        len(deposit_breakdown) >= 2
                        and explicit_deposit < breakdown_sum
                        and any(abs(explicit_deposit - d.amount) <= 0.05 for d in deposit_breakdown)
                    )
                )
            ):
                # 现金存款机不可能存入非整数分（如 4,000.03），也不可能比完整一致的纸币明细大 10 倍以上（如数字粘连 1,002,002.00）
                amount = breakdown_sum
                if total is not None:
                    total = breakdown_sum
            else:
                # 有明确总额证据时保留双方原始识别值，只标记异常。
                amount = explicit_deposit
                if total is not None:
                    total = explicit_deposit
                if abs(breakdown_sum - explicit_deposit) > 0.05:
                    warnings.append(
                        f"存款金额校验不一致: 明细合计({breakdown_sum:.2f}) "
                        f"!= DEPOSIT AMOUNT({explicit_deposit:.2f})"
                    )
        elif amount is None:
            amount = breakdown_sum
            if total is None:
                total = breakdown_sum

    # 收款方归一化：还款场景常见 Lak Artha 系列写法（含 Kak/L.a.k OCR 混淆）
    if payee.name and _looks_like_lak_artha_name(payee.name):
        payee.name = "Lak Artha (Pvt) Ltd"

    success = bool(amount is not None or payee.account is not None or payee.name is not None)
    # App 还款发起页/上传截图页不是交易凭证，强制 success=false
    # 泰米尔/僧伽罗语版 LakCash 还款页不含英文标签，但存在 LakCash 品牌且无任何银行/交易凭证特征
    has_any_ref = any(
        getattr(references, attr)
        for attr in (
            "transaction_id",
            "txn_ref",
            "retrieval_ref",
            "bank_reference_number",
            "e_receipt_reference",
            "my_ref",
            "receiver_ref",
        )
    )
    if doc_type == "unknown" and (
        _is_app_loan_page(full_text)
        or (bank is None and status is None and "lakcash" in full_text.lower() and not has_any_ref)
    ):
        success = False
        warnings.append("上传图片不是银行交易凭证，请上传银行还款截图")

    if _is_boc_mobile_txn_details(lines):
        field_labels = _BOC_MOBILE_TXN_LABELS
    elif _is_boc_smartpay(lines):
        field_labels = _BOC_SMARTPAY_LABELS
    elif _is_boc_app(lines):
        field_labels = _BOC_APP_LABELS
    elif _is_boc_flex(lines):
        field_labels = _BOC_FLEX_LABELS
    elif bank == "vishwa":
        field_labels = _SAMPATH_VISHWA_LABELS
    elif bank == "peoples_bank":
        field_labels = _PEOPLES_BANK_LABELS
    elif _is_cash_deposit(lines):
        field_labels = _CDM_LABELS
    elif bank == "lb_finance":
        field_labels = _LB_FINANCE_LABELS
    elif bank == "ipay":
        field_labels = _IPAY_LABELS
    elif bank == "union_bank":
        field_labels = _UNION_UBGO_LABELS
    elif bank == "ntb":
        field_labels = (
            "Status",
            "Amount",
            "Date",
            "Time",
            "Reference number",
            "From account",
            "To account",
            "To account name",
            "Bank",
            "Service charge",
            "Description",
        )
    else:
        field_labels = _E_RECEIPT_LABELS

    if bank == "ipay":
        fields = _build_ipay_fields(lines)
        transaction_date = _parse_datetime(fields.get("Transaction Date", ""))
        if transaction_date:
            fields["Transaction Date"] = transaction_date.replace("T", " ")
            fields["Date & Time"] = fields["Transaction Date"]
    elif bank == "union_bank":
        fields = _build_union_ubgo_fields(lines)
        if amount is None and fields.get("Amount"):
            amount = _parse_money(fields["Amount"])
        if fee is None and fields.get("Service Charge"):
            fee = _parse_money(fields["Service Charge"])
        if total is None and amount is not None:
            total = amount + (fee or 0.0)
        if not payee.account and fields.get("Pay To"):
            payee.account = _account_token(fields["Pay To"]) or fields["Pay To"].strip()
            payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
        if not payee.name and fields.get("Beneficiary Name"):
            raw_name = fields["Beneficiary Name"].strip(" .")
            compact = re.sub(r"[^a-z]", "", raw_name.lower())
            payee.name = "Lak Artha (Pvt) Ltd" if "lakartha" in compact else raw_name
        if payee.name:
            fields["Beneficiary Name"] = payee.name
        if not payee.bank and fields.get("Beneficiary Bank"):
            payee.bank = fields["Beneficiary Bank"]
        if not payer.account and fields.get("Paid From"):
            payer.account = fields["Paid From"].strip()
            payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
        if not payer.bank:
            payer.bank = "Union Bank of Colombo PLC"
        if amount is not None or payee.account is not None or fields.get("Reference Number"):
            success = True
    elif _is_peoples_otp(lines):
        fields = _build_label_fields(lines, _PEOPLES_OTP_LABELS)
        from_account = fields.get("From Account", "")
        account_match = re.match(r"(?i)^\s*(LKR\s*)?(\d+(?:-\d+){2,})(?:\s+(.*))?$", from_account)
        if account_match:
            fields["From Account"] = f"{'LKR ' if account_match.group(1) else ''}{account_match.group(2)}"
            inline_name = (account_match.group(3) or "").strip()
            if not re.fullmatch(r"[A-Za-z][A-Za-z .'-]{2,}", inline_name) or _looks_like_label_text(inline_name):
                inline_name = ""
            # The next OCR line belongs to the payer, not the account number.
            for line in _sorted_by_y(lines):
                if account_match.group(2) not in line.text:
                    continue
                boundary = _line_center_y(line.box)
                following = [other for other in _sorted_by_y(lines)
                             if boundary + 2 < _line_center_y(other.box) <= boundary + 150
                             and re.fullmatch(r"[A-Za-z][A-Za-z .'-]{4,}", other.text.strip())
                             and not _looks_like_label_text(other.text)]
                if inline_name and following:
                    payer.name = f"{inline_name} {following[0].text.strip()}"
                elif following:
                    payer.name = following[0].text.strip()
                elif inline_name:
                    payer.name = inline_name
                break
        # 结构化付款/收款方：OTP 页无 Pay from/to 分区，从扁平字段回填
        if not payee.account and fields.get("Beneficiary Account Number"):
            payee.account = _account_token(fields["Beneficiary Account Number"]) or fields[
                "Beneficiary Account Number"
            ].strip()
        if not payee.name and fields.get("Beneficiary Name"):
            payee.name = fields["Beneficiary Name"]
        if not payee.bank and fields.get("Beneficiary Account Bank"):
            payee.bank = re.sub(r"^\d+\s*-\s*", "", fields["Beneficiary Account Bank"]).strip()
        if fields.get("From Account"):
            payer.account = fields["From Account"].strip()
        payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
        payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
        if amount is None and fields.get("Transfer Amount"):
            amount = _parse_money(fields["Transfer Amount"])
        if fields.get("Transfer Description") and not _looks_like_label_text(fields["Transfer Description"]):
            references.remarks = references.remarks or fields["Transfer Description"]
            fields.setdefault("Remarks", fields["Transfer Description"])
        if not success and (
            payee.account or payee.name or fields.get("Reference Number") or fields.get("Status")
        ):
            success = True
    elif bank == "peoples_bank":
        fields = _build_peoples_pay_fields(lines, payer, payee)
        if _is_peoples_pay_sinhala_layout(lines) and fields.get("Trace No"):
            trace_no = fields["Trace No"]
        # 僧伽罗语等标签缺失时，结构化金额常被状态栏噪点带偏，用扁平金额回填
        for src_key, setter in (
            ("Amount (LKR)", "amount"),
            ("Fee Amount (LKR)", "fee"),
            ("Total debit amount (LKR)", "total"),
        ):
            parsed = _parse_money(fields.get(src_key) or "")
            if parsed is None:
                continue
            if setter == "amount" and (amount is None or amount < 100):
                amount = parsed
            elif setter == "fee" and (fee is None or fee < 1):
                fee = parsed
            elif setter == "total" and (total is None or total < 100 or (amount is not None and total < amount)):
                total = parsed
        if amount is not None and fee is not None and (total is None or total < amount):
            total = amount + fee
        if amount is not None or payee.account is not None or fields.get("Payer Account No"):
            success = True
    elif doc_type == "e_receipt":
        fields = _build_ereceipt_fields(lines)
        if amount is None and fields.get("Transfer Amount"):
            parsed_amt = _parse_money(fields["Transfer Amount"])
            if parsed_amt is not None and parsed_amt < 50_000_000:
                amount = parsed_amt
                if total is None:
                    total = parsed_amt
        if not payer.name and fields.get("Sender's Name"):
            payer.name = fields["Sender's Name"]
        if not payer.account and fields.get("Sender's Account Number"):
            payer.account = fields["Sender's Account Number"]
            payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
        if not payee.name and fields.get("Beneficiary Name"):
            raw_payee = fields["Beneficiary Name"]
            payee.name = (
                "Lak Artha (Pvt) Ltd" if _looks_like_lak_artha_name(raw_payee) else raw_payee
            )
        payee_acct_field = (
            fields.get("Beneficiary Account Number")
            or fields.get("Beneficiary's Account Number")
        )
        if not payee.account and payee_acct_field:
            acct_tok = _account_token(payee_acct_field)
            if acct_tok:
                payee.account = acct_tok
                payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
        if not references.bank_reference_number and fields.get("Bank Reference Number"):
            references.bank_reference_number = fields["Bank Reference Number"]
        if not references.e_receipt_reference:
            for ln in lines:
                m_eref = re.search(
                    r"(?i)(?:e-?receipt|eceipt|ceipt)\s+reference\s*[:：]?\s*([A-Za-z0-9]{4}(?:-[A-Za-z0-9]{4})+)",
                    ln.text,
                )
                if m_eref:
                    references.e_receipt_reference = m_eref.group(1)
                    break
        if not references.remarks and fields.get("Beneficiary's Account Narration"):
            narr = fields["Beneficiary's Account Narration"]
            if not _looks_like_label_text(narr):
                references.remarks = narr
        if not status and fields.get("Status"):
            status = _detect_status(fields["Status"])
        if not dt and fields.get("Transaction Date/Time"):
            parsed_dt = _parse_datetime(fields["Transaction Date/Time"])
            if parsed_dt:
                dt = parsed_dt
        if not success and (amount is not None or payee.account is not None or payee.name is not None):
            success = True
    elif bank == "nsb" and "nsb online banking" in full_text.lower():
        fields = _build_nsb_fields(lines)
    elif bank == "nsb":
        # NSB Online Payment - Mobile：左标签冒号右值
        fields = _build_label_fields(lines, _NSB_MOBILE_LABELS, same_row=True)
        dash = _build_dash_label_fields(lines, _NSB_MOBILE_LABELS)
        for k, v in dash.items():
            fields.setdefault(k, v)
    elif _is_hnb_app_receipt(lines) or _is_to_only_receipt(lines):
        fields = _build_dash_label_fields(lines, _HNB_APP_LABELS)
        fields = _repair_receiver_reference(fields, lines)
        if fields.get("Receiver Reference"):
            references.receiver_ref = fields["Receiver Reference"]
        # ComBank / HNB App 金额常为独立 "LKR x,xxx.00" 行
        if not any("amount" in k.lower() for k in fields):
            for ln in lines:
                # OCR can read the thousands comma as a dot (10.000.00).
                # Parse the complete number, not just its first decimal group.
                m = re.search(r"(?i)\bLKR\s*(\d[\d,.\s]*)", ln.text)
                if m:
                    value = _parse_money(m.group(1))
                    if value is not None:
                        fields["Amount"] = f"LKR {value:,.2f}"
                        break
        if fields.get("Amount"):
            parsed_amount = _parse_money(fields["Amount"])
            if parsed_amount is not None:
                amount = parsed_amount
                success = True
        # HNB / ComBank App：结构化 From/To 写回扁平字段（API 只返回 fields）
        if _is_hnb_app_receipt(lines) or _is_to_only_receipt(lines):
            if payer.name:
                fields.setdefault("From", payer.name)
                fields.setdefault("Sender's Name", payer.name)
            if payer.bank:
                fields.setdefault("Sender's Bank", payer.bank)
            if payee.name:
                fields.setdefault("Beneficiary Name", payee.name)
                fields.setdefault("To", payee.name)
            if payee.account:
                fields.setdefault("Beneficiary Account Number", payee.account)
                fields.setdefault("Account Number", payee.account)
            if payee.bank:
                fields.setdefault("Beneficiary Bank", payee.bank)
            if _is_to_only_receipt(lines):
                if _looks_like_beneficiary_notified(full_text):
                    fields.setdefault("Status", "Beneficiary Notified")
                elif status == "success":
                    fields.setdefault("Status", "Success")
    elif _is_boc_mobile_txn_details(lines):
        fields = _build_label_fields(lines, _BOC_MOBILE_TXN_LABELS)
        _repair_boc_sender_name(fields, lines)
        # 顶部大额为转账金额；Fees & Charges 为手续费（勿把 25 当成主金额）
        fee_v = fields.get("Fees & Charges")
        if fee_v:
            parsed_fee = _parse_money(fee_v)
            if parsed_fee is not None:
                fee = parsed_fee
        # 通用金额抽取常误把手续费当成主金额，先清掉再认顶部大额
        if fee is not None and amount is not None and abs(amount - fee) < 0.01:
            amount = None
        picked = _pick_boc_hero_transfer_amount(lines, fee)
        if picked is not None:
            amount = picked
            fields["Transfer Amount"] = f"LKR {amount:,.2f}"
        if fee is not None and amount is not None:
            total = amount + fee
        elif amount is not None:
            total = amount
        # 结构化收付款方以扁平字段为准（竖拍时通用分区易串位）
        if fields.get("Receiver's Account No"):
            payee.account = fields["Receiver's Account No"]
        if fields.get("Receiver's Bank"):
            payee.bank = fields["Receiver's Bank"]
        if fields.get("Receiver's Name"):
            raw_name = fields["Receiver's Name"]
            payee.name = (
                "Lak Artha (Pvt) Ltd" if _looks_like_lak_artha_name(raw_name) else raw_name
            )
            fields["Receiver's Name"] = payee.name
        if fields.get("Sender's Account No"):
            payer.account = fields["Sender's Account No"]
        if fields.get("Sender's Name"):
            payer.name = fields["Sender's Name"]
        if fields.get("Sender's Bank Name"):
            payer.bank = fields["Sender's Bank Name"]
        elif not payer.bank:
            payer.bank = "Bank of Ceylon"
        payer.account_prefix, payer.account_last4 = _derive_account_parts(payer.account)
        payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
        if amount is not None or payee.account or fields.get("Remarks"):
            success = True
        # 日期常在截图角落：2026.11.01
        if not any("date" in k.lower() for k in fields):
            for ln in lines:
                if re.fullmatch(r"\d{4}[./\-]\d{1,2}[./\-]\d{1,2}", ln.text.strip()):
                    fields["Date"] = ln.text.strip().replace(".", "-")
                    parsed_dt = _parse_datetime(fields["Date"])
                    if parsed_dt:
                        dt = parsed_dt
                    break
    elif _is_boc_smartpay(lines):
        fields = _build_label_fields(lines, _BOC_SMARTPAY_LABELS)
        dash = _build_dash_label_fields(lines, _BOC_SMARTPAY_LABELS)
        for k, v in dash.items():
            fields.setdefault(k, v)
        fields = _repair_boc_smartpay_fields(fields, lines)
        if fields.get("Receiver Name") and re.search(r"(?i)\blkr\b|\d[.,]\d{2}", fields["Receiver Name"]):
            fields.pop("Receiver Name", None)
        if fields.get("Receiver Name"):
            payee.name = fields["Receiver Name"]
        if fields.get("Receiver Account & Bank"):
            account_bank = fields["Receiver Account & Bank"]
            account_match = re.search(r"\d{6,}", account_bank)
            if account_match:
                payee.account = account_match.group()
                bank_name = account_bank[account_match.end():].strip()
                if bank_name:
                    payee.bank = bank_name
        combined = _parse_datetime(f"{fields.get('Transaction Date', '')} {fields.get('Transaction Time', '')}")
        if combined:
            dt = combined
            fields["Date & Time"] = combined.replace("T", " ")
        if fields.get("Invoice Number"):
            references.transaction_id = fields["Invoice Number"]
            fields["Payment Reference"] = fields["Invoice Number"]
            fields["Transaction Reference"] = fields["Invoice Number"]
    elif bank == "ntb":
        # 斜向 NationsTrustBank 水印极多，先滤掉再抽字段，避免粘进 Description
        ntb_lines = _filter_ntb_watermark_lines(lines)
        fields = _build_label_fields(ntb_lines, field_labels)
        fields = _scrub_ntb_text_fields(fields, ntb_lines)
    else:
        fields = _build_label_fields(lines, field_labels)
    # 金额小数点被 OCR 误读为冒号时还原（如 "2,500:00" → "2,500.00"）
    fields = _normalize_money_fields(fields)
    if bank == "vishwa":
        for key in ("Source Account Number", "Source Account"):
            candidates = _vishwa_source_accounts(lines, key)
            value = str(fields.get(key) or "")
            value = re.sub(r"^\s*\*?\s*[:：]\s*", "", value).strip()
            if candidates:
                value = min(candidates, key=lambda item: (item[0], -item[1], -len(item[2])))[2]
            if re.fullmatch(r"(?i)[*x\d][*x\d\s-]*\d{4,}", value):
                fields[key] = value
                payer.account = value
            else:
                fields.pop(key, None)
                if key == "Source Account Number":
                    payer.account = None
        if fields.get("Amount"):
            parsed = _parse_money(fields["Amount"])
            if parsed is not None:
                amount = parsed
    if _is_cash_deposit(lines) or (bank == "commercial_bank" and fields.get("DATE")):
        fields = _repair_cdm_typed_fields(fields, lines)
        customer = fields.get("CUSTOMER NAME")
        if customer and not _is_plausible_cdm_field_value(
            "CUSTOMER NAME", str(customer)
        ):
            fields.pop("CUSTOMER NAME", None)
        elif customer:
            fields["CUSTOMER NAME"] = _normalize_cdm_lak_artha_customer_name(
                str(customer), bank
            )
        fields = _synthesize_cdm_datetime_fields(fields)
        if payee.name and not _is_plausible_cdm_field_value(
            "CUSTOMER NAME", payee.name
        ):
            payee.name = None
        if _cdm_account_is_narration(payee.account, fields, lines):
            payee.account = None
        # OCR 常漏读 CARDLESS DEPOSIT / 账号 / 存款总额行，用已识别结构化结果回填
        if not fields.get("TRANSACTION") and _is_cash_deposit(lines):
            fields["TRANSACTION"] = "CARDLESS DEPOSIT"
        if not fields.get("ACCOUNT NUMBER") and payee.account:
            fields["ACCOUNT NUMBER"] = payee.account
        if (
            not fields.get("CUSTOMER NAME")
            and payee.name
            and _is_plausible_cdm_field_value("CUSTOMER NAME", payee.name)
        ):
            fields["CUSTOMER NAME"] = payee.name
        # 中间带补检后：无标签时从纯数字行/户名行兜底
        if not fields.get("ACCOUNT NUMBER"):
            recovered_acct = _recover_cdm_account_number(lines)
            if recovered_acct:
                fields["ACCOUNT NUMBER"] = recovered_acct
        # Lak Artha 截断账号再补一次（repair 后仍可能缺户名锚点）
        completed_acct = _maybe_complete_lak_artha_account(
            fields.get("ACCOUNT NUMBER"), fields.get("CUSTOMER NAME"), lines
        )
        if completed_acct:
            fields["ACCOUNT NUMBER"] = completed_acct
        if fields.get("ACCOUNT NUMBER"):
            payee.account = fields["ACCOUNT NUMBER"]
            payee.account_prefix, payee.account_last4 = _derive_account_parts(payee.account)
        if not fields.get("CUSTOMER NAME"):
            recovered_name = _recover_cdm_customer_name(lines)
            if recovered_name:
                fields["CUSTOMER NAME"] = recovered_name
                if (
                    not payee.name
                    or not _is_plausible_cdm_field_value(
                        "CUSTOMER NAME", payee.name
                    )
                ):
                    payee.name = recovered_name
        if fields.get("CUSTOMER NAME"):
            fields["CUSTOMER NAME"] = _normalize_cdm_lak_artha_customer_name(
                str(fields["CUSTOMER NAME"]), bank
            )
            if payee.name:
                payee.name = _normalize_cdm_lak_artha_customer_name(payee.name, bank)
        if branch:
            # 多候选时 _extract_branch 已优选；覆盖 OCR 串位网点
            cur_br = fields.get("BRANCH")
            if not cur_br or _branch_quality(branch) > _branch_quality(str(cur_br)):
                fields["BRANCH"] = branch
        if deposit_breakdown and original_boxes:
            verified_rows = []
            for row in deposit_breakdown:
                if abs(row.quantity * row.denomination - row.amount) <= 0.01:
                    verified_rows.append(row)
                    continue
                # Sometimes OCR joins the count to LKR (e.g. 3LKR1,000.00).
                # Recover it only when the same row and total both corroborate it.
                candidates = set()
                if len(deposit_breakdown) == 1 and amount is not None and abs(row.amount - amount) <= 0.01:
                    for line in lines:
                        match = re.fullmatch(r"(?i)\s*(\d{1,3})\s*LKR\s*([\d,.]+)\s*", line.text)
                        if not match:
                            continue
                        qty = int(match.group(1))
                        denomination = _parse_money(match.group(2))
                        if denomination == row.denomination and abs(qty * denomination - row.amount) <= 0.01:
                            candidates.add(qty)
                if len(candidates) == 1:
                    verified_rows.append(DenominationOut(denomination=row.denomination, quantity=candidates.pop(), amount=row.amount))
            deposit_breakdown = verified_rows
            if not deposit_breakdown:
                for key in ("NOTES", "VALUE", "AMOUNT"):
                    fields.pop(key, None)
        if deposit_breakdown:
            # 保持现有扁平 API；多行用稳定的 " | " 分隔，不丢失任一纸币行。
            fields["NOTES"] = " | ".join(str(row.quantity) for row in deposit_breakdown)
            fields["VALUE"] = " | ".join(
                f"LKR {row.denomination:,.2f}" for row in deposit_breakdown
            )
            fields["AMOUNT"] = " | ".join(
                f"{row.amount:,.2f}" for row in deposit_breakdown
            )
        # 行小计（400）不得写入 DEPOSIT AMOUNT / 结构化金额
        if amount is not None and _looks_like_cdm_notes_row_amount(amount, lines):
            amount = None
            total = None
            fields.pop("DEPOSIT AMOUNT", None)
        # DEPOSIT AMOUNT：结构化总额优先；面额表面值（5000）被误填时用 10,200 覆盖
        if amount is not None:
            dep_amt = _parse_money(fields["DEPOSIT AMOUNT"]) if fields.get("DEPOSIT AMOUNT") else None
            has_lkr = _cdm_deposit_amount_has_lkr(lines)
            if dep_amt is None or dep_amt < 100 or (
                abs(dep_amt - amount) > 0.005
                and abs(dep_amt - round(dep_amt)) > 0.001
                and abs(amount - round(amount)) <= 0.001
            ) or (
                abs(dep_amt - amount) > 0.01
                and _has_notes_value_table(lines)
                and dep_amt in _COMMON_DENOMS
            ) or (
                dep_amt is not None
                and dep_amt >= amount * 10
                and deposit_breakdown
                and abs(sum(d.amount for d in deposit_breakdown) - amount) <= 0.05
            ) or (
                has_lkr
                and not re.match(r"(?i)^\s*lkr\b", str(fields.get("DEPOSIT AMOUNT") or ""))
            ):
                prefix = "LKR " if has_lkr else ""
                fields["DEPOSIT AMOUNT"] = f"{prefix}{amount:,.2f}"
            if fee is None:
                total = amount
        elif fields.get("DEPOSIT AMOUNT"):
            parsed_amt = _parse_money(fields["DEPOSIT AMOUNT"])
            if parsed_amt is not None and _looks_like_cdm_notes_row_amount(parsed_amt, lines):
                fields.pop("DEPOSIT AMOUNT", None)
            elif parsed_amt is not None and (amount is None or amount >= 50_000_000):
                amount = parsed_amt
                total = parsed_amt if total is None or (total is not None and total >= 50_000_000) else total
        # TRANSACTION / STATUS 串了邻行时收束
        txn = fields.get("TRANSACTION")
        if txn and re.search(r"(?i)cardless\s*deposit", txn):
            fields["TRANSACTION"] = "CARDLESS DEPOSIT"
        st = fields.get("TRANSACTION STATUS")
        if st:
            m = re.search(r"(?i)\b(successful|success|failed|fail|rejected)\b", st)
            if m:
                fields["TRANSACTION STATUS"] = m.group(0).upper()
                if fields["TRANSACTION STATUS"] == "SUCCESS":
                    fields["TRANSACTION STATUS"] = "SUCCESSFUL"
        if not fields.get("SOURCE OF FUNDS"):
            for ln in lines:
                m_sof = re.match(
                    r"(?i)^\s*s[o0cu]ur[cqg]e\s*[o0c]f\s*fund[s5]\s*[:：\-]?\s*(.+)$",
                    ln.text.strip(),
                )
                if m_sof and m_sof.group(1).strip():
                    val_sof = m_sof.group(1).strip().upper()
                    fields["SOURCE OF FUNDS"] = (
                        "UNKNOWN"
                        if re.match(r"^UNK[NH]?O[WHN#]{0,3}\b", val_sof)
                        else val_sof
                    )
                    break
        if not fields.get("TRANSACTION STATUS") and status == "success":
            # 仅当 OCR 原文能佐证成功时填写，避免无 Status 行时硬造
            if re.search(r"(?i)success", full_text):
                fields["TRANSACTION STATUS"] = "SUCCESSFUL"
        if not fields.get("TRANSACTION STATUS") and (
            any(re.search(r"(?i)\bsu[cg]{2}[ef]s{1,2}f[ul]{0,2}\b", ln.text) for ln in lines)
            and any(re.search(r"(?i)ransaction\s*statu[se]", ln.text) for ln in lines)
        ):
            fields["TRANSACTION STATUS"] = "SUCCESSFUL"
            status = "success"
        # 竖拍串位后，结构化 terminal/trace 也常被右侧银行名污染，以修复后的扁平字段为准
        if fields.get("TERMINAL ID") and _looks_like_terminal_id_value(fields["TERMINAL ID"]):
            terminal_id = fields["TERMINAL ID"]
        if fields.get("TRACE") and re.match(r"^\d{1,6}$", str(fields["TRACE"])):
            trace_no = fields["TRACE"]
        # Date & Time 合成后回写结构化 datetime
        for dt_key in ("Date & Time", "Transaction Date/Time"):
            if fields.get(dt_key):
                parsed_dt = _parse_datetime(fields[dt_key])
                if parsed_dt:
                    dt = parsed_dt
                    break
        # 回填 amount 后刷新 success；CDM 仅表头完整时也视为识别成功
        if amount is not None or payee.account is not None or payee.name is not None:
            success = True
        elif fields.get("TRACE") or fields.get("TERMINAL ID"):
            success = True
    fields = _enrich_reference_aliases(fields, references)
    # 金额字段被水印/噪点污染时，用已解析数值回填
    for amount_key in list(fields.keys()):
        if "amount" not in amount_key.lower():
            continue
        raw_amt = fields.get(amount_key) or ""
        if amount is not None and not re.search(r"\d{1,3}(?:,\d{3})*(?:\.\d{2})?|\d+\.\d{2}", raw_amt):
            fields[amount_key] = f"LKR {amount:,.2f}"
    if bank == "ntb":
        if fields.get("Status") and "nationstrust" in str(fields["Status"]).lower():
            if status:
                fields["Status"] = "Success" if status == "success" else status
        # Reference number 里的水印前缀已在 alias 里剥掉；同步写回
        if fields.get("Payment Reference") and "Reference number" in fields:
            fields["Reference number"] = fields["Payment Reference"]
        # 再次清洗（Remarks 兜底可能在后面写入前先对齐 Description）
        fields = _scrub_ntb_text_fields(fields, _filter_ntb_watermark_lines(lines))
        if fields.get("Description") and not fields.get("Remarks"):
            fields["Remarks"] = fields["Description"]
        elif fields.get("Remarks"):
            rem = _scrub_ntb_watermark_glue(str(fields["Remarks"]))
            if rem:
                fields["Remarks"] = rem
            else:
                fields.pop("Remarks", None)
    # 时间无标签（如 BOC App 独立的 "10.08.2026 , 06:45 PM" 行）时，从 OCR 原文补 Date & Time
    if not any("date" in k.lower() or "time" in k.lower() for k in fields):
        raw_dt = _find_datetime_raw(lines)
        if raw_dt:
            fields["Date & Time"] = raw_dt
        elif dt:
            fields["Date & Time"] = dt.replace("T", " ")
    # Remarks 兜底：结构化字段已提取但 fields 无 Remarks 时补上（如 People's Pay 占位标签下一行值）
    if (
        references.remarks
        and not _looks_like_label_text(references.remarks)
        and not any("remark" in k.lower() for k in fields)
    ):
        fields["Remarks"] = references.remarks
    # CDM 空 NARRATION 常被写成 Remarks；标签残片/交易类型不得作为备注
    if fields.get("NARRATION") and (
        _looks_like_label_text(fields["NARRATION"])
        or re.search(r"(?i)cardless\s*deposit|cash\s*deposit|s[o0]ur[cqg]e\s*[o0]f\s*funds", fields["NARRATION"])
    ):
        fields.pop("NARRATION", None)
    if fields.get("Remarks") and (
        _looks_like_label_text(fields["Remarks"])
        or _looks_like_remarks_hint(fields["Remarks"])
        or re.search(
            r"(?i)cardless\s*deposit|cash\s*deposit|s[o0cu]ur[cqg]e\s*[o0c]f\s*fund[s5]|\bm[o0ujc]?b[i1l]le\s*[nm][o0uc]?\b",
            fields["Remarks"],
        )
        or (
            _is_cash_deposit(lines)
            and _cdm_narration_is_blank_row_hallucination(str(fields["Remarks"]), lines)
        )
    ):
        fields.pop("Remarks", None)
        references.remarks = None
    if fields.get("NARRATION") and not any("remark" in k.lower() for k in fields):
        narr = fields["NARRATION"]
        if not re.search(r"(?i)cardless\s*deposit|cash\s*deposit", narr):
            fields["Remarks"] = narr
    elif doc_type == "cash_deposit_slip" and fields.get("Remarks"):
        fields["Remarks"] = re.sub(
            r"(?<=[A-Za-z0-9])\$(?=[A-Za-z0-9])",
            "S",
            str(fields["Remarks"]),
        )
    if _is_cash_deposit(lines) and (
        _cdm_narration_is_mobile_label_noise(str(fields.get("NARRATION") or ""), lines)
        or _cdm_narration_is_blank_row_hallucination(str(fields.get("NARRATION") or ""), lines)
    ):
        false_narration = fields.pop("NARRATION", None)
        if _norm_label(str(fields.get("Remarks") or "")) == _norm_label(str(false_narration or "")):
            fields.pop("Remarks", None)
        if _norm_label(str(references.remarks or "")) == _norm_label(str(false_narration or "")):
            references.remarks = None
    # NTB：Remarks/Description 兜底写入后再剥一次水印乱码（如 NatiPU8QAW）
    if bank == "ntb":
        for key in ("Description", "Remarks"):
            if not fields.get(key):
                continue
            cleaned = _scrub_ntb_watermark_glue(str(fields[key]))
            if cleaned:
                fields[key] = cleaned
            else:
                fields.pop(key, None)
        if fields.get("Description") and not fields.get("Remarks"):
            fields["Remarks"] = fields["Description"]
    # 时间字段统一成 24 小时制（YYYY-MM-DD HH:MM:SS），去掉 AM/PM 与点号分隔
    for k in list(fields.keys()):
        if k in ("TIME",):
            # CDM 的 TIME 保持 HH:MM，避免被解析成仅时间失败后丢掉
            if re.match(r"^\s*([01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?\s*$", fields[k] or ""):
                continue
        if "date" in k.lower() or "time" in k.lower():
            parsed = _parse_datetime(fields[k])
            if parsed:
                fields[k] = parsed.replace("T", " ")
                # 扁平 Date & Time 更可信时回写结构化 datetime
                if "date" in k.lower() and "time" in k.lower():
                    dt = parsed

    return RepaymentResult(
        success=success,
        doc_type=doc_type,
        status=status,
        bank=bank,
        payer=payer,
        payee=payee,
        amount=amount,
        fee=fee,
        total_debit=total,
        currency="LKR",
        datetime=dt,
        references=references,
        fields=fields,
        deposit_breakdown=deposit_breakdown,
        branch=branch,
        terminal_id=terminal_id,
        trace_no=trace_no,
        warnings=warnings,
        lines=[OcrLineOut(text=l.text, confidence=l.confidence, box=original_boxes.get(id(l), l.box)) for l in lines] if include_lines else [],
    )
