"""编码纠偏工具（mojibake 修复）。

典型场景：源库某列实际以 GBK 编码存储中文，而驱动以 latin-1 / cp1252 方式取回，
于是「一般处方药品名称」被解成 ``Ò»°ã´¦·½Ò©Æ·Ãû³Æ``、``¾­Æ¤×µ¶¯ÂöÇòÄÒÀ©ÕÅ³ÉÐÎÊõ``
这类形如「带重音符号的西欧字符」的乱码，并在数据迁移时被原样写入目标库。

本模块提供无损还原：把乱码串重新 encode 成单字节（latin-1 / cp1252）拿到原始字节，
再按 GBK / GB18030 / Big5 / UTF-8 重新解码；仅当新结果确实含中日韩字符时才采纳，
因此对正常文本是幂等且安全的（不会破坏本来正确的中英文）。
"""

import logging
from typing import Any, Optional, Tuple

logger = logging.getLogger(__name__)

# 尝试顺序：GBK 系先行（国内老系统绝大多数是 GBK/CP936），其后 Big5，最后 UTF-8
_DECODE_CANDIDATES: Tuple[str, ...] = ("gbk", "gb18030", "big5", "utf-8")

# 视为「单字节乱码」的字符区间：U+0080 ~ U+00FF（latin-1）与 CP1252 的 U+2000 系符号
_CJK_RANGES: Tuple[Tuple[int, int], ...] = (
    (0x3400, 0x4DBF),   # CJK 扩展 A
    (0x4E00, 0x9FFF),   # CJK 基本区
    (0xF900, 0xFAFF),   # CJK 兼容
)


def _count_cjk(text: str, limit: int = 1) -> int:
    """统计（最多到 limit 个）CJK 字符个数，便于提前短路。"""
    found = 0
    for ch in text:
        code = ord(ch)
        for lo, hi in _CJK_RANGES:
            if lo <= code <= hi:
                found += 1
                break
        if found >= limit:
            return found
    return found


def _looks_like_mojibake(text: str) -> bool:
    """粗判是否为「高位字节被当西欧字符解码」的乱码：含 U+0080~U+00FF 或 CP1252 特殊符号。"""
    for ch in text:
        code = ord(ch)
        if 0x80 <= code <= 0xFF:
            return True
        if 0x2010 <= code <= 0x2122:  # CP1252 的 “” – — ˜ ™ 等
            return True
    return False


def _is_safe_text(text: str) -> bool:
    """还原结果必须不含控制字符（除常见空白），避免把二进制误当文本。"""
    for ch in text:
        code = ord(ch)
        if code < 0x20 and ch not in "\t\r\n":
            return False
        if code == 0x7F:
            return False
    return True


def _lossy_decode(raw: bytes, enc: str) -> Tuple[str, int]:
    """按给定编码逐段解码，遇到非法/被截断的字节就跳过并计数。

    返回 (解码文本, 丢弃的字节数)。丢弃字节数是判断「这次解码是否可信」的关键指标：
    正常中文串丢弃 0~1 个残字节即可完整还原，而合法的西欧文本（如 Café Müller）
    强行按 GBK 解码会丢一堆字节。
    """
    out: List[str] = []
    dropped = 0
    i, n = 0, len(raw)
    while i < n:
        for size in (2, 1, 3, 4):
            if i + size > n:
                continue
            try:
                out.append(raw[i:i + size].decode(enc))
            except (UnicodeDecodeError, LookupError):
                continue
            i += size
            break
        else:
            dropped += 1
            i += 1
    return "".join(out), dropped


def _cjk_ratio(text: str) -> float:
    if not text:
        return 0.0
    return _count_cjk(text, limit=len(text)) / len(text)


def smart_decode_bytes(data: bytes) -> str:
    """把来源不明的字节序列按常见中文编码解码，返回最可能是文本的结果。

    顺序：严格 UTF-8 → 严格 GBK/GB18030/Big5 → 单字节(latin-1/cp1252) + 乱码纠正
    → 容错解码（丢弃被截断的残字节）。这样 ``b"Caf\\xe9"`` 仍是 ``Café``，
    而 GBK 中文字节则被正确还原成中文，而不是 ``Ò»°ã``。
    """
    if not isinstance(data, (bytes, bytearray)):
        return str(data)
    raw = bytes(data)
    if not raw:
        return ""

    # 1. 严格 UTF-8
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass

    # 2. 严格中文编码
    for enc in _DECODE_CANDIDATES:
        try:
            strict = raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
        if _is_safe_text(strict):
            return strict

    # 3. 单字节编码视图：先拿到「一字节一字符」的表象，再按乱码规则还原
    for enc in ("latin-1", "cp1252"):
        try:
            view = raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
        if _count_cjk(view) > 0:
            return view
        return fix_mojibake(view)

    # 4. 含被截断的多字节残字节：容错丢弃后返回
    for enc in _DECODE_CANDIDATES:
        text, _dropped = _lossy_decode(raw, enc)
        if text and _is_safe_text(text):
            return text
    return raw.decode("latin-1", errors="replace")


def _decode_strict_then_lossy(raw: bytes, enc: str) -> Optional[str]:
    """先严格解码；失败则用 ignore 丢弃被截断的残字节（容错历史脏数据）。"""
    try:
        return raw.decode(enc)
    except (UnicodeDecodeError, LookupError):
        pass
    try:
        return raw.decode(enc, errors="ignore")
    except (UnicodeDecodeError, LookupError):
        return None


def _restore_from_single_byte(raw: bytes) -> Optional[str]:
    """把「单字节编码视图」还原成原始字节后，按中文编码重新解码。

    只接受可信结果：丢弃字节数极少（容忍历史数据被按字节截断的残字节）、
    解码后中文占比足够高。这样既能救回 ``Ò»°ã´¦·½``，也不会把合法的
    西欧文本 ``Café Müller`` 误改成别的样子。
    """
    # 1. 严格 UTF-8（中文以 UTF-8 存储、却被按 latin-1 解出的情形）
    try:
        as_utf8 = raw.decode("utf-8")
    except UnicodeDecodeError:
        as_utf8 = None
    if as_utf8 and _is_safe_text(as_utf8) and _count_cjk(as_utf8) > 0:
        return as_utf8

    # 2. GBK / GB18030 / Big5 容错解码，取「丢弃字节最少 + 中文占比最高」者
    max_dropped = max(1, int(len(raw) * 0.15))
    best: Optional[Tuple[Tuple[int, float], str]] = None
    for enc in _DECODE_CANDIDATES:
        text, dropped = _lossy_decode(raw, enc)
        if not text or not _is_safe_text(text):
            continue
        if _count_cjk(text) == 0:
            continue
        if dropped > max_dropped:
            continue
        ratio = _cjk_ratio(text)
        if ratio < 0.5:
            continue
        score = (dropped, -ratio)
        if best is None or score < best[0]:
            best = (score, text)
    return best[1] if best else None


def fix_mojibake(value: Any) -> Any:
    """修复「单字节乱码」字符串；非 str 类型原样返回。

    判定策略（保守，避免误伤）：
      1. 纯 ASCII 直接返回；
      2. 原串已含 CJK 字符 → 认为本就是正常文本，原样返回（幂等）；
      3. 原串不含高位字符 → 原样返回；
      4. 能还原出可信中文才采纳，否则原样返回。
    """
    if not isinstance(value, str) or not value:
        return value

    # 快速路径：纯 ASCII
    if value.isascii():
        return value

    # 已经包含中文，说明文本本身正常，不做任何改动（幂等保护）
    if _count_cjk(value) > 0:
        return value

    if not _looks_like_mojibake(value):
        return value

    for single_byte_enc in ("latin-1", "cp1252"):
        try:
            raw = value.encode(single_byte_enc)
        except (UnicodeEncodeError, LookupError):
            continue
        candidate = _restore_from_single_byte(raw)
        if candidate and candidate != value:
            logger.debug(
                "mojibake 修复命中 | %s | %r => %r",
                single_byte_enc, value[:80], candidate[:80],
            )
            return candidate

    return value


def normalize_cell(value: Any, is_text_column: bool = False) -> Any:
    """单元格级别的编码纠偏（迁移写入前的最后一道闸）。

    仅处理字符串（按需）与文本列上的 bytes；其他类型（int/Decimal/datetime/
    bytes 二进制列）一律原样透传，确保不改变数据语义、不误伤二进制列。
    """
    if isinstance(value, str):
        return fix_mojibake(value)
    if isinstance(value, (bytes, bytearray)) and is_text_column:
        text = decode_text_bytes(bytes(value))
        if text is not None:
            return text
    return value


def decode_text_bytes(raw: bytes) -> Optional[str]:
    """仅当字节序列能安全解释为文本时返回字符串，否则返回 None（表示应按二进制原样保留）。"""
    if not raw:
        return None
    try:
        text = smart_decode_bytes(raw)
    except Exception:
        return None
    if not _is_safe_text(text):
        return None
    # 含 CJK 或可打印 ASCII 才认作文本；纯二进制（含大量控制字节）不处理
    if _count_cjk(text) > 0:
        return fix_mojibake(text)
    if text.isprintable() and all(ord(c) < 128 for c in text):
        return text
    return None


def fix_mojibake_deep(value: Any) -> Any:
    """递归修复容器/单元格中的乱码（list / tuple / dict / str）。"""
    if isinstance(value, str):
        return fix_mojibake(value)
    if isinstance(value, tuple):
        return tuple(fix_mojibake_deep(v) for v in value)
    if isinstance(value, list):
        return [fix_mojibake_deep(v) for v in value]
    if isinstance(value, dict):
        return {k: fix_mojibake_deep(v) for k, v in value.items()}
    return value


def sanitize_row(row: Any) -> Any:
    """清洗一行数据（tuple / list / dict），仅对 str 生效，bytes 等二进制保持原样。"""
    if isinstance(row, tuple):
        return tuple(fix_mojibake(v) for v in row)
    if isinstance(row, list):
        return [fix_mojibake(v) for v in row]
    if isinstance(row, dict):
        return {k: fix_mojibake(v) for k, v in row.items()}
    return fix_mojibake(row)


def has_mojibake(value: Any) -> bool:
    """供测试/诊断使用：判断给定字符串是否会被改写。"""
    return isinstance(value, str) and fix_mojibake(value) != value


__all__ = [
    "fix_mojibake",
    "fix_mojibake_deep",
    "sanitize_row",
    "normalize_cell",
    "decode_text_bytes",
    "smart_decode_bytes",
    "has_mojibake",
]
