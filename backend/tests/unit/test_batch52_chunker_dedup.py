"""批次五十二：去除语义窗口二次 embedding + 每 chunk 恰好一次 embedding。

实现契约：
- ``semantic_chunker`` 边界检测使用本地确定性 hashing 向量，**不导入/不调用**
  远程 embedding 服务（旧实现先嵌入滑动窗口，随后 doc_processor 再嵌入最终
  chunk——同一内容两遍模型调用）；
- 最终 chunk 的正式向量仍由 ``doc_processor`` 每块恰好生成一次（含上下文
  摘要前缀，检索质量口径不变）。

变异点：把 ``semantic_chunker`` 的窗口 embedding 调用加回来 → 第一个用例红；
让 ``_get_embeddings`` 对每块调用两次 → 流水线用例红。
"""

import pytest

import app.services.semantic_chunker as sc_mod
from app.services.semantic_chunker import SemanticChunker, _local_embedding


@pytest.mark.asyncio
async def test_semantic_chunker_never_calls_embedding_service():
    assert not hasattr(sc_mod, "embedding_service"), (
        "semantic_chunker 不得再持有 embedding 服务引用（双 embedding 根因）"
    )

    from app.services.embedding_service import embedding_service

    async def forbidden(_texts):
        raise AssertionError("语义窗口不得调用远程 embedding")

    original = embedding_service.get_embeddings
    embedding_service.get_embeddings = forbidden
    try:
        text = "".join(
            [
                "数据安全管理制度要求各部门建立数据分类分级台账并定期复核更新。" * 12,
                "今天天气晴朗，公园里的花开得正好，游客纷纷拍照留念并在草坪上野餐。" * 12,
                "数据库备份必须每日执行并保留三十天历史副本，异地副本需加密保存。" * 12,
                "周末的足球比赛吸引了大量观众到场观看，球场周边交通一度十分拥堵。" * 12,
            ]
        )
        chunks = await SemanticChunker().split_text(text)
    finally:
        embedding_service.get_embeddings = original

    assert len(chunks) >= 2, "本地向量仍应在主题切换处产生语义断点"
    assert all(chunk["text"].strip() for chunk in chunks)


@pytest.mark.asyncio
async def test_each_final_chunk_embedded_exactly_once(monkeypatch):
    """parse（分块）→ processor（向量化）全链路：每个 chunk 恰好一次。"""
    from app.services import document_parser as parser_mod
    from app.worker import doc_processor as proc_mod

    async def no_summary(_text):
        return "测试摘要"

    monkeypatch.setattr(parser_mod.document_service, "_generate_summary", no_summary)

    text = (
        "第一条 总则\n"
        "为规范公司数据安全管理工作，保障数据在全生命周期内的保密性、完整性与可用性，"
        "依据国家有关法律法规并结合公司实际，制定本数据安全管理制度，全体员工均应严格遵守。\n"
        "本制度所称数据，是指公司在生产经营活动中收集、存储、传输和处理的全部电子与纸质信息记录，"
        "包括客户资料、合同文本、财务凭证、研发文档以及生产运营数据等全部信息资产。\n"
        "第二条 数据分类\n"
        "公司数据根据敏感程度和影响范围划分为公开数据、内部数据、机密数据三个等级，"
        "不同等级对应不同的访问审批流程、加密存储要求和对外提供限制，任何部门不得擅自降级使用。\n"
        "各部门应当在每年第一季度完成本部门数据资产盘点，并将分类分级结果报信息安全部备案，"
        "逾期未完成盘点的部门将被暂停新增数据系统的上线审批权限。\n"
        "第三条 安全责任\n"
        "信息安全部负责本制度的组织实施、监督检查与年度评审，业务部门负责人对本部门数据安全负直接责任，"
        "并将数据安全指标纳入年度绩效考核体系。\n"
        "发生数据泄露事件时，发现人应当立即报告信息安全部，并在二十四小时内提交书面事件说明，"
        "信息安全部应当在事件处置结束后组织复盘并更新风险清单。\n"
        "公司每年至少组织一次全员数据安全应急演练，演练结果纳入部门年度安全考核。"
    )
    chunks = await parser_mod.document_service._create_contextual_chunks(text)
    assert len(chunks) == 3
    chunk_texts = [c["chunk_text"] for c in chunks]

    calls: list[list[str]] = []

    async def spy(texts):
        calls.append(list(texts))
        return [[float(i)] for i in range(len(texts))]

    monkeypatch.setattr(proc_mod.embedding_service, "get_embeddings", spy)
    vectors = await proc_mod.DocumentProcessor()._get_embeddings(chunk_texts)

    assert len(calls) == 1, "整篇文档只允许一次批量 embedding 调用"
    assert len(calls[0]) == len(chunks), "输入条数必须等于 chunk 数（每块恰好一次）"
    assert calls[0] == [t.replace("\n", " ") for t in chunk_texts]
    assert len(vectors) == len(chunks)


@pytest.mark.asyncio
async def test_clause_document_chunking_stable_without_remote_embeddings():
    text = (
        "第一条 适用范围\n"
        "本制度适用于公司全体员工、劳务派遣人员以及为公司提供服务的全部外部合作方，"
        "合作方应当在入场前签署数据保密协议并接受不少于两小时的数据安全专项培训。\n"
        "本制度同样适用于公司所有信息系统、办公终端、移动设备以及承载数据的第三方云服务，"
        "任何未纳入清单管理的存储介质不得用于存放公司数据。\n"
        "外部合作方离场时应当完成数据清退证明，并由对接部门负责人签字确认。\n"
        "第二条 数据分级\n"
        "公司数据分为公开、内部、机密三个等级，机密数据必须加密存储并限制访问人员范围，"
        "访问记录至少保留三年以备内部审计和外部监管检查。\n"
        "数据等级发生变更时，应当由原审批人复核并在数据资产台账中同步记录变更原因与生效时间，"
        "未经复核的降级操作一律视为违规。\n"
        "新建信息系统上线前必须完成数据分级评审，未通过评审的系统不得接入生产环境。\n"
        "第三条 责任主体\n"
        "信息安全部负责制度落实、监督检查与事件响应，各业务部门负责人承担本部门数据安全直接责任，"
        "并将制度执行情况纳入季度管理评审。\n"
        "对违反本制度造成数据泄露或重大风险的单位和个人，公司将依据情节轻重追究相应责任。\n"
        "本制度自发布之日起施行，原有相关规定与本制度不一致的，以本制度为准。\n"
        "本制度由信息安全部负责解释。"
    )
    chunks = await SemanticChunker().split_text(text)

    assert len(chunks) == 3
    assert [c["metadata"]["section_title"].split()[0] for c in chunks] == [
        "第一条",
        "第二条",
        "第三条",
    ]
    assert all(c["metadata"].get("start_pos") is not None for c in chunks)


def test_local_embeddings_are_deterministic_normalized_and_similarity_sane():
    a1 = _local_embedding("数据安全管理制度要求备份")
    a2 = _local_embedding("数据安全管理制度要求备份")
    b = _local_embedding("周末足球比赛观众很多")

    assert a1 == a2
    assert abs(sum(v * v for v in a1) ** 0.5 - 1.0) < 1e-9
    dot_similar = sum(
        x * y for x, y in zip(a1, _local_embedding("数据安全制度要求备份"), strict=True)
    )
    dot_different = sum(x * y for x, y in zip(a1, b, strict=True))
    assert dot_similar > dot_different


@pytest.mark.asyncio
async def test_blank_text_produces_no_chunks_and_no_work():
    chunker = SemanticChunker()
    assert await chunker.split_text("") == []
    assert await chunker.split_text("   \n\n  ") == []


def test_chunker_module_has_no_network_embedding_dependency():
    import inspect

    module_source = inspect.getsource(sc_mod)
    assert "embedding_service.get_embeddings" not in module_source
    assert "from app.services.embedding_service import" not in module_source
