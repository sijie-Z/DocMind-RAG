"""批次六十四 H-04：文档解析资源上限（zip bomb / 页数 / 行数 / 字符数）。

覆盖：
- OOXML 预检：条目数、单项/总解压大小、压缩比、加密条目、损坏包；
- 真实解析路径：DOCX/XLSX/PPTX 在超限时抛 DocumentResourceLimitError
  （不被 fallback 吞掉），PDF 页数/页面尺寸/总字符数同样 fail-closed；
- /chat/parse-upload 把资源上限映射为 413 明确 4xx，且解析在线程池执行，
  事件循环在阻塞解析期间保持可响应。

变异点：
- 删除 ``_preflight_ooxml_zip`` 中任一维度检查 → 对应用例红；
- ``_collect_pdf_pages`` 去掉页数/尺寸/字符检查 → 对应用例红；
- XLSX/PPTX 去掉行数/slide 数检查 → 对应用例红；
- 解析库调用从 ``asyncio.to_thread`` 改回同步直调 → 事件循环用例红；
- parse-upload 不再映射 DocumentResourceLimitError → 4xx 用例红。
"""

import asyncio
import io
import sys
import time
import types
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import app.services.document_parser as document_parser
from app.exceptions import PayloadTooLargeError
from app.services.document_parser import (
    DocumentParser,
    DocumentResourceLimitError,
    _preflight_ooxml_zip,
)


@pytest.fixture
def parser():
    return DocumentParser()


def _write_zip(path, entries: dict[str, bytes], *, compresslevel: int = 9) -> None:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data, compresslevel=compresslevel)


# ── OOXML 预检：zip bomb 各维度 ──────────────────────────────────────────


class TestOoxmlPreflight:
    def test_entry_count_limit(self, tmp_path, monkeypatch):
        path = tmp_path / "many.zip"
        _write_zip(path, {f"f{i}.xml": b"x" for i in range(5)})
        monkeypatch.setattr(document_parser, "_OOXML_MAX_ENTRIES", 4)

        with pytest.raises(DocumentResourceLimitError) as exc:
            _preflight_ooxml_zip(str(path))
        assert exc.value.limit_type == "ooxml_max_entries"

    def test_single_entry_size_limit(self, tmp_path, monkeypatch):
        path = tmp_path / "big.zip"
        _write_zip(path, {"word/document.xml": b"A" * 4096})
        monkeypatch.setattr(document_parser, "_OOXML_MAX_ENTRY_UNCOMPRESSED_BYTES", 1024)

        with pytest.raises(DocumentResourceLimitError) as exc:
            _preflight_ooxml_zip(str(path))
        assert exc.value.limit_type == "ooxml_max_entry_bytes"

    def test_total_uncompressed_limit(self, tmp_path, monkeypatch):
        path = tmp_path / "total.zip"
        # 多个条目各自在单项上限内，合计超总上限。
        _write_zip(path, {f"f{i}.xml": bytes([i]) * 512 for i in range(4)})
        monkeypatch.setattr(document_parser, "_OOXML_MAX_TOTAL_UNCOMPRESSED_BYTES", 1500)

        with pytest.raises(DocumentResourceLimitError) as exc:
            _preflight_ooxml_zip(str(path))
        assert exc.value.limit_type == "ooxml_max_total_bytes"

    def test_compression_ratio_limit(self, tmp_path, monkeypatch):
        path = tmp_path / "ratio.zip"
        # 2MB 全零压缩后仅几 KB：典型的自适应压缩炸弹。
        _write_zip(path, {"blob.bin": b"\x00" * (2 * 1024 * 1024)})
        monkeypatch.setattr(document_parser, "_OOXML_RATIO_MIN_BYTES", 1024)
        monkeypatch.setattr(document_parser, "_OOXML_MAX_COMPRESSION_RATIO", 20)

        with pytest.raises(DocumentResourceLimitError) as exc:
            _preflight_ooxml_zip(str(path))
        assert exc.value.limit_type == "ooxml_max_compression_ratio"

    def test_image_entry_limit(self, tmp_path, monkeypatch):
        path = tmp_path / "image.zip"
        _write_zip(path, {"word/media/image1.png": b"P" * 2048})
        monkeypatch.setattr(document_parser, "_OOXML_MAX_IMAGE_BYTES", 1024)

        with pytest.raises(DocumentResourceLimitError) as exc:
            _preflight_ooxml_zip(str(path))
        assert exc.value.limit_type == "ooxml_max_image_bytes"

    def test_encrypted_entry_rejected(self, tmp_path):
        path = tmp_path / "encrypted.zip"
        _write_zip(path, {"word/document.xml": b"<xml/>"})
        # 直接篡改中央目录的加密标志位（bit 0；infolist 读的是中央目录）。
        raw = bytearray(path.read_bytes())
        idx = raw.find(b"PK\x01\x02")
        assert idx >= 0
        raw[idx + 8] |= 0x1
        path.write_bytes(raw)

        with pytest.raises(DocumentResourceLimitError) as exc:
            _preflight_ooxml_zip(str(path))
        assert exc.value.limit_type == "ooxml_encrypted_entry"

    def test_malformed_zip_rejected(self, tmp_path):
        path = tmp_path / "broken.zip"
        path.write_bytes(b"not a zip file at all")

        with pytest.raises(ValueError):
            _preflight_ooxml_zip(str(path))


# ── 真实解析路径：超限必须 fail-closed，不被 fallback 吞掉 ──────────────────


class TestParserEnforcement:
    @pytest.mark.asyncio
    async def test_docx_zip_bomb_rejected_before_library(self, parser, tmp_path, monkeypatch):
        path = tmp_path / "bomb.docx"
        _write_zip(
            path,
            {
                "word/document.xml": b"<w:document>" + b"A" * 4096,
                "[Content_Types].xml": b"<Types/>",
            },
        )
        monkeypatch.setattr(document_parser, "_OOXML_MAX_ENTRY_UNCOMPRESSED_BYTES", 1024)

        with pytest.raises(DocumentResourceLimitError):
            await parser._parse_docx(str(path))

    @pytest.mark.asyncio
    async def test_pdf_page_count_limit(self, parser, monkeypatch):
        pages = [SimpleNamespace(width=612, height=792) for _ in range(3)]

        class _FakePdf:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            @property
            def pages(self):
                return pages

        monkeypatch.setattr(document_parser.pdfplumber, "open", lambda _p: _FakePdf())
        monkeypatch.setattr(document_parser, "_PDF_MAX_PAGES", 2)

        with pytest.raises(DocumentResourceLimitError) as exc:
            await parser._parse_pdf("fake.pdf")
        assert exc.value.limit_type == "pdf_max_pages"

    @pytest.mark.asyncio
    async def test_pdf_page_dimension_limit(self, parser, monkeypatch):
        pages = [SimpleNamespace(width=500, height=500)]

        class _FakePdf:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            @property
            def pages(self):
                return pages

        monkeypatch.setattr(document_parser.pdfplumber, "open", lambda _p: _FakePdf())
        monkeypatch.setattr(document_parser, "_PDF_MAX_PAGE_DIMENSION_POINTS", 100.0)

        with pytest.raises(DocumentResourceLimitError) as exc:
            await parser._parse_pdf("fake.pdf")
        assert exc.value.limit_type == "pdf_max_page_dimension"

    @pytest.mark.asyncio
    async def test_pdf_extracted_chars_limit(self, parser, monkeypatch):
        class _Page:
            width = 100
            height = 100

            @staticmethod
            def extract_text():
                return "A" * 100

            @staticmethod
            def extract_tables(**_kwargs):
                return []

        class _FakePdf:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            pages = [_Page()]

        monkeypatch.setattr(document_parser.pdfplumber, "open", lambda _p: _FakePdf())
        monkeypatch.setattr(document_parser, "_MAX_EXTRACTED_CHARS", 10)

        with pytest.raises(DocumentResourceLimitError) as exc:
            await parser._parse_pdf("fake.pdf")
        assert exc.value.limit_type == "max_extracted_chars"

    @pytest.mark.asyncio
    async def test_xlsx_row_limit(self, parser, tmp_path, monkeypatch):
        from openpyxl import Workbook

        workbook = Workbook()
        sheet = workbook.active
        for row in range(5):
            sheet.append([f"r{row}"])
        path = tmp_path / "rows.xlsx"
        workbook.save(path)
        monkeypatch.setattr(document_parser, "_XLSX_MAX_ROWS", 3)

        with pytest.raises(DocumentResourceLimitError) as exc:
            await parser._parse_excel(str(path))
        assert exc.value.limit_type == "xlsx_max_rows"

    @pytest.mark.asyncio
    async def test_pptx_slide_limit(self, parser, tmp_path, monkeypatch):
        pptx = pytest.importorskip("pptx")

        presentation = pptx.Presentation()
        for _ in range(2):
            slide = presentation.slides.add_slide(presentation.slide_layouts[6])
            box = slide.shapes.add_textbox(0, 0, 914400, 914400)
            box.text_frame.text = "hello"
        path = tmp_path / "two.pptx"
        presentation.save(path)
        monkeypatch.setattr(document_parser, "_PPTX_MAX_SLIDES", 1)

        with pytest.raises(DocumentResourceLimitError) as exc:
            await parser._parse_pptx(str(path))
        assert exc.value.limit_type == "pptx_max_slides"


# ── 事件循环不阻塞 ────────────────────────────────────────────────────────


class TestEventLoopResponsiveness:
    @pytest.mark.asyncio
    async def test_blocking_pdf_extraction_does_not_stall_loop(self, parser, monkeypatch):
        """同步解析库的阻塞工作必须在 to_thread 中执行；心跳持续递增。"""

        def _slow_collect(_file_path, _profile):
            time.sleep(0.3)
            return [{"text": "A" * 100, "table_mds": []}]

        monkeypatch.setattr(DocumentParser, "_collect_pdf_pages", staticmethod(_slow_collect))

        ticks = 0
        stop = False

        async def _heartbeat():
            nonlocal ticks
            while not stop:
                ticks += 1
                await asyncio.sleep(0.01)

        beat = asyncio.create_task(_heartbeat())
        try:
            result = await parser._parse_pdf("fake.pdf")
        finally:
            stop = True
            await beat

        assert result["content"].startswith("AAA")
        assert ticks >= 10, f"解析期间事件循环被阻塞：只跑了 {ticks} 次心跳"


# ── F2：PDF OCR 渲染像素预算（分配前降 scale）────────────────────────────


class TestPdfOcrRenderBudget:
    @pytest.mark.asyncio
    async def test_huge_page_scale_is_capped_before_allocation(self, parser, monkeypatch):
        """14400pt 页面在 200 DPI 下是 40000×40000 px；必须先按预算降 scale。"""
        from PIL import Image

        captured: dict[str, float] = {}

        class _Bitmap:
            def to_pil(self):
                return Image.new("RGB", (8, 8))

        class _Page:
            def get_size(self):
                return (14400.0, 14400.0)

            def render(self, scale):
                captured["scale"] = scale
                return _Bitmap()

        class _FakePdf:
            def __init__(self, _path):
                pass

            def __getitem__(self, _index):
                return _Page()

            def close(self):
                pass

        fake_module = types.ModuleType("pypdfium2")
        fake_module.PdfDocument = _FakePdf
        monkeypatch.setitem(sys.modules, "pypdfium2", fake_module)
        monkeypatch.setattr(document_parser, "_get_ocr_engine", lambda: lambda _img: ([], None))

        text = await parser._ocr_pdf_page("fake.pdf", 1)

        assert text == ""
        scale = captured["scale"]
        rendered_pixels = (14400.0 * scale) * (14400.0 * scale)
        assert rendered_pixels <= parser._PDF_OCR_MAX_RENDER_PIXELS + 1
        assert 14400.0 * scale <= parser._PDF_OCR_RENDER_LONG_SIDE_CAP + 0.5

    def test_render_scale_floor_rejects_instead_of_allocating(self, parser, monkeypatch):
        monkeypatch.setattr(parser, "_PDF_OCR_MIN_RENDER_SCALE", 1.0)

        with pytest.raises(DocumentResourceLimitError) as exc:
            parser._pdf_ocr_render_scale(14400, 14400)
        assert exc.value.limit_type == "pdf_ocr_render_pixels"


# ── /chat/parse-upload：明确 4xx + 线程池 + 权限 ───────────────────────────


class TestParseUploadErrorMapping:
    @pytest.mark.asyncio
    async def test_pdf_ocr_render_budget_maps_to_413_end_to_end(self, monkeypatch):
        """F2 端到端：_ocr_pdf_page 的资源错误必须穿透到 parse-upload 的 413。

        变异：删除 `_ocr_pdf_page` 的 ``except DocumentResourceLimitError: raise``
        → 错误被降级成“本页无文字”，parse-upload 返回 500 → 本用例红。
        """
        from PIL import Image

        import app.api.v1.endpoints.chat as chat_api

        async def _org(_user, _db):
            return 1

        async def _quota(*_args, **_kwargs):
            return None

        class _PdfPage:
            width = 1000
            height = 1000

            @staticmethod
            def extract_text():
                return ""  # <50 字 → auto 档触发 OCR

            @staticmethod
            def extract_tables(**_kwargs):
                return []

        class _PdfPlumberDoc:
            pages = [_PdfPage()]

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class _Bitmap:
            def to_pil(self):
                return Image.new("RGB", (8, 8))

        class _PdfiumPage:
            def get_size(self):
                return (14400.0, 14400.0)

            def render(self, scale):
                return _Bitmap()

        class _PdfiumDoc:
            def __init__(self, _path):
                pass

            def __getitem__(self, _index):
                return _PdfiumPage()

            def close(self):
                pass

        fake_module = types.ModuleType("pypdfium2")
        fake_module.PdfDocument = _PdfiumDoc
        monkeypatch.setitem(sys.modules, "pypdfium2", fake_module)
        monkeypatch.setattr(document_parser.pdfplumber, "open", lambda _path: _PdfPlumberDoc())
        monkeypatch.setattr(document_parser, "_get_ocr_engine", lambda: lambda _img: ([], None))
        # 把最低可用 scale 抬高，使 14400pt 页面必然触发像素预算拒绝。
        monkeypatch.setattr(DocumentParser, "_PDF_OCR_MIN_RENDER_SCALE", 1.0)

        monkeypatch.setattr(chat_api, "require_organization", _org)
        monkeypatch.setattr(chat_api.organization_settings_service, "ensure_monthly_quota", _quota)

        upload = SimpleNamespace(
            filename="big.pdf",
            file=io.BytesIO(b"%PDF-1.4 fake"),
            read=AsyncMock(return_value=b"%PDF-1.4 fake"),
            seek=AsyncMock(),
        )
        user = SimpleNamespace(id=7, organization_id=1, is_superuser=False)

        with pytest.raises(PayloadTooLargeError) as exc:
            await chat_api.chat_parse_upload(file=upload, current_user=user, db=SimpleNamespace())
        assert exc.value.status_code == 413
        assert exc.value.error_code == "DOCUMENT_RESOURCE_LIMIT"
        assert exc.value.detail["limit_type"] == "pdf_ocr_render_pixels"

    @pytest.mark.asyncio
    async def test_resource_limit_maps_to_413(self, monkeypatch):
        import app.api.v1.endpoints.chat as chat_api

        async def _org(_user, _db):
            return 1

        async def _quota(*_args, **_kwargs):
            return None

        async def _parse(_self, _path, **_kwargs):
            raise DocumentResourceLimitError(
                "OOXML 压缩比异常", limit_type="ooxml_max_compression_ratio", limit=200
            )

        monkeypatch.setattr(chat_api, "require_organization", _org)
        monkeypatch.setattr(chat_api.organization_settings_service, "ensure_monthly_quota", _quota)
        monkeypatch.setattr(DocumentParser, "parse_local_file", _parse)

        upload = SimpleNamespace(
            filename="bomb.docx",
            file=io.BytesIO(b"x"),
            read=AsyncMock(return_value=b"x"),
            seek=AsyncMock(),
        )
        upload.file.seek(0, 2)
        user = SimpleNamespace(id=7, organization_id=1, is_superuser=False)

        with pytest.raises(PayloadTooLargeError) as exc:
            await chat_api.chat_parse_upload(file=upload, current_user=user, db=SimpleNamespace())
        assert exc.value.status_code == 413
        assert exc.value.error_code == "DOCUMENT_RESOURCE_LIMIT"
        assert exc.value.detail["limit_type"] == "ooxml_max_compression_ratio"
