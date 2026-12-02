上传文档是让知识库「知道」你的资料的第一步。上传后系统会在后台完成解析、切分与向量化，只有状态变成「已索引」的文档才能被检索到。

## 操作步骤

1. 左侧菜单进入「知识库」，点击上传按钮。
2. 选择文件。一次只能选择一个文件，可多次点击累积上传任务。
3. 可选填标题（默认使用文件名）、标签与描述，便于后续筛选和识别。
4. 提交后在「上传任务」抽屉查看进度；处理中的文档每 5 秒自动刷新状态。

## 支持的文件格式

以解析器的实际支持列表为准：

- 文档：PDF、Word（.docx）、Excel（.xlsx）、PowerPoint（.pptx）、TXT、Markdown（.md）、CSV。
- 图片：PNG、JPG、JPEG、GIF、WEBP、BMP；GIF 只识别第一帧。

需要注意：

- 旧版 Word（.doc）与 Excel（.xls）不受支持：上传入口会直接拒绝，并提示另存为 .docx / .xlsx。
- 旧版 PowerPoint（.ppt）不受支持：上传入口会按「不支持的文件格式」直接拒绝，请先另存为 .pptx 再上传。.pptx 只抽取幻灯片文本框与表格文字；图片/媒体与演讲者备注不做 OCR/解析。
- 图片只做 OCR 文字识别，不做图像内容理解；识别不到文字的图片会显式解析失败，而不是生成空文档。

单个文件上限为 100MB，超过会直接拒绝。

## 状态含义

主上传路径的正常链路是「等待处理 → 解析中 → 已索引」；「失败」表示解析或入库出错。「已上传」「已解析」是兼容/历史状态，正常上传不会经过。

网格视图里状态只显示为彩色图标，切到列表视图可以看到中文状态文字。

## 解析失败怎么办

1. 失败文档的卡片或行内会出现红色错误提示条（不是页面顶部），点击可查看解析错误详情。
2. 对状态为「失败」的单个文档，点击「重新解析」重新提交任务。
3. 失败文档较多时，可使用工具栏的「最近失败文档重建」。

重建/重新解析需要索引重建权限；普通成员可能看到按钮但请求被拒绝（403），此时请联系组织管理员或平台管理员处理。

## 依据（代码事实）

- `frontend/src/views/knowledge/components/KnowledgeUploadPanel.vue`（上传入口与可选格式）
- `frontend/src/views/knowledge/index.vue`（状态展示、失败提示、重新解析、最近失败文档重建）
- `backend/app/services/document_parser.py`（13 种扩展名与 OCR 行为）
- `backend/app/services/file_service.py`（上传白名单与 100MB 限制）
- `backend/app/api/v1/endpoints/documents.py`（上传接口）
- `backend/app/core/config/database.py`（MAX_FILE_SIZE）
- `backend/app/worker/doc_processor.py`（后台处理与失败落库）
