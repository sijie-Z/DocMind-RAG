"""Pytest 配置与公共 fixture。"""

import faulthandler
import os
import sys

# Fix sys.path: ensure .venv-test packages take priority over leaked hermes venv
# (hermes venv's pydantic_core is incompatible with this Python version)
_VENV_TEST = os.path.join(os.path.dirname(__file__), "..", ".venv-test", "Lib", "site-packages")
_VENV_TEST = os.path.abspath(_VENV_TEST)
if os.path.isdir(_VENV_TEST):
    for _p in list(sys.path):
        if "hermes-agent" in _p:
            sys.path.remove(_p)
    if _VENV_TEST not in sys.path:
        sys.path.insert(0, _VENV_TEST)

import pytest
from fastapi.testclient import TestClient

# 在导入 app 之前设置测试环境变量，避免 Settings validator 报错
# tiktoken 的 BPE 缓存（issue #164 起随仓库携带，见 backend/docker/tiktoken_cache/）。
# 不指过去的话，tiktoken 首次 get_encoding() 会去公网下载：受限网络下拿不到 →
# 静默降级成启发式计数 → 依赖「精确计数」的用例（如 test_agent_loop_wiring 的
# 超预算压缩）会随环境时红时绿。指到仓库内的缓存后，测试对网络封闭、结果稳定。
_TIKTOKEN_CACHE = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "docker", "tiktoken_cache")
)

_TEST_ENV = {
    "SECRET_KEY": "test-secret-key-for-pytest-only-32chars!",
    "JWT_SECRET_KEY": "test-jwt-secret-key-for-pytest-only!",
    "DATABASE_URL": "mysql+aiomysql://root:root@localhost:3306/test_db",
    "REDIS_HOST": "localhost",
    "REDIS_PORT": "6379",
    "ELASTICSEARCH_HOSTS": '["http://localhost:9200"]',
    "KAFKA_BOOTSTRAP_SERVERS": "localhost:9092",
    "MINIO_ENDPOINT": "localhost:9000",
    "DEEPSEEK_API_KEY": "test-key",
    "EMBEDDING_API_KEY": "test-key",
    "ENABLE_RATE_LIMIT": "false",
    "ENABLE_MONITORING": "false",
    "ENABLE_SCHEDULER": "false",
    "PROMETHEUS_ENABLED": "true",
    "SANDBOX_MODE": "ast",  # force AST sandbox in tests (no Docker dependency)
    # issue #508：Deep-analysis guard 在测试进程默认关闭——既有用例（#480 续传/
    # #301 落库/#475 命令等）刻意覆盖 /chat/stream 的 legacy useAgent 分支；
    # guard 自身的生产语义由 tests/api/test_chat_stream.py 显式开启后钉住。
    "CHAT_DEEP_ANALYSIS_GUARD": "false",
    # issue #510：调用级 JSONL 在生产默认开启；测试里默认关闭，避免用例把
    # backend/logs/llm_calls.jsonl 写成大文件。需要验证 JSONL 的用例自行
    # monkeypatch settings 打开并指向 tmp_path（见 test_llm_call_jsonl.py）。
    "LLM_CALL_LOG_ENABLED": "false",
    # 批次七十五复审：PDF 子进程隔离在单测里默认关闭，保留既有
    # pdfplumber/pypdfium2 monkeypatch 测试缝；隔离路径由专门用例显式开启。
    "DOCUMENT_PDF_ISOLATION_ENABLED": "false",
}
if os.path.isdir(_TIKTOKEN_CACHE):
    _TEST_ENV["TIKTOKEN_CACHE_DIR"] = _TIKTOKEN_CACHE

# 应用测试环境变量
for k, v in _TEST_ENV.items():
    os.environ.setdefault(k, v)

# 单测阻塞看门狗（PR #861）：CI 的 3.11 腿曾因跨测试状态导致 lifespan/MCP 用例
# 在事件循环中永久等待，白耗整个 job 时限（当时 120 分钟）且没有现场。每个用例开始前装入
# faulthandler 定时器，180s 未结束即打印全部线程栈并退出进程；用例结束（含全部
# fixture teardown）后取消。不改变任何断言/超时语义，只把无限等待收敛为有栈
# 可查的快速失败。
_TEST_WATCHDOG_SECONDS = 180


@pytest.fixture(autouse=True)
def _test_hang_watchdog():
    dump_target = sys.__stderr__ if sys.__stderr__ is not None else sys.stderr
    faulthandler.dump_traceback_later(_TEST_WATCHDOG_SECONDS, exit=True, file=dump_target)
    try:
        yield
    finally:
        faulthandler.cancel_dump_traceback_later()


@pytest.fixture(autouse=True)
def _reset_llm_breaker():
    """隔离全局熔断器（issue #242）：executor 的 `_LLM_BREAKER` 是进程级单例
    （生产正确：一个进程一份、跨请求累积）。但测试进程里，注入失败的用例会把
    它打到 OPEN，污染后续用例的 LLM 调用路径——每个用例前后复位，保证用例间
    行为与接线前一致。"""
    from app.agent import executor as _ex_mod

    _ex_mod._LLM_BREAKER._reset()
    yield
    _ex_mod._LLM_BREAKER._reset()


@pytest.fixture(autouse=True)
def _reset_acl_generation():
    """隔离 ACL 代次的进程内回退计数，避免换序执行相互污染。"""
    from app.rag import cache as _cache_mod

    before = dict(_cache_mod._ACL_GENERATION_LOCAL)
    _cache_mod._ACL_GENERATION_LOCAL.clear()
    try:
        yield
    finally:
        _cache_mod._ACL_GENERATION_LOCAL.clear()
        _cache_mod._ACL_GENERATION_LOCAL.update(before)


@pytest.fixture(autouse=True)
def _reset_quota_caches():
    """隔离批次六十七的进程内预算快照/告警键缓存。

    服务是模块级单例；不同用例复用相同 organization_id 的内存库，缓存若跨
    用例存活会让「刚写入的用量」被旧快照遮住。生产语义由写入路径显式失效
    保证，测试进程另在用例边界清空。
    """
    from app.services.organization_settings_service import reset_quota_caches

    reset_quota_caches()
    try:
        yield
    finally:
        reset_quota_caches()


@pytest.fixture(scope="session")
def client():
    """创建 FastAPI TestClient（session 级别复用）。"""
    from app.main import app

    return TestClient(app)
