"""批次七十五 H-05：PDF 内部 Flate 流有界解压（解压炸弹）。

变异点：
- ``_collect_pdf_pages`` 删除 ``_preflight_pdf_streams`` 调用 →
  ``test_collect_pages_rejects_flate_bomb_before_pdfplumber`` 走到 pdfplumber（红）；
- 解码器改用无界 ``zlib.decompress`` → 预算用例红；
- 删除「/Filter 被长注释藏出窗口」的 zlib 头兜底 → 对应用例红。
"""

from __future__ import annotations

import zlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import app.services.document_parser as document_parser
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


def test_ccitt_columns_bomb_rejected_before_allocation(monkeypatch):
    from pdfminer.psparser import LIT

    monkeypatch.setattr(document_parser, "_PDF_MAX_CCITT_COLUMNS", 10_000)
    stream = _pdf_stream(
        b"\x00" * 16,
        LIT("CCITTFaxDecode"),
        parms={"K": -1, "Columns": 100_000_000, "Rows": 100},
    )
    with pytest.raises(DocumentResourceLimitError) as exc:
        stream.get_data()
    assert exc.value.limit_type == "pdf_ccitt_dimensions"


def test_ccitt_missing_rows_rejected(monkeypatch):
    from pdfminer.psparser import LIT

    stream = _pdf_stream(
        b"\x00" * 16,
        LIT("CCITTFaxDecode"),
        parms={"K": -1, "Columns": 1728},
    )
    with pytest.raises(DocumentResourceLimitError) as exc:
        stream.get_data()
    assert exc.value.limit_type == "pdf_ccitt_dimensions"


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
