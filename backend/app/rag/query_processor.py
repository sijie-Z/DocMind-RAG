"""Query processing — intent classification, query rewrite, HyDE generation."""

import json
import logging
import re
from typing import Literal

from app.core.config import settings
from app.core.llm_failfast import LLMUnreachableError, create_chat_completion
from app.core.llm_gateway import gateway_chat_completion
from app.core.llm_usage import record_response_usage
from app.core.prometheus import RAG_QUERY_REWRITE_TOTAL

logger = logging.getLogger(__name__)

QueryIntent = Literal[
    "factual", "procedural", "list", "definition", "comparison", "causal", "summary", "other"
]
QueryComplexity = Literal["simple", "medium", "complex"]
RetrievalStrategy = Literal["keyword_only", "hybrid", "hybrid_hyde", "vector_only"]


class QueryComplexityClassifier:
    """Classifies query complexity to adapt retrieval strategy (Adaptive RAG).

    - simple:  keyword-only search (fast, no embedding calls)
    - medium:  hybrid keyword + vector (default)
    - complex: hybrid + HyDE + multi-rewrite (full pipeline)
    """

    COMPLEXITY_SIGNALS = {
        "high": [
            "对比",
            "比较",
            "区别",
            "优缺点",
            "分析",
            "评估",
            "综合",
            "总结",
            "为什么",
            "原因",
            "影响",
            "趋势",
            "策略",
            "方案",
            "建议",
            "compare",
            "analyze",
            "evaluate",
            "synthesize",
            "trade-off",
        ],
        "medium": [
            "如何",
            "怎么",
            "步骤",
            "流程",
            "有哪些",
            "列出",
            "解释",
            "how",
            "explain",
            "list",
            "describe",
            "define",
        ],
    }

    @classmethod
    def classify(cls, query: str) -> QueryComplexity:
        q = query.strip().lower()
        if not q:
            return "simple"

        # Length signal: very short queries are usually simple lookups
        if len(q) <= 8:
            return "simple"

        # Check complexity signals
        high_hits = sum(1 for w in cls.COMPLEXITY_SIGNALS["high"] if w in q)
        medium_hits = sum(1 for w in cls.COMPLEXITY_SIGNALS["medium"] if w in q)

        if high_hits >= 2 or (high_hits >= 1 and len(q) > 40):
            return "complex"
        if medium_hits >= 1 or high_hits >= 1 or len(q) > 30:
            return "medium"
        return "simple"

    @classmethod
    def get_strategy(cls, query: str) -> RetrievalStrategy:
        complexity = cls.classify(query)
        return {
            "simple": "keyword_only",
            "medium": "hybrid",
            "complex": "hybrid_hyde",
        }[complexity]


# ── issue #225（决策文档第 7 条・默认 A）：search_mode 显式覆盖自动路由 ─────────
# 公开模式名（API 字段 SearchMode 的取值）⇄ 内部策略名的单一事实源。
# 此前 REST 端点接受 search_mode 却从不传到检索层（knowledge_service 与
# rag_service 门面两处静默丢弃），「换个模式再试」是无效动作——本映射把
# 显式模式变成对本次请求检索臂组合的强制覆盖；None/缺省保持自动路由。
SEARCH_MODE_TO_STRATEGY: dict[str, RetrievalStrategy] = {
    "keyword": "keyword_only",
    "vector": "vector_only",  # 仅向量臂；与显式 hybrid 一致不跑 HyDE（enable_hyde=False）
    "hybrid": "hybrid",  # 显式 hybrid = 两臂 + RRF（不含 HyDE；HyDE 是自动路由给复杂查询的增强）
}
STRATEGY_TO_SEARCH_MODE: dict[str, str] = {
    "keyword_only": "keyword",
    "vector_only": "vector",
    "hybrid": "hybrid",
    "hybrid_hyde": "hybrid",  # 公开粒度：hybrid_hyde 仍是「混合搜索（+可选 HyDE 增强）」
}


def resolve_retrieval_strategy(query: str, search_mode: str | None = None) -> RetrievalStrategy:
    """本次检索实际采用的策略：显式 search_mode 覆盖自动路由；None 走分类器。

    未知字符串按「未提供」处理（回落自动路由）——API 边界由 SearchMode 枚举
    校验（非法值 422），此处只是内部调用方的防御口径，不引入第二套校验。
    """
    if search_mode:
        forced = SEARCH_MODE_TO_STRATEGY.get(search_mode)
        if forced is not None:
            return forced
    return QueryComplexityClassifier.get_strategy(query)


def effective_search_mode(query: str, search_mode: str | None = None) -> str:
    """本次请求实际生效的公开模式名（响应回显口径 = 生效语义，issue #225）。

    - 显式模式：即所传值；
    - 自动路由：按顶层查询的路由结果映射（simple→keyword；medium/complex→hybrid）。
      注意：复合查询分解后各子查询独立路由，公开粒度均为上述三值之一，回显取
      顶层查询的路由档位。
    """
    if search_mode in SEARCH_MODE_TO_STRATEGY:
        return search_mode
    return STRATEGY_TO_SEARCH_MODE[QueryComplexityClassifier.get_strategy(query)]


# ── issue #194：boost 字段单一事实源（只允许 ES mapping 中真实存在的字段） ──
# 历史配置给 9 个 mapping / 索引写入都不存在的意图字段加权（title /
# list_content / definition / comparison / pros_cons / reason / result /
# summary / conclusion）：multi_match 对未映射字段的加权恒为 0，是「看起来
# 按意图调权、实际全部空气」的死配置，还误导排查者反复去调这些不存在的权重。
# 白名单收敛为 mapping（app/core/elasticsearch.py::_knowledge_index_mapping）
# 中真实存在、且索引期有/将有写入方的字段：
#   content / chunk_text / filename —— 索引期已在写（doc_processor）；
#   section_title —— mapping 已就绪，顶层写入由 #188（并行批次）落地，
#   落地前该项仍为 0 分，保留是为了 #188 合入后无需再改本表。注意其
#   mapping 当前是裸 text（standard 分析器）：#188 写入中文标题时应评估
#   切到 cjk，否则中文标题会按单字匹配，1.8 权重可能引入噪声。
# 不变式：每个意图的 boost 字段 ⊆ BOOSTABLE_FIELDS ⊆ mapping.properties，
# 由 tests/unit/test_issue194_boost_fields.py 钉住（只能保证「字段存在且
# 有加权」，不能证明索引期确有写入方——写侧覆盖随 #188 的验收补齐）。
BOOSTABLE_FIELDS: frozenset[str] = frozenset({"content", "chunk_text", "filename", "section_title"})


class QueryIntentClassifier:
    """Classifies query intent to optimize retrieval strategy."""

    INTENT_PATTERNS: dict[QueryIntent, list[str]] = {
        "factual": [
            "是谁",
            "是什么",
            "在哪",
            "什么时候",
            "第几",
            "多少时间",
            "长度",
            "面积",
            "人口",
        ],
        "procedural": ["如何", "怎么", "怎样", "步骤", "流程", "操作", "方法", "过程", "操作步骤"],
        "list": ["有哪些", "有什么", "列出", "哪些", "名单", "列表", "罗列"],
        "definition": ["什么是", "定义", "含义", "意思", "概念", "解释"],
        "comparison": ["区别", "不同", "比较", "差异", "对比", "哪一个好", "优缺点"],
        "causal": ["为什么", "原因", "结果", "导致", "因此", "所以", "由于"],
        "summary": ["总结", "概括", "摘要", "概述", "要点", "核心内容"],
    }

    @classmethod
    def classify(cls, query: str) -> QueryIntent:
        q = query.lower().strip()
        scores: dict[str, float] = {intent: 0.0 for intent in cls.INTENT_PATTERNS}
        for intent, patterns in cls.INTENT_PATTERNS.items():
            for pattern in patterns:
                if pattern in q:
                    scores[intent] += 1.0
        if max(scores.values()) == 0:
            return "other"
        return max(scores, key=scores.get)

    # issue #194：意图 → 字段加权。字段必须存在于 ES mapping 且被索引期写入，
    # 否则就是「加权空气」——新增字段前先确认写入方并同步 BOOSTABLE_FIELDS。
    _INTENT_BOOST_FIELDS: dict[QueryIntent, list[str]] = {
        "factual": ["chunk_text^2", "content^2"],
        "procedural": ["chunk_text^2", "content^2", "section_title^1.8"],
        "list": ["chunk_text^1.5", "content^1.5"],
        "definition": ["chunk_text^2", "content^2"],
        "comparison": ["chunk_text^2", "content^2"],
        "causal": ["chunk_text^2", "content^2"],
        "summary": ["chunk_text^1.5", "content^1.5"],
        "other": ["chunk_text^2", "content^2", "filename^1.2"],
    }

    @classmethod
    def get_boost_fields(cls, intent: QueryIntent) -> list[str]:
        """按意图返回 multi_match 的字段加权；字段必须是 mapping 的真实属性。

        #194：只使用 ``BOOSTABLE_FIELDS`` 中的字段。历史实现里的 9 个意图
        字段（title/definition/comparison/...）在 mapping 与索引写入中都不
        存在，ES 对它们的加权恒为 0——那是死配置，不是「按意图调权」。

        运行时守卫：意图表若被改出白名单，宁可不加权也不下发未映射字段
        （同时告警，便于在测试之外也暴露配置漂移）。若某意图的字段**全部**
        被守卫剔除，回落到安全默认字段——multi_match 的 ``fields`` 不能为空
        （ES 侧会拒绝空字段列表）。
        """
        specs = cls._INTENT_BOOST_FIELDS.get(intent, cls._INTENT_BOOST_FIELDS["other"])
        fields: list[str] = []
        for spec in specs:
            name = spec.split("^", 1)[0]
            if name in BOOSTABLE_FIELDS:
                fields.append(spec)
            else:
                logger.warning(
                    "#194: boost 字段 %r 不在 BOOSTABLE_FIELDS 中，已忽略（检查 ES mapping/索引写入）",
                    name,
                )
        if not fields:
            logger.warning("#194: intent=%r 的 boost 字段全部不在白名单，回落到默认字段", intent)
            fields = ["chunk_text^2", "content^2"]
        return fields


def extract_query_terms(query: str, limit: int | None = 12) -> list[str]:
    """Extract meaningful terms from query (bigrams for CJK, words for Latin).

    limit：返回上限（默认 12，既有调用方行为不变）；``None`` = 不截断。
    #208 Phase 2 环 C：keyword 臂的语料术语表选择需要「先拿到全部候选项、
    再按术语表成员优先取舍」，因此提供不截断出口（`retriever._keyword_arm_terms`）。
    """
    q = (query or "").strip().lower()
    if not q:
        return []
    cjk_segments = re.findall(r"[一-鿿]+", q)
    raw_terms = []
    for seg in cjk_segments:
        for i in range(len(seg) - 1):
            gram = seg[i : i + 2]
            if gram not in raw_terms:
                raw_terms.append(gram)
    en_terms = re.findall(r"[a-z0-9]{2,}", q)
    for t in en_terms:
        if t not in raw_terms:
            raw_terms.append(t)
    stop_words = {
        "请",
        "帮我",
        "一下",
        "关于",
        "如何",
        "怎么",
        "什么",
        "是什么",
        "可以",
        "这个",
        "那个",
        "因为",
        "所以",
        "如果",
        "但是",
        "而且",
        "或者",
        "也是",
        "还是",
        "并且",
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "is",
        "are",
        "was",
        "be",
        "have",
        "has",
        "had",
        "do",
        "does",
        "did",
        "will",
        "would",
        "could",
    }
    terms = [t for t in raw_terms if t.strip() and len(t) >= 2 and t not in stop_words]
    return terms if limit is None else terms[:limit]


def rewrite_query_candidates(query: str) -> list[str]:
    """Lightweight local query rewrite (no LLM call)."""
    candidates: list[str] = []
    q = (query or "").strip()
    if not q:
        return candidates

    # Truncate long queries
    if len(q) > 200:
        q = q[:197] + "..."

    candidates.append(q)

    # No-punctuation version
    no_punct = re.sub(r"[，。！？；：、,.!?;:]", " ", q)
    no_punct = re.sub(r"\s+", " ", no_punct).strip()
    if no_punct and no_punct != q:
        candidates.append(no_punct)

    # Stop-word removed version
    stop_words = {"请", "帮我", "一下", "关于", "如何", "怎么", "是什么", "什么是", "给我", "是否"}
    tokens = [t for t in re.split(r"\s+", no_punct or q) if t]
    filtered = " ".join(t for t in tokens if t not in stop_words)
    if filtered and filtered not in candidates:
        candidates.append(filtered)

    dedup = []
    for c in candidates:
        c = c.strip()
        if c and c not in dedup:
            dedup.append(c)
    rewrite_count = max(1, int(getattr(settings, "RAG_QUERY_REWRITE_COUNT", 4) or 4))
    dedup = dedup[:rewrite_count]
    if len(dedup) > 1:
        # 指标补埋（issue #242 第 10 条）：计数器此前全仓零调用点。
        # 语义 = 除原查询外新增的改写变体数（不是"又跑了一次检索"）。
        RAG_QUERY_REWRITE_TOTAL.inc(len(dedup) - 1)
    return dedup


async def rewrite_query_llm(query: str, openai_client, model: str) -> list[str]:
    """Use LLM to generate query expansion variants (via json_object mode)."""
    if not openai_client or not getattr(settings, "RAG_ENABLE_QUERY_REWRITE", True):
        return [query]
    try:
        prompt = (
            "作为搜索专家，请为用户的原始问题生成 3 个相关的搜索查询变体（中文）。"
            "返回 JSON 对象，queries 字段为字符串数组。"
            f"\n\n原始问题: {query}"
        )
        resp = await gateway_chat_completion(
            openai_client,
            # issue #467：连接阶段短超时 + 连接类错误零重试（fast-fail）；
            # 读阶段仍受 RAG_QUERY_REWRITE_TIMEOUT_SECONDS（外层 wait_for 同值）约束。
            read_timeout=settings.RAG_QUERY_REWRITE_TIMEOUT_SECONDS,
            tier="utility",
            _transport=create_chat_completion,
            model=model,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.3,
            max_tokens=200,
            response_format={"type": "json_object"},
        )
        # H-05：检索期 LLM 调用必须计入组织预算（source=rag_retrieval）。
        await record_response_usage(resp, model=model)
        content = resp.choices[0].message.content or ""
        parsed = json.loads(content)
        queries = parsed.get("queries") or parsed.get("variants") or parsed.get("results") or []
        if isinstance(queries, list) and len(queries) >= 1:
            results = [query]
            for q in queries:
                key = str(q).strip()
                if key and key not in results:
                    results.append(key)
            return results[:4]
        return [query]
    except LLMUnreachableError as e:
        # issue #467：连接级不可达——立即降级为原始查询，不再等满改写超时。
        logger.warning(f"LLM query rewrite unreachable (fast-fail): {e}")
        return [query]
    except Exception as e:
        logger.warning(f"LLM query rewrite failed: {e}")
        return [query]


async def decompose_query(
    query: str, openai_client, model: str, max_subqueries: int = 4
) -> list[str]:
    """Decompose a complex query into focused sub-questions for multi-perspective RAG.

    Uses json_object response mode to avoid regex fragility.
    Each sub-question targets a distinct dimension of the original query.
    """
    if not openai_client:
        return [query]
    try:
        prompt = (
            "你是一个查询分解专家。请将用户的复杂问题拆解为多个聚焦的子问题，"
            "每个子问题关注原问题的一个独立维度（如：定义、原因、影响、方案、数据等）。\n"
            f"要求：拆分为 2 到 {max_subqueries} 个子问题，每个子问题独立可检索，"
            "彼此覆盖不同方面。\n"
            "返回 JSON 对象，sub_questions 字段为字符串数组。"
            f"\n\n用户问题: {query}"
        )
        resp = await gateway_chat_completion(
            openai_client,
            # issue #467：调用方（pipeline）外层 wait_for 已有 30s 量级预算；
            # 这里的 read_timeout 与流式生成同源，连接阶段另由短超时兜底，
            # 端点不可达时立即降级为原始查询（不等满外层预算）。
            read_timeout=float(settings.AI_STREAM_TIMEOUT),
            tier="utility",
            _transport=create_chat_completion,
            model=model,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.3,
            max_tokens=300,
            response_format={"type": "json_object"},
        )
        # H-05：查询分解的 provider usage 必须先记账，JSON 解析失败也不例外
        # （tokens 已真实消耗）。记账是旁路，失败不影响分解结果。
        await record_response_usage(resp, model=model)
        content = resp.choices[0].message.content or ""
        parsed = json.loads(content)
        subqueries = (
            parsed.get("sub_questions") or parsed.get("subquestions") or parsed.get("queries") or []
        )
        if isinstance(subqueries, list) and len(subqueries) >= 1:
            seen = {query.lower().strip()}
            result = [query]
            for sq in subqueries:
                key = str(sq).strip().lower()
                if key and key not in seen:
                    result.append(str(sq).strip())
                    seen.add(key)
            return result[:max_subqueries]
        return [query]
    except LLMUnreachableError as e:
        # issue #467：连接级不可达——立即降级为原始查询。
        logger.warning(f"Query decomposition unreachable (fast-fail): {e}")
        return [query]
    except Exception as e:
        logger.warning(f"Query decomposition failed: {e}")
        return [query]


async def generate_hyde_doc(query: str, intent: QueryIntent, openai_client, model: str) -> str:
    """Generate a hypothetical document for HyDE retrieval."""
    if not openai_client:
        return ""
    templates = {
        "factual": "请提供一个准确的事实性回答，包含具体的数值、日期或名称。50-100字。",
        "procedural": "请按步骤说明操作流程，使用数字序号。50-100字。",
        "list": "请列出相关要点，每个要点简洁明了。50-100字。",
        "definition": "请给出清晰的定义，包含关键特征和例子。50-100字。",
        "comparison": "请从多个维度对比分析，列出异同点。50-100字。",
        "causal": "请说明原因和可能的结果/影响。50-100字。",
        "summary": "请给出简明扼要的总结，包含核心要点。50-100字。",
        "other": "请提供一段事实性的简短回答。50-100字。",
    }
    template = templates.get(intent, templates["other"])
    try:
        prompt = (
            f"请为以下问题写一段理想的回答。\n要求：{template}\n"
            f"这段回答将用于向量检索，请尽可能使用专业术语和核心关键词。\n\n问题: {query}"
        )
        resp = await gateway_chat_completion(
            openai_client,
            # issue #467：HyDE 是可选增强，读预算与 retriever 外层 wait_for 一致；
            # 连接阶段短超时 + 不可达负缓存保证死端点不再等满 1.5s。
            read_timeout=1.5,
            tier="utility",
            _transport=create_chat_completion,
            model=model,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.3,
            max_tokens=300,
        )
        # H-05：HyDE 也是检索期真实 LLM 成本面，同样归因到 rag_retrieval。
        await record_response_usage(resp, model=model)
        return resp.choices[0].message.content or ""
    except LLMUnreachableError as e:
        # issue #467：连接级不可达——立即跳过 HyDE。
        logger.warning(f"HyDE generation unreachable (fast-fail): {e}")
        return ""
    except Exception as e:
        logger.warning(f"HyDE generation failed: {e}")
        return ""


async def generate_multi_hyde_docs(
    query: str, intent: QueryIntent, openai_client, model: str, num_docs: int = 2
) -> list[str]:
    """Generate multiple HyDE documents from different perspectives."""
    if not openai_client:
        return []
    perspectives_map = {
        "factual": ["官方定义视角", "数据统计视角", "实际案例视角"],
        "procedural": ["步骤概览视角", "细节说明视角", "注意事项视角"],
        "list": ["完整清单视角", "优先级视角"],
        "definition": ["概念定义视角", "特征描述视角"],
        "comparison": ["共同点视角", "差异点视角"],
        "causal": ["直接原因视角", "深层原因视角"],
        "summary": ["核心结论视角", "关键要点视角"],
        "other": ["概述视角", "细节视角"],
    }
    perspectives = perspectives_map.get(intent, perspectives_map["other"])[:num_docs]
    try:
        docs = []
        for perspective in perspectives:
            prompt = (
                f"从【{perspective}】的角度，为以下问题提供一个理想的回答。\n"
                f"要求：50-80字，事实性表述，用于向量检索。\n\n问题: {query}"
            )
            resp = await gateway_chat_completion(
                openai_client,
                read_timeout=float(settings.RAG_QUERY_REWRITE_TIMEOUT_SECONDS),
                tier="utility",
                _transport=create_chat_completion,
                model=model,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.4,
                max_tokens=200,
            )
            await record_response_usage(resp, model=model)
            content = resp.choices[0].message.content or ""
            if content:
                docs.append(content)
        return docs
    except Exception as e:
        logger.warning(f"Multi-HyDE generation failed: {e}")
        return []
