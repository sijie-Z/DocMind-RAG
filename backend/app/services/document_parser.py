"""
文档解析服务 - 支持PDF、Word、Excel、TXT等多种格式
"""

import asyncio
import contextlib
import logging
import math
import os
import re
import shutil
import sys
import tempfile
import zipfile
import zlib
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Literal

import docx2txt
import pandas as pd
import pdfplumber
from defusedxml.ElementTree import fromstring as _safe_xml_fromstring
from docx import Document as DocxDocument
from openpyxl import load_workbook
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.llm_gateway import gateway_chat_completion
from app.core.llm_usage import (
    LLMUsageAttribution,
    llm_usage_attribution,
    record_response_usage,
    replay_usage_records,
)
from app.core.time_utils import utcnow
from app.models.document import Document, DocumentChunk, DocumentStatus
from app.rag.chunk_config import ChunkConfig, resolve_chunk_config
from app.rag.citation_integrity import (
    chunk_text_sha256,
    deterministic_chunk_id,
    document_content_sha256,
    next_document_version,
)
from app.rag.source_provenance import LEGACY_UNVERIFIED, PARSER_ORIGINAL

logger = logging.getLogger(__name__)

# 批次八十四：单次解析的 KB 切块配置（ContextVar 隔离并发任务；to_thread 自动
# 继承上下文）。未设置 = 历史默认配置（lexical_hash/1200/0/2400）。
_CURRENT_CHUNK_CONFIG: ContextVar[ChunkConfig | None] = ContextVar(
    "document_chunk_config", default=None
)


@contextlib.contextmanager
def chunk_config_scope(chunk_config: Any = None):
    """为一次解析建立 per-KB 切块配置作用域（含 PDF 隔离子进程 worker）。"""
    config = resolve_chunk_config(chunk_config) if chunk_config is not None else None
    token = _CURRENT_CHUNK_CONFIG.set(config)
    try:
        yield config
    finally:
        _CURRENT_CHUNK_CONFIG.reset(token)


# ── 受限解析档位（竞品对标 P0：DeepDoc / Docling force_ocr + accurate table）──
# 只允许三种值；默认 auto 与旧行为逐字一致。不新增依赖：OCR 复用 rapidocr，
# 精细表格只用 pdfplumber 自带的 table_settings。
ParseProfile = Literal["auto", "ocr", "table_accurate"]
PARSE_PROFILES: tuple[str, ...] = ("auto", "ocr", "table_accurate")

_TABLE_ACCURATE_SETTINGS: dict[str, Any] = {
    "vertical_strategy": "lines",
    "horizontal_strategy": "lines",
    "intersection_tolerance": 3,
    "snap_tolerance": 3,
    "join_tolerance": 3,
    "edge_min_length": 3,
}

# ── PPTX 文本抽取（python-pptx；只取文本框/表格，图片与媒体跳过）────────
# 有界：group shape 递归深度、metadata 中的逐页明细、跳过计数器全部有上限，
# 恶意/异常文件不能通过这些维度把内存或栈打爆。
_PPTX_MAX_GROUP_DEPTH = 5
_PPTX_MAX_SLIDES_IN_METADATA = 200
_PPTX_MAX_SKIP_COUNTER = 9999
_PPTX_MAX_ERROR_CHARS = 300

# 按解码顺序（shape tree）拼接同一页内的多个文本块；页与页之间空行分隔。
_PPTX_SLIDE_HEADER = "【幻灯片 {number}】"

# ── 解析资源上限（安全审计 H-04）──────────────────────────────────────────
# 所有 OOXML（docx/xlsx/pptx）在交给 python-docx/openpyxl/python-pptx 之前，
# 先按 zip 中央目录做一次 fail-closed 预检：条目数、单项/总解压大小、压缩比。
# 中央目录可以伪造，因此真正的成员读取统一走 _read_zip_member_bounded 的
# 分块读取 + 实际字节上限（纵深防御），绝不裸 zf.read(untrusted)。
_OOXML_MAX_ENTRIES = 2048
_OOXML_MIN_CD_RECORD_BYTES = 46  # 中央目录文件头最小固定长度（无名称/extra/comment）
_OOXML_MAX_CD_FILENAME_BYTES = 255  # 合法 OOXML 条目名的保守上限
_OOXML_MAX_ENTRY_UNCOMPRESSED_BYTES = 64 * 1024 * 1024
_OOXML_MAX_TOTAL_UNCOMPRESSED_BYTES = 256 * 1024 * 1024
_OOXML_MAX_COMPRESSION_RATIO = 200
_OOXML_RATIO_MIN_BYTES = 1024 * 1024
_OOXML_MAX_DOCUMENT_XML_BYTES = 32 * 1024 * 1024
_OOXML_MAX_IMAGE_BYTES = 20 * 1024 * 1024
_OOXML_IMAGE_PREFIXES = ("word/media/", "ppt/media/", "xl/media/")
_OOXML_READ_CHUNK_BYTES = 1024 * 1024

# 单文档总提取字符 / 结构化条目上限：防止“压缩包不大、解压后文本巨大”的
# 内存与下游分块/嵌入放大（PDF 页数、PPTX slide 数、XLSX 行数、各种格式的
# 总字符数）。测试通过 monkeypatch 这些模块常量来构造边界，无需真实大文件。
_MAX_EXTRACTED_CHARS = 2_000_000
_PDF_MAX_PAGES = 500
_PDF_MAX_PAGE_DIMENSION_POINTS = 14400.0  # 200 英寸（PDF 规范的页面上限）
_PPTX_MAX_SLIDES = 1000
_XLSX_MAX_ROWS = 100_000

# ── PDF 流有界解压（批次七十五 H-05，闭合上一轮 H-04）──────────────────
# pdfminer 的 Flate/LZW/RunLength 解码没有输出上限：约 1MB 的高压缩比流
# 可在 zlib.decompress 阶段膨胀到 GB 级，页数/字符上限都在解压**之后**才
# 能检查。这里在交给 pdfplumber/pdfminer **之前**按 PDF 语法扫描 stream，
# 用有界解码器（max_length / 输出预算）先走一遍：超限一律 413，绝不进入
# 无界解压。常量保持模块级，测试可 monkeypatch 构造边界。
_PDF_MAX_DECODED_STREAM_BYTES = 128 * 1024 * 1024  # 单文档解码后总字节预算
_PDF_MAX_SINGLE_STREAM_BYTES = 64 * 1024 * 1024  # 单条流解码上限
_PDF_MAX_STREAM_INPUT_BYTES = 256 * 1024 * 1024  # 扫描期原始流字节总上限
_PDF_MAX_STREAM_COUNT = 20_000  # 流数量上限（结构洪泛）
_PDF_STREAM_DICT_LOOKBACK_BYTES = 1024 * 1024  # 单条流向前找字典的窗口
_PDF_LZW_MAX_CODES = 4_000_000  # LZW 码字数量上限（CPU/字典内存）
# Predictor/CCITT 参数上限（批次七十五复审）：解码器会按 Columns 先分配
# 行缓冲/位图，必须在调用库函数之前 fail-closed，不能只看解压输出字节。
_PDF_MAX_PREDICTOR_COLUMNS = 1_000_000
_PDF_MAX_PREDICTOR_ROW_BYTES = 8 * 1024 * 1024
_PDF_MAX_CCITT_COLUMNS = 100_000

# ── PDF 对象/ token /布局字符放大预算（批次八十一 H-07）────────────────────
# 解压字节有界仍不足：63MB 的 /ObjStm 可被 pdfminer 解析成数百万 token/
# 对象，单页海量文本操作会在 extract_text() 返回前为每个 glyph 创建 LTChar。
# 预扫描先数间接对象头；实际解析侧 patch pdfminer 的 tokenizer / layout /
# document 层，在任何大对象结构构造前 fail-closed（413）。
_PDF_MAX_OBJECTS = 200_000  # 文档级间接对象/ObjStm 对象数上限
_PDF_MAX_TOKENS = 2_000_000  # pdfminer tokenizer 累计 token 上限
# LTChar/LTCurve 的 Python 对象远大于源字符：按对象估算内存（约 384 字节/
# glyph，含矩阵/字体/图形状态引用）而不是 2M 字符硬上限；256MB 预算把峰值
# 控制在容器余量内（2M glyph 估算会到 ~750MB+）。
_PDF_MAX_LAYOUT_BYTES = 256 * 1024 * 1024
_PDF_LAYOUT_CHAR_ESTIMATED_BYTES = 384
_PDF_MAX_LAYOUT_CHARS = _PDF_MAX_LAYOUT_BYTES // _PDF_LAYOUT_CHAR_ESTIMATED_BYTES
_PDF_MAX_PATH_SEGMENTS = 400_000  # 路径段/LTCurve 累计上限（~200MB 估算）
_PDF_MAX_OBJSTM_STREAM_BYTES = 16 * 1024 * 1024  # 单条 ObjStm 解码后字节上限
_PDF_OBJECT_KW_RE = re.compile(
    rb"(?<![A-Za-z0-9_])[0-9]{1,10}[ \t\r\n\f\x00]+[0-9]{1,5}[ \t\r\n\f\x00]+obj(?![A-Za-z0-9_])"
)
_PDF_OBJSTM_TYPE_RE = re.compile(rb"/ObjStm(?![A-Za-z0-9_])")
_PDF_OBJSTM_N_RE = re.compile(rb"/N[ \t\r\n\f\x00]+([0-9]{1,12})")

# 位图 OCR 像素预算（批次八十一 H-07）：Pillow 打开时只读头，但
# exif_transpose/convert 会先完整解码；13k×13k 图片可在几 MB 内产生 1GB+
# 峰值。必须在任何转换前按 width*height 拒绝。
_IMAGE_MAX_PIXELS = 40_000_000

# XLSX 单元格放大预算（批次八十一 H-07）：单行百万 <c> 会让 openpyxl 在
# yield 该行时构造巨型 tuple；在 load_workbook 前按工作表 XML 预扫。
_XLSX_MAX_CELLS_PER_ROW = 20_000
_XLSX_MAX_TOTAL_CELLS = 2_000_000
# 兼容 namespace 前缀（<x:row>/<x:c>）；XML 标签名本身不含空白，lookahead
# 覆盖属性前的空白/自闭合/换行。openpyxl 按命名空间解析，前缀文件同样有效。
_XLSX_TAG_RE = re.compile(rb"<(?:[A-Za-z_][A-Za-z0-9_.-]*:)?(?P<tag>row|c)(?=[\s/>])")

_PDF_WS_BYTES = frozenset(b" \t\r\n\f\x00")
# PDF 空白包括 \f；部分生成器在 stream 关键字与 EOL 之间带 \f/空格。
_PDF_STREAM_KW_RE = re.compile(rb"(?<![A-Za-z0-9_])stream[ \t\f\v\x00]*(?:\r\n|\n|\r)")
_PDF_LENGTH_RE = re.compile(rb"/Length\s+(\d{1,10})(?!\s+\d{1,5}\s+R)(?!\d)")
_PDF_INDIRECT_LENGTH_RE = re.compile(rb"/Length\s+\d{1,10}\s+\d{1,5}\s+R")
_PDF_FILTER_KEY_RE = re.compile(rb"/(?:Filter|F)(?![A-Za-z0-9])")
# PDF name 可用 #xx 十六进制转义（如 /Run#4CengthDecode）；先捕获再反转义。
_PDF_FILTER_NAME_RE = re.compile(rb"/((?:[A-Za-z0-9*]|#[0-9A-Fa-f]{2})+)")
_PDF_INFLATE_FILTERS = frozenset({"FlateDecode", "Fl", "LZWDecode", "LZW"})
_PDF_OTHER_DECODE_FILTERS = frozenset(
    {"ASCII85Decode", "A85", "ASCIIHexDecode", "AHx", "RunLengthDecode", "RL"}
)
_PDF_CCITT_FILTERS = frozenset({"CCITTFaxDecode", "CCF"})


def _pdf_ccitt_allowed() -> bool:
    """CCITT 仅在显式信任开关下才允许解码（默认 fail-closed）。

    实测 385 字节 CCITT 流可让 pdfminer 的位流解析跑满 120s/3.5MB 输出；
    单纯校验 Columns/Rows 只能约束输出，不能约束解析时间。默认整类拒绝，
    扫描件 OCR 走 pypdfium2 渲染路径（同样在隔离子进程内）。
    """
    return bool(getattr(settings, "DOCUMENT_PDF_ALLOW_CCITT", False))


def _pdf_isolation_enabled() -> bool:
    return bool(getattr(settings, "DOCUMENT_PDF_ISOLATION_ENABLED", True))


# 单次文档解析的解码预算（contextvar：线程池解析互不串扰）。预扫描与
# pdfminer 实际解码共用同一预算；实际解码侧是权威防线（防止预扫描被语法
# 变体绕过）。
_PDF_DECODE_BUDGET: ContextVar[list[int] | None] = ContextVar("pdf_decode_budget", default=None)
_PDFMINER_ORIG_PNG_PREDICTOR = None
_PDFMINER_ORIG_TIFF_PREDICTOR = None
_PDFMINER_ORIG_CCITT = None
# 批次八十一 H-07：pdfminer 解析放大守卫的原始函数（进程级安装一次）。
_PDFMINER_ORIG_NEXTTOKEN = None
_PDFMINER_ORIG_RENDER_CHAR = None
_PDFMINER_ORIG_PAINT_PATH = None
_PDFMINER_ORIG_GETOBJ = None
_PDFMINER_ORIG_GET_OBJECTS = None


def _pdf_looks_like_zlib(data, start: int) -> bool:
    """stream 数据前两字节是否符合 zlib 头（CMF/FLG 校验）。

    用于「字典没定位到 /Filter」的兜底：即便攻击者用超长注释把 /Filter
    藏在字典定位窗口之外，只要是真的 Flate 流，数据本身仍带 zlib 头，
    有界预检依然能拦住解压炸弹。
    """
    if start + 2 > len(data):
        return False
    cmf = data[start]
    flg = data[start + 1]
    return (cmf & 0x0F) == 8 and ((cmf << 8) | flg) % 31 == 0


def _pdf_stream_dict_range(data, pos: int) -> tuple[int, int] | None:
    """定位 ``stream`` 关键字前紧邻的字典 ``<< ... >>`` 字节区间。

    使用 rfind（C 实现）在 mmap/bytes 上反向匹配，避免把每个流的 1MB
    回看窗口切片复制（大量流时会造成二次方内存开销）。
    """
    low = max(0, pos - _PDF_STREAM_DICT_LOOKBACK_BYTES)
    close = data.rfind(b">>", low, pos)
    if close < 0:
        return None
    depth = 0
    cursor = close
    guard = 0
    while True:
        open_idx = data.rfind(b"<<", low, cursor)
        close_idx = data.rfind(b">>", low, cursor)
        if open_idx < 0 and close_idx < 0:
            return None
        if open_idx >= 0 and open_idx == 0:
            # 文件起始的 <<：不能再有更外层字典，直接作为匹配开括号。
            return 0, close + 2
        if open_idx > close_idx:
            depth -= 1
            if depth < 0:
                return open_idx, close + 2
            cursor = open_idx
        else:
            depth += 1
            cursor = close_idx
        guard += 1
        if guard > 20_000:
            return None


def _pdf_filters_in_range(data, start: int, end: int) -> list[str]:
    """从 stream 字典区间提取过滤器名（保持 PDF 解码顺序）。

    PDF name 允许 ``#xx`` 十六进制转义（``/Run#4CengthDecode`` ==
    ``/RunLengthDecode``）；统一反转义后再匹配，避免转义写法绕过预扫描。
    """
    match = _PDF_FILTER_KEY_RE.search(data, start, end)
    if match is None:
        return []
    cursor = match.end()
    limit = min(end, cursor + 4096)
    while cursor < limit and data[cursor] in _PDF_WS_BYTES:
        cursor += 1
    if cursor < limit and data[cursor : cursor + 1] == b"[":
        close = data.find(b"]", cursor, limit)
        scan_end = close + 1 if close >= 0 else limit
        return [
            _unescape_pdf_name(name) for name in _PDF_FILTER_NAME_RE.findall(data, cursor, scan_end)
        ]
    name_match = _PDF_FILTER_NAME_RE.match(data, cursor, limit)
    return [_unescape_pdf_name(name_match.group(1))] if name_match else []


def _unescape_pdf_name(raw: bytes) -> str:
    """解码 PDF name 的 ``#xx`` 转义（非法转义原样保留）。"""
    out = bytearray()
    index = 0
    while index < len(raw):
        if raw[index] == 0x23 and index + 2 < len(raw):
            try:
                out.append(int(raw[index + 1 : index + 3], 16))
                index += 3
                continue
            except ValueError:
                pass
        out.append(raw[index])
        index += 1
    return out.decode("latin-1")


def _pdf_inflate_bounded(data: bytes, limit: int) -> tuple[bytes | None, int]:
    """有界 zlib 解压：输出超过 limit 立即抛资源上限。

    损坏数据返回 ``(None, partial_size)``——交给 pdfminer 按它自己的
    容错语义处理（这不是「解压炸弹」）。每次 decompress 用 max_length
    限制输出，内存峰值不超过 limit（而不是整块 GB 级 bytes）。
    """
    if not data:
        return b"", 0
    decompressor = zlib.decompressobj()
    chunks: list[bytes] = []
    total = 0
    pending = data
    step = 1024 * 1024
    guard = 0
    while True:
        try:
            chunk = decompressor.decompress(pending, min(step, limit - total + 1))
        except zlib.error:
            return None, total
        if chunk:
            total += len(chunk)
            if total > limit:
                raise _limit_error(
                    f"PDF 流解压超过上限（>{limit} 字节）",
                    limit_type="pdf_decompressed_stream_bytes",
                    limit=limit,
                )
            chunks.append(chunk)
        if decompressor.eof:
            break
        next_pending = decompressor.unconsumed_tail
        if not next_pending or next_pending == pending:
            break
        pending = next_pending
        guard += 1
        if guard > len(data) + 1024:
            break
    return b"".join(chunks), total


def _pdf_lzw_bounded(data: bytes, limit: int) -> tuple[bytes | None, int]:
    """有界 PDF LZW 解码（输出预算 + 码字数上限 + 字典上限 4096）。

    与 pdfminer.lzw 的位序/宽度切换（EarlyChange=1）一致；区别是任何
    维度超限都 fail-closed，且输出不会先拼成无界 bytes。
    """
    if not data:
        return b"", 0
    total_bits = len(data) * 8
    bitpos = 0
    table: list[bytes | None] = [bytes((value,)) for value in range(256)] + [None, None]
    prev: bytes | None = b""
    chunks: list[bytes] = []
    total = 0
    codes = 0
    nbits = 9

    def read_code(bits: int) -> int:
        nonlocal bitpos
        if bitpos + bits > total_bits:
            raise EOFError
        value = 0
        for _ in range(bits):
            byte = data[bitpos >> 3]
            value = (value << 1) | ((byte >> (7 - (bitpos & 7))) & 1)
            bitpos += 1
        return value

    while True:
        try:
            code = read_code(nbits)
        except EOFError:
            break
        codes += 1
        if codes > _PDF_LZW_MAX_CODES:
            raise _limit_error(
                f"PDF LZW 码字数量超过上限（>{_PDF_LZW_MAX_CODES}）",
                limit_type="pdf_lzw_codes",
                limit=_PDF_LZW_MAX_CODES,
            )
        if code == 256:  # clear
            table = [bytes((value,)) for value in range(256)] + [None, None]
            prev = b""
            nbits = 9
            continue
        if code == 257:  # EOD
            break
        if prev == b"" or prev is None:
            if code >= len(table) or table[code] is None:
                break
            entry = table[code]
        elif code < len(table) and table[code] is not None:
            entry = table[code]
            if len(table) < 4096:
                table.append(prev + entry[:1])
        elif code == len(table):
            entry = prev + prev[:1]
            if len(table) < 4096:
                table.append(entry)
        else:
            break
        total += len(entry)
        if total > limit:
            raise _limit_error(
                f"PDF 流解压超过上限（>{limit} 字节）",
                limit_type="pdf_decompressed_stream_bytes",
                limit=limit,
            )
        chunks.append(entry)
        prev = entry
        table_len = len(table)
        if table_len == 511:
            nbits = 10
        elif table_len == 1023:
            nbits = 11
        elif table_len == 2047:
            nbits = 12
    return b"".join(chunks), total


def _pdf_runlength_bounded(data: bytes, limit: int) -> tuple[bytes | None, int]:
    """有界 RunLength 解码（每字节最多膨胀 128 倍）。"""
    if not data:
        return b"", 0
    chunks: list[bytes] = []
    total = 0
    index = 0
    length = len(data)
    while index < length:
        control = data[index]
        index += 1
        if control == 128:
            break
        if control < 128:
            count = control + 1
            chunk = data[index : index + count]
            index += len(chunk)
        else:
            if index >= length:
                break
            chunk = bytes((data[index],)) * (257 - control)
            index += 1
        total += len(chunk)
        if total > limit:
            raise _limit_error(
                f"PDF 流解压超过上限（>{limit} 字节）",
                limit_type="pdf_decompressed_stream_bytes",
                limit=limit,
            )
        chunks.append(chunk)
    return b"".join(chunks), total


def _pdf_decode_stream_chain(data: bytes, filters: list[str], budget: int) -> int:
    """按解码顺序执行过滤器链，返回该流解码后的总字节数（有界）。"""
    limit = min(_PDF_MAX_SINGLE_STREAM_BYTES, budget)
    total = 0
    current = data
    for name in filters:
        remaining = limit - total
        if remaining <= 0:
            raise _limit_error(
                "PDF 流解压超过上限", limit_type="pdf_decompressed_stream_bytes", limit=limit
            )
        if name in ("FlateDecode", "Fl"):
            decoded, size = _pdf_inflate_bounded(current, remaining)
        elif name in ("LZWDecode", "LZW"):
            decoded, size = _pdf_lzw_bounded(current, remaining)
        elif name in ("RunLengthDecode", "RL"):
            decoded, size = _pdf_runlength_bounded(current, remaining)
        elif name in ("ASCII85Decode", "A85"):
            try:
                from pdfminer.ascii85 import ascii85decode

                decoded = ascii85decode(current)
            except Exception:  # noqa: BLE001 — 损坏数据交给 pdfminer
                return total
            size = len(decoded)
        elif name in ("ASCIIHexDecode", "AHx"):
            try:
                from pdfminer.ascii85 import asciihexdecode

                decoded = asciihexdecode(current)
            except Exception:  # noqa: BLE001
                return total
            size = len(decoded)
        else:
            # DCT/JBIG2/JPX 在 pdfminer 中是 pass-through（数据原样进入下一个
            # 过滤器），Crypt 会在解码前被拒绝。继续沿链检查后续 Flate/LZW：
            # 否则 ["DCTDecode","FlateDecode"] 这类链可绕过解压预算。
            # CCITT 由 pdfminer 真正解码，无法在此用低成本模型限界，保守返回。
            if name in ("CCITTFaxDecode", "CCF"):
                return total
            total += len(current)
            if total > limit:
                raise _limit_error(
                    "PDF 流解压超过上限",
                    limit_type="pdf_decompressed_stream_bytes",
                    limit=limit,
                )
            continue
        if decoded is None:
            return total
        total += size
        if total > limit:
            raise _limit_error(
                "PDF 流解压超过上限",
                limit_type="pdf_decompressed_stream_bytes",
                limit=limit,
            )
        current = decoded
    return total


def _preflight_pdf_streams(file_path: str) -> None:
    """在 pdfplumber/pdfminer 之前做有界解压预检（批次七十五 H-05）。

    - 扫描所有 ``stream`` 块，按字典里的 /Filter 链有界解码；
    - 找不到 /Filter 时按 zlib 头兜底（防注释把字典藏出定位窗口）；
    - 单流/单文档/原始流总量/流数量四个维度都有上限；
    - 超限抛 ``DocumentResourceLimitError``（调用方映射 413）。
    """
    try:
        file_size = os.path.getsize(file_path)
    except OSError:
        # 文件不存在/不可读：下游 pdfplumber 会按既有语义报错；预检不改变
        # 其它错误形态（既有单测用 fake.pdf + monkeypatch pdfplumber）。
        return
    if file_size <= 0:
        return
    try:
        import mmap

        with open(file_path, "rb") as handle:
            with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
                _scan_pdf_streams(data)
    except DocumentResourceLimitError:
        raise
    except (OSError, ValueError):
        # mmap 不可用（空文件/特殊文件系统）时退回一次性读入；仍保持有界。
        with open(file_path, "rb") as handle:
            data_bytes = handle.read()
        _scan_pdf_streams(data_bytes)


def _scan_pdf_streams(data) -> None:
    total_decoded = 0
    total_input = 0
    stream_count = 0
    # H-07：先数间接对象头（``N G obj``）。预扫描只读字节，不构造对象；
    # 对象数本身即可放大 pdfminer 的解析/缓存结构。
    for object_count, _match in enumerate(_PDF_OBJECT_KW_RE.finditer(data), 1):
        if object_count > _PDF_MAX_OBJECTS:
            raise _limit_error(
                f"PDF 对象数量超过上限（>{_PDF_MAX_OBJECTS}）",
                limit_type="pdf_max_objects",
                limit=_PDF_MAX_OBJECTS,
            )
    for match in _PDF_STREAM_KW_RE.finditer(data):
        stream_count += 1
        if stream_count > _PDF_MAX_STREAM_COUNT:
            raise _limit_error(
                f"PDF 流数量超过上限（>{_PDF_MAX_STREAM_COUNT}）",
                limit_type="pdf_stream_count",
                limit=_PDF_MAX_STREAM_COUNT,
            )
        start = match.end()
        dict_range = _pdf_stream_dict_range(data, match.start())
        end = len(data)
        is_objstm = False
        if dict_range is not None:
            dict_start, dict_end = dict_range
            length_match = _PDF_LENGTH_RE.search(data, dict_start, dict_end)
            if length_match is not None:
                declared = int(length_match.group(1))
                if 0 <= declared <= len(data) - start:
                    end = start + declared
            filters = _pdf_filters_in_range(data, dict_start, dict_end)
            # /ObjStm：pdfminer 会把解码结果整体 tokenize 成对象列表。
            # 在解压前按 /N 与单流解码上限拒绝放大结构。
            dict_bytes = data[dict_start:dict_end]
            is_objstm = bool(_PDF_OBJSTM_TYPE_RE.search(dict_bytes))
            if is_objstm:
                n_match = _PDF_OBJSTM_N_RE.search(dict_bytes)
                if n_match is not None and int(n_match.group(1)) > _PDF_MAX_OBJECTS:
                    raise _limit_error(
                        f"PDF ObjStm 对象数超过上限（>{_PDF_MAX_OBJECTS}）",
                        limit_type="pdf_objstm_objects",
                        limit=_PDF_MAX_OBJECTS,
                    )
        else:
            filters = []
        if end == len(data):
            found = data.find(b"endstream", start, len(data))
            if found >= 0:
                end = found
        if end <= start:
            continue
        # CCITT 默认整类拒绝：解析时间无法用 Rows/Columns 可靠限界。
        if (
            filters
            and any(name in _PDF_CCITT_FILTERS for name in filters)
            and not _pdf_ccitt_allowed()
        ):
            raise _limit_error(
                "PDF 含 CCITT 压缩流，默认拒绝（无法证明有界）",
                limit_type="pdf_ccitt_unsupported",
                limit=0,
            )
        if filters:
            if not any(
                name in _PDF_INFLATE_FILTERS or name in _PDF_OTHER_DECODE_FILTERS
                for name in filters
            ):
                # 纯 DCT/CCITT/JBIG2/JPX/Crypt：pdfminer 不解压，跳过。
                continue
        elif not _pdf_looks_like_zlib(data, start):
            continue
        else:
            filters = ["FlateDecode"]
        span = end - start
        total_input += span
        if total_input > _PDF_MAX_STREAM_INPUT_BYTES:
            raise _limit_error(
                f"PDF 流原始字节总量超过上限（>{_PDF_MAX_STREAM_INPUT_BYTES}）",
                limit_type="pdf_stream_input_bytes",
                limit=_PDF_MAX_STREAM_INPUT_BYTES,
            )
        raw = bytes(data[start:end])
        stream_budget = _PDF_MAX_DECODED_STREAM_BYTES - total_decoded
        if is_objstm:
            # ObjStm 解码结果会被整体 tokenize；单流预算收紧到 16MB。
            stream_budget = min(stream_budget, _PDF_MAX_OBJSTM_STREAM_BYTES)
        try:
            decoded = _pdf_decode_stream_chain(raw, filters, stream_budget)
        except DocumentResourceLimitError:
            if is_objstm:
                raise _limit_error(
                    f"PDF ObjStm 解码后超过上限（>{_PDF_MAX_OBJSTM_STREAM_BYTES} 字节）",
                    limit_type="pdf_objstm_bytes",
                    limit=_PDF_MAX_OBJSTM_STREAM_BYTES,
                ) from None
            raise
        total_decoded += decoded
        if total_decoded > _PDF_MAX_DECODED_STREAM_BYTES:
            raise _limit_error(
                f"PDF 全部流解压总量超过上限（>{_PDF_MAX_DECODED_STREAM_BYTES} 字节）",
                limit_type="pdf_decompressed_total_bytes",
                limit=_PDF_MAX_DECODED_STREAM_BYTES,
            )


class DocumentResourceLimitError(ValueError):
    """文档超出服务端解析资源上限（zip bomb / 页数 / 行数 / 字符数）。

    继承 ``ValueError``：属于客户端可修正的输入问题，不是服务端故障。
    调用方（``/chat/parse-upload``）必须映射为明确 4xx，不得落 500。
    """

    error_code = "DOCUMENT_RESOURCE_LIMIT"

    def __init__(self, message: str, *, limit_type: str, limit: int | float | None = None):
        super().__init__(message)
        self.limit_type = limit_type
        self.limit = limit


class DocumentParseFailedError(ValueError):
    """PDF 子进程崩溃/OOM/异常退出（批次七十五复审）。

    与「文件资源超限」区分：这是解析执行面失败，但对上传端点同样是可判别的
    4xx（413 ``DOCUMENT_PARSE_FAILED``），不得落成 500。
    """

    error_code = "DOCUMENT_PARSE_FAILED"

    def __init__(self, message: str, *, reason: str | None = None):
        super().__init__(message)
        self.reason = reason


def _limit_error(
    message: str, *, limit_type: str, limit: int | float
) -> DocumentResourceLimitError:
    return DocumentResourceLimitError(message, limit_type=limit_type, limit=limit)


# ── 实际解码侧有界化（批次七十五复审）─────────────────────────────────
# 预扫描会遭遇语法变体（间接 /Length、/F 别名、#xx 转义、stream 后非标准
# 空白、xref 修复路径等）。最终权威防线是把 pdfminer 的 Flate/LZW/
# RunLength/Predictor/CCITT 解码本身替换为有预算版本：任何路径进入实际
# 解码都受限，不依赖预扫描是否识别出流。


@contextlib.contextmanager
def _pdf_decode_budget(total: int | None = None):
    """为单次文档解析建立解码/解析预算上下文（线程池解析互不串扰）。

    预算槽位：``[解码字节, token 数, 布局字符数, 对象数, 路径段数]``。
    """
    token = _PDF_DECODE_BUDGET.set(
        [
            int(total if total is not None else _PDF_MAX_DECODED_STREAM_BYTES),
            int(_PDF_MAX_TOKENS),
            int(_PDF_MAX_LAYOUT_CHARS) * int(_PDF_LAYOUT_CHAR_ESTIMATED_BYTES),
            int(_PDF_MAX_OBJECTS),
            int(_PDF_MAX_PATH_SEGMENTS),
        ]
    )
    try:
        yield
    finally:
        _PDF_DECODE_BUDGET.reset(token)


def _pdf_remaining_budget() -> int:
    state = _PDF_DECODE_BUDGET.get()
    if state is None:
        return _PDF_MAX_DECODED_STREAM_BYTES
    return max(0, int(state[0]))


def _pdf_consume_decoded(size: int) -> None:
    """登记一次实际解码的字节数；超过单流/单文档预算立即 413。"""
    if size > _PDF_MAX_SINGLE_STREAM_BYTES:
        raise _limit_error(
            f"PDF 流解压超过上限（>{_PDF_MAX_SINGLE_STREAM_BYTES} 字节）",
            limit_type="pdf_decompressed_stream_bytes",
            limit=_PDF_MAX_SINGLE_STREAM_BYTES,
        )
    state = _PDF_DECODE_BUDGET.get()
    if state is None:
        return
    state[0] -= size
    if state[0] < 0:
        raise _limit_error(
            f"PDF 全部流解压总量超过上限（>{_PDF_MAX_DECODED_STREAM_BYTES} 字节）",
            limit_type="pdf_decompressed_total_bytes",
            limit=_PDF_MAX_DECODED_STREAM_BYTES,
        )


def _pdf_consume_token() -> None:
    """登记一个 pdfminer token（实际解析侧；预扫描没有上下文时 no-op）。"""
    state = _PDF_DECODE_BUDGET.get()
    if state is None:
        return
    state[1] -= 1
    if state[1] < 0:
        raise _limit_error(
            f"PDF token 数量超过上限（>{_PDF_MAX_TOKENS}）",
            limit_type="pdf_max_tokens",
            limit=_PDF_MAX_TOKENS,
        )


def _pdf_consume_layout_chars(count: int = 1) -> None:
    """登记 LTChar 布局字符（按估算对象内存扣减预算）。"""
    if count <= 0:
        return
    state = _PDF_DECODE_BUDGET.get()
    if state is None:
        return
    state[2] -= count * int(_PDF_LAYOUT_CHAR_ESTIMATED_BYTES)
    if state[2] < 0:
        raise _limit_error(
            f"PDF 布局对象估算内存超过上限（约 >{_PDF_MAX_LAYOUT_CHARS} 字符 / "
            f"{_PDF_MAX_LAYOUT_BYTES} 字节）",
            limit_type="pdf_max_layout_chars",
            limit=_PDF_MAX_LAYOUT_CHARS,
        )


def _pdf_consume_object() -> None:
    """登记一个被实际解析的间接对象（缓存命中不重复计数）。"""
    state = _PDF_DECODE_BUDGET.get()
    if state is None:
        return
    state[3] -= 1
    if state[3] < 0:
        raise _limit_error(
            f"PDF 对象数量超过上限（>{_PDF_MAX_OBJECTS}）",
            limit_type="pdf_max_objects",
            limit=_PDF_MAX_OBJECTS,
        )


def _pdf_consume_path_segments(count: int) -> None:
    """登记路径段（LTCurve 放大）；超过预算立即 413。"""
    if count <= 0:
        return
    state = _PDF_DECODE_BUDGET.get()
    if state is None:
        return
    state[4] -= count
    if state[4] < 0:
        raise _limit_error(
            f"PDF 路径段数量超过上限（>{_PDF_MAX_PATH_SEGMENTS}）",
            limit_type="pdf_max_path_segments",
            limit=_PDF_MAX_PATH_SEGMENTS,
        )


def _pdf_bounded_zlib_decompress(data: bytes) -> bytes:
    """替换 pdfminer.pdftypes.zlib.decompress：输出有界，损坏仍抛 zlib.error。"""
    limit = min(_PDF_MAX_SINGLE_STREAM_BYTES, _pdf_remaining_budget())
    if limit <= 0:
        raise _limit_error(
            "PDF 流解压预算已耗尽",
            limit_type="pdf_decompressed_total_bytes",
            limit=_PDF_MAX_DECODED_STREAM_BYTES,
        )
    decoded, size = _pdf_inflate_bounded(data, limit)
    if decoded is None:
        raise zlib.error("invalid zlib stream")
    _pdf_consume_decoded(size)
    return decoded


def _pdf_bounded_decompress_corrupted(data: bytes) -> bytes:
    """pdfminer ``decompress_corrupted`` 的有界版本（跳过 CRC 但仍限输出）。"""
    limit = min(_PDF_MAX_SINGLE_STREAM_BYTES, _pdf_remaining_budget())
    if limit <= 0:
        raise _limit_error(
            "PDF 流解压预算已耗尽",
            limit_type="pdf_decompressed_total_bytes",
            limit=_PDF_MAX_DECODED_STREAM_BYTES,
        )
    decompressor = zlib.decompressobj()
    chunks: list[bytes] = []
    total = 0
    for index, byte in enumerate(data):
        try:
            chunk = decompressor.decompress(bytes((byte,)), limit - total + 1)
        except zlib.error:
            # 与原实现一致：只容忍 CRC 尾部错误，其它损坏向上抛。
            if index < len(data) - 3:
                raise
            break
        if chunk:
            total += len(chunk)
            if total > limit:
                raise _limit_error(
                    f"PDF 流解压超过上限（>{limit} 字节）",
                    limit_type="pdf_decompressed_stream_bytes",
                    limit=limit,
                )
            chunks.append(chunk)
    _pdf_consume_decoded(total)
    return b"".join(chunks)


def _pdf_bounded_lzwdecode(data: bytes) -> bytes:
    limit = min(_PDF_MAX_SINGLE_STREAM_BYTES, _pdf_remaining_budget())
    decoded, size = _pdf_lzw_bounded(data, limit)
    if decoded is None:  # pragma: no cover — 有界解码器不会返回 None
        return b""
    _pdf_consume_decoded(size)
    return decoded


def _pdf_bounded_rldecode(data: bytes) -> bytes:
    limit = min(_PDF_MAX_SINGLE_STREAM_BYTES, _pdf_remaining_budget())
    decoded, size = _pdf_runlength_bounded(data, limit)
    if decoded is None:  # pragma: no cover
        return b""
    _pdf_consume_decoded(size)
    return decoded


def _pdf_bounded_png_predictor(
    pred: int, colors: int, columns: int, bitspercomponent: int, data: bytes
) -> bytes:
    try:
        from pdfminer.pdftypes import int_value

        colors_i = int_value(colors if colors is not None else 1)
        columns_i = int_value(columns if columns is not None else 1)
        bits_i = int_value(bitspercomponent)
    except Exception:  # noqa: BLE001 — 参数不可解析即 fail-closed
        raise _limit_error(
            "PDF Predictor 参数非法",
            limit_type="pdf_predictor_dimensions",
            limit=_PDF_MAX_PREDICTOR_COLUMNS,
        ) from None
    row_bytes = colors_i * columns_i * bits_i // 8
    if (
        columns_i <= 0
        or columns_i > _PDF_MAX_PREDICTOR_COLUMNS
        or row_bytes <= 0
        or row_bytes > _PDF_MAX_PREDICTOR_ROW_BYTES
    ):
        raise _limit_error(
            "PDF Predictor Columns/行宽超过上限",
            limit_type="pdf_predictor_dimensions",
            limit=_PDF_MAX_PREDICTOR_COLUMNS,
        )
    limit = min(_PDF_MAX_SINGLE_STREAM_BYTES, _pdf_remaining_budget())
    if len(data) > limit:
        raise _limit_error(
            "PDF Predictor 输入超过解压预算",
            limit_type="pdf_decompressed_stream_bytes",
            limit=limit,
        )
    result = _PDFMINER_ORIG_PNG_PREDICTOR(pred, colors_i, columns_i, bits_i, data)
    if len(result) > limit:
        raise _limit_error(
            "PDF Predictor 输出超过解压预算",
            limit_type="pdf_decompressed_stream_bytes",
            limit=limit,
        )
    _pdf_consume_decoded(len(result))
    return result


def _pdf_bounded_tiff_predictor(
    colors: int, columns: int, bitspercomponent: int, data: bytes
) -> bytes:
    try:
        from pdfminer.pdftypes import int_value

        colors_i = int_value(colors if colors is not None else 1)
        columns_i = int_value(columns if columns is not None else 1)
        bits_i = int_value(bitspercomponent)
    except Exception:  # noqa: BLE001
        raise _limit_error(
            "PDF TIFF Predictor 参数非法",
            limit_type="pdf_predictor_dimensions",
            limit=_PDF_MAX_PREDICTOR_COLUMNS,
        ) from None
    row_bytes = columns_i * colors_i * bits_i // 8
    if (
        columns_i <= 0
        or columns_i > _PDF_MAX_PREDICTOR_COLUMNS
        or row_bytes <= 0
        or row_bytes > _PDF_MAX_PREDICTOR_ROW_BYTES
    ):
        raise _limit_error(
            "PDF TIFF Predictor Columns/行宽超过上限",
            limit_type="pdf_predictor_dimensions",
            limit=_PDF_MAX_PREDICTOR_COLUMNS,
        )
    limit = min(_PDF_MAX_SINGLE_STREAM_BYTES, _pdf_remaining_budget())
    if len(data) > limit:
        raise _limit_error(
            "PDF TIFF Predictor 输入超过解压预算",
            limit_type="pdf_decompressed_stream_bytes",
            limit=limit,
        )
    result = _PDFMINER_ORIG_TIFF_PREDICTOR(colors_i, columns_i, bits_i, data)
    if len(result) > limit:
        raise _limit_error(
            "PDF TIFF Predictor 输出超过解压预算",
            limit_type="pdf_decompressed_stream_bytes",
            limit=limit,
        )
    _pdf_consume_decoded(len(result))
    return result


def _pdf_bounded_ccittfaxdecode(data: bytes, params: dict[str, object]) -> bytes:
    """CCITT 默认 fail-closed（批次七十五复审）。

    pdfminer 的 CCITT 位流解析可被极小输入放大成分钟级 CPU，Rows/Columns
    只能约束输出尺寸、不能约束解析时间；默认整类 413。显式开启
    ``DOCUMENT_PDF_ALLOW_CCITT`` 时才做尺寸校验并解码。
    """
    if not _pdf_ccitt_allowed():
        raise _limit_error(
            "PDF 含 CCITT 压缩流，默认拒绝（无法证明有界）",
            limit_type="pdf_ccitt_unsupported",
            limit=0,
        )
    try:
        from pdfminer.pdftypes import int_value

        k = int_value(params.get("K"))
        columns = int_value(params.get("Columns"))  # type: ignore[arg-type]
    except Exception:  # noqa: BLE001
        raise _limit_error(
            "PDF CCITT 缺少合法 Columns，拒绝无界解码",
            limit_type="pdf_ccitt_dimensions",
            limit=_PDF_MAX_CCITT_COLUMNS,
        ) from None
    if k != -1:
        # 非 G4：与原实现一致地拒绝（PDFValueError）。
        return _PDFMINER_ORIG_CCITT(data, params)
    if columns <= 0 or columns > _PDF_MAX_CCITT_COLUMNS:
        raise _limit_error(
            "PDF CCITT Columns 超过上限",
            limit_type="pdf_ccitt_dimensions",
            limit=_PDF_MAX_CCITT_COLUMNS,
        )
    rows_raw = params.get("Rows")
    try:
        rows = int_value(rows_raw)  # type: ignore[arg-type]
    except Exception:  # noqa: BLE001
        raise _limit_error(
            "PDF CCITT 缺少 Rows，拒绝无界解码",
            limit_type="pdf_ccitt_dimensions",
            limit=_PDF_MAX_CCITT_COLUMNS,
        ) from None
    if rows <= 0:
        raise _limit_error(
            "PDF CCITT 缺少 Rows，拒绝无界解码",
            limit_type="pdf_ccitt_dimensions",
            limit=_PDF_MAX_CCITT_COLUMNS,
        )
    row_bytes = (columns + 7) // 8
    expected = row_bytes * rows
    limit = min(_PDF_MAX_SINGLE_STREAM_BYTES, _pdf_remaining_budget())
    if expected > limit:
        raise _limit_error(
            "PDF CCITT 解码输出超过上限",
            limit_type="pdf_ccitt_dimensions",
            limit=limit,
        )
    result = _PDFMINER_ORIG_CCITT(data, params)
    if len(result) > limit:
        raise _limit_error(
            "PDF CCITT 解码输出超过上限",
            limit_type="pdf_ccitt_dimensions",
            limit=limit,
        )
    _pdf_consume_decoded(len(result))
    return result


class _PdfBoundedZlibProxy:
    """仅替换 pdfminer.pdftypes 模块内 zlib 全局：其它模块不受影响。"""

    error = zlib.error

    @staticmethod
    def decompress(data: bytes) -> bytes:
        return _pdf_bounded_zlib_decompress(data)


def _pdfminer_bounded_nexttoken(self):
    """pdfminer tokenizer 守卫：每个 token 在构造/入栈前计入预算。"""
    _pdf_consume_token()
    return _PDFMINER_ORIG_NEXTTOKEN(self)


def _pdfminer_bounded_render_char(self, *args, **kwargs):
    """layout 守卫：LTChar 创建前计数字符（page.extract_text 之前的防线）。"""
    _pdf_consume_layout_chars(1)
    return _PDFMINER_ORIG_RENDER_CHAR(self, *args, **kwargs)


def _pdfminer_bounded_paint_path(self, *args, **kwargs):
    """路径守卫：按 path 段数计数，防止 LTCurve 放大。"""
    path = args[4] if len(args) > 4 else kwargs.get("path")
    try:
        segments = len(path) if path is not None else 0
    except TypeError:
        segments = 0
    _pdf_consume_path_segments(segments)
    return _PDFMINER_ORIG_PAINT_PATH(self, *args, **kwargs)


def _pdfminer_bounded_getobj(self, objid):
    """对象守卫：缓存未命中的间接对象解析计入文档预算。"""
    if objid not in getattr(self, "_cached_objs", {}):
        _pdf_consume_object()
    return _PDFMINER_ORIG_GETOBJ(self, objid)


def _pdfminer_bounded_get_objects(self, stream):
    """ObjStm 守卫：/N 与解码字节上限在 tokenize 之前检查。"""
    declared = None
    try:
        declared = int(stream.get("N"))
    except (TypeError, ValueError):
        declared = None
    if declared is not None and declared > _PDF_MAX_OBJECTS:
        raise _limit_error(
            f"PDF ObjStm 对象数超过上限（>{_PDF_MAX_OBJECTS}）",
            limit_type="pdf_objstm_objects",
            limit=_PDF_MAX_OBJECTS,
        )
    data = stream.get_data()
    if len(data) > _PDF_MAX_OBJSTM_STREAM_BYTES:
        raise _limit_error(
            f"PDF ObjStm 解码后超过上限（>{_PDF_MAX_OBJSTM_STREAM_BYTES} 字节）",
            limit_type="pdf_objstm_bytes",
            limit=_PDF_MAX_OBJSTM_STREAM_BYTES,
        )
    return _PDFMINER_ORIG_GET_OBJECTS(self, stream)


def _install_pdfminer_bounded_decoders() -> None:
    """把有界解码器 + 解析放大守卫安装到 pdfminer（进程级、幂等）。

    预扫描是「解析前尽量早拒」，本补丁是「无论语法如何变体，进入实际解码/
    解析都受预算约束」的权威防线：
    - pdftypes 解码器：Flate/LZW/RunLength/Predictor/CCITT 字节预算；
    - tokenizer（PSBaseParser.nexttoken）：token 数；
    - layout（PDFLayoutAnalyzer.render_char / paint_path）：LTChar/LTCurve 数；
    - document（PDFDocument.getobj / _get_objects）：对象数与 ObjStm 上限。
    """
    global _PDFMINER_ORIG_PNG_PREDICTOR, _PDFMINER_ORIG_TIFF_PREDICTOR, _PDFMINER_ORIG_CCITT
    global _PDFMINER_ORIG_NEXTTOKEN, _PDFMINER_ORIG_RENDER_CHAR, _PDFMINER_ORIG_PAINT_PATH
    global _PDFMINER_ORIG_GETOBJ, _PDFMINER_ORIG_GET_OBJECTS
    try:
        import pdfminer.converter as converter
        import pdfminer.pdfdocument as pdfdocument
        import pdfminer.pdfparser  # noqa: F401 — 确保 pdfparser 模块已加载
        import pdfminer.pdftypes as pdftypes
        import pdfminer.psparser as psparser
    except Exception:  # noqa: BLE001 — pdfminer 不可用时由调用方报解析错误
        return
    if not getattr(pdftypes, "_docmind_bounded_decoders", False):
        _PDFMINER_ORIG_PNG_PREDICTOR = pdftypes.apply_png_predictor
        _PDFMINER_ORIG_TIFF_PREDICTOR = pdftypes.apply_tiff_predictor
        _PDFMINER_ORIG_CCITT = pdftypes.ccittfaxdecode
        pdftypes.zlib = _PdfBoundedZlibProxy()
        pdftypes.decompress_corrupted = _pdf_bounded_decompress_corrupted
        pdftypes.lzwdecode = _pdf_bounded_lzwdecode
        pdftypes.rldecode = _pdf_bounded_rldecode
        pdftypes.apply_png_predictor = _pdf_bounded_png_predictor
        pdftypes.apply_tiff_predictor = _pdf_bounded_tiff_predictor
        pdftypes.ccittfaxdecode = _pdf_bounded_ccittfaxdecode
        pdftypes._docmind_bounded_decoders = True
    if getattr(pdftypes, "_docmind_amplification_guards", False):
        return
    _PDFMINER_ORIG_NEXTTOKEN = psparser.PSBaseParser.nexttoken
    _PDFMINER_ORIG_RENDER_CHAR = converter.PDFLayoutAnalyzer.render_char
    _PDFMINER_ORIG_PAINT_PATH = converter.PDFLayoutAnalyzer.paint_path
    _PDFMINER_ORIG_GETOBJ = pdfdocument.PDFDocument.getobj
    _PDFMINER_ORIG_GET_OBJECTS = pdfdocument.PDFDocument._get_objects
    psparser.PSBaseParser.nexttoken = _pdfminer_bounded_nexttoken
    converter.PDFLayoutAnalyzer.render_char = _pdfminer_bounded_render_char
    converter.PDFLayoutAnalyzer.paint_path = _pdfminer_bounded_paint_path
    pdfdocument.PDFDocument.getobj = _pdfminer_bounded_getobj
    pdfdocument.PDFDocument._get_objects = _pdfminer_bounded_get_objects
    pdftypes._docmind_amplification_guards = True


_install_pdfminer_bounded_decoders()


def _pdf_unwrap_resource_limit(exc: BaseException) -> DocumentResourceLimitError | None:
    """沿异常链找回被 pdfplumber/pdfminer 包装的 DocumentResourceLimitError。

    pdfminer 的解析循环可能把底层异常统一包成 PdfminerException/PDFException；
    若其中有我们的资源上限，必须原样上抛，调用方才能映射 413 而不是 500。
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    for _ in range(12):
        if current is None:
            return None
        if isinstance(current, DocumentResourceLimitError):
            return current
        if id(current) in seen:
            return None
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return None


def _pdf_worker_env() -> dict[str, str]:
    """构造 worker 环境：显式把 backend 根加入 PYTHONPATH。

    subprocess 不像 multiprocessing spawn 那样自动传递父进程 sys.path；
    生产/测试都通过 ``python -m app.services.document_parser_worker`` 启动，
    需要保证 ``app`` 包可导入。其余 PYTHONPATH（如测试依赖目录）原样保留。
    """
    env = os.environ.copy()
    backend_root = str(Path(__file__).resolve().parents[2])
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join([part for part in (backend_root, existing) if part])
    env.setdefault("PYTHONIOENCODING", "utf-8")
    return env


async def _terminate_pdf_worker(process) -> None:
    """硬超时/异常收口：terminate → 2s → kill → 等退出（幂等）。"""
    if process.returncode is not None:
        return
    try:
        process.terminate()
    except (ProcessLookupError, OSError):
        pass
    try:
        await asyncio.wait_for(process.wait(), timeout=2)
    except TimeoutError:
        try:
            process.kill()
        except (ProcessLookupError, OSError):
            pass
        await process.wait()


async def parse_pdf_isolated(
    file_path: str,
    profile: str = "auto",
    *,
    timeout_seconds: float | None = None,
    attribution: LLMUsageAttribution | None = None,
    chunk_config: Any = None,
) -> dict[str, Any]:
    """用独立 ``python -m`` worker 解析 PDF，硬超时 terminate/kill。

    不使用 multiprocessing fork/spawn（CI 实测 spawn 后段与图像/OCR C 扩展
    的线程导入冲突，导致父进程 segfault）。worker 通过 stdin 接收 JSON、
    把 JSON 写入父进程指定的结果文件；stdout 丢弃、stderr 仅用于诊断。
    """
    import json
    import tempfile
    from dataclasses import asdict

    normalized_profile = normalize_parse_profile(profile)
    timeout = float(
        timeout_seconds
        if timeout_seconds is not None
        else getattr(settings, "DOCUMENT_PDF_ISOLATION_TIMEOUT_SECONDS", 300)
    )
    timeout = max(0.05, timeout)
    payload = {
        "file_path": file_path,
        "profile": normalized_profile,
        "attribution": asdict(attribution) if attribution is not None else None,
        # 批次八十四：per-KB 切块配置必须随 payload 进入隔离子进程，否则
        # DOCUMENT_PDF_ISOLATION_ENABLED=true 时 worker 永远按默认 lexical_hash 切块。
        "chunk_config": (
            resolve_chunk_config(chunk_config).as_dict() if chunk_config is not None else None
        ),
        "memory_mb": int(getattr(settings, "DOCUMENT_PDF_SUBPROCESS_MEMORY_MB", 2048)),
    }
    fd, result_path = tempfile.mkstemp(prefix="docmind_pdf_worker_", suffix=".json")
    os.close(fd)
    process = None
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "app.services.document_parser_worker",
            result_path,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            env=_pdf_worker_env(),
        )
        try:
            _stdout, stderr = await asyncio.wait_for(
                process.communicate(json.dumps(payload, ensure_ascii=False).encode("utf-8")),
                timeout=timeout,
            )
        except TimeoutError:
            await _terminate_pdf_worker(process)
            raise TimeoutError(f"PDF 解析超过 {timeout:.1f}s 上限，worker 已终止") from None

        stderr_tail = (stderr or b"").decode("utf-8", "replace")[-2000:]
        try:
            message = json.loads(Path(result_path).read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            detail = f"; stderr={stderr_tail}" if stderr_tail else ""
            raise DocumentParseFailedError(
                f"PDF 解析 worker 异常退出（code={process.returncode}）{detail}",
                reason=f"worker_exit_{process.returncode}",
            ) from None
        if not isinstance(message, dict):
            raise DocumentParseFailedError("PDF 解析 worker 返回格式非法", reason="worker_protocol")
        kind = message.get("kind")
        if kind == "ok":
            result = message.get("result")
            if not isinstance(result, dict):
                raise DocumentParseFailedError("PDF 解析 worker 结果非法", reason="worker_protocol")
            await replay_usage_records(message.get("usage_records"))
            return result
        if kind == "limit":
            raise DocumentResourceLimitError(
                str(message.get("message") or "PDF 解析超过资源上限"),
                limit_type=str(message.get("limit_type") or "pdf_resource_limit"),
                limit=message.get("limit"),
            )
        error_type = str(message.get("error_type") or "WorkerError")
        error_text = str(message.get("message") or "")
        raise DocumentParseFailedError(
            f"PDF 解析失败（{error_type}）: {error_text}",
            reason=f"worker_{error_type}",
        )
    finally:
        if process is not None and process.returncode is None:
            await _terminate_pdf_worker(process)
        try:
            os.unlink(result_path)
        except OSError:
            pass


def _enforce_extracted_chars(text: str, *, parser: str) -> str:
    """单文档总提取字符硬上限；返回原文本（调用方直接链式使用）。"""
    if len(text) > _MAX_EXTRACTED_CHARS:
        raise _limit_error(
            f"{parser} 提取文本超过上限（{_MAX_EXTRACTED_CHARS} 字符）",
            limit_type="max_extracted_chars",
            limit=_MAX_EXTRACTED_CHARS,
        )
    return text


def _validate_ooxml_central_directory_budget(entries: int, cd_size: int, file_size: int) -> None:
    """V4-H4：按 EOCD/Zip64 的 entries + cd_size 双重约束中央目录预算。

    ``zipfile.ZipFile._RealGetContents`` 按 ``size_cd`` 循环解析中央目录，
    **不按 entries 停止**：伪造 ``entries=1`` + 巨大 ``cd_size`` 可在
    ``infolist()`` 阶段生成百万个 ZipInfo 造成 OOM。这里必须在构造 ZipFile
    之前同时限制：
    - 声明条目数 <= _OOXML_MAX_ENTRIES；
    - cd_size 不超上限：每条记录最小 46 字节固定头 + 保守文件名上限；
    - 声明 entries 必须放得进 cd_size（entries*46 <= cd_size）；
    - cd_size 不可能超过文件本身大小。
    """
    max_entries = int(_OOXML_MAX_ENTRIES)
    if entries > max_entries:
        raise _limit_error(
            f"OOXML 条目数超过上限（{entries} > {max_entries}）",
            limit_type="ooxml_max_entries",
            limit=max_entries,
        )
    if cd_size < 0 or cd_size > file_size:
        raise _limit_error(
            "OOXML 中央目录大小非法（超出文件范围），拒绝解析",
            limit_type="ooxml_max_entries",
            limit=max_entries,
        )
    max_cd_bytes = max_entries * (_OOXML_MIN_CD_RECORD_BYTES + _OOXML_MAX_CD_FILENAME_BYTES)
    if cd_size > max_cd_bytes:
        raise _limit_error(
            f"OOXML 中央目录超过上限（cd_size={cd_size} > {max_cd_bytes} 字节）",
            limit_type="ooxml_max_entries",
            limit=max_entries,
        )
    if entries * _OOXML_MIN_CD_RECORD_BYTES > cd_size:
        raise _limit_error(
            f"OOXML 中央目录与条目数不一致（entries={entries}, cd_size={cd_size}）",
            limit_type="ooxml_max_entries",
            limit=max_entries,
        )


def _preflight_zip_entry_count(file_path: str) -> None:
    """H-07 / V4-H4：在构造 ``zipfile.ZipFile`` 之前按 EOCD/Zip64 预扫条目数。

    ``ZipFile`` 会先完整解析中央目录再返回 ``infolist()``；一个伪造了百万
    条目的中央目录可在条目数检查之前就吃掉大量内存。这里只读文件尾部
    （EOCD 最大注释 64KB + 固定 22 字节）和 Zip64 记录，超过上限立即 413。

    强化校验（复审）：
    - EOCD 选择**精确复刻 CPython 3.12 ``zipfile._EndRecData``**：
      1) fast path 仅当最后 22 字节以 ``PK\\x05\\x06`` 开头且 comment_len==0；
      2) 否则在最后 65,557 字节窗口中取**最后一个**签名（``rfind``），
         永不跳过它去回溯更早的签名；
      3) 选中记录的 comment_len 必须精确落到 EOF（否则 fail-closed 拒绝）；
      4) 找不到签名 / 记录不足 22 字节则返回，交给 ZipFile 的 BadZipFile 语义；
    - 相对这个选中 EOCD，按 CPython ``_EndRecData64`` 的固定布局（locator
      eocd_pos-20、record eocd_pos-76）无条件探测 Zip64：只要两处签名合法，
      Zip64 record 就会覆盖 EOCD（即使 EOCD 字段非哨兵、即使 locator reloff
      伪造），因此预算按生效的 Zip64 值校验并拒绝 EOCD/Zip64 不一致；
    - 任一条目数字段为 16 位/32 位哨兵（0xFFFF/0xFFFFFFFF）时必须有合法
      Zip64 record；缺失即 413（无法证明条目数在预算内）；
    - V4-H4：同时校验 ``cd_size`` 与 ``entries`` 的关系和上限（Zip64 同）。
    """
    try:
        size = os.path.getsize(file_path)
    except OSError:
        return
    if size < 22:
        return
    try:
        with open(file_path, "rb") as fh:
            eocd_pos = -1
            eocd = b""

            # 1) CPython fast path: only when the final 22 bytes are an EOCD
            # with comment_len == 0 (data[-2:] == b"\x00\x00").
            fh.seek(size - 22)
            last22 = fh.read(22)
            if (
                len(last22) == 22
                and last22.startswith(b"PK\x05\x06")
                and last22[-2:] == b"\x00\x00"
            ):
                eocd_pos = size - 22
                eocd = last22

            # 2) CPython slow path: LAST signature in the final 65,557-byte
            # window; never skip it to find an earlier EOF-aligned record.
            if eocd_pos < 0:
                max_comment_start = max(size - 65_535 - 22, 0)
                fh.seek(max_comment_start)
                window = fh.read(65_557)
                start = window.rfind(b"PK\x05\x06")
                if start < 0:
                    return
                rec = window[start : start + 22]
                if len(rec) != 22:
                    return
                eocd_pos = max_comment_start + start
                eocd = rec

            # 3) The selected EOCD's comment must land exactly at EOF; trailing
            # bytes / misaligned comment_len fail closed (never fall back to an
            # earlier signature).
            comment_len = int.from_bytes(eocd[20:22], "little")
            if eocd_pos + 22 + comment_len != size:
                raise _limit_error(
                    "OOXML EOCD 所选记录与文件末尾不一致（尾部存在多余字节或 comment_len 错位），拒绝解析",
                    limit_type="ooxml_max_entries",
                    limit=_OOXML_MAX_ENTRIES,
                )

            entries = int.from_bytes(eocd[10:12], "little")
            cd_size = int.from_bytes(eocd[12:16], "little")
            cd_offset = int.from_bytes(eocd[16:20], "little")
            eocd_has_sentinel = (
                entries == 0xFFFF or cd_size == 0xFFFFFFFF or cd_offset == 0xFFFFFFFF
            )

            # CPython ``_EndRecData64`` 总是探测 EOCD 前的 Zip64 locator
            # （固定 eocd_pos-20），并在固定位置 eocd_pos-76 读取 Zip64 record；
            # 只要两处签名合法就会用 record 覆盖 EOCD 的 entries/cd_size/cd_offset
            # ——**即使 EOCD 字段并非哨兵、即使 locator reloff 是伪造的**。
            # 这里与 CPython 一样只信固定位置，忽略 locator reloff。
            locator_pos = eocd_pos - 20
            locator = b""
            locator_present = False
            if locator_pos >= 0:
                fh.seek(locator_pos)
                locator = fh.read(20)
                locator_present = len(locator) == 20 and locator.startswith(b"PK\x06\x07")

            if locator_present:
                diskno = int.from_bytes(locator[4:8], "little")
                reloff = int.from_bytes(locator[8:16], "little")
                disks = int.from_bytes(locator[16:20], "little")
                if diskno != 0 or disks > 1:
                    raise _limit_error(
                        "OOXML Zip64 多磁盘归档不支持，拒绝解析",
                        limit_type="ooxml_max_entries",
                        limit=_OOXML_MAX_ENTRIES,
                    )
                record_pos = eocd_pos - 76
                if record_pos < 0:
                    raise _limit_error(
                        "OOXML Zip64 record 位置非法，拒绝解析",
                        limit_type="ooxml_max_entries",
                        limit=_OOXML_MAX_ENTRIES,
                    )
                if reloff != record_pos:
                    raise _limit_error(
                        f"OOXML Zip64 locator/record 偏移不一致（{reloff} != {record_pos}），拒绝解析",
                        limit_type="ooxml_max_entries",
                        limit=_OOXML_MAX_ENTRIES,
                    )
                fh.seek(record_pos)
                record = fh.read(56)
                if len(record) < 56 or not record.startswith(b"PK\x06\x06"):
                    raise _limit_error(
                        "OOXML Zip64 record 缺失或损坏，拒绝解析",
                        limit_type="ooxml_max_entries",
                        limit=_OOXML_MAX_ENTRIES,
                    )
                z64_entries = int.from_bytes(record[32:40], "little")
                z64_cd_size = int.from_bytes(record[40:48], "little")
                z64_cd_offset = int.from_bytes(record[48:56], "little")
                # 非哨兵 EOCD 字段必须与生效的 Zip64 record 一致；不一致即伪造
                # （例如 EOCD entries=1/cd_size=46 掩盖 Zip64 的 50k 条目）。
                if entries != 0xFFFF and entries != z64_entries:
                    raise _limit_error(
                        f"OOXML EOCD 与 Zip64 条目数不一致（{entries} != {z64_entries}）",
                        limit_type="ooxml_max_entries",
                        limit=_OOXML_MAX_ENTRIES,
                    )
                if cd_size != 0xFFFFFFFF and cd_size != z64_cd_size:
                    raise _limit_error(
                        f"OOXML EOCD 与 Zip64 中央目录大小不一致（{cd_size} != {z64_cd_size}）",
                        limit_type="ooxml_max_entries",
                        limit=_OOXML_MAX_ENTRIES,
                    )
                if cd_offset != 0xFFFFFFFF and cd_offset != z64_cd_offset:
                    raise _limit_error(
                        "OOXML EOCD 与 Zip64 中央目录偏移不一致，拒绝解析",
                        limit_type="ooxml_max_entries",
                        limit=_OOXML_MAX_ENTRIES,
                    )
                _validate_ooxml_central_directory_budget(z64_entries, z64_cd_size, size)
                return

            if eocd_has_sentinel:
                raise _limit_error(
                    "OOXML 使用 Zip64 哨兵但缺少合法 locator，拒绝解析",
                    limit_type="ooxml_max_entries",
                    limit=_OOXML_MAX_ENTRIES,
                )
            _validate_ooxml_central_directory_budget(entries, cd_size, size)
    except DocumentResourceLimitError:
        raise
    except (OSError, ValueError):
        # 结构不可解析：交给 zipfile 的 BadZipFile 语义，不在此处伪造结论。
        return


def _preflight_ooxml_zip(file_path: str) -> None:
    """OOXML zip 包资源预检（必须在任何解压/库解析之前调用）。

    拒绝：条目过多、单项/总解压体积超限、压缩比异常（zip bomb）、加密条目、
    超大的内嵌图片。读取中央目录本身不接触成员内容，不会触发解压膨胀。
    H-07 扩展：先按 EOCD/Zip64 预扫条目数（不构造 ZipFile 即可拒绝超大中央
    目录）；XLSX 在 load_workbook 前按工作表 XML 预扫行/单元格放大。
    """
    _preflight_zip_entry_count(file_path)
    try:
        with zipfile.ZipFile(file_path) as zf:
            infos = zf.infolist()

            if len(infos) > _OOXML_MAX_ENTRIES:
                raise _limit_error(
                    f"OOXML 条目数超过上限（{len(infos)} > {_OOXML_MAX_ENTRIES}）",
                    limit_type="ooxml_max_entries",
                    limit=_OOXML_MAX_ENTRIES,
                )

            total_uncompressed = 0
            total_compressed = 0
            for info in infos:
                if info.flag_bits & 0x1:
                    raise _limit_error(
                        f"OOXML 包含加密条目，拒绝解析: {info.filename[:200]}",
                        limit_type="ooxml_encrypted_entry",
                        limit=1,
                    )
                size = max(0, int(info.file_size or 0))
                compressed = max(0, int(info.compress_size or 0))
                if size > _OOXML_MAX_ENTRY_UNCOMPRESSED_BYTES:
                    raise _limit_error(
                        f"OOXML 单条目解压后超过上限（{size} > "
                        f"{_OOXML_MAX_ENTRY_UNCOMPRESSED_BYTES} 字节）",
                        limit_type="ooxml_max_entry_bytes",
                        limit=_OOXML_MAX_ENTRY_UNCOMPRESSED_BYTES,
                    )
                if size > _OOXML_MAX_IMAGE_BYTES and info.filename.lower().startswith(
                    _OOXML_IMAGE_PREFIXES
                ):
                    raise _limit_error(
                        f"OOXML 内嵌图片超过上限（{size} > {_OOXML_MAX_IMAGE_BYTES} 字节）",
                        limit_type="ooxml_max_image_bytes",
                        limit=_OOXML_MAX_IMAGE_BYTES,
                    )
                total_uncompressed += size
                total_compressed += compressed
                if total_uncompressed > _OOXML_MAX_TOTAL_UNCOMPRESSED_BYTES:
                    raise _limit_error(
                        f"OOXML 总解压大小超过上限（>{_OOXML_MAX_TOTAL_UNCOMPRESSED_BYTES} 字节）",
                        limit_type="ooxml_max_total_bytes",
                        limit=_OOXML_MAX_TOTAL_UNCOMPRESSED_BYTES,
                    )
                # 小条目（如纯 XML 声明）的比率没有统计意义，只在有效体积上判断。
                if (
                    size >= _OOXML_RATIO_MIN_BYTES
                    and compressed > 0
                    and size / compressed > _OOXML_MAX_COMPRESSION_RATIO
                ):
                    raise _limit_error(
                        f"OOXML 压缩比异常（{size}/{compressed}），疑似 zip bomb",
                        limit_type="ooxml_max_compression_ratio",
                        limit=_OOXML_MAX_COMPRESSION_RATIO,
                    )

            if (
                total_uncompressed >= _OOXML_RATIO_MIN_BYTES
                and total_compressed > 0
                and total_uncompressed / total_compressed > _OOXML_MAX_COMPRESSION_RATIO
            ):
                raise _limit_error(
                    "OOXML 总体压缩比异常，疑似 zip bomb",
                    limit_type="ooxml_max_compression_ratio",
                    limit=_OOXML_MAX_COMPRESSION_RATIO,
                )

            sheet_names = [
                info.filename
                for info in infos
                if info.filename.startswith("xl/worksheets/") and info.filename.endswith(".xml")
            ]
            if sheet_names:
                _preflight_xlsx_sheet_cells(zf, sheet_names)
    except zipfile.BadZipFile as exc:
        raise ValueError(f"不是有效的 OOXML 压缩包: {exc}") from exc
    except OSError as exc:
        raise ValueError(f"无法读取 OOXML 压缩包: {exc}") from exc


def _read_zip_member_bounded(zf: zipfile.ZipFile, name: str, *, max_bytes: int) -> bytes:
    """读取 zip 成员的实际字节上限（分块，绝不一次性 read() 未知大小成员）。

    中央目录声明的 ``file_size`` 只用于提前拒绝；实际读取同样有硬上限，
    防止伪造中央目录让解压流量突破预检。
    """
    try:
        info = zf.getinfo(name)
    except KeyError as exc:
        raise ValueError(f"OOXML 缺少必需条目: {name}") from exc
    if int(info.file_size or 0) > max_bytes:
        raise _limit_error(
            f"OOXML 条目解压后超过上限（{name}）",
            limit_type="ooxml_member_bytes",
            limit=max_bytes,
        )
    chunks: list[bytes] = []
    remaining = max_bytes + 1
    with zf.open(name) as member:
        while remaining > 0:
            chunk = member.read(min(_OOXML_READ_CHUNK_BYTES, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    data = b"".join(chunks)
    if len(data) > max_bytes:
        raise _limit_error(
            f"OOXML 条目实际解压大小超过上限（{name}）",
            limit_type="ooxml_member_bytes",
            limit=max_bytes,
        )
    return data


def _preflight_xlsx_sheet_cells(zf: zipfile.ZipFile, sheet_names: list[str]) -> None:
    """H-07：在 openpyxl 之前按工作表 XML 预扫行/单元格放大。

    单行百万 ``<c>`` 会让 ``iter_rows(values_only=True)`` 在 yield 时构造巨型
    tuple；行数/总字符检查都发生在 tuple 构造之后。这里用单个命名空间感知的
    正则**流式**遍历标签（不构建位置列表），在命中上限时立即 413；``<x:row>``
    与标签内换行同样被识别，不能通过前缀变体绕过。
    """
    total_cells = 0
    total_rows = 0
    row_cells = 0
    for name in sheet_names:
        row_cells = 0
        data = _read_zip_member_bounded(zf, name, max_bytes=_OOXML_MAX_ENTRY_UNCOMPRESSED_BYTES)
        for match in _XLSX_TAG_RE.finditer(data):
            if match.group("tag") == b"row":
                total_rows += 1
                if total_rows > _XLSX_MAX_ROWS:
                    raise _limit_error(
                        f"XLSX 行数超过上限（>{_XLSX_MAX_ROWS}）",
                        limit_type="xlsx_max_rows",
                        limit=_XLSX_MAX_ROWS,
                    )
                row_cells = 0
                continue
            row_cells += 1
            total_cells += 1
            if row_cells > _XLSX_MAX_CELLS_PER_ROW:
                raise _limit_error(
                    f"XLSX 单行单元格数超过上限（{row_cells} > {_XLSX_MAX_CELLS_PER_ROW}）",
                    limit_type="xlsx_max_cells_per_row",
                    limit=_XLSX_MAX_CELLS_PER_ROW,
                )
            if total_cells > _XLSX_MAX_TOTAL_CELLS:
                raise _limit_error(
                    f"XLSX 单元格总数超过上限（>{_XLSX_MAX_TOTAL_CELLS}）",
                    limit_type="xlsx_max_cells",
                    limit=_XLSX_MAX_TOTAL_CELLS,
                )


def normalize_parse_profile(value: Any) -> ParseProfile:
    """把上传入口的可选档位收敛为受限枚举；非法值显式拒绝（不静默跑错档）。

    None / 空白串一律 auto，保证旧调用方不传参时行为完全不变；其它类型（如
    FastAPI 直接函数调用时的 Form 描述对象）也按未指定处理，避免测试替身被
    误判为非法值。
    """
    if value is None:
        return "auto"
    if not isinstance(value, str):
        return "auto"
    profile = value.strip().lower()
    if not profile:
        return "auto"
    if profile not in PARSE_PROFILES:
        raise ValueError(f"非法解析档位: {value!r}；允许值为 {', '.join(PARSE_PROFILES)}")
    return profile  # type: ignore[return-value]


# ── 图片 OCR（位图 → 文本 → 现有 chunk/嵌入/索引管道）────────────────
# 引擎：rapidocr-onnxruntime（onnxruntime 纯 CPU 推理、零系统依赖，
# 不需要 tesseract 等外部二进制）。惰性单例：模型只在首次遇到图片时
# 加载一次，不拖慢其它格式解析与进程启动。
_OCR_MAX_IMAGE_SIDE = 2000
"""OCR 前降采样的最长边上限（像素）。

为什么是 2000：引擎检测模型的最优输入短边约 736px，2000px 长边已远超
其有效分辨率；更大的图只是内存与耗时的黑洞（单张超大扫描件解码可达
百 MB 级）。该值与引擎内置 max_side_len=2000 对齐，避免二次缩放。
"""

_ocr_engine = None


def _get_ocr_engine():
    """惰性单例获取 RapidOCR 引擎（首次调用加载模型）。"""
    global _ocr_engine
    if _ocr_engine is None:
        from rapidocr_onnxruntime import RapidOCR

        _ocr_engine = RapidOCR()
    return _ocr_engine


def _ocr_engine_version() -> str:
    try:
        from importlib.metadata import version

        return version("rapidocr-onnxruntime")
    except Exception:  # 包元数据缺失不影响解析主流程
        return "unknown"


_CJK_CHAR = re.compile(
    r"[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]"
)


def _join_ocr_segments(left: str, right: str) -> str:
    """拼接同一文本行的两段：中文之间直接接、其余用空格分隔。"""
    if left and right and _CJK_CHAR.search(left[-1]) and _CJK_CHAR.search(right[0]):
        return left + right
    return f"{left} {right}"


def _open_pdfium_document(file_path: str):
    """惰性打开 pypdfium2 文档用于文本层优先提取；不可用/畸形文件返回 None。

    PDFium 与 pdfplumber 对旋转图形文字的处理不同：前者按正常阅读顺序输出，
    后者会把旋转图注拆成倒序 token 行。优先 PDFium，失败时调用方回退
    pdfplumber（并过滤非 upright 字符）。
    """
    try:
        import pypdfium2 as pdfium

        return pdfium.PdfDocument(file_path)
    except Exception:  # noqa: BLE001 — 可选依赖/畸形文件均回退 pdfplumber
        return None


def _pdfium_page_text(doc, page_index: int) -> str:
    """读取 PDFium 文本页并统一换行；任何异常返回空串交由回退路径处理。"""
    if doc is None:
        return ""
    page = None
    textpage = None
    try:
        page = doc[page_index]
        textpage = page.get_textpage()
        text = textpage.get_text_range() or ""
        return str(text).replace("\r\n", "\n").replace("\r", "\n")
    except Exception:  # noqa: BLE001
        return ""
    finally:
        if textpage is not None:
            with contextlib.suppress(Exception):
                textpage.close()
        if page is not None:
            with contextlib.suppress(Exception):
                page.close()


class DocumentParser:
    """文档解析器 - 支持多种文件格式"""

    def __init__(self):
        self.supported_extensions = {
            ".pdf": self._parse_pdf,
            ".docx": self._parse_docx,
            ".xlsx": self._parse_excel,
            ".pptx": self._parse_pptx,
            ".txt": self._parse_txt,
            ".md": self._parse_txt,
            ".csv": self._parse_txt,
            ".html": self._parse_html,
            ".htm": self._parse_html,
            # 位图走 OCR（rapidocr-onnxruntime）；GIF 仅识别首帧（动图逐帧
            # 不在当前范围，帧数在元数据留痕 ocr_gif_frames_total）
            ".png": self._parse_image,
            ".jpg": self._parse_image,
            ".jpeg": self._parse_image,
            ".webp": self._parse_image,
            ".bmp": self._parse_image,
            ".gif": self._parse_image,
        }

    async def parse_document(
        self,
        file_path: str,
        organization_id: str,
        parse_profile: str | None = None,
        *,
        user_id: int | None = None,
        chunk_config: Any = None,
    ) -> dict[str, Any]:
        """
        解析文档

        Args:
            file_path: 文件路径 (可以是本地路径，也可以是 MinIO 对象名称或 URL)
            organization_id: 组织ID
            parse_profile: 可选档位（auto/ocr/table_accurate），默认 auto=旧行为
            user_id: 可选上传者；仅用于把文档背景摘要的 LLM usage 归因到
                ``source=document_summary``（不传时行为与旧版逐字一致）
            chunk_config: 可选 per-KB 切块配置（ChunkConfig / mapping / KB 行）。
                None = 历史默认（lexical_hash/1200/0/2400，行为不变）。

        Returns:
            解析结果，包含内容 and 元数据
        """
        profile = normalize_parse_profile(parse_profile)
        active_config = resolve_chunk_config(chunk_config) if chunk_config is not None else None
        config_token = _CURRENT_CHUNK_CONFIG.set(active_config)
        import tempfile

        from app.core.minio_client import minio_client

        temp_file_path = None
        try:
            # 1. 判断并获取文件本地路径
            if (
                file_path.startswith("http://")
                or file_path.startswith("https://")
                or "/" in file_path
            ):
                # 可能是 URL 或 MinIO 路径，需要先下载到本地临时文件
                logger.info(f"正在从存储下载文件以供解析: {file_path}")

                # 统一提取对象名（兼容对象名与历史 URL 两种存储格式）
                from app.core.minio_client import normalize_object_name

                object_name = normalize_object_name(file_path)

                # 创建临时文件
                ext = Path(file_path).suffix.lower() or ".tmp"
                fd, temp_file_path = tempfile.mkstemp(suffix=ext)
                os.close(fd)

                # 下载文件
                try:
                    await asyncio.to_thread(
                        minio_client.fget_object,
                        settings.MINIO_BUCKET_NAME,
                        object_name,
                        temp_file_path,
                    )
                    current_file_path = temp_file_path
                except Exception as e:
                    logger.error(f"从 MinIO 下载文件失败: {str(e)}")
                    # 兜底：如果 fget_object 失败，尝试直接作为本地路径（虽然大概率也会失败）
                    current_file_path = file_path
            else:
                current_file_path = file_path

            path = Path(current_file_path)
            if not path.exists():
                raise FileNotFoundError(f"文件不存在: {current_file_path}")

            # 获取文件扩展名
            extension = path.suffix.lower()

            # 检查是否支持该格式
            if extension not in self.supported_extensions:
                raise ValueError(f"不支持的文件格式: {extension}")

            # 调用对应的解析方法；只有 PDF 有档位差异（其它格式本来就是
            # 固定策略，OCR 位图永远走 OCR），避免给所有 handler 加无用形参。
            parse_method = self.supported_extensions[extension]
            with self._parse_usage_context(organization_id, user_id):
                if extension == ".pdf":
                    if _pdf_isolation_enabled():
                        result = await parse_pdf_isolated(
                            current_file_path,
                            profile,
                            attribution=self._parse_attribution(organization_id, user_id),
                            chunk_config=active_config,
                        )
                    elif profile != "auto":
                        result = await self._parse_pdf(current_file_path, profile)
                    else:
                        result = await parse_method(current_file_path)
                else:
                    result = await parse_method(current_file_path)

            # 添加通用元数据
            result["file_name"] = path.name
            result["file_size"] = path.stat().st_size
            result["file_extension"] = extension
            result["organization_id"] = organization_id
            self._stamp_parse_profile(result, profile)
            self._ensure_doc_ir(result)

            logger.info(f"文档解析成功: {file_path}")
            return result

        except Exception as e:
            logger.error(f"文档解析失败: {file_path}, 错误: {str(e)}")
            raise
        finally:
            _CURRENT_CHUNK_CONFIG.reset(config_token)
            # 清理临时文件
            if temp_file_path and os.path.exists(temp_file_path):
                with contextlib.suppress(OSError):
                    os.remove(temp_file_path)

    @staticmethod
    def _parse_attribution(organization_id: Any, user_id: int | None) -> LLMUsageAttribution | None:
        """构造解析期 LLM（文档背景摘要）归因；无真实用户时返回 None。

        显式对象除了给进程内上下文使用，还要序列化传入 PDF 隔离子进程：
        spawn 子进程不继承 contextvars，只在父进程设置归因会让摘要用量丢失。
        """
        if user_id is None:
            return None
        try:
            org_id = int(organization_id)
            uid = int(user_id)
        except (TypeError, ValueError):
            return None
        request_id = None
        try:
            from app.core.request_id import get_request_id

            request_id = get_request_id()
        except Exception:  # noqa: BLE001 — 无请求上下文
            request_id = None
        return LLMUsageAttribution(
            organization_id=org_id,
            user_id=uid,
            source="document_summary",
            feature="document_summary",
            request_id=request_id,
        )

    @staticmethod
    def _parse_usage_context(organization_id: Any, user_id: int | None):
        """解析期 LLM 用量归因上下文（进程内路径；无语义时为空上下文）。"""
        attribution = DocumentParser._parse_attribution(organization_id, user_id)
        if attribution is None:
            return contextlib.nullcontext()
        return llm_usage_attribution(attribution)

    @staticmethod
    def _stamp_parse_profile(result: dict[str, Any], profile: ParseProfile) -> None:
        """把本次实际解析档位写入结果、metadata 与每个 chunk 的 meta_data。

        DocumentChunk.meta_data 是现有 JSON 列（worker / process_document 都从
        chunk["metadata"] 写入），复用它即可落库留痕，无需 migration；不污染
        original_text（证据原文）也不改检索文本。
        """
        result["parse_profile_used"] = profile
        metadata = result.setdefault("metadata", {})
        metadata["parse_profile"] = profile
        for chunk in result.get("chunks", []):
            chunk_meta = chunk.get("metadata")
            if isinstance(chunk_meta, dict):
                chunk_meta["parse_profile"] = profile

    @staticmethod
    def _ensure_doc_ir(result: dict[str, Any]) -> None:
        """Guarantee outline_json and chunk DocIR fields on every parse result without mutating text."""
        from app.ingestion.outline import build_outline_tree, section_path_at_offset

        metadata = result.setdefault("metadata", {})
        outline_json = result.get("outline_json")
        if outline_json is None:
            existing_meta_outline = metadata.get("outline_json")
            if isinstance(existing_meta_outline, dict):
                outline_json = existing_meta_outline
            else:
                outline_json = build_outline_tree(result.get("content") or "")
        result["outline_json"] = outline_json
        if isinstance(metadata, dict):
            metadata["outline_json"] = outline_json
        for chunk in result.get("chunks", []):
            if not isinstance(chunk, dict):
                continue
            if chunk.get("section_path") is None:
                chunk["section_path"] = section_path_at_offset(outline_json, chunk.get("start_pos"))
            chunk.setdefault("anchor_bboxes", [])

    async def parse_local_file(
        self,
        file_path: str,
        organization_id: str,
        parse_profile: str | None = None,
        *,
        user_id: int | None = None,
        chunk_config: Any = None,
    ) -> dict[str, Any]:
        """解析本地文件，不经过 MinIO 下载逻辑（用于聊天即时解析）。

        W0-6：organization_id 必填，且必须是正整数组织 ID。旧默认值 ``"0"``
        会把漏传组织的解析结果标成 0 号组织（fail-open 哨兵），已删除。
        ``user_id`` 仅用于文档摘要 usage 归因（可选）。
        """
        profile = normalize_parse_profile(parse_profile)
        active_config = resolve_chunk_config(chunk_config) if chunk_config is not None else None
        config_token = _CURRENT_CHUNK_CONFIG.set(active_config)
        org_raw = "" if organization_id is None else str(organization_id).strip()
        try:
            org_id = int(org_raw)
        except (TypeError, ValueError):
            _CURRENT_CHUNK_CONFIG.reset(config_token)
            raise ValueError(
                f"parse_local_file 的 organization_id 非法: {organization_id!r}，拒绝解析"
            ) from None
        if org_id <= 0:
            _CURRENT_CHUNK_CONFIG.reset(config_token)
            raise ValueError(
                f"parse_local_file 的 organization_id={organization_id!r} 非法："
                "必须是正整数组织 ID（0/-1 是历史 fail-open 哨兵，已禁用）"
            )

        try:
            path = Path(file_path)
            if not path.exists():
                raise FileNotFoundError(f"文件不存在: {file_path}")

            extension = path.suffix.lower()
            if extension not in self.supported_extensions:
                raise ValueError(f"不支持的文件格式: {extension}")

            parse_method = self.supported_extensions[extension]
            with self._parse_usage_context(org_id, user_id):
                if extension == ".pdf":
                    if _pdf_isolation_enabled():
                        result = await parse_pdf_isolated(
                            str(path),
                            profile,
                            attribution=self._parse_attribution(org_id, user_id),
                            chunk_config=active_config,
                        )
                    elif profile != "auto":
                        result = await self._parse_pdf(str(path), profile)
                    else:
                        result = await parse_method(str(path))
                else:
                    result = await parse_method(str(path))
            result["file_name"] = path.name
            result["file_size"] = path.stat().st_size
            result["file_extension"] = extension
            result["organization_id"] = str(org_id)
            self._stamp_parse_profile(result, profile)
            self._ensure_doc_ir(result)

            return result
        finally:
            _CURRENT_CHUNK_CONFIG.reset(config_token)

    # 扫描件 PDF 兜底：pypdfium2 渲染当前页 → RapidOCR 识别。
    _PDF_OCR_DPI = 200
    _PDF_OCR_MAX_PAGES = 30
    """最多 OCR 的页数：扫描合同/制度通常 ≤ 30 页；超出部分跳过并在 metadata 留痕，
    避免整本影印件把单篇解析拖到分钟级。"""
    # F2：渲染前的像素预算。14400pt 页面在 200 DPI 下会分配 40000×40000
    # 像素（BGRA 约 6.4GB）；必须在 page.render 之前按预算降低 scale。
    _PDF_OCR_MAX_RENDER_PIXELS = 40_000_000
    _PDF_OCR_RENDER_LONG_SIDE_CAP = _OCR_MAX_IMAGE_SIDE * 2
    _PDF_OCR_MIN_RENDER_SCALE = 0.05

    def _pdf_ocr_render_scale(self, width_pt: float, height_pt: float) -> float:
        """按像素预算计算 OCR 渲染 scale（F2，必须在分配 bitmap 之前调用）。

        规则：先按 200 DPI；若长边超过 OCR 目标尺寸的 2 倍则降 scale；再按
        40MP 总像素预算收紧。低于最小可用 scale 时抛资源上限错误（调用方映射
        413），绝不先分配再降采样。
        """
        try:
            width = float(width_pt)
            height = float(height_pt)
        except (TypeError, ValueError):
            width = height = 0.0
        if width <= 0 or height <= 0:
            raise _limit_error(
                "PDF 页面尺寸无效，无法 OCR 渲染",
                limit_type="pdf_ocr_render_pixels",
                limit=self._PDF_OCR_MAX_RENDER_PIXELS,
            )

        scale = self._PDF_OCR_DPI / 72.0
        long_side_pt = max(width, height)
        long_cap = max(1.0, float(self._PDF_OCR_RENDER_LONG_SIDE_CAP))
        if long_side_pt * scale > long_cap:
            scale = long_cap / long_side_pt

        pixels = (width * scale) * (height * scale)
        max_pixels = max(1, int(self._PDF_OCR_MAX_RENDER_PIXELS))
        if pixels > max_pixels:
            scale *= math.sqrt(max_pixels / pixels)

        if scale < self._PDF_OCR_MIN_RENDER_SCALE:
            raise _limit_error(
                "PDF 页面 OCR 渲染需要超过像素上限，已拒绝（请拆分页面后重试）",
                limit_type="pdf_ocr_render_pixels",
                limit=max_pixels,
            )
        return scale

    async def _ocr_pdf_page(self, file_path: str, page_num: int) -> str:
        """渲染 PDF 指定页并 OCR，返回识别文本；失败或超限返回空串（不抛异常）。

        刻意不抛：单页 OCR 失败不应让整篇 PDF 解析崩掉 —— 其它页仍可能拿到文字。
        资源上限除外（F2）：超像素预算必须 fail-closed，不能静默跳过。
        """
        if page_num > self._PDF_OCR_MAX_PAGES:
            logger.info(f"📄 页面 {page_num} 超出 OCR 页数上限，跳过")
            return ""
        try:
            import pypdfium2 as pdfium

            engine = _get_ocr_engine()

            def _render_and_ocr() -> str:
                pdf = pdfium.PdfDocument(file_path)
                try:
                    page = pdf[page_num - 1]
                    # F2：渲染前按像素预算计算 scale（page.render 会立即分配）。
                    width_pt, height_pt = page.get_size()
                    scale = self._pdf_ocr_render_scale(width_pt, height_pt)
                    bitmap = page.render(scale=scale)
                    pil_img = bitmap.to_pil()
                finally:
                    with contextlib.suppress(Exception):
                        pdf.close()

                # 与图片上传同一降采样上限，避免超大页面把内存吃满
                long_side = max(pil_img.size)
                if long_side > _OCR_MAX_IMAGE_SIDE:
                    ratio = _OCR_MAX_IMAGE_SIDE / long_side
                    pil_img = pil_img.resize(
                        (max(1, int(pil_img.width * ratio)), max(1, int(pil_img.height * ratio)))
                    )
                ocr_result, _elapse = engine(pil_img)
                return "\n".join(self._order_ocr_lines(ocr_result)) if ocr_result else ""

            return await asyncio.to_thread(_render_and_ocr)
        except DocumentResourceLimitError:
            # F2：像素预算超限是确定性拒绝（映射 413），不得降级成“本页无文字”。
            raise
        except Exception as e:
            logger.warning(f"页面 {page_num} OCR 失败: {e}")
            return ""

    @staticmethod
    def _collect_pdf_pages(file_path: str, profile: ParseProfile) -> list[dict[str, Any]]:
        """同步提取每页文本与表格（由调用方放进线程池，不阻塞事件循环）。

        页数、页面尺寸与累计字符在提取过程中 fail-closed；表格在同步侧就转成
        Markdown，异步侧只负责可选的逐页 OCR（它本身也走线程池）。
        """
        # 批次七十五 H-05：在 pdfplumber/pdfminer 解析前先做有界流解压预检；
        # 同时建立单文档解码预算，实际解码侧（pdfminer 补丁）也共享该预算。
        # 预扫描可能被语法变体绕过，实际解码侧是权威防线。
        _preflight_pdf_streams(file_path)
        # 文本层优先使用 PDFium（pypdfium2）：pdfminer/pdfplumber 对旋转图形文字
        # （论文插图、旋转标注）会按错误方向拆成倒序 token 行，且部分字体下丢
        # 词间空格。PDFium 返回正常阅读顺序与空格；缺失/失败时回退 pdfplumber
        # （并过滤非 upright 的旋转字符，避免把旋转图注当正文）。
        # 文档在预检与页数校验之后、解码预算作用域内才打开，避免跳过资源上限。
        pdfium_doc = None

        def _page_text(page, page_index: int) -> str:
            pdfium_text = _pdfium_page_text(pdfium_doc, page_index)
            if pdfium_text.strip():
                return pdfium_text
            extracted_text = page.extract_text()
            page_text: str = str(extracted_text) if extracted_text else ""
            chars = getattr(page, "chars", None)
            filter_fn = getattr(page, "filter", None)
            if page_text and chars and callable(filter_fn):
                try:
                    upright_count = sum(1 for c in chars if c.get("upright", True))
                    if upright_count < len(chars):
                        filtered = page.filter(
                            lambda obj: obj.get("object_type") != "char" or obj.get("upright", True)
                        )
                        filtered_text = filtered.extract_text() or ""
                        if str(filtered_text).strip():
                            page_text = str(filtered_text)
                        elif upright_count == 0:
                            # 整页都是旋转字符：宁可为空触发 OCR，也不输出倒序正文。
                            page_text = ""
                except Exception:  # noqa: BLE001
                    pass
            return page_text

        try:
            with _pdf_decode_budget():
                with pdfplumber.open(file_path) as pdf:
                    page_count = len(pdf.pages)
                    if page_count > _PDF_MAX_PAGES:
                        raise _limit_error(
                            f"PDF 页数超过上限（{page_count} > {_PDF_MAX_PAGES}）",
                            limit_type="pdf_max_pages",
                            limit=_PDF_MAX_PAGES,
                        )
                    pdfium_doc = _open_pdfium_document(file_path)
                    pages: list[dict[str, Any]] = []
                    total_chars = 0
                    for page_index, page in enumerate(pdf.pages):
                        width = float(getattr(page, "width", 0) or 0)
                        height = float(getattr(page, "height", 0) or 0)
                        if (
                            width > _PDF_MAX_PAGE_DIMENSION_POINTS
                            or height > _PDF_MAX_PAGE_DIMENSION_POINTS
                        ):
                            raise _limit_error(
                                "PDF 页面尺寸超过上限"
                                f"（{width:.0f}x{height:.0f} > {_PDF_MAX_PAGE_DIMENSION_POINTS:.0f}pt）",
                                limit_type="pdf_max_page_dimension",
                                limit=_PDF_MAX_PAGE_DIMENSION_POINTS,
                            )

                        page_text = _page_text(page, page_index)

                        # 旋转图形页（论文插图/热力图）在 pdfplumber 的表格识别里会被
                        # 拆成倒序 token 单元格（如 "ehT | waL"）。当页面大量字符为
                        # 非 upright 旋转文字（>=20%）时，跳过该页表格抽取，避免把
                        # 图形网格当表格写进文档正文；正文仍由 PDFium 正常读取。
                        skip_tables = False
                        chars = getattr(page, "chars", None)
                        if chars:
                            upright_n = sum(1 for c in chars if c.get("upright", True))
                            rotated_n = len(chars) - upright_n
                            if rotated_n >= max(20, int(len(chars) * 0.2)):
                                skip_tables = True
                        if skip_tables:
                            tables = []
                        elif profile == "table_accurate":
                            tables = page.extract_tables(table_settings=_TABLE_ACCURATE_SETTINGS)
                        else:
                            tables = page.extract_tables()
                        table_mds: list[str] = []
                        for table in tables:
                            if table:
                                df = pd.DataFrame(table)
                                df = df.dropna(how="all").fillna("")
                                if not df.empty:
                                    markdown_str = df.to_markdown(index=False)
                                    if markdown_str is not None:
                                        table_mds.append("\n" + str(markdown_str) + "\n")

                        total_chars += len(page_text) + sum(len(t_md) for t_md in table_mds)
                        if total_chars > _MAX_EXTRACTED_CHARS:
                            raise _limit_error(
                                f"PDF 提取文本超过上限（>{_MAX_EXTRACTED_CHARS} 字符）",
                                limit_type="max_extracted_chars",
                                limit=_MAX_EXTRACTED_CHARS,
                            )
                        line_bboxes: list[dict[str, Any]] = []
                        if not skip_tables and width > 0 and height > 0:
                            from app.ingestion.pdf_bbox import extract_pdf_page_line_bboxes

                            line_bboxes = extract_pdf_page_line_bboxes(
                                page,
                                page_number=page_index + 1,
                                width=width,
                                height=height,
                            )
                        pages.append(
                            {
                                "text": page_text,
                                "table_mds": table_mds,
                                "line_bboxes": line_bboxes,
                            }
                        )
                    return pages
        finally:
            if pdfium_doc is not None:
                with contextlib.suppress(Exception):
                    pdfium_doc.close()

    async def _parse_pdf(self, file_path: str, profile: ParseProfile = "auto") -> dict[str, Any]:
        """
        高级 PDF 解析 - 支持文本提取、表格识别与 OCR 兜底

        profile=ocr：每一页都强制 OCR（仍受 30 页上限保护），覆盖"有少量文字
        但正文在图片里"的扫描合同；auto 只在页面文本 < 50 字时 OCR。
        profile=table_accurate：表格用 pdfplumber 线框策略 + 容差参数，保留
        行列结构；auto 保持默认 extract_tables() 参数。
        """
        try:
            text_content = ""
            metadata: dict[str, Any] = {
                "pages": [],
                "tables_count": 0,
                "ocr_used": False,
                "table_parse_mode": "accurate" if profile == "table_accurate" else "default",
            }
            # #197：拼接 text_content 时记录每页的字符区间，供切分器把
            # chunk 的起始位置映射成页码（页信息不再只停在文档级 metadata）。
            page_ranges: list[tuple[int, int, int]] = []
            page_line_bboxes: dict[int, list[dict[str, Any]]] = {}

            # H-04：pdfplumber 的逐页 extract_text/extract_tables 是同步 CPU/IO
            # 工作。放进线程池后，超大/畸形 PDF 只占一个 worker 线程，不会阻塞
            # 共享事件循环（worker 心跳与全体租户 API 不受影响）。
            try:
                page_payloads = await asyncio.to_thread(self._collect_pdf_pages, file_path, profile)
            except DocumentResourceLimitError:
                raise
            except Exception as exc:  # noqa: BLE001 — 解包 pdfminer 包装后原样上抛
                limit = _pdf_unwrap_resource_limit(exc)
                if limit is not None:
                    raise limit from None
                raise

            for page_num, payload in enumerate(page_payloads, 1):
                page_text: str = payload["text"]
                table_mds: list[str] = payload["table_mds"]
                line_bboxes = payload.get("line_bboxes") or []
                if line_bboxes:
                    page_line_bboxes[page_num] = line_bboxes

                # 如果文本太少，尝试 OCR (扫描件识别)
                #    渲染用 pypdfium2（纯 wheel，无 poppler 依赖），识别用
                #    项目既有的 RapidOCR —— 与图片上传/DOCX 内嵌图同一条链路。
                #    ocr 档位对每一页强制 OCR（有上限保护），auto 仍按 <50 字兜底
                if profile == "ocr" or len(page_text.strip()) < 50:
                    ocr_text = await self._ocr_pdf_page(file_path, page_num)
                    if ocr_text.strip():
                        if profile == "ocr":
                            # 强制档：OCR 文本优先，但保留文本层补充（去重拼接）
                            page_text = (
                                ocr_text if not page_text.strip() else page_text + "\n" + ocr_text
                            )
                        else:
                            page_text = ocr_text
                        metadata["ocr_used"] = True
                        logger.info(f"✅ 页面 {page_num} OCR 识别成功，长度: {len(page_text)}")

                # 合并文本和表格
                combined_text: str = page_text
                for t_md in table_mds:
                    combined_text += t_md

                # #197：记录本页在 text_content 中的字符区间（含页尾分隔符）
                page_start = len(text_content)
                text_content += combined_text + "\n\n"
                if len(text_content) > _MAX_EXTRACTED_CHARS:
                    raise _limit_error(
                        f"PDF 提取文本超过上限（>{_MAX_EXTRACTED_CHARS} 字符）",
                        limit_type="max_extracted_chars",
                        limit=_MAX_EXTRACTED_CHARS,
                    )
                page_ranges.append((page_num, page_start, len(text_content)))
                metadata["tables_count"] += len(table_mds)

                metadata["pages"].append(
                    {
                        "page_number": page_num,
                        "text_length": len(page_text),
                        "tables_found": len(table_mds),
                    }
                )

            # issue #301 批 D（#28）：全页无有效文本（扫描件 + OCR 依赖缺失是生产
            # 常见组合）必须显式失败，对齐 _parse_docx 的先例——修前这里返回
            # content="" + 一个空 chunk，空内容会一路向量化并被写成 INDEXED
            # （列表"已完成"、内容为空、永远搜不到，parse_error=None）。
            if not text_content.strip():
                raise Exception(
                    "未提取到有效文本内容：可能是扫描件（OCR 依赖 pytesseract/pdf2image 不可用），或文件本身为空"
                )

            from app.ingestion.outline import build_outline_tree

            outline_json = build_outline_tree(text_content, page_ranges=page_ranges)
            metadata["outline_json"] = outline_json

            return {
                "content": text_content.strip(),
                "content_length": len(text_content),
                "metadata": metadata,
                "outline_json": outline_json,
                "chunks": await self._create_contextual_chunks(
                    text_content,
                    page_ranges=page_ranges,
                    page_line_bboxes=page_line_bboxes,
                    outline_json=outline_json,
                ),
            }
        except DocumentResourceLimitError:
            # 资源上限是确定性拒绝，必须是清晰的 4xx/失败原因，不得被包装成
            # 普通解析失败（否则调用方无法区分“文件太大”与“文件损坏”）。
            raise
        except Exception as e:
            # pdfminer/pdfplumber 可能把资源上限包装成自己的异常类型：
            # 沿异常链找回后必须原样上抛（否则 413 变 500）。
            limit = _pdf_unwrap_resource_limit(e)
            if limit is not None:
                raise limit from None
            logger.error(f"PDF 解析失败: {str(e)}")
            raise Exception(f"PDF 解析失败: {str(e)}")

    async def _parse_docx(self, file_path: str) -> dict[str, Any]:
        """解析Word文档（OOXML 预检 + 库解析移出事件循环）。

        H-04：交给 python-docx 之前先按中央目录检查条目数/解压大小/压缩比；
        python-docx 的包加载与段落/表格遍历是同步 CPU 工作，放入线程池执行，
        避免恶意文件阻塞共享事件循环。
        """
        # 资源上限 fail-closed：DocumentResourceLimitError 直接上抛，不进入
        # 下面的 fallback 链（fallback 也读同一 zip，绕过预检毫无意义）。
        is_zip = await asyncio.to_thread(zipfile.is_zipfile, file_path)
        if is_zip:
            await asyncio.to_thread(_preflight_ooxml_zip, file_path)

        metadata: dict[str, Any] = {"paragraphs": [], "tables": []}
        text_content = ""

        def _extract_docx_document() -> tuple[str, dict[str, Any]]:
            text = ""
            meta: dict[str, Any] = {"paragraphs": [], "tables": []}
            doc = DocxDocument(file_path)

            # H-07：累计字符在循环内检查，避免“先构造完整超大字符串再判限”。
            def _consume_docx_chars(count: int) -> None:
                nonlocal text_length
                text_length += max(0, int(count))
                if text_length > _MAX_EXTRACTED_CHARS:
                    raise _limit_error(
                        f"DOCX 提取文本超过上限（>{_MAX_EXTRACTED_CHARS} 字符）",
                        limit_type="max_extracted_chars",
                        limit=_MAX_EXTRACTED_CHARS,
                    )

            text_length = 0

            # 提取段落文本
            for para_num, paragraph in enumerate(doc.paragraphs, 1):
                if paragraph.text.strip():
                    _consume_docx_chars(len(paragraph.text))
                    text += paragraph.text + "\n\n"

                    # 记录段落信息
                    para_info = {
                        "paragraph_number": para_num,
                        "text_length": len(paragraph.text),
                        "style": paragraph.style.name if paragraph.style else "Normal",
                    }
                    meta["paragraphs"].append(para_info)

            # 提取表格内容
            for table_num, table in enumerate(doc.tables, 1):
                table_text = ""
                for row in table.rows:
                    row_text = []
                    for cell in row.cells:
                        cell_text = cell.text.strip()
                        _consume_docx_chars(len(cell_text) + 3)
                        row_text.append(cell_text)
                    table_text += " | ".join(row_text) + "\n"

                if table_text.strip():
                    text += f"\n【表格 {table_num}】\n{table_text}\n"

                    # 记录表格信息
                    table_info = {
                        "table_number": table_num,
                        "rows": len(table.rows),
                        "columns": len(table.columns) if table.rows else 0,
                        "text_length": len(table_text),
                    }
                    meta["tables"].append(table_info)

            # 提取文档属性
            if doc.core_properties:
                meta.update(
                    {
                        "title": doc.core_properties.title or "",
                        "author": doc.core_properties.author or "",
                        "subject": doc.core_properties.subject or "",
                        "created": str(doc.core_properties.created)
                        if doc.core_properties.created
                        else "",
                        "modified": str(doc.core_properties.modified)
                        if doc.core_properties.modified
                        else "",
                    }
                )
            return text, meta

        try:
            text_content, metadata = await asyncio.to_thread(_extract_docx_document)
        except DocumentResourceLimitError:
            raise
        except Exception as e:
            logger.warning(f"python-docx 解析失败，尝试回退方案: {str(e)}")

        if len(text_content.strip()) < 20:
            try:
                fallback = await asyncio.to_thread(docx2txt.process, file_path) or ""
                if len(fallback) > _MAX_EXTRACTED_CHARS:
                    raise _limit_error(
                        f"DOCX 提取文本超过上限（>{_MAX_EXTRACTED_CHARS} 字符）",
                        limit_type="max_extracted_chars",
                        limit=_MAX_EXTRACTED_CHARS,
                    )
                if fallback.strip():
                    text_content = fallback.strip()
                    metadata["fallback_parser"] = "docx2txt"
            except DocumentResourceLimitError:
                raise
            except Exception as e:
                logger.warning(f"docx2txt 解析失败: {str(e)}")

        if len(text_content.strip()) < 20:
            xml_text = await asyncio.to_thread(self._extract_docx_text_from_xml, file_path)
            if len(xml_text) > _MAX_EXTRACTED_CHARS:
                raise _limit_error(
                    f"DOCX 提取文本超过上限（>{_MAX_EXTRACTED_CHARS} 字符）",
                    limit_type="max_extracted_chars",
                    limit=_MAX_EXTRACTED_CHARS,
                )
            if xml_text.strip():
                text_content = xml_text.strip()
                metadata["fallback_parser"] = "zip_xml"

        # 扫描件兜底：正文无文字、但文档里嵌了图片 → 对这些图片做 OCR。
        # 实测（2026-11-14，真实语料）「面试的一些问题.docx」就是纯图片文档，
        # 三个文本解析器全部拿不到字，旧实现直接 FAILED 且提示不可执行。
        if not text_content.strip():
            ocr_text, ocr_meta = await self._ocr_docx_embedded_images(file_path)
            if ocr_text.strip():
                text_content = ocr_text.strip()
                metadata.update(ocr_meta)
                metadata["fallback_parser"] = "ocr_docx_images"

        if not text_content.strip():
            media = await asyncio.to_thread(self._docx_media_count, file_path)
            if media:
                raise Exception(
                    f"DOCX解析失败：未提取到有效文本内容（文档内嵌 {media} 张图片，"
                    "OCR 未识别出文字）。可上传文本版，或提供更清晰的扫描件"
                )
            raise Exception(
                "DOCX解析失败：未提取到有效文本内容（文档本身没有文字内容，既非扫描件也无正文）"
            )

        _enforce_extracted_chars(text_content, parser="DOCX")
        return {
            "content": text_content.strip(),
            "content_length": len(text_content),
            "metadata": metadata,
            "chunks": await self._create_contextual_chunks(text_content),
        }

    def _extract_docx_text_from_xml(self, file_path: str) -> str:
        try:
            if not zipfile.is_zipfile(file_path):
                return ""
            with zipfile.ZipFile(file_path, "r") as zf:
                if "word/document.xml" not in zf.namelist():
                    return ""
                # H-04：绝不裸 zf.read —— 分块读取 + 实际字节上限，中央目录
                # 声明大小不可信。
                xml_bytes = _read_zip_member_bounded(
                    zf,
                    "word/document.xml",
                    max_bytes=_OOXML_MAX_DOCUMENT_XML_BYTES,
                )
            # 解析的是用户上传文件的内嵌 XML：defusedxml 会拒绝实体定义与外部引用，
            # 防住实体膨胀/XXE（对应 bandit B314）。
            root = _safe_xml_fromstring(xml_bytes)
            namespace = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
            texts = [node.text for node in root.findall(".//w:t", namespace) if node.text]
            return "\n".join([t.strip() for t in texts if t and t.strip()])
        except DocumentResourceLimitError:
            # 资源上限不得被 fallback 吞成“没有文本”而让其它路径继续解压。
            raise
        except Exception as e:
            logger.warning(f"zip_xml 解析失败: {str(e)}")
            return ""

    async def _parse_excel(self, file_path: str) -> dict[str, Any]:
        """解析Excel文件（OOXML 预检 + 行数/字符上限 + 库解析移出事件循环）。"""
        # xlsx 也是 OOXML zip：openpyxl 打开前先做包级预检（防止 zip bomb）。
        is_zip = await asyncio.to_thread(zipfile.is_zipfile, file_path)
        if is_zip:
            await asyncio.to_thread(_preflight_ooxml_zip, file_path)

        def _extract_workbook() -> tuple[str, dict[str, Any]]:
            text = ""
            meta: dict[str, Any] = {"sheets": []}
            workbook = load_workbook(file_path, read_only=True)
            try:
                total_rows = 0
                for sheet_name in workbook.sheetnames:
                    worksheet = workbook[sheet_name]
                    sheet_text = f"【工作表: {sheet_name}】\n\n"

                    # 提取表格数据
                    for _row_num, row in enumerate(worksheet.iter_rows(values_only=True), 1):
                        total_rows += 1
                        if total_rows > _XLSX_MAX_ROWS:
                            raise _limit_error(
                                f"XLSX 行数超过上限（>{_XLSX_MAX_ROWS}）",
                                limit_type="xlsx_max_rows",
                                limit=_XLSX_MAX_ROWS,
                            )
                        # H-07：预检已按 XML 行段拒绝；这里对库实际产出的行再兜一层。
                        if len(row) > _XLSX_MAX_CELLS_PER_ROW:
                            raise _limit_error(
                                f"XLSX 单行单元格数超过上限（>{_XLSX_MAX_CELLS_PER_ROW}）",
                                limit_type="xlsx_max_cells_per_row",
                                limit=_XLSX_MAX_CELLS_PER_ROW,
                            )
                        row_data = []
                        for cell_value in row:
                            if cell_value is not None:
                                row_data.append(str(cell_value))

                        if row_data:
                            sheet_text += " | ".join(row_data) + "\n"
                        if len(text) + len(sheet_text) > _MAX_EXTRACTED_CHARS:
                            raise _limit_error(
                                f"XLSX 提取文本超过上限（>{_MAX_EXTRACTED_CHARS} 字符）",
                                limit_type="max_extracted_chars",
                                limit=_MAX_EXTRACTED_CHARS,
                            )

                    if sheet_text.strip():
                        text += sheet_text + "\n"

                        # 记录工作表信息
                        sheet_info = {
                            "sheet_name": sheet_name,
                            "max_row": worksheet.max_row,
                            "max_column": worksheet.max_column,
                            "text_length": len(sheet_text),
                        }
                        meta["sheets"].append(sheet_info)
            finally:
                workbook.close()
            return text, meta

        try:
            text_content, metadata = await asyncio.to_thread(_extract_workbook)
            _enforce_extracted_chars(text_content, parser="XLSX")
            return {
                "content": text_content.strip(),
                "content_length": len(text_content),
                "metadata": metadata,
                "chunks": await self._create_contextual_chunks(text_content),
            }

        except DocumentResourceLimitError:
            raise
        except Exception as e:
            raise Exception(f"Excel文件解析失败: {str(e)}")

    # ── PPTX（python-pptx）────────────────────────────────────────────
    @staticmethod
    def _pptx_bump(counter: dict[str, int], name: str) -> None:
        """有界计数：恶意文件里媒体/异常 shape 再多也只记到上限。"""
        counter[name] = min(counter.get(name, 0) + 1, _PPTX_MAX_SKIP_COUNTER)

    def _pptx_consume_text(self, char_budget: list[int], count: int) -> None:
        """H-07：逐 shape 累计字符，超限在任何后续行/页拼接前 fail-closed。"""
        char_budget[0] += max(0, int(count))
        if char_budget[0] > _MAX_EXTRACTED_CHARS:
            raise _limit_error(
                f"PPTX 提取文本超过上限（>{_MAX_EXTRACTED_CHARS} 字符）",
                limit_type="max_extracted_chars",
                limit=_MAX_EXTRACTED_CHARS,
            )

    def _pptx_shape_texts(
        self,
        shape: Any,
        depth: int,
        counters: dict[str, int],
        char_budget: list[int] | None = None,
    ) -> list[str]:
        """递归抽取单个 shape 的文本；图片/媒体/其它无文本 shape 只计数跳过。

        - group shape：深度受限递归（超过上限整棵子树跳过并计数）；
        - 表格（GraphicFrame.has_table）：按行 ``cell | cell`` 拼接单元格文本；
        - 文本框/占位符：``text_frame.text``；
        - 图片、媒体（视频/音频）、图表、连接线等：不产出文本，计入有界计数器。
        """
        from pptx.enum.shapes import MSO_SHAPE_TYPE

        if char_budget is None:
            char_budget = [0]
        shape_type = getattr(shape, "shape_type", None)
        if shape_type == MSO_SHAPE_TYPE.GROUP:
            if depth >= _PPTX_MAX_GROUP_DEPTH:
                self._pptx_bump(counters, "skipped_group_depth")
                return []
            texts: list[str] = []
            for child in shape.shapes:
                texts.extend(self._pptx_shape_texts(child, depth + 1, counters, char_budget))
            return texts

        if getattr(shape, "has_table", False):
            table_lines: list[str] = []
            for row in shape.table.rows:
                cells = [cell.text.strip() for cell in row.cells]
                if any(cells):
                    line = " | ".join(cells)
                    self._pptx_consume_text(char_budget, len(line))
                    table_lines.append(line)
            if table_lines:
                self._pptx_bump(counters, "tables")
                return ["\n".join(table_lines)]
            return []

        # 图片/媒体分类：普通图片与媒体按 shape_type 识别；**已填充图片的占位符**
        # 在 python-pptx 里 shape_type 仍是 PLACEHOLDER（类为 PlaceholderPicture），
        # 只能靠公开的 ``image`` 属性与空占位符区分——否则会被误记到
        # skipped_other_shapes，与 metadata 的“跳过媒体数”语义不符。
        is_picture_placeholder = shape_type == MSO_SHAPE_TYPE.PLACEHOLDER and hasattr(
            shape, "image"
        )
        if is_picture_placeholder or shape_type in (
            MSO_SHAPE_TYPE.PICTURE,
            MSO_SHAPE_TYPE.LINKED_PICTURE,
            MSO_SHAPE_TYPE.MEDIA,
            MSO_SHAPE_TYPE.WEB_VIDEO,
        ):
            self._pptx_bump(counters, "skipped_media")
            return []

        if getattr(shape, "has_text_frame", False):
            text = shape.text_frame.text.strip()
            if text:
                self._pptx_consume_text(char_budget, len(text))
                return [text]
            return []

        # 图表/连接线/组合外框等无文本 shape：留计数，便于识别“只有图形”的页。
        self._pptx_bump(counters, "skipped_other_shapes")
        return []

    async def _parse_pptx(self, file_path: str) -> dict[str, Any]:
        """解析 PowerPoint (.pptx)：逐页抽取文本框与表格文本。

        范围边界：只取幻灯片正文（含 group shape 内的文本与表格单元格）；
        图片/视频/音频（需 OCR/媒体处理）、演讲者备注页、动画均不在本解析器
        内。空正文（只有图片/空白页）返回空 ``content`` 与零个 chunk，不伪造文本；
        这与空 ``.xlsx`` **不同**（后者仍输出工作表标题行）——空内容由下游
        ``doc_processor`` 的 CHUNK_EMPTY 空分块护栏判为处理失败，不会落入 INDEXED。
        损坏/加密/非 OOXML 文件统一包装成有界 ``PPTX解析失败`` 异常，绝不泄漏
        原始异常类型或超长正文。

        H-04：OOXML 预检、python-pptx 的包加载与逐页遍历均在线程池执行；
        slide 数超过服务端上限时显式拒绝。
        """

        def _package_names() -> set[str]:
            # 先做 OOXML 包级预检：python-pptx 对损坏包会抛 PackageNotFoundError，
            # 预先判断能给调用方更可操作的错误；加密的 PPTX 是 OLE 容器（非 zip）。
            if not zipfile.is_zipfile(file_path):
                raise ValueError("不是有效的 PPTX（OOXML zip），可能已损坏、加密或是旧版 .ppt")
            _preflight_ooxml_zip(file_path)
            with zipfile.ZipFile(file_path) as zf:
                return set(zf.namelist())

        def _extract_presentation() -> tuple[str, dict[str, Any]]:
            try:
                from pptx import Presentation
            except ImportError as exc:  # 依赖缺失与文件损坏区分开，便于运维定位
                raise RuntimeError("PPTX 解析依赖 python-pptx 未安装") from exc

            presentation = Presentation(file_path)
            slide_total = len(presentation.slides)
            if slide_total > _PPTX_MAX_SLIDES:
                raise _limit_error(
                    f"PPTX slide 数超过上限（{slide_total} > {_PPTX_MAX_SLIDES}）",
                    limit_type="pptx_max_slides",
                    limit=_PPTX_MAX_SLIDES,
                )

            counters: dict[str, int] = {
                "tables": 0,
                "skipped_media": 0,
                "skipped_group_depth": 0,
                "skipped_other_shapes": 0,
            }
            slide_infos: list[dict[str, Any]] = []
            text_parts: list[str] = []
            slide_count = 0
            text_slide_count = 0
            total_chars = 0
            # H-07：跨 slide 的字符预算；超限在 shape 抽取阶段即拒绝。
            char_budget: list[int] = [0]

            for slide_number, slide in enumerate(presentation.slides, 1):
                slide_count = slide_number
                before = dict(counters)
                slide_texts: list[str] = []
                for shape in slide.shapes:
                    slide_texts.extend(self._pptx_shape_texts(shape, 0, counters, char_budget))
                slide_text = "\n".join(part for part in slide_texts if part.strip())
                if slide_text.strip():
                    part = f"{_PPTX_SLIDE_HEADER.format(number=slide_number)}\n{slide_text}"
                    total_chars += len(part)
                    if total_chars > _MAX_EXTRACTED_CHARS:
                        raise _limit_error(
                            f"PPTX 提取文本超过上限（>{_MAX_EXTRACTED_CHARS} 字符）",
                            limit_type="max_extracted_chars",
                            limit=_MAX_EXTRACTED_CHARS,
                        )
                    text_parts.append(part)
                    text_slide_count += 1
                if len(slide_infos) < _PPTX_MAX_SLIDES_IN_METADATA:
                    slide_infos.append(
                        {
                            "slide_number": slide_number,
                            "text_length": len(slide_text),
                            "tables_found": counters["tables"] - before["tables"],
                            "media_skipped": counters["skipped_media"] - before["skipped_media"],
                        }
                    )

            text_content = "\n\n".join(text_parts)
            metadata: dict[str, Any] = {
                "parser": "python-pptx",
                "slide_count": slide_count,
                "text_slide_count": text_slide_count,
                "tables_count": counters["tables"],
                "skipped_media_count": counters["skipped_media"],
                "skipped_group_depth_count": counters["skipped_group_depth"],
                "skipped_other_shape_count": counters["skipped_other_shapes"],
                "slides": slide_infos,
            }
            if slide_count > _PPTX_MAX_SLIDES_IN_METADATA:
                # 逐页明细有界截断，但页数总量仍如实记录。
                metadata["slides_truncated"] = True
            return text_content, metadata

        try:
            names = await asyncio.to_thread(_package_names)
            if "ppt/presentation.xml" not in names:
                raise ValueError("不是有效的 PPTX（缺少 ppt/presentation.xml）")

            text_content, metadata = await asyncio.to_thread(_extract_presentation)
            _enforce_extracted_chars(text_content, parser="PPTX")

            return {
                "content": text_content.strip(),
                "content_length": len(text_content),
                "metadata": metadata,
                "chunks": await self._create_contextual_chunks(text_content),
            }

        except DocumentResourceLimitError:
            raise
        except Exception as e:
            message = str(e).strip().replace("\n", " ") or type(e).__name__
            message = message[:_PPTX_MAX_ERROR_CHARS]
            logger.error(f"PPTX 解析失败: {message}")
            raise Exception(f"PPTX解析失败: {message}") from e

    async def _parse_txt(self, file_path: str) -> dict[str, Any]:
        """解析文本文件（读取在线程池 + 总字符上限）。"""
        encodings = ["utf-8", "gbk", "gb2312", "utf-16"]

        def _read_text() -> tuple[str | None, str]:
            # 只读到上限 + 1：超大文本文件不会先整文件进内存再判超限。
            for encoding in encodings:
                try:
                    with open(file_path, encoding=encoding) as file:
                        return file.read(_MAX_EXTRACTED_CHARS + 1), encoding
                except UnicodeDecodeError:
                    continue
            return None, "utf-8"

        try:
            text_content, encoding_used = await asyncio.to_thread(_read_text)

            if text_content is None:
                raise Exception("无法识别的文件编码")

            _enforce_extracted_chars(text_content, parser="文本")

            metadata: dict[str, Any] = {
                "encoding": encoding_used,
                "line_count": len(text_content.split("\n")),
                "char_count": len(text_content),
            }

            return {
                "content": text_content.strip(),
                "content_length": len(text_content),
                "metadata": metadata,
                "chunks": await self._create_contextual_chunks(text_content),
            }

        except DocumentResourceLimitError:
            raise
        except Exception as e:
            raise Exception(f"文本文件解析失败: {str(e)}")

    # 扫描件兜底：DOCX 内嵌图片的 OCR。
    # 为什么需要：真实语料里「面试的一些问题.docx」正文为空、全是截图，
    # 三个文本解析器（python-docx / docx2txt / zip-xml）都拿不到字。
    _DOCX_MEDIA_SUFFIXES = (".png", ".jpg", ".jpeg", ".bmp", ".webp")
    _DOCX_OCR_MAX_IMAGES = 20
    """单文档最多 OCR 的图片数：扫描件常见 1–10 张，20 张足以覆盖且能挡住整本影印件。"""

    def _docx_media_names(self, file_path: str) -> list[str]:
        """DOCX 包内 word/media/ 下的图片条目名（按包内顺序）。"""
        try:
            with zipfile.ZipFile(file_path) as zf:
                return [
                    n
                    for n in zf.namelist()
                    if n.startswith("word/media/") and n.lower().endswith(self._DOCX_MEDIA_SUFFIXES)
                ]
        except Exception as e:
            logger.warning(f"读取 DOCX 媒体清单失败: {e}")
            return []

    def _docx_media_count(self, file_path: str) -> int:
        return len(self._docx_media_names(file_path))

    async def _ocr_docx_embedded_images(self, file_path: str) -> tuple[str, dict[str, Any]]:
        """对 DOCX 内嵌图片做 OCR，返回 (拼接文本, metadata)；无字时返回 ("", {})。

        复用与图片上传完全相同的链路（`_load_prepared_image` + RapidOCR +
        `_order_ocr_lines`），因此方向矫正、白底合成、降采样与行序规则保持一致。
        """
        names = (await asyncio.to_thread(self._docx_media_names, file_path))[
            : self._DOCX_OCR_MAX_IMAGES
        ]
        if not names:
            return "", {}

        def _read_blobs() -> list[tuple[str, bytes]]:
            with zipfile.ZipFile(file_path) as zf:
                return [
                    (n, _read_zip_member_bounded(zf, n, max_bytes=_OOXML_MAX_IMAGE_BYTES))
                    for n in names
                ]

        try:
            # F3：媒体清单与解压读取都在线程池；有界但可达数秒的解压不得
            # 阻塞共享事件循环。
            blobs = await asyncio.to_thread(_read_blobs)
        except DocumentResourceLimitError:
            raise
        except Exception as e:
            logger.warning(f"读取 DOCX 内嵌图片失败: {e}")
            return "", {}

        engine = _get_ocr_engine()
        blocks: list[str] = []
        scores: list[float] = []
        total_chars = 0
        tmpdir = tempfile.mkdtemp(prefix="docmind-docx-ocr-")
        try:
            for idx, (name, blob) in enumerate(blobs):
                suffix = Path(name).suffix.lower() or ".png"
                tmp = Path(tmpdir) / f"{idx}{suffix}"
                try:
                    tmp.write_bytes(blob)
                    img, _info = await asyncio.to_thread(self._load_prepared_image, str(tmp))
                    ocr_result, _elapse = await asyncio.to_thread(engine, img)
                except DocumentResourceLimitError:
                    # H-07：内嵌图片超像素/字符预算是确定性 413，不得跳过图片
                    # 降级成“没识别到文字”。
                    raise
                except Exception as e:
                    logger.warning(f"内嵌图片 OCR 失败（{name}）: {e}")
                    continue
                lines = self._order_ocr_lines(ocr_result) if ocr_result else []
                if lines:
                    block = "\n".join(lines)
                    total_chars += len(block) + 1
                    if total_chars > _MAX_EXTRACTED_CHARS:
                        raise _limit_error(
                            f"DOCX OCR 文本超过上限（>{_MAX_EXTRACTED_CHARS} 字符）",
                            limit_type="max_extracted_chars",
                            limit=_MAX_EXTRACTED_CHARS,
                        )
                    blocks.append(block)
                    scores.extend(float(item[2]) for item in ocr_result if str(item[1]).strip())
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

        text = "\n".join(blocks).strip()
        if not text:
            return "", {}
        return text, {
            "ocr_engine": "rapidocr-onnxruntime",
            "ocr_engine_version": _ocr_engine_version(),
            "ocr_images": len(blobs),
            "ocr_images_with_text": len(blocks),
            "ocr_avg_score": round(sum(scores) / len(scores), 4) if scores else None,
        }

    async def _parse_html(self, file_path: str) -> dict[str, Any]:
        """HTML 解析：抽正文，丢弃脚本/样式/导航/页脚等噪音。

        为什么需要：真实语料里有数百个 .html（博客、Confluence 导出、网页存档），
        以前上传直接 400「不支持的文件格式」，这类资料完全进不了知识库。
        优先级：`<article>` > `<main>` > `<body>`，避免把侧边栏/评论一起收进来。
        """

        def _extract() -> tuple[str, str]:
            from bs4 import BeautifulSoup

            # 上限按字符读取：HTML 标签会放大字符数，给正文上限留 4 倍余量，
            # 但绝不把任意大文件整体读入内存。
            with open(file_path, encoding="utf-8", errors="ignore") as fh:
                raw = fh.read(_MAX_EXTRACTED_CHARS * 4)
            soup = BeautifulSoup(raw, "lxml")
            title = soup.title.get_text(strip=True) if soup.title else ""
            for tag in soup(
                ["script", "style", "noscript", "nav", "footer", "header", "aside", "form", "svg"]
            ):
                tag.decompose()
            root = soup.find("article") or soup.find("main") or soup.body or soup
            return title, root.get_text("\n", strip=True)

        try:
            title, text = await asyncio.to_thread(_extract)
        except ImportError as e:
            raise Exception("HTML解析失败：缺少 beautifulsoup4/lxml 依赖") from e
        except Exception as e:
            logger.error(f"HTML 解析失败: {e}")
            raise Exception(f"HTML解析失败: {e}") from e

        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        _enforce_extracted_chars(text, parser="HTML")
        if len(text) < 20:
            raise Exception(
                "HTML解析失败：未提取到有效正文（页面可能是纯脚本渲染的空壳，"
                "或正文全部在 iframe 中）"
            )

        metadata: dict[str, Any] = {
            "title": title,
            "parser": "beautifulsoup4+lxml",
            "content_length": len(text),
        }
        return {
            "content": text,
            "content_length": len(text),
            "metadata": metadata,
            "chunks": await self._create_contextual_chunks(text),
        }

    async def _parse_image(self, file_path: str) -> dict[str, Any]:
        """位图 OCR 解析：PNG/JPG/JPEG/WEBP/BMP（GIF 取首帧）。

        链路：PIL 规整（EXIF 方向矫正 / 透明底合成白底 / 大图降采样）→
        RapidOCR 识别 → 按稳定行序拼接文本。识别不到文字时**显式失败**
        （issue #301 诚实原则）：照片/图形类图片没有任何产出空内容、
        却被当成"解析成功"写 INDEXED 的空间。
        """
        try:
            img, img_info = await asyncio.to_thread(self._load_prepared_image, file_path)
            # 首次调用加载模型（单例）；识别本身是同步 CPU 密集调用，放线程
            # 池执行，避免阻塞事件循环（worker 心跳与解析共享同一循环，#156）。
            engine = _get_ocr_engine()
            ocr_result, _elapse = await asyncio.to_thread(engine, img)

            lines = self._order_ocr_lines(ocr_result) if ocr_result else []
            if not lines:
                raise Exception(
                    "未识别到文字：图片可能不含文字（照片/图形），或文字质量过低"
                    "（OCR 引擎 rapidocr-onnxruntime，纯 CPU 推理）"
                )

            scores = [float(item[2]) for item in ocr_result if str(item[1]).strip()]
            text_content = "\n".join(lines)
            _enforce_extracted_chars(text_content, parser="图片")

            metadata: dict[str, Any] = {
                "ocr_engine": "rapidocr-onnxruntime",
                "ocr_engine_version": _ocr_engine_version(),
                # 防御性：正常路径 lines 非空 ⟹ scores 非空（同一过滤条件）；
                # 但均值计算不该依赖这条隐性顺序（评审加固点）——空列表给 None
                "ocr_avg_score": round(sum(scores) / len(scores), 4) if scores else None,
                "ocr_lines": len(lines),
                "image_size": list(img_info["original_size"]),
                "ocr_image_size": list(img_info["prepared_size"]),
                "ocr_resized": img_info["resized"],
            }
            frames = img_info.get("frames", 1)
            if frames > 1:
                # 多帧动图只识别首帧：留痕，避免"识别不全"被误读为"识别错"
                metadata["ocr_gif_frames_total"] = frames
                logger.warning(f"GIF 动图 {frames} 帧，仅 OCR 首帧（逐帧识别不在当前范围）")

            return {
                "content": text_content,
                "content_length": len(text_content),
                "metadata": metadata,
                "chunks": await self._create_contextual_chunks(text_content),
            }
        except DocumentResourceLimitError:
            # H-07：像素预算/字符上限是确定性拒绝（413），不得被包装成普通
            # “图片解析失败”而丢失 limit_type。
            raise
        except Exception as e:
            logger.error(f"图片 OCR 解析失败: {str(e)}")
            raise Exception(f"图片解析失败: {str(e)}") from e

    def _load_prepared_image(self, file_path: str) -> tuple[Any, dict[str, Any]]:
        """打开图片并做 OCR 前规整；返回（PIL Image, 尺寸/帧数信息）。

        独立成同步方法：调用方用 asyncio.to_thread 跑，解码+缩放的 CPU
        活在文件句柄关闭前全部完成（返回的图像已 load，与文件解耦）。

        H-07：``Image.open`` 只读头，但 ``exif_transpose`` / ``convert`` 会先
        完整解码。必须在任何转换前按 ``width*height`` 拒绝超预算图片。刻意
        不再改写 Pillow 进程级 ``MAX_IMAGE_PIXELS``：显式尺寸检查先于解码，
        Pillow 的 DecompressionBombError 仍作为第二道防线捕获；避免全局阈值
        在并发解析/其它格式之间泄漏。
        """
        from PIL import Image

        max_pixels = max(1, int(_IMAGE_MAX_PIXELS))
        try:
            with Image.open(file_path) as img:
                width, height = img.size
                if width <= 0 or height <= 0 or width * height > max_pixels:
                    raise _limit_error(
                        f"图片像素数超过上限（{width}x{height} > {max_pixels}）",
                        limit_type="image_max_pixels",
                        limit=max_pixels,
                    )
                info: dict[str, Any] = {
                    "original_size": (img.width, img.height),
                    "frames": getattr(img, "n_frames", 1),
                }
                prepared = self._prepare_image(img)
                prepared.load()  # 强制在 with 内物化数据
        except Image.DecompressionBombError as exc:
            raise _limit_error(
                f"图片像素数超过上限（>{max_pixels}）",
                limit_type="image_max_pixels",
                limit=max_pixels,
            ) from exc
        info["prepared_size"] = prepared.size
        info["resized"] = prepared.size != info["original_size"]
        return prepared, info

    def _prepare_image(self, img):
        """OCR 前规整：EXIF 方向矫正 → 透明底合成白底 → 大图降采样。"""
        from PIL import Image, ImageOps

        # 1) EXIF 方向（手机照片常见）：不矫正 = 把画面旋转 90°/镜像后送 OCR
        img = ImageOps.exif_transpose(img)

        # 2) 透明背景合成到白底（PNG 截图常见）：直接 convert("RGB") 会丢
        #    alpha，透明像素可能以黑底落地，深色文字在黑底上等于消失
        if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            background = Image.new("RGB", rgba.size, (255, 255, 255))
            background.paste(rgba, mask=rgba.split()[-1])
            img = background
        elif img.mode != "RGB":
            img = img.convert("RGB")

        # 3) 大图降采样（上限与理由见 _OCR_MAX_IMAGE_SIDE 注释）
        w, h = img.size
        if max(w, h) > _OCR_MAX_IMAGE_SIDE:
            scale = _OCR_MAX_IMAGE_SIDE / max(w, h)
            img = img.resize(
                (max(1, round(w * scale)), max(1, round(h * scale))),
                Image.Resampling.LANCZOS,
            )
        return img

    @staticmethod
    def _order_ocr_lines(ocr_result: list) -> list[str]:
        """把引擎输出按稳定行序重排、拼接为文本行。

        引擎返回 [box(4 点), text, score] 列表，检测顺序不保证阅读顺序。
        这里按 y 中心排序、把同一水平行（y 中心差 ≤ 0.6×行高）的框按 x
        聚拢后拼接：同一输入 → 同一输出，行序不随机。同行的段间用
        _join_ocr_segments 处理（中文直接接、其余补空格）。
        """
        items = []
        for item in ocr_result:
            text = str(item[1]).strip()
            if not text:
                continue
            box = item[0]
            ys = [float(p[1]) for p in box]
            xs = [float(p[0]) for p in box]
            items.append(
                {"text": text, "y": sum(ys) / len(ys), "h": max(ys) - min(ys), "x": min(xs)}
            )
        if not items:
            return []

        items.sort(key=lambda it: (it["y"], it["x"]))
        lines: list[list[dict]] = []
        for it in items:
            if lines:
                ref = lines[-1][0]
                if abs(it["y"] - ref["y"]) <= 0.6 * max(ref["h"], it["h"], 1.0):
                    lines[-1].append(it)
                    continue
            lines.append([it])

        result = []
        for line in lines:
            line.sort(key=lambda it: it["x"])
            merged = line[0]["text"]
            for it in line[1:]:
                merged = _join_ocr_segments(merged, it["text"])
            result.append(merged)
        return result

    async def _generate_summary(self, text: str) -> str:
        """生成文档的简短摘要，用于上下文增强检索。"""
        if not text or len(text) < 1000:
            return ""

        try:
            from app.services.rag_service import rag_service

            if not rag_service.openai_client:
                return ""

            prompt = (
                "请为以下文档内容生成一段非常简短的背景介绍（50-100字）。"
                "这段文字将作为上下文附加到文档的每一个片段中，以帮助检索模型理解其背景。\n\n"
                f"文档内容: {text[:3000]}..."
            )

            model = (
                settings.LOCAL_LLM_MODEL if settings.ENABLE_LOCAL_LLM else settings.DEEPSEEK_MODEL
            )
            resp = await gateway_chat_completion(
                rag_service.openai_client,
                read_timeout=30.0,
                tier="utility",
                model=model,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.3,
                max_tokens=200,
            )
            # M-10：文档背景摘要使用服务端 key 真实消耗 token——usage 有值就
            # 归因到 document_summary（无归因上下文时 helper 自动跳过）。
            await record_response_usage(resp, model=model, source="document_summary")
            return (resp.choices[0].message.content or "").strip()
        except Exception as e:
            logger.warning(f"Summary generation failed: {e}")
            return ""

    async def _create_contextual_chunks(
        self,
        text_content: str,
        page_ranges: list[tuple[int, int, int]] | None = None,
        chunk_config: Any = None,
        *,
        page_line_bboxes: dict[int, list[dict[str, Any]]] | None = None,
        outline_json: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """实现上下文增强分块 (Contextual Retrieval)，融合 per-KB 切块策略。

        #197：旧签名里的 ``metadata`` 形参从未被使用（页信息只停在文档级
        ``metadata["pages"]``，chunk 永远拿不到页码）——已删除；PDF 解析期
        记录的页偏移改由显式 ``page_ranges``（``(页码, 起偏移, 止偏移)``）
        传入，切分器据此为每个 chunk 产出 ``start_pos``/``end_pos`` 并映射
        ``page_number``。其它格式没有页概念 → 传 None（页码保持 None，不伪造）。

        批次八十四：``chunk_config`` 显式传入优先，其次读取解析上下文（由
        ``parse_document`` 注入的 KB 配置），否则使用历史默认配置
        （lexical_hash/1200/0/2400）——默认路径与旧实现逐字一致。
        """
        from app.ingestion.outline import build_outline_tree, section_path_at_offset
        from app.ingestion.pdf_bbox import match_chunk_bboxes

        if chunk_config is not None:
            config = resolve_chunk_config(chunk_config)
        else:
            config = resolve_chunk_config(_CURRENT_CHUNK_CONFIG.get())

        active_outline = (
            outline_json
            if isinstance(outline_json, dict)
            else build_outline_tree(text_content, page_ranges=page_ranges)
        )

        # 1. 生成文档级摘要
        summary = await self._generate_summary(text_content)

        # 2. 执行切块（返回 list[dict]，每个含 text + metadata：
        #    section_title / start_pos / end_pos / page_number）
        from app.rag.chunking import chunk_text_with_config
        from app.services.semantic_chunker import SemanticChunker, semantic_chunker

        semantic_chunks = chunk_text_with_config(text_content, config, page_ranges=page_ranges)
        if semantic_chunks is None:
            # lexical_hash：沿用既有语义切分器（chunk_size 映射为 chunk_max_chars）。
            if config.chunk_size == 1200:
                semantic_chunks = await semantic_chunker.split_text(
                    text_content, page_ranges=page_ranges
                )
            else:
                chunker = SemanticChunker(chunk_max_chars=config.chunk_size)
                semantic_chunks = await chunker.split_text(text_content, page_ranges=page_ranges)
            if config.chunk_overlap > 0:
                from app.rag.chunking import add_overlap_to_semantic_chunks

                semantic_chunks = add_overlap_to_semantic_chunks(
                    text_content,
                    semantic_chunks,
                    config.chunk_size,
                    config.chunk_overlap,
                    page_ranges=page_ranges,
                )

        chunks = []
        for i, ch in enumerate(semantic_chunks):
            chunk_text = ch["text"]
            chunk_meta = ch.get("metadata", {})
            section_title = chunk_meta.get("section_title")
            role = chunk_meta.get("role") or "child"
            parent_chunk_index = chunk_meta.get("parent_chunk_index")
            chunk_type = chunk_meta.get("type") or "contextual_semantic_split"
            start_pos = chunk_meta.get("start_pos")
            page_number = chunk_meta.get("page_number")
            section_path = section_path_at_offset(active_outline, start_pos)
            anchor_bboxes = (
                match_chunk_bboxes(chunk_text, page_line_bboxes, page_number=page_number)
                if page_line_bboxes
                else []
            )

            # 3. 增强文本：[背景摘要] + 原文本
            if summary:
                enhanced_text = f"【文档背景：{summary}】\n\n{chunk_text}"
            else:
                enhanced_text = chunk_text

            chunk_metadata = {
                "type": chunk_type,
                "has_summary": bool(summary),
                "section_title": section_title or chunk_meta.get("section_title"),
                # #197：PDF 页码；非 PDF 为 None
                "page_number": page_number,
                "chunk_strategy": config.strategy,
                "section_path": section_path,
                "anchor_bboxes": anchor_bboxes,
            }
            if role == "parent":
                chunk_metadata["role"] = "parent"
            if parent_chunk_index is not None:
                chunk_metadata["parent_chunk_index"] = parent_chunk_index

            chunk_out: dict[str, Any] = {
                "chunk_index": i,
                "chunk_text": enhanced_text,
                "original_text": chunk_text,
                # 解析器即生产者：original_text 由本函数从解析文本直接产出，
                # 显式标记 provenance，下游（parse-upload 等）才能按统一口径
                # 确认「这是原文」而不是缺标记即 legacy。
                "text_provenance": PARSER_ORIGINAL,
                "chunk_length": len(enhanced_text),
                # #197：块在原文中的字符区间（document_chunks.start_pos/end_pos）
                "start_pos": start_pos,
                "end_pos": chunk_meta.get("end_pos"),
                "section_path": section_path,
                "anchor_bboxes": anchor_bboxes,
                "role": role,
                "metadata": chunk_metadata,
            }
            if parent_chunk_index is not None:
                chunk_out["parent_chunk_index"] = parent_chunk_index
            chunks.append(chunk_out)
        return chunks

    async def process_document(self, document_id: str) -> bool:
        """
        处理文档 - 解析内容并创建分块

        Args:
            document_id: 文档ID

        Returns:
            处理成功返回True，失败返回False
        """
        try:
            async with AsyncSessionLocal() as session:
                # 获取文档信息
                result = await session.execute(
                    select(Document)
                    .where(Document.id == document_id)
                    .options(selectinload(Document.chunks))
                )
                document = result.scalar_one_or_none()

                if not document:
                    logger.error(f"文档不存在: {document_id}")
                    return False

                # 更新文档状态为处理中（忽略 SQLAlchemy Column 类型提示报警）
                document.status = DocumentStatus.PARSING
                await session.commit()

                try:
                    # 解析文档
                    parse_result = await self.parse_document(
                        document.file_path, document.organization_id
                    )

                    # 更新文档信息
                    document.status = DocumentStatus.PARSED  # type: ignore
                    document.content_length = parse_result["content_length"]  # type: ignore
                    document.chunk_count = len(parse_result["chunks"])  # type: ignore
                    document.parsed_at = utcnow()  # type: ignore
                    if parse_result.get("outline_json") is not None:
                        document.outline_json = parse_result["outline_json"]  # type: ignore[attr-defined]

                    # 保存文档分块（与 worker 写 DB 的口径一致：原文列 + 写入方
                    # provenance 标记；缺标记/空原文一律 legacy，不冒充原文）。
                    # 批次 66：同样使用确定性 chunk id / hash / 文档版本，避免
                    # 这条兼容路径重新引入可漂移的 uuid。
                    parsed_chunks = parse_result["chunks"]
                    evidence_texts: list[str] = []
                    for chunk_data in parsed_chunks:
                        metadata = chunk_data.get("metadata", {}) or {}
                        original_text = chunk_data.get("original_text")
                        marker = chunk_data.get("text_provenance")
                        provenance = (
                            marker
                            if marker == PARSER_ORIGINAL
                            and isinstance(original_text, str)
                            and original_text.strip()
                            else LEGACY_UNVERIFIED
                        )
                        evidence_texts.append(
                            original_text
                            if provenance == PARSER_ORIGINAL
                            else chunk_data["chunk_text"]
                        )
                    new_content_sha256 = document_content_sha256(evidence_texts)
                    document.version_seq = next_document_version(  # type: ignore[attr-defined]
                        document.version_seq,  # type: ignore[attr-defined]
                        document.content_sha256,  # type: ignore[attr-defined]
                        new_content_sha256,
                    )
                    document.content_sha256 = new_content_sha256  # type: ignore[attr-defined]

                    for i, chunk_data in enumerate(parsed_chunks):
                        metadata = chunk_data.get("metadata", {}) or {}
                        original_text = chunk_data.get("original_text")
                        marker = chunk_data.get("text_provenance")
                        provenance = (
                            marker
                            if marker == PARSER_ORIGINAL
                            and isinstance(original_text, str)
                            and original_text.strip()
                            else LEGACY_UNVERIFIED
                        )
                        chunk_index = chunk_data["chunk_index"]
                        chunk_id = deterministic_chunk_id(
                            document_id,
                            document.version_seq,  # type: ignore[attr-defined]
                            chunk_index,
                            evidence_texts[i],
                        )
                        raw_section_path = chunk_data.get("section_path") or metadata.get(
                            "section_path"
                        )
                        raw_bboxes = chunk_data.get("anchor_bboxes")
                        if raw_bboxes is None:
                            raw_bboxes = metadata.get("anchor_bboxes")
                        chunk = DocumentChunk(
                            id=chunk_id,
                            document_id=document_id,
                            document_version=document.version_seq,  # type: ignore[attr-defined]
                            chunk_sha256=chunk_text_sha256(evidence_texts[i]),
                            chunk_index=chunk_index,
                            chunk_text=chunk_data["chunk_text"],
                            # 只有被标记证实的原文才入列：与 preview/review 的
                            # 「列非空 ⟹ 写入方已证实」不变式保持一致。
                            original_text=(
                                original_text if provenance == PARSER_ORIGINAL else None
                            ),
                            chunk_length=chunk_data["chunk_length"],
                            role=chunk_data.get("role") or "child",
                            parent_id=None,
                            start_pos=chunk_data.get("start_pos"),
                            end_pos=chunk_data.get("end_pos"),
                            page_number=metadata.get("page_number"),
                            section_title=metadata.get("section_title"),
                            section_path=(
                                str(raw_section_path)[:500] if raw_section_path else None
                            ),
                            anchor_bboxes=raw_bboxes if isinstance(raw_bboxes, list) else None,
                            meta_data={**metadata, "text_provenance": provenance},
                        )
                        session.add(chunk)

                    await session.commit()
                    logger.info(f"文档处理完成: {document_id}")
                    return True

                except Exception as e:
                    await session.rollback()

                    # 更新文档状态为失败
                    if document:
                        document.status = DocumentStatus.FAILED  # type: ignore
                        document.parse_error = str(e)  # type: ignore
                        await session.commit()

                    logger.error(f"文档处理失败: {document_id}, 错误: {str(e)}")
                    return False

        except Exception as e:
            logger.error(f"处理文档时发生异常: {document_id}, 错误: {str(e)}")
            return False

    async def get_document_chunks(self, document_id: str) -> list[DocumentChunk]:
        """
        获取文档的分块

        Args:
            document_id: 文档ID

        Returns:
            文档分块列表
        """
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(DocumentChunk)
                .where(DocumentChunk.document_id == document_id)
                .order_by(DocumentChunk.chunk_index)
            )
            # 转为 list 来匹配返回签名 List[DocumentChunk]
            return list(result.scalars().all())

    async def search_similar_chunks(
        self, query: str, organization_id: str, limit: int = 10
    ) -> list[dict[str, Any]]:
        """
        搜索相似的文档分块（待实现 - 需要向量嵌入）

        Args:
            query: 查询文本
            organization_id: 组织ID
            limit: 返回结果数量限制

        Returns:
            相似分块列表
        """
        # 这里将实现基于向量的相似度搜索
        # 暂时返回空列表，等向量嵌入服务完成后再实现
        return []


document_service = DocumentParser()
