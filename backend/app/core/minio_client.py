import logging
from datetime import timedelta
from typing import BinaryIO

from minio import Minio
from minio.error import S3Error

from app.core.config import settings
from app.core.logging import sanitize_log_value

logger = logging.getLogger(__name__)


def normalize_object_name(file_path: str) -> str:
    """将存储的 file_path（对象名或完整 URL）统一解析为 MinIO 对象名。

    兼容历史数据两种存储格式：
    - 对象名：documents/{org}/{uuid}.pdf 或 {org}/{md5}.pdf
    - 完整 URL：http://{endpoint}/{bucket}/{object...}
    """
    if not file_path:
        return file_path
    if "://" in file_path:
        # http(s)://host/bucket/object/... → 取 bucket 之后的部分
        parts = file_path.split("/")
        try:
            bucket_index = parts.index(settings.MINIO_BUCKET_NAME)
            return "/".join(parts[bucket_index + 1 :])
        except ValueError:
            # bucket 名不在路径中：退化为取最后一段之后的全部（兼容旧格式）
            return "/".join(parts[4:]) if len(parts) > 4 else parts[-1]
    return file_path


class MinioClient:
    def __init__(self):
        self._client = None
        # 修复：初始化桶检查标志，避免 _ensure_bucket_exists 启用即崩
        self._bucket_checked = False

    @property
    def client(self):
        if self._client is None:
            self._client = Minio(
                settings.MINIO_ENDPOINT,
                access_key=settings.MINIO_ACCESS_KEY,
                secret_key=settings.MINIO_SECRET_KEY,
                secure=settings.MINIO_SECURE,
                region=settings.MINIO_REGION,
            )
        return self._client

    @property
    def bucket_name(self):
        return settings.MINIO_BUCKET_NAME

    def _ensure_bucket_exists(self) -> None:
        """首次使用时确保 bucket 存在（issue #234）。

        此前这段是**死代码**——没有任何调用者，于是全新环境（空 MinIO）上传
        必然 `NoSuchBucket`。现在由 put/get 入口懒调用；用 `self.client`
        （会懒初始化，原实现用 `self._client` 在首用时为 None）；仅**成功**后
        才置标记，失败留痕且下次重试。失败不阻断（与既有容错风格一致）。
        """
        if self._bucket_checked:
            return
        try:
            if not self.client.bucket_exists(self.bucket_name):
                self.client.make_bucket(self.bucket_name)
                logger.info(f"Created bucket {self.bucket_name}")
            self._bucket_checked = True
        except Exception as e:
            logger.warning(f"MinIO bucket check failed (non-blocking, will retry): {e}")

    def put_object(
        self,
        object_name: str,
        data: BinaryIO,
        length: int,
        content_type: str = "application/octet-stream",
        **kwargs,
    ):
        self._ensure_bucket_exists()
        try:
            target_bucket = kwargs.get("bucket_name") or kwargs.get("bucket") or self.bucket_name
            self.client.put_object(
                target_bucket, object_name, data, length, content_type=content_type
            )
            logger.info(
                f"Uploaded {sanitize_log_value(object_name)} to {sanitize_log_value(target_bucket)}"
            )
            return object_name
        except S3Error as e:
            logger.error(f"Error uploading object: {e}")
            raise

    def get_object(self, object_name: str):
        self._ensure_bucket_exists()
        try:
            return self.client.get_object(self.bucket_name, object_name)
        except S3Error as e:
            logger.error(f"Error getting object: {e}")
            raise

    def stat_object(self, object_name: str, **kwargs):
        try:
            target_bucket = kwargs.get("bucket_name") or kwargs.get("bucket") or self.bucket_name
            return self.client.stat_object(target_bucket, object_name)
        except S3Error as e:
            logger.error(f"Error stat object: {e}")
            raise

    def get_presigned_url(self, object_name: str, expires: timedelta = timedelta(hours=1)):
        try:
            return self.client.get_presigned_url(
                "GET", self.bucket_name, object_name, expires=expires
            )
        except S3Error as e:
            logger.error(f"Error getting presigned URL: {e}")
            raise

    def fget_object(self, bucket_name: str, object_name: str, file_path: str):
        try:
            return self.client.fget_object(bucket_name, object_name, file_path)
        except Exception as e:
            logger.error(f"Error downloading object to file: {e}")
            raise

    def remove_object(self, object_name: str, bucket_name: str = None):
        try:
            target_bucket = bucket_name or self.bucket_name
            self.client.remove_object(target_bucket, object_name)
            logger.info(f"Removed {object_name} from {target_bucket}")
        except S3Error as e:
            logger.error(f"Error removing object: {e}")
            raise

    def copy_object(
        self,
        source_object_name: str,
        target_object_name: str,
        *,
        bucket_name: str | None = None,
    ):
        """服务端复制对象（工作区重命名用；不把字节拉到应用进程）。"""
        from minio.commonconfig import CopySource

        target_bucket = bucket_name or self.bucket_name
        self._ensure_bucket_exists()
        try:
            return self.client.copy_object(
                target_bucket,
                target_object_name,
                CopySource(target_bucket, source_object_name),
            )
        except S3Error as e:
            logger.error(f"Error copying object: {e}")
            raise

    def list_objects(self, prefix: str = "", *, max_items: int | None = None):
        """列出对象 ``(object_name, last_modified)``（孤儿 GC 用）。"""
        self._ensure_bucket_exists()
        try:
            iterator = self.client.list_objects(self.bucket_name, prefix=prefix, recursive=True)
            out = []
            for obj in iterator:
                out.append((obj.object_name, getattr(obj, "last_modified", None)))
                if max_items is not None and len(out) >= max_items:
                    break
            return out
        except S3Error as e:
            logger.error(f"Error listing objects: {e}")
            raise


minio_client = MinioClient()
