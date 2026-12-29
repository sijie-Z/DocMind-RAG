"""Infrastructure settings — database, Redis, Elasticsearch, Kafka, MinIO, file upload."""

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class DatabaseSettings(BaseSettings):
    """Database, Redis, Elasticsearch, Kafka, MinIO, and file upload settings."""

    model_config = SettingsConfigDict(
        env_file=".env",
        case_sensitive=True,
        extra="ignore",
    )

    # MySQL
    DATABASE_URL: str = ""
    DATABASE_POOL_SIZE: int = 20
    DATABASE_MAX_OVERFLOW: int = 10

    @field_validator("DATABASE_URL")
    @classmethod
    def validate_database_url(cls, v: str) -> str:
        if not v:
            raise ValueError("DATABASE_URL must be set in production")
        return v

    # Redis
    REDIS_HOST: str = "localhost"
    REDIS_PORT: int = 6390
    REDIS_DB: int = 0
    REDIS_PASSWORD: str | None = None

    # Elasticsearch
    # 注：分词器不是配置项——运行时由 _ESHolder 自动选择（默认 cjk，探测到 IK 后
    # 用 ik_smart/ik_max_word，见 core/elasticsearch.py）。此前的 ES_ANALYZER /
    # ES_SEARCH_ANALYZER 字段零消费且默认值 "standard" 与运行时矛盾
    # （issue #242：误导性强于无用，已删除）。
    ELASTICSEARCH_HOSTS: list[str] = ["http://localhost:9200"]
    ELASTICSEARCH_INDEX_NAME: str = "paicongming_knowledge"

    # 批次五十二：ES bulk 写入边界（性能审计 #5/#13）。
    # - CHUNK_SIZE：单个 bulk HTTP 请求的最大 action 数（原实现用 helpers 默认
    #   500，且 max_chunk_bytes 100MB——大文档会一次性序列化整批）。
    # - MAX_BYTES：单请求近似字节上限（按 JSON 序列化体积估算），两个边界
    #   谁先到谁切批；单条 action 自身超限时单独成批（不会丢数据）。
    # - MAX_RETRIES：逐项失败里可重试状态（429/5xx、es_rejected_execution）
    #   的重试轮数；不可重试项（mapping 冲突等）立即终局失败，不做无意义重试。
    ES_BULK_CHUNK_SIZE: int = Field(default=200, ge=1, le=5000)
    ES_BULK_MAX_BYTES: int = Field(default=5_000_000, ge=65_536, le=100_000_000)
    ES_BULK_MAX_RETRIES: int = Field(default=3, ge=0, le=10)
    ES_BULK_RETRY_BACKOFF_SECONDS: float = Field(default=0.5, ge=0.0, le=30.0)

    # Kafka
    # 注：chat 链路从不走 Kafka（消费者只订阅 file-processing），此前的
    # KAFKA_CHAT_PROCESSING_TOPIC 字段零消费（issue #242 已删除）。
    KAFKA_BOOTSTRAP_SERVERS: list[str] | str = "localhost:9092"
    KAFKA_FILE_PROCESSING_TOPIC: str = "file-processing"

    # 双轨文档队列传输（ADR-009 D1 / Phase 2B-2）：
    # - kafka（默认）：Enterprise 主通道，绝不触碰 Redis Streams；
    # - redis_streams：Lite 单机模式，完全绕过 Kafka；
    # - auto：优先 Kafka，不可达/发送失败时降级至 Redis Streams（worker 并发排空）。
    # 刻意声明为 str 而非 Literal：拼写错误由 resolve_queue_transport_mode()
    # 打 warning 并回退 kafka，避免环境变量失误阻断进程启动。
    QUEUE_TRANSPORT: str = "kafka"
    DOCUMENT_QUEUE_REDIS_STREAM: str = "docmind:file-processing"
    DOCUMENT_QUEUE_REDIS_GROUP: str = "doc_processor_group"
    DOCUMENT_QUEUE_REDIS_DLQ_STREAM: str = "docmind:file-processing:dlq"
    DOCUMENT_QUEUE_REDIS_MAXLEN: int = Field(default=10_000, ge=100, le=1_000_000)
    # 生产环境应显著大于 DEFER_RETRY_DELAY_SECONDS*1000（默认 5000ms），避免延迟重试项被过早 reclaim。
    DOCUMENT_QUEUE_REDIS_RECLAIM_IDLE_MS: int = Field(default=300_000, ge=1_000, le=3_600_000)

    # MinIO
    MINIO_ENDPOINT: str = "localhost:9000"
    MINIO_ACCESS_KEY: str = ""
    MINIO_SECRET_KEY: str = ""
    MINIO_BUCKET_NAME: str = "docmind"
    MINIO_SECURE: bool = False
    MINIO_REGION: str = "us-east-1"
    UPLOAD_TEMP_DIR: str = "temp_uploads"

    # File upload
    MAX_FILE_SIZE: int = 100 * 1024 * 1024  # 100MB
    CHUNK_SIZE: int = 5 * 1024 * 1024  # 5MB
    UPLOAD_DIR: str = "uploads"
    USER_STORAGE_LIMIT_BYTES: int = 10 * 1024 * 1024 * 1024

    # Document parsing
    # 注：支持的文件类型不是配置项——白名单与解析器能力强耦合（file_service 的
    # allowed_extensions / document_parser 的 supported_extensions 两处同为
    # 12 种格式（6 文档 + 6 图片）。此前的 SUPPORTED_FILE_TYPES 字段零消费（issue #242 已删除）；
    # 未来若要放开更多格式，正确动作是扩展 parser，而不是把常量改读 env。
    OCR_LANGUAGE: str = "chi_sim+eng"
