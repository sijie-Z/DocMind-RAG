"""File service unit tests — validation, hashing, MIME checks."""

import hashlib
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.exceptions import ValidationError
from app.models.document import DocumentType
from app.services.file_service import _ALLOWED_MIME_TYPES, FileUploadService

# ── Helpers ──────────────────────────────────────────────────────────


def _make_upload_file(
    filename: str = "test.pdf", content: bytes = b"dummy", content_type: str = "application/pdf"
):
    """Create a mock UploadFile."""
    f = MagicMock()
    f.filename = filename
    f.content_type = content_type
    f.read = AsyncMock(return_value=content)
    return f


# ── Service instance ────────────────────────────────────────────────


@pytest.fixture
def svc():
    return FileUploadService()


# ── _validate_file ──────────────────────────────────────────────────


class TestValidateFile:
    def test_valid_pdf(self, svc):
        svc._validate_file("report.pdf", 1024)

    def test_valid_docx(self, svc):
        svc._validate_file("report.docx", 1024)

    def test_valid_pptx(self, svc):
        svc._validate_file("slides.pptx", 1024)

    def test_valid_txt(self, svc):
        svc._validate_file("notes.txt", 1024)

    def test_invalid_extension_raises(self, svc):
        with pytest.raises(HTTPException) as exc_info:
            svc._validate_file("virus.exe", 1024)
        assert exc_info.value.status_code == 400

    def test_file_too_large_raises(self, svc):
        with pytest.raises(HTTPException) as exc_info:
            svc._validate_file("big.pdf", 200 * 1024 * 1024)
        assert exc_info.value.status_code == 400

    def test_legacy_doc_rejected_with_actionable_message(self, svc):
        with pytest.raises(HTTPException) as exc_info:
            svc._validate_file("legacy.doc", 1024)
        assert exc_info.value.status_code == 400
        assert "另存为" in exc_info.value.detail and ".docx" in exc_info.value.detail

    def test_legacy_xls_rejected_with_actionable_message(self, svc):
        with pytest.raises(HTTPException) as exc_info:
            svc._validate_file("legacy.xls", 1024)
        assert exc_info.value.status_code == 400
        assert "另存为" in exc_info.value.detail and ".xlsx" in exc_info.value.detail

    def test_legacy_extensions_not_in_allowed_list(self, svc):
        assert ".doc" not in svc.allowed_extensions
        assert ".xls" not in svc.allowed_extensions
        assert ".docx" in svc.allowed_extensions
        assert ".xlsx" in svc.allowed_extensions
        assert ".pptx" in svc.allowed_extensions


class TestDocumentTypeMapping:
    """批次三十六：上传路径的扩展名 → DocumentType / MIME 与解析能力一致。"""

    def test_office_extension_type_mapping(self, svc):
        assert svc._get_document_type(".docx") is DocumentType.WORD
        assert svc._get_document_type(".xlsx") is DocumentType.EXCEL
        assert svc._get_document_type(".pptx") is DocumentType.PPT

    def test_office_extension_content_type_mapping(self, svc):
        assert (
            svc._get_content_type(".xlsx")
            == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        assert (
            svc._get_content_type(".pptx")
            == "application/vnd.openxmlformats-officedocument.presentationml.presentation"
        )

    def test_avatar_valid(self, svc):
        svc._validate_file("avatar.jpg", 1024, is_avatar=True)

    def test_avatar_invalid_extension(self, svc):
        with pytest.raises(HTTPException):
            svc._validate_file("avatar.pdf", 1024, is_avatar=True)

    def test_avatar_too_large(self, svc):
        with pytest.raises(HTTPException):
            svc._validate_file("avatar.jpg", 10 * 1024 * 1024, is_avatar=True)


# ── _generate_file_hash ─────────────────────────────────────────────


class TestGenerateFileHash:
    def test_returns_sha256(self, svc):
        content = b"hello world"
        expected = hashlib.sha256(content).hexdigest()
        assert svc._generate_file_hash(content) == expected

    def test_empty_content(self, svc):
        assert svc._generate_file_hash(b"") == hashlib.sha256(b"").hexdigest()

    def test_different_content_different_hash(self, svc):
        h1 = svc._generate_file_hash(b"abc")
        h2 = svc._generate_file_hash(b"def")
        assert h1 != h2


# ── _validate_mime_type ─────────────────────────────────────────────


class TestValidateMimeType:
    def test_matching_mime_and_extension(self, svc):
        mock_ft = MagicMock()
        kind = MagicMock()
        kind.mime = "application/pdf"
        mock_ft.guess.return_value = kind
        with patch.dict("sys.modules", {"filetype": mock_ft}):
            svc._validate_mime_type(b"%PDF-1.4 fake", "report.pdf")

    def test_mismatched_extension_raises(self, svc):
        mock_ft = MagicMock()
        kind = MagicMock()
        kind.mime = "application/pdf"
        mock_ft.guess.return_value = kind
        with patch.dict("sys.modules", {"filetype": mock_ft}):
            with pytest.raises(ValidationError, match="doesn't match"):
                svc._validate_mime_type(b"%PDF-1.4 fake", "report.docx")

    def test_unknown_mime_raises(self, svc):
        mock_ft = MagicMock()
        kind = MagicMock()
        kind.mime = "application/x-unknown-type"
        mock_ft.guess.return_value = kind
        with patch.dict("sys.modules", {"filetype": mock_ft}):
            with pytest.raises(ValidationError, match="not allowed"):
                svc._validate_mime_type(b"unknown", "file.xyz")

    def test_none_detection_allows_text_extensions(self, svc):
        mock_ft = MagicMock()
        mock_ft.guess.return_value = None
        with patch.dict("sys.modules", {"filetype": mock_ft}):
            svc._validate_mime_type(b"plain text", "notes.txt")

    def test_none_detection_rejects_non_text(self, svc):
        mock_ft = MagicMock()
        mock_ft.guess.return_value = None
        with patch.dict("sys.modules", {"filetype": mock_ft}):
            with pytest.raises(ValidationError, match="Unable to verify"):
                svc._validate_mime_type(b"data", "file.xyz")


# ── _ALLOWED_MIME_TYPES ─────────────────────────────────────────────


class TestAllowedMimeTypes:
    def test_pdf_mime(self):
        assert ".pdf" in _ALLOWED_MIME_TYPES["application/pdf"]

    def test_docx_mime(self):
        assert (
            ".docx"
            in _ALLOWED_MIME_TYPES[
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            ]
        )

    def test_xlsx_pptx_mime(self):
        assert (
            ".xlsx"
            in _ALLOWED_MIME_TYPES[
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            ]
        )
        assert (
            ".pptx"
            in _ALLOWED_MIME_TYPES[
                "application/vnd.openxmlformats-officedocument.presentationml.presentation"
            ]
        )

    def test_text_plain_allows_multiple(self):
        exts = _ALLOWED_MIME_TYPES["text/plain"]
        assert ".txt" in exts
        assert ".md" in exts
        assert ".csv" in exts

    def test_image_types_match_parser_capability(self):
        # round2 后端卫生修复②：解析链已接图片（document_parser 的 _parse_image，
        # OCR 支线）→ 上传白名单按「准入与解析能力对齐」的初衷同步放行图片；
        # 解析器不支持的格式（.doc/msword）仍不得放行。
        assert ".png" in _ALLOWED_MIME_TYPES["image/png"]
        assert {".jpg", ".jpeg"} <= _ALLOWED_MIME_TYPES["image/jpeg"]
        assert ".gif" in _ALLOWED_MIME_TYPES["image/gif"]
        assert ".webp" in _ALLOWED_MIME_TYPES["image/webp"]
        assert ".bmp" in _ALLOWED_MIME_TYPES["image/bmp"]
        assert "application/msword" not in _ALLOWED_MIME_TYPES


# ── upload identity sanitizer ────────────────────────────────────


class TestUploadIdentitySanitizer:
    def test_rejects_path_traversal_filename(self, svc):
        with pytest.raises(HTTPException) as exc_info:
            svc._sanitize_upload_identity("../evil.pdf", "a" * 64)
        assert exc_info.value.status_code == 400

    def test_rejects_windows_separator_filename(self, svc):
        with pytest.raises(HTTPException):
            svc._sanitize_upload_identity("..\\evil.pdf", "a" * 64)

    def test_rejects_invalid_hash(self, svc):
        with pytest.raises(HTTPException):
            svc._sanitize_upload_identity("report.pdf", "not-a-hash")

    def test_accepts_valid_identity(self, svc):
        name, digest = svc._sanitize_upload_identity("report.pdf", "A" * 64)
        assert name == "report.pdf"
        assert digest == "a" * 64


# ── delete_file ─────────────────────────────────────────────────────


class _S3ErrorLike(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class _BareStatusError(Exception):
    """没有对象级 code、只有 HTTP 状态码的错误（路由/网关故障形态）。"""

    def __init__(self, status: int):
        super().__init__(f"HTTP {status}")
        self.response = MagicMock(status=status)


_STAT_PROOF_CASES = [
    (_S3ErrorLike("NoSuchKey"), True, "nosuchkey"),
    (_S3ErrorLike("NoSuchObject"), True, "nosuchobject"),
    (_S3ErrorLike("NoSuchBucket"), False, "nosuchbucket"),
    (_S3ErrorLike("NotFound"), False, "notfound-code"),
    (_BareStatusError(404), False, "bare-404"),
    (RuntimeError("stat unavailable"), False, "network-error"),
]


class TestDeleteFile:
    @pytest.mark.asyncio
    @patch("app.services.file_service.minio_client")
    @patch("app.services.file_service.Path")
    async def test_deletes_from_minio_and_local(self, mock_path_cls, mock_minio, svc):
        mock_path_instance = MagicMock()
        mock_path_instance.is_absolute.return_value = False
        mock_path_instance.exists.return_value = True
        mock_path_instance.is_file.return_value = True
        mock_path_cls.return_value = mock_path_instance

        with patch("app.services.file_service.os"):
            result = await svc.delete_file("documents/test.pdf")
            assert result is True
            mock_minio.remove_object.assert_called_once()

    @pytest.mark.asyncio
    @patch("app.services.file_service.minio_client")
    @patch("app.services.file_service.Path")
    async def test_reports_minio_failure_without_local_copy(self, mock_path_cls, mock_minio, svc):
        """MinIO 删除失败且无本地文件可删 → False（调用方标记 cleanup_pending）。

        修复前这里恒返回 True：注释假设「文件可能只在本地」，但生产对象都在
        MinIO —— 吞掉失败会让删除接口谎报清理完成。
        """
        mock_minio.remove_object.side_effect = Exception("connection refused")
        mock_path_instance = MagicMock()
        mock_path_instance.is_absolute.return_value = True
        mock_path_instance.exists.return_value = False
        mock_path_cls.return_value = mock_path_instance

        result = await svc.delete_file("some/path.pdf")
        assert result is False

    @pytest.mark.asyncio
    @patch("app.services.file_service.minio_client")
    @patch("app.services.file_service.Path")
    async def test_minio_failure_with_local_copy_removed_still_pending(
        self, mock_path_cls, mock_minio, svc
    ):
        """R2 评审回归：MinIO 报错时本地副本删掉也不能直接算清理完成。

        stat 无法证明远端对象不存在（连接错误）→ 保守返回 False，调用方据此
        标记 file_cleanup_pending。修复前 ``minio_removed or local_removed``
        会把这种半清理谎报成完全成功。
        """
        mock_minio.remove_object.side_effect = Exception("connection refused")
        mock_minio.stat_object.side_effect = Exception("stat unavailable")
        mock_path_instance = MagicMock()
        mock_path_instance.is_absolute.return_value = False
        mock_path_instance.exists.return_value = True
        mock_path_instance.is_file.return_value = True
        mock_path_cls.return_value = mock_path_instance

        with patch("app.services.file_service.os"):
            result = await svc.delete_file("1/doc.pdf")

        assert result is False
        mock_minio.stat_object.assert_called_once_with("1/doc.pdf")

    @pytest.mark.asyncio
    @patch("app.services.file_service.minio_client")
    @patch("app.services.file_service.Path")
    async def test_minio_failure_with_remote_object_present_is_pending(
        self, mock_path_cls, mock_minio, svc
    ):
        """stat 证明远端对象仍存在 → 即使本地副本已删也必须 pending。"""
        mock_minio.remove_object.side_effect = Exception("connection refused")
        mock_minio.stat_object.return_value = object()
        mock_path_instance = MagicMock()
        mock_path_instance.is_absolute.return_value = False
        mock_path_instance.exists.return_value = True
        mock_path_instance.is_file.return_value = True
        mock_path_cls.return_value = mock_path_instance

        with patch("app.services.file_service.os"):
            result = await svc.delete_file("1/doc.pdf")

        assert result is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("stat_error", "expected"),
        [(error, expected) for error, expected, _name in _STAT_PROOF_CASES],
        ids=[name for _error, _expected, name in _STAT_PROOF_CASES],
    )
    @patch("app.services.file_service.minio_client")
    @patch("app.services.file_service.Path")
    async def test_minio_failure_stat_proof_matrix(
        self, mock_path_cls, mock_minio, svc, stat_error, expected
    ):
        """R3 stat 四态回归：仅对象级 NoSuchKey/NoSuchObject 可判清理完成。

        NoSuchBucket（桶不存在）、NotFound、裸 HTTP 404（路由/网关）、网络异常、
        对象仍存在都不能证明「这个对象已删」—— 一律 False → file_cleanup_pending。
        """
        mock_minio.remove_object.side_effect = Exception("connection refused")
        mock_minio.stat_object.side_effect = stat_error
        mock_path_instance = MagicMock()
        mock_path_instance.is_absolute.return_value = False
        mock_path_instance.exists.return_value = True
        mock_path_instance.is_file.return_value = True
        mock_path_cls.return_value = mock_path_instance

        with patch("app.services.file_service.os"):
            result = await svc.delete_file("1/doc.pdf")

        assert result is expected

    @pytest.mark.asyncio
    @patch("app.services.file_service.minio_client")
    @patch("app.services.file_service.Path")
    async def test_local_only_absolute_path_preserved(self, mock_path_cls, mock_minio, svc):
        """纯本地文件（绝对路径）无远端对象：MinIO 报错不影响既有语义。"""
        mock_minio.remove_object.side_effect = Exception("invalid object name")
        mock_path_instance = MagicMock()
        mock_path_instance.is_absolute.return_value = True
        mock_path_instance.exists.return_value = True
        mock_path_instance.is_file.return_value = True
        mock_path_cls.return_value = mock_path_instance

        with patch("app.services.file_service.os"):
            result = await svc.delete_file("D:/uploads/local-only.pdf")

        assert result is True
        mock_minio.stat_object.assert_not_called()

    @pytest.mark.asyncio
    @patch("app.services.file_service.minio_client")
    @patch("app.services.file_service.Path")
    async def test_extracts_object_name_from_url(self, mock_path_cls, mock_minio, svc):
        mock_path_instance = MagicMock()
        mock_path_instance.is_absolute.return_value = True
        mock_path_instance.exists.return_value = False
        mock_path_cls.return_value = mock_path_instance

        await svc.delete_file("http://minio:9000/documents/org1/file.pdf")
        mock_minio.remove_object.assert_called_once_with("org1/file.pdf")


# ── chunk upload validation ─────────────────────────────────────────


class TestChunkValidation:
    @pytest.mark.asyncio
    async def test_empty_chunk_raises(self, svc):
        with pytest.raises(HTTPException) as exc_info:
            await svc.upload_chunk(b"", 0, 3, "test.pdf", "hash", "org1", "user1")
        assert exc_info.value.status_code == 400

    @pytest.mark.asyncio
    async def test_invalid_chunk_index_raises(self, svc):
        with pytest.raises(HTTPException) as exc_info:
            await svc.upload_chunk(b"data", -1, 3, "test.pdf", "hash", "org1", "user1")
        assert exc_info.value.status_code == 400

    @pytest.mark.asyncio
    async def test_chunk_index_out_of_range_raises(self, svc):
        with pytest.raises(HTTPException) as exc_info:
            await svc.upload_chunk(b"data", 5, 3, "test.pdf", "hash", "org1", "user1")
        assert exc_info.value.status_code == 400


# ── _check_all_chunks_uploaded ──────────────────────────────────────


class TestCheckAllChunks:
    @pytest.mark.asyncio
    async def test_all_present(self, svc):
        mock_dir = MagicMock()
        chunk_files = {i: MagicMock() for i in range(3)}
        mock_dir.__truediv__ = lambda self, name: chunk_files.get(
            int(name.split("_")[1]), MagicMock(exists=lambda: False)
        )
        # Simplified: use real Path with tmp
        import os
        import tempfile

        tmpdir = tempfile.mkdtemp()
        for i in range(3):
            open(os.path.join(tmpdir, f"chunk_{i}"), "w").close()
        result = await svc._check_all_chunks_uploaded(Path(tmpdir), 3)
        assert result is True

    @pytest.mark.asyncio
    async def test_missing_chunk(self, svc):
        import os
        import tempfile

        tmpdir = tempfile.mkdtemp()
        # Only create 2 of 3 chunks
        for i in range(2):
            open(os.path.join(tmpdir, f"chunk_{i}"), "w").close()
        result = await svc._check_all_chunks_uploaded(Path(tmpdir), 3)
        assert result is False
