"""Migrate ES knowledge index to v2 schema (additive put_mapping + backfill or blue-green alias swap).

Never deletes or recreates existing indices. Safe to re-run (idempotent).

Usage:
    python scripts/migrate_es_v2_index.py --mode additive [--index NAME] [--backfill] [--batch-size 200]
    python scripts/migrate_es_v2_index.py --mode blue-green --target-index NAME
    python scripts/migrate_es_v2_index.py --mode blue-green --target-index NAME --skip-create --swap-read --swap-write --read-alias ALIAS_R --write-alias ALIAS_W
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from elasticsearch import AsyncElasticsearch  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.core.database import AsyncSessionLocal  # noqa: E402
from app.core.elasticsearch import (  # noqa: E402
    atomic_swap_aliases,
    create_versioned_index,
    ensure_v2_additive_mapping,
    resolve_write_index_name,
)
from app.core.log_safety import log_safe  # noqa: E402
from app.models.document import Document, DocumentAcl  # noqa: E402
from app.services.document_acl import build_document_acl_principals  # noqa: E402
from app.services.document_status import (  # noqa: E402
    require_count_response,
    require_update_by_query_response,
)

logger = logging.getLogger("migrate_es_v2_index")


async def backfill_v2_fields(
    client: AsyncElasticsearch,
    index_name: str,
    *,
    batch_size: int = 200,
    session_factory=None,
) -> dict[str, int]:
    """Backfill ``knowledge_base_id`` and ``acl_principals`` onto existing ES chunks by keyset pagination.

    Opens a fresh short-lived DB session per batch so MySQL REPEATABLE READ does
    not pin a single snapshot across the entire migration. When running online
    without a monotonic ``acl_version`` column, drain ACL/KB writes or run a
    post-backfill reconciliation pass afterwards.
    """
    size = max(1, min(1000, int(batch_size)))
    last_id: str | None = None
    documents = 0
    chunks_updated = 0
    factory = session_factory or AsyncSessionLocal

    while True:
        async with factory() as session:
            stmt = (
                select(
                    Document.id,
                    Document.organization_id,
                    Document.knowledge_base_id,
                    Document.visibility,
                    Document.uploaded_by,
                )
                .order_by(Document.id.asc())
                .limit(size)
            )
            if last_id is not None:
                stmt = stmt.where(Document.id > last_id)
            rows = list((await session.execute(stmt)).all())
            if not rows:
                break

            private_ids = [
                doc_id
                for doc_id, _org_id, _kb_id, visibility, _uploaded_by in rows
                if (
                    visibility.value if hasattr(visibility, "value") else str(visibility or "")
                ).lower()
                == "private"
            ]
            grants_by_doc: dict[str, list[int]] = {}
            if private_ids:
                grant_rows = (
                    await session.execute(
                        select(DocumentAcl.document_id, DocumentAcl.subject_id).where(
                            DocumentAcl.document_id.in_(private_ids),
                            DocumentAcl.subject_type == "user",
                        )
                    )
                ).all()
                for doc_id, subject_id in grant_rows:
                    grants_by_doc.setdefault(str(doc_id), []).append(subject_id)

        for doc_id, org_id, kb_id, visibility, uploaded_by in rows:
            principals = build_document_acl_principals(
                org_id,
                visibility,
                uploaded_by,
                grants_by_doc.get(str(doc_id), ()),
            )
            response = await client.update_by_query(
                index=index_name,
                query={
                    "bool": {
                        "filter": [
                            {"term": {"organization_id": str(org_id)}},
                            {"term": {"document_id": doc_id}},
                        ]
                    }
                },
                script={
                    "source": (
                        "ctx._source.knowledge_base_id = params.kb_id; "
                        "ctx._source.acl_principals = params.acl_principals"
                    ),
                    "params": {
                        "kb_id": kb_id,
                        "acl_principals": principals,
                    },
                },
                conflicts="abort",
                refresh=False,
            )
            chunks_updated += require_update_by_query_response(
                response,
                context=f"ES v2 backfill for document {doc_id}",
                allow_conflicts=False,
            )
            documents += 1
        last_id = str(rows[-1][0])

    await client.indices.refresh(index=index_name)
    return {"documents": documents, "chunks_updated": chunks_updated}


def _resolve_explicit_alias(cli_value: str, env_value: str, label: str) -> str:
    alias = (cli_value or "").strip() or (env_value or "").strip()
    if not alias:
        raise ValueError(
            f"{label} is required when swapping aliases (refusing to default to concrete index name)"
        )
    return alias


async def run_cli(
    argv: list[str] | None = None, *, client: AsyncElasticsearch | None = None
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("additive", "blue-green"), required=True)
    parser.add_argument("--index", default=resolve_write_index_name())
    parser.add_argument("--backfill", action="store_true")
    parser.add_argument("--batch-size", type=int, default=200)
    parser.add_argument("--target-index", default="")
    parser.add_argument("--read-alias", default="")
    parser.add_argument("--write-alias", default="")
    parser.add_argument("--skip-create", action="store_true")
    parser.add_argument("--allow-empty-swap", action="store_true")
    parser.add_argument("--swap-read", action="store_true")
    parser.add_argument("--swap-write", action="store_true")
    args = parser.parse_args(argv)

    owns_client = client is None
    es = client or AsyncElasticsearch(
        hosts=settings.ELASTICSEARCH_HOSTS,
        verify_certs=getattr(settings, "ELASTICSEARCH_VERIFY_CERTS", False),
        ssl_show_warn=False,
        request_timeout=30,
    )
    try:
        if args.mode == "additive":
            added = await ensure_v2_additive_mapping(es, args.index)
            print(f"additive mapping complete on {args.index}: added={added}")
            if args.backfill:
                stats = await backfill_v2_fields(es, args.index, batch_size=args.batch_size)
                print(
                    f"backfill complete on {args.index}: "
                    f"documents={stats['documents']} chunks_updated={stats['chunks_updated']}"
                )
        else:
            if not args.target_index:
                raise ValueError("--target-index is required in blue-green mode")
            if args.swap_read and not args.skip_create and not args.allow_empty_swap:
                raise ValueError(
                    "Refusing to swap live read alias onto newly created empty index without "
                    "--skip-create (after reindex) or explicit --allow-empty-swap"
                )
            alias_specs: list[tuple[str, bool | None]] = []
            if args.swap_read:
                read_alias = _resolve_explicit_alias(
                    args.read_alias,
                    getattr(settings, "ELASTICSEARCH_READ_ALIAS", ""),
                    "--read-alias / ELASTICSEARCH_READ_ALIAS",
                )
                alias_specs.append((read_alias, None))
            if args.swap_write:
                write_alias = _resolve_explicit_alias(
                    args.write_alias,
                    getattr(settings, "ELASTICSEARCH_WRITE_ALIAS", ""),
                    "--write-alias / ELASTICSEARCH_WRITE_ALIAS",
                )
                alias_specs.append((write_alias, True))
            if not args.skip_create:
                await create_versioned_index(es, args.target_index)
                print(f"created versioned index: {args.target_index}")
            if args.swap_read and args.skip_create and not args.allow_empty_swap:
                count_resp = await es.count(index=args.target_index)
                doc_count = require_count_response(
                    count_resp, context=f"ES v2 pre-swap count for {args.target_index}"
                )
                if doc_count == 0:
                    raise ValueError(
                        f"Refusing to swap live read alias onto empty index {args.target_index!r} "
                        "without explicit --allow-empty-swap"
                    )
            if alias_specs:
                res = await atomic_swap_aliases(
                    es,
                    alias_specs=alias_specs,
                    target_index=args.target_index,
                    require_v2_fields=True,
                )
                print(f"swapped aliases: {res}")
        return 0
    except Exception as exc:
        logger.error("ES v2 migration failed (%s): %s", type(exc).__name__, log_safe(str(exc)))
        return 1
    finally:
        if owns_client:
            await es.close()


async def _amain() -> int:
    logging.basicConfig(level=logging.INFO)
    return await run_cli()


def main() -> int:
    return asyncio.run(_amain())


if __name__ == "__main__":
    raise SystemExit(main())
