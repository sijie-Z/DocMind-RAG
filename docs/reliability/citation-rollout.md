# 引用完整性 strict 滚动上线 Runbook（批次 79）

适用范围：`RAG_SOURCE_PROVENANCE_MODE=strict` 下的引用（citation）字段、独立核验、
历史引用 stale 判定、Agent/导出/分享/公开知识库 DTO，以及迁移 079/批量重建。

## 1. 契约（规范字段）

规范 snake_case DTO（`app/rag/citation_integrity.py::CITATION_FIELDS`）：

```
document_id, document_version, chunk_id, page, clause_no,
start_pos, end_pos, quote, quote_sha256, chunk_sha256,
document_process_fingerprint, stale, live_source_stale,
verified, text_provenance
```

- `document_process_fingerprint`：文档内容指纹 + 版本序 + 引用处理契约版本的
  SHA-256（`document_process_fingerprint()`）。任一变化都会让旧引用过期；
  legacy 文档（无 `content_sha256`）为 `null`，绝不伪造。
- `stale`：引用与当前 chunk/文档不一致；读路径同时置 `live_source_stale=true`
  且 **强制 `verified=false`**，引用卡不得再显示「已验证」。
- `verified`：只有「parser 原文 + quote 在存储原文中可定位 + chunk/版本/指纹
  一致」才为 true。生成路径（chat/agent/公开 KB/知识库搜索带 DB 会话时）会
  回读 `document_chunks.original_text` 独立核验；strict 下核验失败直接丢弃，
  全部失败时显式拒答/拒跑，不以检索快照作答。
- 公开分享/公开 KB 只按字段 allowlist 暴露定位/quote/hash/stale 字段；文件名、
  路径、组织、上传者、知识库 id 仍不出现在公开响应。

## 2. 上线前检查

1. 迁移与索引 mapping（无新迁移；迁移 head 保持 `086_identity_reliability`）：
   ```bash
   cd backend
   python -m alembic current        # 期望 086
   python scripts/add_rag_source_provenance_mapping.py
   ```
   该脚本对既有索引做 additive `put_mapping`：补齐 `original_text`、
   `document_version`、`chunk_sha256`、`document_content_sha256`、
   `document_process_fingerprint`、`start_pos`、`end_pos`。不改写既有 mapping；
   字段冲突会显式失败，需人工核对。
2. 重建存量文档（把 parser 原文写回 `document_chunks.original_text` 并刷新 ES）：
   - 单篇：`POST /api/v1/knowledge/rebuild/{document_id}`（需要
     `REBUILD_DOCUMENT_INDEX` 权限），随后由 worker 处理。
   - 批量：按组织/文档清单循环投递同一端点；或使用
     `python scripts/reconcile_knowledge_index.py` 对账/修复后重建缺失文档。
   - 重建是幂等的：内容未变时 `version_seq` 不变、确定性 chunk id 不变；
     内容变化才 `version_seq + 1` 并让旧引用变为 stale。
3. 观测健康口径：
   - `GET /health` 的 `citations` 段（60 秒缓存，真实 COUNT，不做假数据）：
     ```json
     {
       "status": "ok | needs_reindex | unknown",
       "provenance_mode": "strict",
       "total_chunks": 1234,
       "legacy_chunks": 0,
       "legacy_documents": 0,
       "legacy_ratio": 0.0
     }
     ```
     `legacy_chunks` = `original_text IS NULL/空` 的 chunk 数；`status` 非 `ok`
     时不得宣告迁移完成。
   - Prometheus（`PROMETHEUS_ENABLED=true`）：
     - `citation_legacy_sources_total{surface,reason}`：仍被读取/服务出去的
       legacy 引用数（`legacy_marker` / `missing_chunk_id` /
       `source_unavailable` / `snapshot_drift` 等）。
     - `citation_verification_total{surface,result}`：独立核验结果
       （`verified` / `snapshot_drift` / `source_unavailable` /
       `store_unavailable`）。

## 3. 上线顺序

1. 先部署代码（DTO/核验/导出/健康口径），保持 `RAG_SOURCE_PROVENANCE_MODE`
   默认 `strict`。
2. 跑 mapping 脚本 + 批量重建；期间 `citations.status=needs_reindex` 和
   `legacy_chunks>0` 属于预期。
3. 观察 `/health` 与 `citation_legacy_sources_total`：legacy 持续下降至 0，
   且 `citation_verification_total{result="snapshot_drift"}` 不出现持续尖峰。
4. 若存量迁移无法及时完成，可临时显式设置 `RAG_SOURCE_PROVENANCE_MODE=compat`
   （只能显式开启；空值仍是 strict）。compat 下 legacy 来源仍标
   `legacy_unverified` / `verified=false`，永不作为证据——只是不拒答。
5. 迁移完成后移除 compat 窗口，保持 strict。

## 4. 回滚

- 代码回滚：恢复上一版本镜像/提交即可；DTO 新字段对旧客户端是附加字段，
  `_PUBLIC_SOURCE_FIELDS` 白名单保持不变的安全边界。
- 数据回滚**不需要**：`document_chunks.original_text`、`version_seq`、
  `content_sha256` 均为迁移 079 已存在的列；本批次没有新增迁移。
- 关闭独立核验不是配置项：任何情况下都不得回退成「用检索文本自证 quote」。

## 5. 验收与变异门禁

- 引用核验/状态/导出/Agent/分享/公开 KB 测试全绿；
- 变异必须能红：删除 Agent locator 字段、stale 仍 `verified=true`、quote 与
  自身比较、导出缺新字段、指纹变化不判 stale、公开面泄露非白名单字段。
- `/export` 支持 `markdown|json|csv`，三种格式均带统一引用字段；CSV 对
  `= + - @` 开头的单元格做公式注入转义。
