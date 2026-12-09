"""批次五十四图谱测试共享夹具（SQLite + Document/Chunk + fake LLM）。"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401 — 注册全部 ORM 元数据
from app.core.database import Base
from app.core.time_utils import utcnow
from app.models.document import (
    Document,
    DocumentChunk,
    DocumentChunkOverride,
    DocumentStatus,
    DocumentType,
)


async def make_graph_factory():
    """内存 SQLite + 全 ORM 建表；返回 (engine, session_factory)。"""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    return engine, factory


async def add_document(
    factory,
    *,
    document_id: str,
    organization_id: int = 1,
    filename: str | None = None,
    chunks: list[tuple[str, str]],
    status: DocumentStatus = DocumentStatus.INDEXED,
    is_enabled: bool = True,
) -> None:
    """写入 Document + DocumentChunk（chunk 为 (chunk_id, text)）。"""
    async with factory() as session:
        session.add(
            Document(
                id=document_id,
                filename=filename or f"{document_id}.md",
                file_path=f"tests/{document_id}.md",
                file_size=sum(len(text) for _, text in chunks),
                file_type=DocumentType.OTHER,
                mime_type="text/markdown",
                status=status,
                is_enabled=is_enabled,
                content_length=sum(len(text) for _, text in chunks),
                chunk_count=len(chunks),
                organization_id=organization_id,
                uploaded_by=1,
                created_at=utcnow(),
                indexed_at=utcnow(),
            )
        )
        session.add_all(
            [
                DocumentChunk(
                    id=chunk_id,
                    document_id=document_id,
                    chunk_index=index,
                    chunk_text=text,
                    original_text=text,
                    chunk_length=len(text),
                    meta_data={"text_provenance": "parser_original"},
                )
                for index, (chunk_id, text) in enumerate(chunks)
            ]
        )
        await session.commit()


def entity(
    name: str,
    entity_type: str,
    chunk_id: str,
    quote: str,
    *,
    confidence: float = 0.9,
    aliases: list[str] | None = None,
    relations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "entity_type": entity_type,
        "chunk_id": chunk_id,
        "quote": quote,
        "confidence": confidence,
        "aliases": aliases or [],
        "relations": relations or [],
    }


def relation(
    source: str,
    target: str,
    chunk_id: str,
    quote: str,
    *,
    relation_type: str = "RELATED_TO",
    confidence: float = 0.9,
) -> dict[str, Any]:
    return {
        "source": source,
        "target": target,
        "chunk_id": chunk_id,
        "quote": quote,
        "relation_type": relation_type,
        "confidence": confidence,
    }


class FakeLLM:
    """最小 chat.completions 替身：按 prompt 产出 JSON（可计数/可挂起）。"""

    def __init__(self, payload=None, *, delay: float = 0.0):
        self.payload = payload
        self.delay = delay
        self.calls: list[dict[str, Any]] = []

        async def create(**kwargs):
            self.calls.append(kwargs)
            if self.delay:
                import asyncio

                await asyncio.sleep(self.delay)
            content = self.payload(kwargs) if callable(self.payload) else self.payload
            if isinstance(content, (list, dict)):
                content = json.dumps(content, ensure_ascii=False)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
            )

        self.chat = SimpleNamespace(completions=SimpleNamespace(create=create))


async def add_override(
    factory,
    *,
    chunk_id: str,
    document_id: str,
    organization_id: int = 1,
    is_enabled: bool = True,
    override_text: str | None = None,
    apply_to_retrieval: bool = False,
) -> str:
    """写入/更新 chunk override（与 chunk_override_service 同字段口径）。"""
    async with factory() as session:
        existing = (
            await session.execute(
                select(DocumentChunkOverride).where(
                    DocumentChunkOverride.document_chunk_id == chunk_id
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            existing.is_enabled = is_enabled
            existing.override_text = override_text
            existing.apply_to_retrieval = apply_to_retrieval
            override_id = existing.id
        else:
            override_id = str(uuid.uuid4())
            session.add(
                DocumentChunkOverride(
                    id=override_id,
                    document_chunk_id=chunk_id,
                    document_id=document_id,
                    organization_id=organization_id,
                    override_text=override_text,
                    is_enabled=is_enabled,
                    apply_to_retrieval=apply_to_retrieval,
                    created_by=1,
                    updated_by=1,
                )
            )
        await session.commit()
    return override_id
