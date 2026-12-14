"""批次八十一 H-07：解析器对象/字符/像素放大预算（fail-closed 413）。

覆盖审计点：
- PDF 间接对象头数量、ObjStm 声明 /N 与单流解码上限（预扫描）；
- pdfminer 实际解析层的 token / LTChar / 对象预算（构造放大前拒绝）；
- 位图在 exif_transpose/convert 之前按 width*height 拒绝；
- DOCX/PPTX/XLSX 在完整字符串/行 tuple 构造前累计字符/单元格；
- ZipFile 之前按 EOCD 条目数拒绝超大中央目录。

变异点（逐条对应断言）：
- 删除任一上限检查 → 对应用例红；
- 把 layout 字符检查移回 ``extract_text()`` 之后 → 真实 PDF 用例红；
- ``_parse_image`` 吞掉 DocumentResourceLimitError → 413 映射用例红。
"""

from __future__ import annotations

import struct
import zlib

import pytest

import app.services.document_parser as parser_mod
from app.services.document_parser import (
    DocumentParser,
    DocumentResourceLimitError,
    _preflight_ooxml_zip,
    _preflight_pdf_streams,
)


@pytest.fixture
def parser() -> DocumentParser:
    return DocumentParser()


def _pdf_with_objects(count: int) -> bytes:
    parts = [b"%PDF-1.4\n"]
    for index in range(count):
        parts.append(f"{index + 1} 0 obj\n<< /Type /Catalog >>\nendobj\n".encode())
    parts.append(b"%%EOF\n")
    return b"".join(parts)


def _pdf_with_objstm(declared_n: int, payload: bytes = b"1 0 2 10 (x)") -> bytes:
    compressed = zlib.compress(payload, 9)
    return (
        b"%PDF-1.4\n1 0 obj\n<< /Type /ObjStm /N "
        + str(declared_n).encode()
        + b" /Filter /FlateDecode /Length "
        + str(len(compressed)).encode()
        + b" >>\nstream\n"
        + compressed
        + b"\nendstream\nendobj\n%%EOF\n"
    )


def test_pdf_indirect_object_count_preflight(tmp_path, monkeypatch):
    path = tmp_path / "objects.pdf"
    path.write_bytes(_pdf_with_objects(5))
    monkeypatch.setattr(parser_mod, "_PDF_MAX_OBJECTS", 2)

    with pytest.raises(DocumentResourceLimitError) as exc:
        _preflight_pdf_streams(str(path))
    assert exc.value.limit_type == "pdf_max_objects"


def test_pdf_objstm_declared_object_count_preflight(tmp_path, monkeypatch):
    path = tmp_path / "objstm.pdf"
    path.write_bytes(_pdf_with_objstm(declared_n=999))
    monkeypatch.setattr(parser_mod, "_PDF_MAX_OBJECTS", 10)

    with pytest.raises(DocumentResourceLimitError) as exc:
        _preflight_pdf_streams(str(path))
    assert exc.value.limit_type == "pdf_objstm_objects"


def test_pdf_objstm_decoded_size_preflight(tmp_path, monkeypatch):
    path = tmp_path / "objstm-big.pdf"
    path.write_bytes(_pdf_with_objstm(declared_n=1, payload=b"x" * 4096))
    monkeypatch.setattr(parser_mod, "_PDF_MAX_OBJSTM_STREAM_BYTES", 1024)

    with pytest.raises(DocumentResourceLimitError) as exc:
        _preflight_pdf_streams(str(path))
    assert exc.value.limit_type == "pdf_objstm_bytes"


def _real_pdf(path: str) -> None:
    fitz = pytest.importorskip("fitz")
    doc = fitz.open()
    page = doc.new_page()
    for index in range(5):
        page.insert_text((72, 72 + index * 20), f"HELLO LINE {index} " + "x" * 40)
    doc.save(path)
    doc.close()


@pytest.mark.asyncio
async def test_pdf_layout_char_budget_rejects_before_extract_returns(parser, tmp_path, monkeypatch):
    path = tmp_path / "layout.pdf"
    _real_pdf(str(path))
    monkeypatch.setattr(parser_mod, "_PDF_MAX_LAYOUT_CHARS", 10)

    with pytest.raises(DocumentResourceLimitError) as exc:
        await parser._parse_pdf(str(path))
    assert exc.value.limit_type == "pdf_max_layout_chars"


@pytest.mark.asyncio
async def test_pdf_token_budget_rejects_at_tokenizer(parser, tmp_path, monkeypatch):
    path = tmp_path / "tokens.pdf"
    _real_pdf(str(path))
    monkeypatch.setattr(parser_mod, "_PDF_MAX_TOKENS", 5)

    with pytest.raises(DocumentResourceLimitError) as exc:
        await parser._parse_pdf(str(path))
    assert exc.value.limit_type == "pdf_max_tokens"


@pytest.mark.asyncio
async def test_image_pixel_budget_rejects_before_prepare(parser, tmp_path, monkeypatch):
    from PIL import Image

    path = tmp_path / "big.png"
    Image.new("RGB", (300, 200), "white").save(str(path))
    monkeypatch.setattr(parser_mod, "_IMAGE_MAX_PIXELS", 1000)

    with pytest.raises(DocumentResourceLimitError) as exc:
        parser._load_prepared_image(str(path))
    assert exc.value.limit_type == "image_max_pixels"

    # 端到端：_parse_image 不得把资源上限吞成普通“图片解析失败”。
    with pytest.raises(DocumentResourceLimitError) as parse_exc:
        await parser._parse_image(str(path))
    assert parse_exc.value.limit_type == "image_max_pixels"


def test_zip_eocd_entry_count_preflight(tmp_path, monkeypatch):
    path = tmp_path / "entry-count.zip"
    # 只有 EOCD（中央目录条目数 100），在构造 ZipFile 之前就必须拒绝。
    eocd = struct.pack("<4s4H2IH", b"PK\x05\x06", 0, 0, 100, 100, 0, 0, 0)
    path.write_bytes(b"not-a-real-central-directory" + eocd)
    monkeypatch.setattr(parser_mod, "_OOXML_MAX_ENTRIES", 10)

    with pytest.raises(DocumentResourceLimitError) as exc:
        _preflight_ooxml_zip(str(path))
    assert exc.value.limit_type == "ooxml_max_entries"


@pytest.mark.asyncio
async def test_xlsx_single_row_cell_budget_before_openpyxl(parser, tmp_path, monkeypatch):
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.append([f"c{index}" for index in range(5)])
    path = tmp_path / "cells.xlsx"
    workbook.save(path)
    monkeypatch.setattr(parser_mod, "_XLSX_MAX_CELLS_PER_ROW", 3)

    with pytest.raises(DocumentResourceLimitError) as exc:
        await parser._parse_excel(str(path))
    assert exc.value.limit_type == "xlsx_max_cells_per_row"


@pytest.mark.asyncio
async def test_docx_in_loop_char_budget(parser, tmp_path, monkeypatch):
    from docx import Document

    document = Document()
    document.add_paragraph("x" * 200)
    path = tmp_path / "chars.docx"
    document.save(str(path))
    monkeypatch.setattr(parser_mod, "_MAX_EXTRACTED_CHARS", 50)

    with pytest.raises(DocumentResourceLimitError) as exc:
        await parser._parse_docx(str(path))
    assert exc.value.limit_type == "max_extracted_chars"


@pytest.mark.asyncio
async def test_pptx_per_shape_char_budget(parser, tmp_path, monkeypatch):
    pptx = pytest.importorskip("pptx")

    presentation = pptx.Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    box = slide.shapes.add_textbox(0, 0, 914400, 914400)
    box.text_frame.text = "y" * 200
    path = tmp_path / "chars.pptx"
    presentation.save(path)
    monkeypatch.setattr(parser_mod, "_MAX_EXTRACTED_CHARS", 50)

    with pytest.raises(DocumentResourceLimitError) as exc:
        await parser._parse_pptx(str(path))
    assert exc.value.limit_type == "max_extracted_chars"


def _eocd(entries: int, comment_len: int = 0) -> bytes:
    return struct.pack("<4s4H2IH", b"PK\x05\x06", 0, 0, entries, entries, 0, 0, comment_len)


def test_layout_char_cap_is_memory_estimated():
    """复审：2M LTChar 对象可能到 GB 级；上限必须按估算内存收紧。"""
    assert parser_mod._PDF_MAX_LAYOUT_CHARS <= 800_000
    assert (
        parser_mod._PDF_MAX_LAYOUT_CHARS * parser_mod._PDF_LAYOUT_CHAR_ESTIMATED_BYTES
        <= parser_mod._PDF_MAX_LAYOUT_BYTES
    )


def test_xlsx_namespace_prefix_and_newlines_cannot_bypass_cell_cap(tmp_path, monkeypatch):
    """复审：<x:row>/<x:c> 与标签内换行必须同样被计入（旧正则只看 <row/<c）。"""
    import zipfile

    sheet = (
        b'<?xml version="1.0"?>'
        b'<x:worksheet xmlns:x="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        b'<x:sheetData><x:row\n r="1"><x:c\n r="A1"/><x:c r="B1"/>'
        b"</x:row></x:sheetData></x:worksheet>"
    )
    path = tmp_path / "prefixed.xlsx"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/worksheets/sheet1.xml", sheet)
    monkeypatch.setattr(parser_mod, "_XLSX_MAX_CELLS_PER_ROW", 1)

    with pytest.raises(DocumentResourceLimitError) as exc:
        _preflight_ooxml_zip(str(path))
    assert exc.value.limit_type == "xlsx_max_cells_per_row"


def test_zip_fake_eocd_in_comment_does_not_hide_real_entry_count(tmp_path, monkeypatch):
    """复审：注释里的伪 EOCD（comment_len 不到 EOF）必须被跳过。"""
    fake = _eocd(entries=0, comment_len=0)
    comment = b"prefix" + fake + b"tail"
    real = _eocd(entries=100, comment_len=len(comment))
    path = tmp_path / "fake-comment.zip"
    path.write_bytes(b"not-a-real-central-directory" + real + comment)
    monkeypatch.setattr(parser_mod, "_OOXML_MAX_ENTRIES", 10)

    with pytest.raises(DocumentResourceLimitError) as exc:
        _preflight_ooxml_zip(str(path))
    assert exc.value.limit_type == "ooxml_max_entries"


def test_zip_16bit_entry_sentinel_without_zip64_is_rejected(tmp_path, monkeypatch):
    """复审：0xFFFF 16 位回绕哨兵不得被当作“条目未知”放行。"""
    path = tmp_path / "sentinel.zip"
    path.write_bytes(b"not-a-real-central-directory" + _eocd(entries=0xFFFF, comment_len=0))
    monkeypatch.setattr(parser_mod, "_OOXML_MAX_ENTRIES", 10)

    with pytest.raises(DocumentResourceLimitError) as exc:
        _preflight_ooxml_zip(str(path))
    assert exc.value.limit_type == "ooxml_max_entries"


@pytest.mark.asyncio
async def test_image_loader_does_not_mutate_pillow_global(parser, tmp_path):
    """复审：不得改写进程级 Image.MAX_IMAGE_PIXELS（并发/其它格式泄漏）。"""
    from PIL import Image

    path = tmp_path / "small.png"
    Image.new("RGB", (80, 60), "white").save(str(path))
    before = Image.MAX_IMAGE_PIXELS
    parser._load_prepared_image(str(path))
    assert before == Image.MAX_IMAGE_PIXELS
