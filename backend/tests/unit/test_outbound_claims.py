"""对外口径断言（W0-7 / issue #416）：对外文档与帮助页声称的能力必须与代码一致。

背景：多处对外表述与实现脱节——
- README 把图服务写成"知识图谱增强检索"，但 backend/app/rag 不消费图谱
  （graph_rag_service.get_subgraph_context 无外部调用）；
- README 把 ContextCompressor 写成 LLM 压缩，实为关键词句子抽取（无 LLM 调用）；
- 帮助页声称支持 PowerPoint、"重试向量化"按钮、guest / 123456 演示口令，
  实际解析器没有 ppt/pptx、该按钮从未可达、演示账号默认关闭且密码随机；
- 产品定义称"不处理图片"，实际 OCR 支持 png/jpg/jpeg/webp/bmp/gif；
- 架构页仍写 19 个工具/路由模块，README 把已修项又列为"后续加固"；
- docs/index.html 仍是 v1.2 / 1022 测试 / 17 API 模块。

本用例是静态口径门禁（不依赖网络/数据库，CI 可 --noconftest 运行）：
错误表述回归即红。变异点：任一被禁表述写回对应文件 → 对应用例精确红。

可复跑命令（backend 目录下）：
    python -m pytest tests/unit/test_outbound_claims.py -q --noconftest
"""

import ast
import json
import re
from pathlib import Path

_UNIT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _UNIT_DIR.parents[2]
# 测试文件数口径只认 docs/facts.json（CI 派生），避免文档/测试各自维护数字。
_FACTS = json.loads((_REPO_ROOT / "docs" / "facts.json").read_text(encoding="utf-8"))["facts"]
_BACKEND_TEST_FILES = int(_FACTS["backend_test_files"])
_FRONTEND_TEST_FILES = int(_FACTS["frontend_test_files"])
_TOTAL_TEST_FILES = int(_FACTS["test_files_total"])

_HELP_VIEW = "frontend/src/views/systemHelp/index.vue"
_LOCALES = [
    "frontend/src/locales/zh.ts",
    "frontend/src/locales/en.ts",
    "frontend/src/locales/ja.ts",
    "frontend/src/locales/fr.ts",
]


def _read(rel: str) -> str:
    return (_REPO_ROOT / rel).read_text(encoding="utf-8")


def _count_router_specs(source: str) -> int:
    """路由模块数 = ROUTER_SPECS 字典键数（issue #479 后的单一路由清单）。

    与 backend/scripts/check_doc_facts.py 的 endpoint_modules 派生口径一致；
    旧口径 ``source.count("include_router(")`` 在 build_router 循环化后失效。
    """
    for node in ast.parse(source).body:
        if isinstance(node, ast.AnnAssign):
            targets = [node.target]
        elif isinstance(node, ast.Assign):
            targets = list(node.targets)
        else:
            continue
        if not any(isinstance(t, ast.Name) and t.id == "ROUTER_SPECS" for t in targets):
            continue
        if not isinstance(node.value, ast.Dict):
            raise AssertionError("ROUTER_SPECS 必须是字典字面量，否则无法派生路由模块数")
        return len(node.value.keys)
    raise AssertionError("router.py 中未找到 ROUTER_SPECS 字典")


def _assert_absent(rel: str, needles: list[str]) -> None:
    text = _read(rel)
    hits = [n for n in needles if n in text]
    assert not hits, f"{rel} 仍含过期/错误表述: {hits}"


def _assert_present(rel: str, needles: list[str]) -> None:
    text = _read(rel)
    missing = [n for n in needles if n not in text]
    assert not missing, f"{rel} 缺少与代码一致的必要表述: {missing}"


def test_readme_graph_and_compressor_claims_match_code():
    """README（中英）不得再声称图谱增强检索 / LLM 压缩，且必须如实写明图谱检索臂已接入。"""
    _assert_absent(
        "README.md",
        [
            "知识图谱增强检索",
            "LLM 上下文压缩",
            "基于 LLM 的检索结果压缩",
            "不参与 RAG 检索链路",
        ],
    )
    _assert_absent(
        "README_EN.md",
        [
            "Knowledge graph enhanced retrieval",
            "LLM context compression",
            "LLM-based context pruning",
            "not part of the RAG retrieval path",
        ],
    )
    # 边界必须写清：图谱检索臂参与 RAG（默认关闭）；压缩为规则式、无 LLM 调用。
    _assert_present(
        "README.md",
        ["图谱检索臂参与 RAG 检索", "第三路 RRF", "默认关闭", "规则式，无 LLM 调用"],
    )
    _assert_present(
        "README_EN.md",
        [
            "GraphRAG retrieval arm participates",
            "third RRF arm",
            "off by default",
            "rule-based, no LLM call",
        ],
    )


def test_graph_and_compressor_code_evidence():
    """口径依据本身也守住：RAG 模块真实消费图谱；压缩器不调用 LLM。"""
    rag_dir = _REPO_ROOT / "backend" / "app" / "rag"
    rag_source = "\n".join(p.read_text(encoding="utf-8") for p in sorted(rag_dir.glob("*.py")))
    assert "GraphRetriever" in rag_source and "GRAPH_RAG_ENABLED" in rag_source, (
        "backend/app/rag 未找到图谱检索臂；若移除图谱接入，请同步更新 README 的边界表述与本测试。"
    )
    retriever_source = _read("backend/app/rag/retriever.py")
    assert "GraphRetriever" in retriever_source
    assert "GRAPH_RAG_ENABLED" in retriever_source, "retriever 未按开关启用图谱臂"
    assert "graph_hits" in retriever_source and "graph_weight" in retriever_source, (
        "图谱候选未进入 RRF 融合（第三路）"
    )
    compressor = _read("backend/app/rag/context_compressor.py")
    tree = ast.parse(compressor)
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.append(node.module or "")
    assert not any(
        re.search(r"llm|openai|anthropic|langchain", module, re.IGNORECASE) for module in imported
    ), (
        "context_compressor.py 引入了 LLM 客户端；若改为 LLM 压缩，"
        "请同步更新 README 的表述与本测试。"
    )
    assert not any(
        isinstance(node, (ast.Await, ast.AsyncFunctionDef)) for node in ast.walk(tree)
    ), (
        "context_compressor.py 出现异步函数/调用（LLM 压缩的典型形态）；"
        "若改为 LLM 压缩，请同步更新 README 的表述与本测试。"
    )
    assert "extract_query_terms" in compressor, (
        "context_compressor.py 应仍是基于查询关键词的规则式句子抽取。"
    )
    pipeline = _read("backend/app/rag/pipeline.py")
    assert "compress_context_list(" in pipeline, (
        "pipeline.py 不再调用 compress_context_list；README 的 RAG 管线描述需同步复核。"
    )


def test_help_page_steps_match_real_ui():
    """帮助内容（guide markdown + 帮助页视图）：PPT 支持 / 重试向量化 / 演示口令，必须与真实 UI 一致。"""
    guide_dir = _REPO_ROOT / "frontend" / "src" / "content" / "guide"
    guide_files = sorted(guide_dir.rglob("*.md"))
    assert guide_files, "帮助中心正文（frontend/src/content/guide/**/*.md）缺失"
    help_text = "\n".join(p.read_text(encoding="utf-8") for p in guide_files)
    help_text += "\n" + _read(_HELP_VIEW)

    for needle in ["重试向量化", "guest / 123456", "guest/123456"]:
        assert needle not in help_text, f"帮助内容仍含过期/错误表述: {needle}"
    # 正向断言真实支持格式（与上传面板 accept / 解析器一致）。
    for needle in ["PDF", "Word", ".docx", ".xlsx", "Markdown", "CSV", "OCR"]:
        assert needle in help_text, f"帮助内容缺少与代码一致的必要表述: {needle}"
    # 真实可达的操作入口（知识库页：行内"重新解析" + 工具栏"最近失败文档重建"）。
    for needle in ["重新解析", "最近失败文档重建", "红色错误提示条"]:
        assert needle in help_text, f"帮助内容缺少与代码一致的必要表述: {needle}"
    # 账号获取的真实路径：登录页"去注册"（/register）与管理员"用户管理"。
    for needle in ["去注册", "用户管理"]:
        assert needle in help_text, f"帮助内容缺少与代码一致的必要表述: {needle}"

    parser = _read("backend/app/services/document_parser.py")
    if ".pptx" not in parser and "'.ppt'" not in parser:
        assert "PowerPoint" not in help_text, (
            "解析器不支持 ppt/pptx，帮助内容不得声称支持 PowerPoint。"
        )
    assert "123456" not in help_text


def test_locales_do_not_publish_fixed_demo_credentials():
    """四语 locale 不得再发布 guest / 123456 固定口令（密码为随机生成）。"""
    for rel in _LOCALES:
        text = _read(rel)
        assert "123456" not in text, f"{rel} 仍含固定弱口令 123456"
        assert "guest /" not in text, f"{rel} 仍发布固定演示账号口令"


def test_product_definition_image_capability_matches_code():
    """产品定义须承认图片 OCR 能力，同时写清不做图像理解/生成。"""
    _assert_absent(
        "docs/product-definition.md",
        [
            "不处理图片",
            "911 个后端测试",
            "111 个前端测试",
            "89 个测试文件",
            "607 个测试文件",
            "328 个测试文件",
            "935 个测试文件",
            "614 个测试文件",
            "329 个测试文件",
            "943 个测试文件",
            "617 个测试文件",
            "合计 947 个测试文件",
            "618 个测试文件",
            "合计 948 个测试文件",
            "623 个测试文件",
            "合计 953 个测试文件",
            "guest 账号自动初始化",
            "2223",
            "861",
            "冻结快照 2026-10-15",
        ],
    )
    _assert_present(
        "docs/product-definition.md",
        [
            "OCR",
            f"{_BACKEND_TEST_FILES} 个测试文件",
            f"{_FRONTEND_TEST_FILES} 个测试文件",
            f"合计 {_TOTAL_TEST_FILES} 个测试文件",
            "ENABLE_DEMO_ACCOUNT",
            "ENABLE_ENSURE_DEMO_ENDPOINT",
        ],
    )
    parser = _read("backend/app/services/document_parser.py")
    # 引号风格随 ruff format 归一（#216），断言按 AST 语义容忍单双引号。
    assert re.search(r"['\"]\.png['\"]\s*:\s*self\._parse_image", parser), (
        "图片 OCR 解析入口消失，请复核产品定义"
    )
    _assert_present("docs/product-definition.md", ["不做图像理解"])


def test_architecture_numbers_match_code():
    """架构页数字与代码一致：37 个内置工具（默认注入 10 个）、45 个路由模块，且不得虚报 Celery。"""
    _assert_absent(
        "docs/architecture.html",
        [
            "19 个工具",
            "19 个路由模块",
            "19 API 模块",
            "23 API 模块",
            "23 个路由模块",
            "24 API 模块",
            "24 个路由模块",
            "25 API 模块",
            "25 个路由模块",
            "26 API 模块",
            "26 个路由模块",
            "28 API 模块",
            "28 个路由模块",
            "29 API 模块",
            "30 个路由模块",
            "29 个路由模块",
            "30 API 模块",
            "33 API 模块",
            "33 个路由模块",
            "34 API 模块",
            "34 个路由模块",
            "35 API 模块",
            "35 个路由模块",
            "37 个路由模块",
            "37 API 模块",
            "38 个路由模块",
            "38 API 模块",
            "39 API 模块",
            "39 个路由模块",
            "40 API 模块",
            "40 个路由模块",
            "41 API 模块",
            "41 个路由模块",
            "42 API 模块",
            "42 个路由模块",
            "44 API 模块",
            "44 个路由模块",
            "39 个内置工具",
            "FastAPI · 19 模块",
            "Celery",
        ],
    )
    _assert_present(
        "docs/architecture.html",
        [
            "37 个内置工具",
            "默认注入 10 个工具",
            "基础工具（11 个）",
            "45 API 模块",
            "45 个路由模块",
        ],
    )
    # 静态注册数 = 非隐藏 @register_tool 数（issue #509：hidden=True 的合并旧名
    # 保留注册但不计入对外「内置工具」口径）；默认注入面 = 无 enabled_predicate
    # 且不在 DEFAULT_DISABLED_TOOLS 中的工具数。
    import importlib.util
    import sys

    script = _REPO_ROOT / "backend" / "scripts" / "check_doc_facts.py"
    spec = importlib.util.spec_from_file_location("check_doc_facts_outbound", script)
    assert spec is not None and spec.loader is not None
    checker = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = checker
    spec.loader.exec_module(checker)
    agent_dir = _REPO_ROOT / "backend" / "app" / "agent"
    registered = checker.derive_registered_tool_names(agent_dir)
    assert len(registered) == 37, (
        f"内置工具注册数不再是 37（非隐藏）；请同步更新 README/docs/index.html/架构页: {registered}"
    )
    default_tools = checker.derive_default_tool_names(agent_dir, agent_dir / "config.py")
    assert len(default_tools) == 10, (
        f"默认注入工具数不再是 10；请同步更新 README/docs/index.html/架构页: {default_tools}"
    )


def test_index_page_stats_are_current():
    """docs/index.html 不再使用 v1.2 / 1022 / 17 等过期数字，且测试数带快照口径。"""
    _assert_absent(
        "docs/index.html",
        [
            "1022",
            "v1.2 ·",
            "3084",
            "947",
            "948",
            "953",
            "冻结快照",
            'stat-num">17<',
            'stat-num">23<',
            'stat-num">24<',
            'stat-num">25<',
            'stat-num">26<',
            'stat-num">28<',
            'stat-num">34<',
            'stat-num">35<',
            'stat-num">38<',
            'stat-num">39<',
            'stat-num">40<',
            'stat-num">41<',
        ],
    )
    _assert_present(
        "docs/index.html",
        [
            "v1.25",
            str(_TOTAL_TEST_FILES),
            "静态派生",
            'stat-num">29<',
            'stat-num">37<',
            'stat-num">45<',
        ],
    )


def test_readme_module_counts_match_code():
    """README/README_EN 的模块、服务、实体、视图与路由数必须与代码一致。"""
    endpoints_dir = _REPO_ROOT / "backend" / "app" / "api" / "v1" / "endpoints"
    endpoints = list(endpoints_dir.glob("*.py"))
    router_source = _read("backend/app/api/v1/router.py")
    services = [
        p
        for p in (_REPO_ROOT / "backend" / "app" / "services").glob("*.py")
        if p.name != "__init__.py"
    ]
    models = [
        p
        for p in (_REPO_ROOT / "backend" / "app" / "models").glob("*.py")
        if p.name != "__init__.py"
    ]
    views = [
        p
        for p in (_REPO_ROOT / "frontend" / "src" / "views").iterdir()
        if p.is_dir()
        and p.name != "__tests__"
        and any(p.rglob("*.vue"))  # 只有测试/辅助文件（如 search/）的目录不是页面模块
        or (p.is_file() and p.suffix == ".vue")
    ]
    route_source = _read("frontend/src/router/index.ts")
    route_records = re.findall(r"^\s*path: '", route_source, re.MULTILINE)
    route_names = re.findall(r"^\s*name: '", route_source, re.MULTILINE)
    counts = {
        "endpoints": len(endpoints),
        "routers": _count_router_specs(router_source),
        "services": len(services),
        "models": len(models),
        "views": len(views),
        "route_records": len(route_records),
        "route_names": len(route_names),
    }
    assert counts == {
        "endpoints": 45,
        "routers": 45,
        "services": 87,
        "models": 47,
        "views": 29,
        "route_records": 60,
        "route_names": 55,
    }, f"代码侧计数已漂移: {counts}；请同步 README 与本测试"

    def _api_table_data_rows(rel: str, start: str) -> int:
        block = _read(rel).split(start, 1)[1].split("Swagger", 1)[0]
        rows = [line for line in block.splitlines() if line.startswith("|")]
        return len(rows) - 2  # 去掉表头与分隔行

    # 表行数直接对 ROUTER_SPECS 派生值断言，避免把当前值再硬编码一份。
    expected_modules = _count_router_specs(router_source)
    assert _api_table_data_rows("README.md", "### 🌐 API 层") == expected_modules, (
        "README API 表行数应与 ROUTER_SPECS 模块数一致"
    )
    assert _api_table_data_rows("README_EN.md", "### 🌐 API Layer") == expected_modules, (
        "README_EN API 表行数应与 ROUTER_SPECS 模块数一致"
    )

    _assert_absent(
        "README.md",
        [
            "19 个端点模块",
            "22 个端点模块",
            "24 个端点模块",
            "25 个端点模块",
            "26 个端点模块",
            "27 个端点模块",
            "28 个端点模块",
            "29 个端点模块",
            "30 个端点模块",
            "33 个端点模块",
            "注册 29 个模块",
            "注册 30 个模块",
            "注册 33 个模块",
            "19 个文件",
            "注册 22 个模块",
            "注册 24 个模块",
            "注册 25 个模块",
            "注册 26 个模块",
            "注册 27 个模块",
            "注册 28 个模块",
            "19 个文件",
            "22 个文件",
            "24 个文件",
            "25 个文件",
            "26 个文件",
            "27 个文件",
            "28 个文件",
            "29 个文件",
            "30 个文件",
            "32 个文件",
            "14 个服务",
            "20 个服务",
            "21 个服务",
            "23 个服务",
            "24 个服务",
            "25 个服务",
            "26 个服务",
            "27 个服务",
            "28 个服务",
            "29 个服务",
            "30 个服务",
            "31 个服务",
            "32 个服务",
            "33 个服务",
            "34 个服务",
            "35 个服务",
            "36 个服务",
            "37 个服务",
            "38 个服务",
            "39 个服务",
            "40 个服务",
            "41 个服务",
            "42 个服务",
            "46 个服务",
            "14 个实体",
            "18 个实体",
            "18 个模型文件",
            "20 个模型文件",
            "21 个模型文件",
            "22 个模型文件",
            "23 个模型文件",
            "26 个模型文件",
            "19 个模块，21 条路由",
            "24 个页面模块，36 条路由记录 / 31 条具名路由",
            "24 个页面模块，37 条路由记录 / 32 条具名路由",
            "26 个页面模块，46 条路由记录 / 41 条具名路由",
            "36 条路由记录（31 条具名路由",
            "37 条路由记录（32 条具名路由",
            "46 条路由记录（41 条具名路由",
            "34 个端点模块",
            "注册 34 个模块",
            "33 个文件",
            "47 个服务",
            "27 个模型文件",
            "26 个页面模块，47 条路由记录 / 42 条具名路由",
            "47 条路由记录（42 条具名路由",
            "35 个端点模块",
            "注册 35 个模块",
            "34 个文件",
            "35 个文件",
            "48 个服务",
            "49 个服务",
            "50 个服务",
            "28 个模型文件",
            "29 个模型文件",
            "26 个页面模块，48 条路由记录 / 43 条具名路由",
            "48 条路由记录（43 条具名路由",
            "27 个页面模块，49 条路由记录 / 44 条具名路由",
            "49 条路由记录（44 条具名路由",
            "57 个服务",
            "58 个服务",
            "60 个服务",
            "61 个服务",
            "62 个服务",
            "63 个服务",
            "32 个模型文件",
            "35 个模型文件",
            "37 个模型文件",
            "40 个端点模块",
            "注册 40 个模块",
            "40 个文件",
            "66 个服务",
            "37 个文件",
            "38 个端点模块",
            "注册 38 个模块",
            "38 个文件",
            "39 个端点模块",
            "注册 39 个模块",
            "39 个文件",
            "41 个端点模块",
            "注册 41 个模块",
            "41 个文件",
            "70 个服务",
            "39 个模型文件",
            "42 个端点模块",
            "注册 42 个模块",
            "42 个文件",
            "79 个服务",
            "44 个模型文件",
            "44 个端点模块",
            "注册 44 个模块",
            "44 个文件",
            "81 个服务",
            "84 个服务",
            "85 个服务",
            "45 个模型文件",
            "28 个页面模块，58 条路由记录 / 53 条具名路由",
            "58 条路由记录（53 条具名路由",
            "28 个页面模块，57 条路由记录 / 52 条具名路由",
            "57 条路由记录（52 条具名路由",
            "44 endpoint modules",
            "44 modules registered",
            "44 files",
            "81 services",
            "84 services",
            "85 services",
            "45 model files",
            "28 page modules, 57 route records / 52 named routes",
            "57 route records (52 named routes",
            "28 个页面模块，53 条路由记录 / 48 条具名路由",
            "29 个页面模块，54 条路由记录 / 49 条具名路由",
            "53 条路由记录（48 条具名路由",
            "29 个页面模块，59 条路由记录 / 54 条具名路由",
            "59 条路由记录（54 条具名路由",
            "29 个页面模块，60 条路由记录 / 54 条具名路由",
            "60 条路由记录（54 条具名路由",
        ],
    )
    _assert_present(
        "README.md",
        [
            "45 个端点模块",
            "注册 45 个模块",
            "45 个文件",
            "87 个服务",
            "47 个模型文件",
            "29 个页面模块，60 条路由记录 / 55 条具名路由",
            "60 条路由记录（55 条具名路由",
        ],
    )
    _assert_absent(
        "README_EN.md",
        [
            "19 endpoint modules",
            "22 endpoint modules",
            "26 endpoint modules",
            "24 endpoint modules",
            "25 endpoint modules",
            "33 endpoint modules",
            "19 modules registered",
            "22 modules registered",
            "24 modules registered",
            "25 modules registered",
            "26 modules registered",
            "27 modules registered",
            "28 modules registered",
            "29 modules registered",
            "30 modules registered",
            "33 modules registered",
            "19 files",
            "22 files",
            "24 files",
            "25 files",
            "26 files",
            "27 files",
            "28 files",
            "29 files",
            "30 files",
            "32 files",
            "14 services",
            "20 services",
            "21 services",
            "23 services",
            "24 services",
            "25 services",
            "26 services",
            "27 services",
            "28 services",
            "29 services",
            "30 services",
            "31 services",
            "32 services",
            "33 services",
            "34 services",
            "35 services",
            "36 services",
            "37 services",
            "38 services",
            "39 services",
            "40 services",
            "41 services",
            "42 services",
            "46 services",
            "14 entities",
            "18 entities",
            "18 model files",
            "20 model files",
            "21 model files",
            "22 model files",
            "23 model files",
            "26 model files",
            "19 modules, 21 routes",
            "24 page modules, 36 route records / 31 named routes",
            "24 page modules, 37 route records / 32 named routes",
            "26 page modules, 46 route records / 41 named routes",
            "36 route records (31 named routes",
            "37 route records (32 named routes",
            "46 route records (41 named routes",
            "34 endpoint modules",
            "34 modules registered",
            "33 files",
            "47 services",
            "27 model files",
            "26 page modules, 47 route records / 42 named routes",
            "47 route records (42 named routes",
            "35 endpoint modules",
            "35 modules registered",
            "34 files",
            "35 files",
            "48 services",
            "49 services",
            "50 services",
            "28 model files",
            "29 model files",
            "26 page modules, 48 route records / 43 named routes",
            "48 route records (43 named routes",
            "27 page modules, 49 route records / 44 named routes",
            "49 route records (44 named routes",
            "57 services",
            "58 services",
            "60 services",
            "61 services",
            "62 services",
            "63 services",
            "32 model files",
            "35 model files",
            "37 model files",
            "40 endpoint modules",
            "40 modules registered",
            "40 files",
            "66 services",
            "37 files",
            "38 endpoint modules",
            "38 modules registered",
            "38 files",
            "39 endpoint modules",
            "39 modules registered",
            "39 files",
            "41 endpoint modules",
            "41 modules registered",
            "41 files",
            "70 services",
            "39 model files",
            "42 endpoint modules",
            "42 modules registered",
            "42 files",
            "79 services",
            "44 model files",
            "28 page modules, 58 route records / 53 named routes",
            "58 route records (53 named routes",
            "28 page modules, 53 route records / 48 named routes",
            "29 page modules, 54 route records / 49 named routes",
            "53 route records (48 named routes",
            "29 page modules, 59 route records / 54 named routes",
            "59 route records (54 named routes",
            "29 page modules, 60 route records / 54 named routes",
            "60 route records (54 named routes",
        ],
    )
    _assert_present(
        "README_EN.md",
        [
            "45 endpoint modules",
            "45 modules registered",
            "45 files",
            "87 services",
            "47 model files",
            "29 page modules, 60 route records / 55 named routes",
            "60 route records (55 named routes",
        ],
    )


def test_sse_event_count_matches_code():
    """README/EN 的 SSE 事件数必须与 EventType 闭集一致（当前 25）。"""
    events_source = _read("backend/app/agent/events.py")
    match = re.search(r"EventType\s*=\s*Literal\[(.*?)\]", events_source, re.DOTALL)
    assert match, "events.py 中未找到 EventType Literal 定义"
    event_types = re.findall(r'"([^"]+)"', match.group(1))
    assert len(event_types) == 25, (
        f"SSE 事件闭集已变化（{len(event_types)} 个）；请同步 README/README_EN 与本测试"
    )
    _assert_absent("README.md", ["12 种 SSE 事件", "SSE 事件类型（12 种）"])
    _assert_present("README.md", ["25 种 SSE 事件", "SSE 事件类型（25 种）"])
    _assert_absent("README_EN.md", ["12 SSE event types", "SSE event types (12 types)"])
    _assert_present("README_EN.md", ["25 SSE event types", "SSE event types (25 types)"])


def test_readme_pending_hardening_is_not_stale():
    """README 不得把已修项又列为"后续加固"。"""
    _assert_absent("README.md", ["后续加固：Agent 记忆接口按用户隔离"])
    # 已完成的加固收口应与 README_EN 口径一致。
    _assert_present("README.md", ["加固收口（已完成）"])


# ── 批次六十九：分块口径不得回退为「语义分块」 ──────────────────────
# 实现是确定性字符 n-gram 哈希边界检测（semantic_chunker.py），不是神经语义
# 模型。文档/演示如写裸「语义分块」或 "semantic chunking" 而不带词法哈希 /
# 非神经限定语，就是把实现说得比真实能力更强 —— 静态门禁直接红。
_SEMANTIC_CHUNK_CLAIM_FILES = (
    "README.md",
    "README_EN.md",
    "docs/USER_GUIDE.md",
    "docs/USER_GUIDE_EN.md",
    "docs/product-definition.md",
    "backend/app/api/v1/endpoints/demo.py",
)
_SEMANTIC_CHUNK_CLAIM_RE = re.compile(r"语义分块|semantic\s+chunk(?:ing|er)?", re.IGNORECASE)
_SEMANTIC_CHUNK_QUALIFIER_RE = re.compile(
    r"词法哈希|非神经|not\s+neural|lexical[- ]hash|not\s+a\s+neural"
    r"|deterministic\s+character\s+n-gram",
    re.IGNORECASE,
)
# 文件名/代码路径不是能力声明，扫描时先剥掉（否则 `semantic_chunker.py` 误报）。
_SEMANTIC_CHUNKER_FILENAME_RE = re.compile(r"semantic_chunker\.py", re.IGNORECASE)


def _bare_semantic_chunking_lines(text: str) -> list[int]:
    """返回含未限定语义分块声明的行号（1-based）。"""
    violations: list[int] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = _SEMANTIC_CHUNKER_FILENAME_RE.sub("", line)
        if _SEMANTIC_CHUNK_CLAIM_RE.search(stripped) and not _SEMANTIC_CHUNK_QUALIFIER_RE.search(
            line
        ):
            violations.append(lineno)
    return violations


def test_user_guides_do_not_advertise_dead_workflow_nodes():
    """批次六十九评审：USER_GUIDE 中英不得再把 TTS/router/通用 LLM 当可用节点。"""
    _assert_absent(
        "docs/USER_GUIDE.md",
        [
            "知识库检索（`tool_search`）、语音合成（`tool_tts`）",
            "条件分支（`condition`）、智能路由（`router`）",
        ],
    )
    _assert_absent(
        "docs/USER_GUIDE_EN.md",
        [
            "knowledge retrieval (`tool_search`), TTS (`tool_tts`)",
            "condition, smart router",
        ],
    )
    _assert_present("docs/USER_GUIDE.md", ["隐藏三类不可用节点", "condition=auto"])
    _assert_present("docs/USER_GUIDE_EN.md", ["hides three unusable nodes", "condition=auto"])


def test_semantic_chunking_claims_are_qualified():
    """变异守护：把文档回退为裸「语义分块」必须红。"""
    problems: list[str] = []
    for rel in _SEMANTIC_CHUNK_CLAIM_FILES:
        path = _REPO_ROOT / rel
        assert path.is_file(), f"扫描目标缺失: {rel}"
        for lineno in _bare_semantic_chunking_lines(path.read_text(encoding="utf-8")):
            problems.append(f"{rel}:{lineno}")
    assert not problems, (
        "以下位置把分块写成裸「语义分块/semantic chunking」："
        f"{problems}；必须明确为词法哈希边界分块 / 非神经语义（实现见 "
        "backend/app/services/semantic_chunker.py）"
    )

    # 判别力自检：当前标准写法通过，裸声明/英文裸声明/无限定语全部红。
    assert _bare_semantic_chunking_lines("分块边界检测是词法哈希边界分块（非神经语义模型）") == []
    assert _bare_semantic_chunking_lines("`semantic_chunker.py` 是文件名，不是声明") == []
    assert _bare_semantic_chunking_lines("系统支持语义分块、混合检索") == [1]
    assert _bare_semantic_chunking_lines("The system supports semantic chunking.") == [1]


def test_batch80_truth_corrections():
    """批次八十文档真实性门禁：过时/危险口径写回即红。

    覆盖 SECRET_KEY 实际用途、AGENTS 基线/迁移 head/计数、在线采样仍为
    管理员端点捕获、多 Agent 恢复边界、引用 runbook 迁移 head。
    """
    _assert_present(
        "deploy/README.md",
        ["会被代码消费", "MFA secret", "工作流触发器 secret", "轮换会导致既有密文不可解密"],
    )
    _assert_absent("deploy/README.md", ["当前未被代码消费"])
    _assert_present("docs/USER_GUIDE.md", ["回退加密密钥来源", "轮换会使既有密文不可解密"])
    _assert_absent("docs/USER_GUIDE.md", ["目前只承担「非空启动校验」"])
    _assert_present(
        "docs/USER_GUIDE_EN.md",
        ["fallback encryption-key source", "makes existing ciphertexts undecryptable"],
    )
    _assert_absent(
        "docs/USER_GUIDE_EN.md", ["currently only enforces the non-empty startup contract"]
    )

    _assert_present(
        "AGENTS.md",
        [
            "`5bb72971`",
            "`086_identity_reliability`",
            "86 个",
            "47 个文件",
            "59 条路由记录/54 具名",
            "启动即持久化完整计划的全部节点",
        ],
    )
    _assert_absent(
        "AGENTS.md", ["`0c246544`", "`084_multi_agent_orchestration`", "业务服务（85 个）"]
    )

    _assert_present(
        "CHANGELOG.md", ["POST /evaluation/sampling/capture", "没有** chat/agent/workflow/worker"]
    )
    _assert_absent("CHANGELOG.md", ["采集真实 run"])
    for locale in _LOCALES:
        _assert_present(locale, ["POST /evaluation/sampling/capture"])
    _assert_absent("frontend/src/locales/zh.ts", ["产生符合条件的运行 / 对话 / Agent / 工作流请求"])

    _assert_present(
        "docs/reliability/citation-rollout.md",
        ["086_identity_reliability", "python -m alembic current        # 期望 086"],
    )
    _assert_absent("docs/reliability/citation-rollout.md", ["迁移 head 保持 `085_approval_ledger`"])
    _assert_present("README.md", ["批次八十起启动即持久化完整计划节点"])
    _assert_present("README_EN.md", ["since batch 80 the full plan is persisted at start"])
