"""批次七十五 H-05：PDF 内部 Flate 流有界解压（解压炸弹）。

变异点：
- ``_collect_pdf_pages`` 删除 ``_preflight_pdf_streams`` 调用 →
  ``test_collect_pages_rejects_flate_bomb_before_pdfplumber`` 走到 pdfplumber（红）；
- 解码器改用无界 ``zlib.decompress`` → 预算用例红；
- 删除「/Filter 被长注释藏出窗口」的 zlib 头兜底 → 对应用例红。
"""

from __future__ import annotations

import asyncio
import time
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import app.services.document_parser as document_parser
from app.core.config import settings
from app.exceptions import PayloadTooLargeError
from app.services.document_parser import (
    DocumentParser,
    DocumentResourceLimitError,
    _preflight_pdf_streams,
)


def _flate_pdf(bomb_payload: bytes, *, hide_filter: bool = False) -> bytes:
    compressed = zlib.compress(bomb_payload, 9)
    if hide_filter:
        # 把 /Filter 放在字典末尾，中间塞 1MB 注释，超出预检的字典定位窗口；
        # 流数据本身仍带 zlib 头，兜底必须拦住。
        pad = b"% " + b"x" * (1024 * 1024 + 256) + b"\n"
        head = (
            b"%PDF-1.4\n1 0 obj\n<< /Length "
            + str(len(compressed)).encode()
            + b" /Filter /FlateDecode >> "
            + pad
            + b"stream\n"
        )
    else:
        head = (
            b"%PDF-1.4\n1 0 obj\n<< /Length "
            + str(len(compressed)).encode()
            + b" /Filter /FlateDecode >>\nstream\n"
        )
    return head + compressed + b"\nendstream\nendobj\n%%EOF\n"


@pytest.fixture
def parser():
    return DocumentParser()


def test_flate_bomb_rejected_with_limit_type(tmp_path, monkeypatch):
    path = tmp_path / "bomb.pdf"
    path.write_bytes(_flate_pdf(b"\x00" * (4 * 1024 * 1024)))
    monkeypatch.setattr(document_parser, "_PDF_MAX_DECODED_STREAM_BYTES", 1024 * 1024)

    with pytest.raises(DocumentResourceLimitError) as exc:
        _preflight_pdf_streams(str(path))
    assert exc.value.limit_type == "pdf_decompressed_stream_bytes"
    assert exc.value.limit == 1024 * 1024


def test_hidden_filter_still_caught_by_zlib_fallback(tmp_path, monkeypatch):
    path = tmp_path / "hidden.pdf"
    path.write_bytes(_flate_pdf(b"\x00" * (4 * 1024 * 1024), hide_filter=True))
    monkeypatch.setattr(document_parser, "_PDF_MAX_DECODED_STREAM_BYTES", 1024 * 1024)

    with pytest.raises(DocumentResourceLimitError) as exc:
        _preflight_pdf_streams(str(path))
    assert exc.value.limit_type == "pdf_decompressed_stream_bytes"


def test_chained_opaque_then_flate_still_bounded(tmp_path, monkeypatch):
    """["DCTDecode","FlateDecode"]：DCT 是 pass-through，后续 Flate 仍须限界。"""
    compressed = zlib.compress(b"\x00" * (4 * 1024 * 1024), 9)
    pdf = (
        b"%PDF-1.4\n1 0 obj\n<< /Length "
        + str(len(compressed)).encode()
        + b" /Filter [/DCTDecode /FlateDecode] >>\nstream\n"
        + compressed
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    path = tmp_path / "chain.pdf"
    path.write_bytes(pdf)
    monkeypatch.setattr(document_parser, "_PDF_MAX_DECODED_STREAM_BYTES", 1024 * 1024)

    with pytest.raises(DocumentResourceLimitError) as exc:
        _preflight_pdf_streams(str(path))
    assert exc.value.limit_type == "pdf_decompressed_stream_bytes"


def test_benign_pdf_stream_passes(tmp_path):
    path = tmp_path / "ok.pdf"
    path.write_bytes(_flate_pdf(b"hello benign content"))
    _preflight_pdf_streams(str(path))  # 不抛错


def test_collect_pages_rejects_bomb_before_pdfplumber(parser, tmp_path, monkeypatch):
    path = tmp_path / "bomb2.pdf"
    path.write_bytes(_flate_pdf(b"\x00" * (4 * 1024 * 1024)))
    monkeypatch.setattr(document_parser, "_PDF_MAX_DECODED_STREAM_BYTES", 1024 * 1024)

    def _must_not_open(_path):
        raise AssertionError("pdfplumber.open 不得在有界解压预检失败后被调用")

    monkeypatch.setattr(document_parser.pdfplumber, "open", _must_not_open)

    with pytest.raises(DocumentResourceLimitError) as exc:
        parser._collect_pdf_pages(str(path), "auto")
    assert exc.value.limit_type == "pdf_decompressed_stream_bytes"


def test_stream_count_limit(tmp_path, monkeypatch):
    path = tmp_path / "many-streams.pdf"
    path.write_bytes(b"%PDF-1.4\n" + b"stream\nx\nendstream\n" * 5)
    monkeypatch.setattr(document_parser, "_PDF_MAX_STREAM_COUNT", 3)

    with pytest.raises(DocumentResourceLimitError) as exc:
        _preflight_pdf_streams(str(path))
    assert exc.value.limit_type == "pdf_stream_count"


@pytest.mark.asyncio
async def test_parse_upload_maps_flate_bomb_to_413(tmp_path, monkeypatch):
    """端到端：/chat/parse-upload 对 PDF 解压炸弹返回 413 + 可判别 limit_type。"""
    import io

    import app.api.v1.endpoints.chat as chat_api
    from app.exceptions import PayloadTooLargeError

    bomb = _flate_pdf(b"\x00" * (4 * 1024 * 1024))
    monkeypatch.setattr(document_parser, "_PDF_MAX_DECODED_STREAM_BYTES", 1024 * 1024)

    async def _org(_user, _db):
        return 1

    async def _quota(*_args, **_kwargs):
        return None

    monkeypatch.setattr(chat_api, "require_organization", _org)
    monkeypatch.setattr(chat_api.organization_settings_service, "ensure_monthly_quota", _quota)

    upload = SimpleNamespace(
        filename="bomb.pdf",
        file=io.BytesIO(bomb),
        read=AsyncMock(return_value=bomb),
        seek=AsyncMock(),
    )
    user = SimpleNamespace(id=7, organization_id=1, is_superuser=False)

    with pytest.raises(PayloadTooLargeError) as exc:
        await chat_api.chat_parse_upload(file=upload, current_user=user, db=SimpleNamespace())
    assert exc.value.status_code == 413
    assert exc.value.error_code == "DOCUMENT_RESOURCE_LIMIT"
    assert exc.value.detail["limit_type"] == "pdf_decompressed_stream_bytes"


# ── 复审：预扫描语法变体 + 实际解码侧权威预算 ──────────────────────────


def _raw_pdf(dict_fragment: bytes, data: bytes, *, stream_sep: bytes = b"\n") -> bytes:
    return (
        b"%PDF-1.4\n1 0 obj\n<< "
        + dict_fragment
        + b" >>stream"
        + stream_sep
        + data
        + b"\nendstream\nendobj\n%%EOF\n"
    )


def _pdf_stream(data: bytes, filters, *, parms=None):
    from pdfminer.pdftypes import PDFStream

    attrs: dict = {"Filter": filters}
    if parms is not None:
        attrs["DecodeParms"] = parms
    return PDFStream(attrs, data)


def test_indirect_length_bomb_rejected(tmp_path, monkeypatch):
    compressed = zlib.compress(b"\x00" * (4 * 1024 * 1024), 9)
    path = tmp_path / "indirect-length.pdf"
    path.write_bytes(
        _raw_pdf(
            b"/Length 99 0 R /Filter /FlateDecode",
            compressed,
        )
    )
    monkeypatch.setattr(document_parser, "_PDF_MAX_DECODED_STREAM_BYTES", 1024 * 1024)
    with pytest.raises(DocumentResourceLimitError) as exc:
        _preflight_pdf_streams(str(path))
    assert exc.value.limit_type == "pdf_decompressed_stream_bytes"


def test_filter_f_alias_bomb_rejected(tmp_path, monkeypatch):
    compressed = zlib.compress(b"\x00" * (4 * 1024 * 1024), 9)
    path = tmp_path / "f-alias.pdf"
    path.write_bytes(
        _raw_pdf(b"/Length " + str(len(compressed)).encode() + b" /F /FlateDecode", compressed)
    )
    monkeypatch.setattr(document_parser, "_PDF_MAX_DECODED_STREAM_BYTES", 1024 * 1024)
    with pytest.raises(DocumentResourceLimitError) as exc:
        _preflight_pdf_streams(str(path))
    assert exc.value.limit_type == "pdf_decompressed_stream_bytes"


def test_escaped_runlength_name_bomb_rejected(tmp_path, monkeypatch):
    # /Run#4CengthDecode == /RunLengthDecode；128 倍膨胀。
    runlength_bomb = b"\x81\x00" * 100_000
    path = tmp_path / "escaped-name.pdf"
    path.write_bytes(
        _raw_pdf(
            b"/Length " + str(len(runlength_bomb)).encode() + b" /Filter /Run#4CengthDecode",
            runlength_bomb,
        )
    )
    monkeypatch.setattr(document_parser, "_PDF_MAX_DECODED_STREAM_BYTES", 1024 * 1024)
    with pytest.raises(DocumentResourceLimitError) as exc:
        _preflight_pdf_streams(str(path))
    assert exc.value.limit_type == "pdf_decompressed_stream_bytes"


def test_stream_keyword_with_formfeed_whitespace_rejected(tmp_path, monkeypatch):
    compressed = zlib.compress(b"\x00" * (4 * 1024 * 1024), 9)
    path = tmp_path / "formfeed.pdf"
    path.write_bytes(
        _raw_pdf(
            b"/Length " + str(len(compressed)).encode() + b" /Filter /FlateDecode",
            compressed,
            stream_sep=b"\f\n",
        )
    )
    monkeypatch.setattr(document_parser, "_PDF_MAX_DECODED_STREAM_BYTES", 1024 * 1024)
    with pytest.raises(DocumentResourceLimitError) as exc:
        _preflight_pdf_streams(str(path))
    assert exc.value.limit_type == "pdf_decompressed_stream_bytes"


def test_missing_xref_fallback_bomb_rejected(tmp_path, monkeypatch):
    # 无 xref/trailer：pdfminer 会走修复/扫描回退；预扫描直接在原始字节上拒绝。
    compressed = zlib.compress(b"\x00" * (4 * 1024 * 1024), 9)
    path = tmp_path / "no-xref.pdf"
    path.write_bytes(
        b"%PDF-1.4\n1 0 obj\n<< /Length "
        + str(len(compressed)).encode()
        + b" /Filter /FlateDecode >>\nstream\n"
        + compressed
        + b"\nendstream\nendobj\n"
    )
    monkeypatch.setattr(document_parser, "_PDF_MAX_DECODED_STREAM_BYTES", 1024 * 1024)
    with pytest.raises(DocumentResourceLimitError) as exc:
        _preflight_pdf_streams(str(path))
    assert exc.value.limit_type == "pdf_decompressed_stream_bytes"


def test_actual_decode_flate_bomb_bounded(monkeypatch):
    """即使预扫描被绕过，pdfminer 实际解码也受预算约束。"""
    from pdfminer.psparser import LIT

    monkeypatch.setattr(document_parser, "_PDF_MAX_SINGLE_STREAM_BYTES", 1024 * 1024)
    stream = _pdf_stream(zlib.compress(b"\x00" * (4 * 1024 * 1024), 9), LIT("FlateDecode"))
    with pytest.raises(DocumentResourceLimitError) as exc:
        stream.get_data()
    assert exc.value.limit_type == "pdf_decompressed_stream_bytes"


def test_actual_decode_escaped_runlength_bomb_bounded(monkeypatch):
    from pdfminer.psparser import LIT

    monkeypatch.setattr(document_parser, "_PDF_MAX_SINGLE_STREAM_BYTES", 1024 * 1024)
    stream = _pdf_stream(b"\x81\x00" * 100_000, LIT("RunLengthDecode"))
    with pytest.raises(DocumentResourceLimitError):
        stream.get_data()


def test_predictor_columns_bomb_rejected_before_allocation(monkeypatch):
    from pdfminer.psparser import LIT

    # 90M Columns 会让 pdfminer 先分配超大 line_above；上限必须在调用前生效。
    monkeypatch.setattr(document_parser, "_PDF_MAX_PREDICTOR_COLUMNS", 10_000)
    stream = _pdf_stream(
        zlib.compress(b"x" * 64),
        LIT("FlateDecode"),
        parms={"Predictor": 12, "Colors": 1, "Columns": 90_000_000, "BitsPerComponent": 8},
    )
    with pytest.raises(DocumentResourceLimitError) as exc:
        stream.get_data()
    assert exc.value.limit_type == "pdf_predictor_dimensions"


def test_ccitt_streams_rejected_by_default(monkeypatch):
    """CCITT 默认整类 413：Rows/Columns 再小也可能造成分钟级 CPU。"""
    from pdfminer.psparser import LIT

    monkeypatch.setattr(settings, "DOCUMENT_PDF_ALLOW_CCITT", False)
    stream = _pdf_stream(
        b"\x00" * 16,
        LIT("CCITTFaxDecode"),
        parms={"K": -1, "Columns": 1728, "Rows": 1},
    )
    with pytest.raises(DocumentResourceLimitError) as exc:
        stream.get_data()
    assert exc.value.limit_type == "pdf_ccitt_unsupported"


def test_ccitt_columns_bomb_rejected_when_opt_in(monkeypatch):
    """显式信任 CCITT 时仍须做 Columns/Rows 尺寸校验。"""
    from pdfminer.psparser import LIT

    monkeypatch.setattr(settings, "DOCUMENT_PDF_ALLOW_CCITT", True)
    monkeypatch.setattr(document_parser, "_PDF_MAX_CCITT_COLUMNS", 10_000)
    stream = _pdf_stream(
        b"\x00" * 16,
        LIT("CCITTFaxDecode"),
        parms={"K": -1, "Columns": 100_000_000, "Rows": 100},
    )
    with pytest.raises(DocumentResourceLimitError) as exc:
        stream.get_data()
    assert exc.value.limit_type == "pdf_ccitt_dimensions"


def test_ccitt_missing_rows_rejected_when_opt_in(monkeypatch):
    from pdfminer.psparser import LIT

    monkeypatch.setattr(settings, "DOCUMENT_PDF_ALLOW_CCITT", True)
    stream = _pdf_stream(
        b"\x00" * 16,
        LIT("CCITTFaxDecode"),
        parms={"K": -1, "Columns": 1728},
    )
    with pytest.raises(DocumentResourceLimitError) as exc:
        stream.get_data()
    assert exc.value.limit_type == "pdf_ccitt_dimensions"


def test_385_byte_ccitt_pdf_rejected_quickly(tmp_path):
    """385B 级 CCITT PDF 必须在预扫描阶段快速 413（不发起到 pdfminer）。"""
    payload = b"\x00" * 385
    path = tmp_path / "tiny-ccitt.pdf"
    path.write_bytes(
        b"%PDF-1.4\n1 0 obj\n<< /Length "
        + str(len(payload)).encode()
        + b" /Filter /CCITTFaxDecode /DecodeParms << /K -1 /Columns 1728 /Rows "
        + b"1 >> >>stream\n"
        + payload
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    started = time.perf_counter()
    with pytest.raises(DocumentResourceLimitError) as exc:
        _preflight_pdf_streams(str(path))
    assert time.perf_counter() - started < 2.0
    assert exc.value.limit_type == "pdf_ccitt_unsupported"


def test_wrapped_decode_limit_is_unwrapped_to_413(monkeypatch, tmp_path):
    """pdfminer 包装的 DocumentResourceLimitError 必须原样上抛（不是 500）。"""
    path = tmp_path / "wrapped.pdf"
    path.write_bytes(b"%PDF-1.4\n1 0 obj\n<< /Length 1 >>\nstream\nx\nendstream\nendobj\n")
    limit = DocumentResourceLimitError(
        "stream too large", limit_type="pdf_decompressed_stream_bytes", limit=1
    )
    wrapped = RuntimeError("pdfminer wrapper")
    wrapped.__cause__ = limit

    class _FakePdf:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        @property
        def pages(self):
            raise wrapped

    monkeypatch.setattr(document_parser.pdfplumber, "open", lambda _p: _FakePdf())

    with pytest.raises(DocumentResourceLimitError) as exc:
        asyncio.run(DocumentParser()._parse_pdf(str(path), "auto"))
    assert exc.value.limit_type == "pdf_decompressed_stream_bytes"


def _repo_evidence_pdf() -> Path:
    path = Path(__file__).resolve().parents[3] / "docs" / "evidence" / "QUALITY-1page.pdf"
    if not path.exists():
        pytest.skip("仓库内缺少 docs/evidence/QUALITY-1page.pdf")
    return path


@pytest.mark.asyncio
async def test_parse_pdf_isolated_success():
    """真实 PDF 在子进程中解析成功（spawn 隔离路径可用）。"""
    result = await document_parser.parse_pdf_isolated(
        str(_repo_evidence_pdf()), "auto", timeout_seconds=90
    )
    assert result["content"]
    assert result["content_length"] > 0


@pytest.mark.asyncio
async def test_parse_pdf_isolated_timeout_kills_child():
    """硬超时后子进程被 terminate/kill，不留下孤儿进程。"""
    import multiprocessing

    before = {proc.pid for proc in multiprocessing.active_children()}
    pdf = str(_repo_evidence_pdf())
    started = time.perf_counter()
    with pytest.raises(TimeoutError):
        await document_parser.parse_pdf_isolated(pdf, "auto", timeout_seconds=0.05)
    elapsed = time.perf_counter() - started
    assert elapsed < 5.0
    await asyncio.sleep(0.2)
    after = {proc.pid for proc in multiprocessing.active_children()}
    assert after <= before, after - before


@pytest.mark.asyncio
async def test_parse_upload_timeout_releases_semaphore_without_orphans(monkeypatch):
    """隔离超时映射 413，且信号量释放、无孤儿进程（worker 不再后台跑）。"""
    import io
    import multiprocessing

    import app.api.v1.endpoints.chat as chat_api

    monkeypatch.setattr(settings, "DOCUMENT_PDF_ISOLATION_ENABLED", True)
    monkeypatch.setattr(settings, "DOCUMENT_PDF_ISOLATION_TIMEOUT_SECONDS", 0.05)

    async def _org(_user, _db):
        return 1

    async def _quota(*_args, **_kwargs):
        return None

    monkeypatch.setattr(chat_api, "require_organization", _org)
    monkeypatch.setattr(chat_api.organization_settings_service, "ensure_monthly_quota", _quota)

    content = b"%PDF-1.4\n1 0 obj\n<< /Length 1 >>\nstream\nx\nendstream\nendobj\n"
    upload = SimpleNamespace(
        filename="slow.pdf",
        file=io.BytesIO(content),
        read=AsyncMock(return_value=content),
        seek=AsyncMock(),
    )
    user = SimpleNamespace(id=7, organization_id=1, is_superuser=False)
    semaphore = chat_api._PARSE_UPLOAD_SEMAPHORE
    before_value = semaphore._value
    before_children = {proc.pid for proc in multiprocessing.active_children()}

    with pytest.raises(PayloadTooLargeError) as exc:
        await chat_api.chat_parse_upload(file=upload, current_user=user, db=SimpleNamespace())
    assert exc.value.status_code == 413
    assert exc.value.error_code == "DOCUMENT_PARSE_TIMEOUT"
    assert semaphore._value == before_value
    await asyncio.sleep(0.2)
    after_children = {proc.pid for proc in multiprocessing.active_children()}
    assert after_children <= before_children


@pytest.mark.asyncio
async def test_parse_upload_maps_wrapped_decode_limit_to_413(monkeypatch):
    """端到端：pdfminer 包装的资源上限必须映射 413 而非 500。"""
    import io

    import app.api.v1.endpoints.chat as chat_api

    limit = DocumentResourceLimitError(
        "stream too large", limit_type="pdf_decompressed_stream_bytes", limit=1
    )
    wrapped = RuntimeError("pdfminer wrapper")
    wrapped.__cause__ = limit

    class _FakePdf:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        @property
        def pages(self):
            raise wrapped

    monkeypatch.setattr(document_parser.pdfplumber, "open", lambda _p: _FakePdf())
    # 单测默认关闭隔离（conftest），这里显式确保走进程内路径。
    monkeypatch.setattr(settings, "DOCUMENT_PDF_ISOLATION_ENABLED", False)

    async def _org(_user, _db):
        return 1

    async def _quota(*_args, **_kwargs):
        return None

    monkeypatch.setattr(chat_api, "require_organization", _org)
    monkeypatch.setattr(chat_api.organization_settings_service, "ensure_monthly_quota", _quota)

    content = b"%PDF-1.4\n1 0 obj\n<< /Length 1 >>\nstream\nx\nendstream\nendobj\n"
    upload = SimpleNamespace(
        filename="wrapped.pdf",
        file=io.BytesIO(content),
        read=AsyncMock(return_value=content),
        seek=AsyncMock(),
    )
    user = SimpleNamespace(id=7, organization_id=1, is_superuser=False)

    with pytest.raises(PayloadTooLargeError) as exc:
        await chat_api.chat_parse_upload(file=upload, current_user=user, db=SimpleNamespace())
    assert exc.value.status_code == 413
    assert exc.value.error_code == "DOCUMENT_RESOURCE_LIMIT"
    assert exc.value.detail["limit_type"] == "pdf_decompressed_stream_bytes"


def test_actual_decode_total_budget_across_streams(monkeypatch):
    from pdfminer.psparser import LIT

    monkeypatch.setattr(document_parser, "_PDF_MAX_SINGLE_STREAM_BYTES", 4 * 1024 * 1024)
    payload = zlib.compress(b"\x00" * (1536 * 1024), 9)
    with document_parser._pdf_decode_budget(2 * 1024 * 1024):
        first = _pdf_stream(payload, LIT("FlateDecode"))
        assert first.get_data()
        second = _pdf_stream(payload, LIT("FlateDecode"))
        with pytest.raises(DocumentResourceLimitError) as exc:
            second.get_data()
    # 预算耗尽时单流上限先于总量检查触发；两种 limit_type 都证明被硬限。
    assert exc.value.limit_type in {
        "pdf_decompressed_total_bytes",
        "pdf_decompressed_stream_bytes",
    }
