"""确定性条款抽取与 V1↔V2 对齐（合同核验场景 Batch 3）。

口径（与 ``_scratch/orchestration/audit_contract_review_gap_20261027.md`` 对齐）：

- 只从 ``DocumentChunk.original_text``（``text_provenance=parser_original``）读取；
  文档未索引/无分块/混有 legacy 时分析显式拒绝，绝不把不完整输入当全量；
- 只抽取四个固定核验项的**文本事实**：期限值/单位（工作日/自然日/月）、起算
  事件、验收/发票前提、例外/暂缓/另有约定/交叉引用；无法确定时标
  ``ambiguous``/``not_found``，绝不猜值；
- 抽取前统一做版式归一（NFKC、去空白、去页码噪声），但证据 quote 始终保存
  原始原文；日期片段（2025年3月/3月15日）与保修/质保/审核等非付款期限
  一律不作为账期候选；
- 对齐 = 文本事实 + 归一化主条款文本哈希：事实不同 → modified；事实相同但
  文本变化（否定/主体/限定语）→ modified；事实与文本相同、条号变化 →
  renumbered；完全相同 → unchanged；无法判定/扫描截断 → unidentified；
- 条款/事件的先后顺序不产生事实差异（按集合比较，仅顺序变化 → unchanged）；
  moved 类型 v1 不产出；排除语境只在期限所在分句及其相邻分句的付款回退中
  生效（「付款方逾期，30 天内应支付货款」这类跨分句排除属已知边界）；交货动词
  与「付款后 N 天内交货」类复合语序、宽限期/质保金期限同句属 v1 已登记
  边界（见 tests 中 xfail / 保守 ambiguous 用例）；
- 纯规则实现：不调用 LLM、不访问网络、不依赖 ES；同一输入重复运行结果一致；
- 主条款以 candidate 证据快照落库（已存在的同一 item/side/chunk 不重复写入，
  不触碰人工已选/角色）。
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import ConflictError
from app.models.document import Document, DocumentChunk, DocumentStatus
from app.models.review import ReviewCase, ReviewEvidence, ReviewItem
from app.rag.source_provenance import SourceProvenanceUnavailableError
from app.services.clause_refs import extract_clause_fields
from app.services.review_case_service import case_detail, ensure_candidate_evidence
from app.services.review_document_service import (
    MAX_EVIDENCE_SCAN_CHUNKS,
    chunk_original_text,
    get_review_meta,
    iter_chunks,
)
from app.services.review_explanation_service import derive_explanation, derive_severity
from app.services.review_rule_snapshot import resolve_case_rules

EXTRACTOR_VERSION = 1
ITEM_KEYS = ("payment_term", "start_condition", "acceptance_invoice", "exception")
# 人工/导出可判定的对齐结果（moved 需要版式位置语义，v1 不产出）。
CHANGE_TYPES = (
    "unchanged",
    "modified",
    "added",
    "removed",
    "renumbered",
    "unidentified",
)

PAYMENT_KEYWORDS = ("付款", "支付", "账期", "价款", "货款", "结算")
PAYMENT_ANCHOR_KEYWORDS = PAYMENT_KEYWORDS + ("结清", "付清", "清偿", "缴纳")
# 弱支付动词：必须带付款宾语（或其后直接结束/接后续动作）才算付款锚点，
# 「结清关系」「结清全部账目」「缴纳相关税费」不得靠动词本身吸成付款
# （评审 A D15 R2）。
_PAYMENT_WEAK_ANCHORS = ("结清", "付清", "清偿", "缴纳")
# 领域型非付款语境（税费/社保/往来账目…）。同义改写无法穷举（相关税费/
# 各项税费/税款/印花税），距离裁决遇到同义词就会回退，因此改为片段级否决：
# 只要与期限同片段且不是付款宾语的定语/括号注释，一律拒绝（评审 B N1、
# 评审 A N1）。
NON_PAYMENT_OBJECT_TERMS = (
    "税费",
    "税款",
    "税金",
    "印花税",
    "所得税",
    "附加税",
    "增值税",
    "社会保险",
    "社保",
    "公积金",
    "往来账目",
    "报销",
    "差旅",
    "诉讼费",
)
# 其它非付款期限语境：仍按「谁距离期限更近」裁决。
NON_PAYMENT_CONTEXT_NON_OBJECT = (
    "保修",
    "质保",
    "审核",
    "有效期",
    "保密期",
    "到期",
    "保证金",
    "押金",
    "逾期",
    "超过",
    "延迟",
    "超期",
    "违约",
    "滞纳",
    "罚息",
    "交货期",
    "交付期",
    "工期",
    "供货期",
    "装运期",
    "服务期",
    "质量保证",
    "供货周期",
    "合同期限",
    "合作期",
    "试用期",
    "租赁期",
)
NON_PAYMENT_CONTEXT = NON_PAYMENT_OBJECT_TERMS + NON_PAYMENT_CONTEXT_NON_OBJECT
# 「天」按自然日；单独「日」无法判定自然日/工作日 → ambiguous。
DURATION_RE = re.compile(r"(\d+)\s*(个)?\s*(工作日|自然日|日历日|天|日)")
MONTH_RE = re.compile(r"(\d+)\s*个\s*月")
# 中文数字月份（三个月 / 六个月）
CN_MONTH_RE = re.compile(r"([一二两三四五六七八九十百零〇]+)\s*个\s*月")
# 交付类事件：期限归属与屏蔽时视作“非付款”锚点。
DELIVERY_TERMS = ("交付", "交货", "供货", "安装", "发货")
# 中文数字期限（三十日 / 六十个工作日 / 一百零五天）
CN_DURATION_RE = re.compile(
    r"([一二两三四五六七八九十百零〇]+)\s*(个)?\s*(工作日|自然日|日历日|天|日)"
)
_CN_DIGITS = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}


def _cn_to_int(text: str) -> int | None:
    """中文数字转整数（覆盖 1–999 的常见合同写法）。"""
    text = text.replace("零", "").replace("〇", "")
    if not text:
        return None
    if "百" in text:
        head, _, tail = text.partition("百")
        hundreds = _CN_DIGITS.get(head, 1) if head else 1
        rest = _cn_to_int(tail) if tail else 0
        if hundreds is None or rest is None:
            return None
        return hundreds * 100 + rest
    if "十" in text:
        head, _, tail = text.partition("十")
        tens = _CN_DIGITS.get(head, 1) if head else 1
        units = _CN_DIGITS.get(tail, 0) if tail else 0
        if tens is None or units is None:
            return None
        return tens * 10 + units
    return _CN_DIGITS.get(text)


SENTENCE_SPLIT_RE = re.compile(r"[。；;！!？?\n]+")
FRAGMENT_SPLIT_RE = re.compile(r"[，,、]")
UNIT_MAP = {"工作日": "workday", "自然日": "day", "日历日": "day", "天": "day"}
START_EVENTS = (
    "收到发票",
    "收到对账单",
    "对账无误",
    "对账无异议",
    "验收合格",
    "货物交付",
    "交付验收",
    "签署之日",
    "生效之日",
    "开票",
    # 政府采购/工程示范文本的高频起算写法（D11，公开范本抽查）。
    "合同签订生效",
    "合同生效",
    "具备实施条件",
)
ACCEPTANCE_TERMS = ("验收合格", "对账单", "验收", "发票", "对账")
EXCEPTION_TERMS = (
    "不可抗力",
    "补充协议",
    "另行协商",
    "另行约定",
    "另有约定",
    "暂缓",
    "除外",
    "例外",
)
_EXCEPTION_TERM_PATTERN = "|".join(re.escape(term) for term in EXCEPTION_TERMS)
# 无冒号但标题形态明确：「第九条 例外 …」。付款条款「第三条 付款期限 除不可抗力外…」
# 不会命中（例外词不在条号之后）。
_NO_COLON_EXCEPTION_RE = re.compile(
    rf"^第[一二三四五六七八九十百零〇0-9]+条\s*(?:{_EXCEPTION_TERM_PATTERN})"
    r"(?:[\s:：，,。；;、]|$)"
)
# 「例外情形下的付款 / 不可抗力情况下的付款」：例外词作定语，属付款条款而非
# 独立例外条款。
_EXCEPTION_AS_PAYMENT_HEADING_RE = re.compile(
    rf"^第[一二三四五六七八九十百零〇0-9]+条\s*(?:{_EXCEPTION_TERM_PATTERN})"
    r"\s*(?:情形|情况)?\s*下?的?\s*[及与和、]?\s*"
    r"(?:[应预首分]?期?付款|应?支付|账期|价款|货款|结算)"
)
# 例外词后是标点、紧跟合同主语（「补充协议，甲方应…」）属正文，不是标题。
_EXCEPTION_BODY_SUBJECT_RE = re.compile(
    rf"^第[一二三四五六七八九十百零〇0-9]+条\s*(?:{_EXCEPTION_TERM_PATTERN})"
    r"\s*[，,。；;、]\s*"
    r"(?:[甲乙丙丁戊]方|双方|各方|任何一方|卖方|买方|供方|需方|承包人|发包人|"
    r"供应商|采购人|本合同|本协议)"
)
# 阈值语境：定义「逾期/超过 N 天」的违约条件时，期限不是账期。
THRESHOLD_CONTEXT = ("逾期", "超过", "延迟", "超期", "违约", "滞纳", "罚息")
CROSS_REF_RE = re.compile(
    r"(?:详见|见|依据|根据|按照|参照)(?:本合同|本协议)?"
    r"第[一二三四五六七八九十百零〇0-9]+条"
)
# 付款语境内的显式条款引用：「具体账期按第四条执行」「付款期限详见第五条」。
# 只认期限型短语（账期/付款期限/结算周期…），裸「付款/支付」会吞掉
# 「支付违约金按第九条」「按第四条约定支付货款」这类非期限引用；引用词前的
# 间隔不得跨句读与冒号，避免从条款标题横穿到远端子句。同一引用短语里的
# 并列/范围目标（第四条、第五条，第四条至第六条）整体跟随，不得只取第一个。
_PAYMENT_TERM_PHRASE = (
    r"(?:付款期限|支付期限|付款时间|支付时间|付款日期|支付日期|"
    r"付款节点|支付节点|付款安排|支付安排|结算期限|结算周期|结算时间|账期)"
)
_REF_VERB = r"(?:详见|参见|见|按照|按|依据|依照|根据|参照|以)"
_REF_CLAUSE = r"(?:本合同|本协议)?第[一二三四五六七八九十百零〇0-9]+条"
_REF_SERIES = r"(?:\s*(?:[、,，和及与]|以及|至)\s*第[一二三四五六七八九十百零〇0-9]+条)*"
_PAYMENT_REF_RE = re.compile(
    rf"(?:"
    rf"{_PAYMENT_TERM_PHRASE}[^。；;：:，,]{{0,6}}?{_REF_VERB}{_REF_CLAUSE}{_REF_SERIES}"
    rf"|{_PAYMENT_TERM_PHRASE}[:：]\s*(?:具体|应当|应|须|需|均|可)?\s*"
    rf"{_REF_VERB}{_REF_CLAUSE}{_REF_SERIES}"
    rf")"
)
_CLAUSE_NO_RE = re.compile(r"第([一二三四五六七八九十百零〇0-9]+)条")
_REF_RANGE_RE = re.compile(
    r"第([一二三四五六七八九十百零〇0-9]+)条\s*至\s*第([一二三四五六七八九十百零〇0-9]+)条"
)


@dataclass(frozen=True)
class Clause:
    """条款：text 为版式归一后的抽取文本，raw_text 为证据 quote 原文。"""

    chunk_id: str
    chunk_index: int
    text: str
    raw_text: str
    clause_no: list[int]
    section_no: list[str]
    page_number: int | None = None
    char_start: int | None = None
    char_end: int | None = None


def normalize_clause_text(text: str) -> str:
    """归一化空白/全半角/页码噪声；只服务抽取与文本对比，不改原文。"""
    value = unicodedata.normalize("NFKC", text)
    value = re.sub(r"第\s*\d+\s*页(?:\s*共\s*\d+\s*页)?", "", value)
    return re.sub(r"\s+", "", value)


# 比较文本事实时剥掉行首条号：仅条号变化记 renumbered，不记 modified。
_CLAUSE_NUMBER_PREFIX_RE = re.compile(r"^第[一二三四五六七八九十百零〇0-9]+条")


def _content_sha(clause: Clause) -> str:
    content = _CLAUSE_NUMBER_PREFIX_RE.sub("", clause.text, count=1)
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _matched_text_sha(clauses: list[Clause]) -> str:
    """命中条款集合的文本哈希（按集合，条款先后顺序不产生差异）。"""
    unique = {clause.chunk_id: clause for clause in clauses}
    return hashlib.sha256(
        "|".join(sorted(_content_sha(c) for c in unique.values())).encode()
    ).hexdigest()


_MASK = "\u0001"
_CONNECTOR_CHARS = set("并且及与、，,。；; \t\n") | {_MASK}


def _collapse_mask(text: str) -> str:
    out: list[str] = []
    prev_mask = False
    for ch in text:
        if ch in _CONNECTOR_CHARS:
            if not prev_mask:
                out.append(_MASK)
            prev_mask = True
        else:
            out.append(ch)
            prev_mask = False
    return "".join(out)


_HEADING_SPLIT_RE = re.compile(r"[:：]")


def _duration_owned_by_delivery(sentence: str, start: int, end: int) -> bool:
    """期限归属交付类事件时，不作为付款期限。

    「30天内交付货款」中的「交付货款」是付款动词短语，仍属付款；
    「10个工作日内交付，甲方随后付款」的 10 归交付（不作为付款 hit）。
    """
    after = sentence[end:]
    if re.search(r"交付(?:全部|首期|剩余|合同约定)?(?:货款|价款|款项)", after[:12]):
        return False
    delivery_index = min(
        (after.find(term) for term in DELIVERY_TERMS if term in after), default=None
    )
    payment_index = min(
        (after.find(keyword) for keyword in PAYMENT_ANCHOR_KEYWORDS if keyword in after),
        default=None,
    )
    if delivery_index is None:
        return False
    return payment_index is None or delivery_index < payment_index


def _mask_payment_durations(text: str) -> str:
    """只屏蔽“最近的语义锚点是付款词”的期限数字。

    依据锚点距离而非整句/整片段：`10个工作日内完成对账并在30天内支付货款` 中
    10 最近的是验收/对账词（保留），30 最近的是“支付”（屏蔽）；跨条款拼接、
    无逗号长句也不会把验收自己的期限一起吞掉。
    """
    matches = (
        list(DURATION_RE.finditer(text))
        + list(MONTH_RE.finditer(text))
        + list(CN_DURATION_RE.finditer(text))
        + list(CN_MONTH_RE.finditer(text))
    )
    mask_spans = sorted(
        {
            (match.start(), match.end())
            for match in matches
            if _nearest_anchor_is_payment(text, match.start(), match.end())
        }
    )
    if not mask_spans:
        return text

    parts: list[str] = []
    cursor = 0
    for start, end in mask_spans:
        if start < cursor:  # 与上一个屏蔽区间重叠（DURATION 已覆盖的情况）
            continue
        parts.append(text[cursor:start])
        parts.append(_MASK)
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


_CONTINUATION_SUBJECTS = (
    "甲方",
    "乙方",
    "丙方",
    "丁方",
    "戊方",
    "双方",
    "各方",
    "任何一方",
    "卖方",
    "买方",
    "供方",
    "需方",
    "承包人",
    "发包人",
    "供应商",
    "采购人",
)

# 连词后接通知/约定类动词时，付款只是被提及而非延续前一片段的谓语。
_CONTINUATION_INTERVENING_VERBS = (
    "通知",
    "告知",
    "提醒",
    "要求",
    "约定",
    "确认",
    "申请",
    "催告",
    "提交",
)


def _payment_continues_after_fragment(text: str, boundary_end: int, sentence_end: int) -> bool:
    """逗号后是否为“并/且/同时支付”式谓语延续。

    「完成对账，并支付货款」的付款期限可以跨逗号归付款；
    「完成验收，随后付款/付款/之后付款/再付款」是新谓语，不得回吸前一片段的期限；
    「完成验收，并由甲方支付货款 / 并提醒付款」连接新主语或通知类动词，
    期限只约束前一片段，同样不得跨逗号归付款。
    """
    tail = text[boundary_end:sentence_end].lstrip()
    if not tail:
        return False
    payment_positions = [
        tail.find(keyword) for keyword in PAYMENT_ANCHOR_KEYWORDS if keyword in tail
    ]
    if not payment_positions:
        return False
    pay_pos = min(payment_positions)
    if any(subject in tail[:pay_pos] for subject in _CONTINUATION_SUBJECTS):
        return False
    if tail[0] in "并且":
        lead = tail[1:pay_pos]
    elif tail.startswith("同时"):
        lead = tail[2:pay_pos]
    else:
        # 连词紧贴付款词（「核对无误并支付」）仍算延续。
        if pay_pos >= 1 and tail[pay_pos - 1] in "并且":
            return True
        return pay_pos >= 2 and tail[pay_pos - 2 : pay_pos] == "同时"
    return not any(verb in lead for verb in _CONTINUATION_INTERVENING_VERBS)


def _nearest_anchor_is_payment(text: str, start: int, end: int) -> bool:
    """判断期限之后的最近语义锚点是否为付款词（方向感知）。

    付款动词常隔“内向乙方/内完成/内安排”几个字（如「30个自然日内向乙方支付」），
    此时期限前紧邻的「验收合格」并不是它的归属；只有期限之后存在锚点时才由其
    决定归属，之后没有锚点才回看之前（覆盖「10天内起算」这类后置定义）。
    """
    # 连谓结构：期限之后、下一个期限之前若出现付款动词（且没有交付类词），
    # 该期限归付款（「30天内完成对账并支付」的 30 是付款期限）。
    next_starts: list[int] = []
    for pattern in (DURATION_RE, MONTH_RE, CN_DURATION_RE, CN_MONTH_RE):
        for match in pattern.finditer(text):
            if match.start() >= end:
                next_starts.append(match.start())
    # 付款动词必须与期限同句：后一句的「付款」不得把前一句的验收期限判成付款。
    sentence_end = len(text)
    boundary = SENTENCE_SPLIT_RE.search(text, end)
    if boundary:
        sentence_end = boundary.start()
    # 连谓付款动词必须与期限同片段：逗号/顿号后的「随后付款」不得回吸前一片段。
    fragment_end = len(text)
    fragment_boundary = FRAGMENT_SPLIT_RE.search(text, end)
    if fragment_boundary:
        fragment_end = fragment_boundary.start()
        if _payment_continues_after_fragment(text, fragment_boundary.end(), sentence_end):
            fragment_end = sentence_end
    span_end = min(next_starts + [sentence_end, fragment_end])
    span = text[end:span_end]
    if any(keyword in span for keyword in PAYMENT_ANCHOR_KEYWORDS) and not any(
        delivery in span for delivery in DELIVERY_TERMS
    ):
        return True

    after: list[tuple[int, int]] = []
    before: list[tuple[int, int]] = []
    for kind, terms in (
        (0, PAYMENT_ANCHOR_KEYWORDS),
        (1, START_EVENTS + ACCEPTANCE_TERMS + DELIVERY_TERMS),
    ):
        for term in terms:
            index = text.find(term)
            while index != -1:
                term_end = index + len(term)
                if index >= end:
                    after.append((index - end, kind))
                elif term_end <= start:
                    before.append((start - term_end, kind))
                index = text.find(term, term_end)
    pool = after if after else before
    if not pool:
        return False
    best = min(pool)  # 距离相同按付款优先（kind=0）
    return best[1] == 0


def _is_exception_article(clause: Clause) -> bool:
    """识别独立的例外条款：标题必须是例外主题（不含付款词），允许无冒号形态。

    - 有标题分隔符：「第九条 例外：…」标题含例外词且不含付款词；
    - 无冒号但标题形态明确：「第九条 例外 …」；
    - 「第三条 付款期限 除不可抗力外…」不命中（例外词不在条号之后）。
    """
    raw = clause.raw_text or clause.text
    # 先认明确的标题形态：「第X条 例外<分隔>…」。即便正文后面还有冒号（如
    # 「例外 因不可抗力导致付款延迟的：顺延30天」）也仍是独立例外条款；
    # 例外词作付款定语（含 及/与/和 连接）或分隔符后紧跟合同主语的属正文。
    if (
        _NO_COLON_EXCEPTION_RE.match(raw)
        and not _EXCEPTION_AS_PAYMENT_HEADING_RE.match(raw)
        and not _EXCEPTION_BODY_SUBJECT_RE.match(raw)
    ):
        return True
    parts = _HEADING_SPLIT_RE.split(clause.text, maxsplit=1)
    if len(parts) >= 2:
        heading = parts[0].split("\n", 1)[0][:40]
        if not any(keyword in heading for keyword in PAYMENT_KEYWORDS) and any(
            term in heading for term in EXCEPTION_TERMS
        ):
            return True
    return False


_LIABILITY_PREFIX_CUES = (
    "甲方",
    "乙方",
    "丙方",
    "双方",
    "任何一方",
    "卖方",
    "买方",
    "供方",
    "需方",
    "应支付",
    "应承担",
    "应当",
)

_LIABILITY_HEADING_TERMS = ("违约", "赔偿", "罚则")
_LIABILITY_SENTENCE_TERMS = ("违约", "赔偿", "罚则", "滞纳金", "罚息", "罚款")
_PENALTY_TERMS = (
    "违约金",
    "赔偿金",
    "滞纳金",
    "罚息",
    "罚款",
    "赔偿损失",
    "罚金",
    "赔偿款",
    "损失赔偿",
    "逾期利息",
    "律师费",
    "补偿金",
    "补偿款",
    "损失费",
    "抚慰金",
)
_PAYMENT_NOUNS = (
    "付款",
    "货款",
    "价款",
    "账期",
    "结算",
    "款项",
    "尾款",
    "进度款",
    "服务费",
    "预付款",
    "首付款",
    "余款",
    "合同总价",
    "总价",
    "金额",
    "费用",
    "全款",
    "工程款",
    "劳务费",
    "债务",
    "欠款",
)
# 罚则冒号/混合标签的付款定义必须含强付款宾语：单凭「费用/金额」不构成
# 付款子句（验收费用/差旅费用/社保费用 是费用用途，评审 B D15 R4）。
# 从 _PAYMENT_NOUNS 派生，避免手工白名单漏项（服务费曾漏掉，评审 B R4）。
_COLON_STRONG_PAYMENT_NOUNS = tuple(noun for noun in _PAYMENT_NOUNS if noun not in ("费用", "金额"))
_SUFFIX_LIABILITY_TERMS = (
    "违约",
    "赔偿",
    "罚",
    "滞纳",
    "利息",
    "律师费",
    "补偿",
    "抚慰金",
    "损失费",
)
_PAYMENT_VERBS = ("支付", "付款", "结算", "结清", "付清", "清偿", "缴纳")
_COLON_REJECT_TERMS = ("计算", "计收", "起算", "整改", "承担", "损失")
_LIABILITY_BOUNDARY_RE = re.compile(r"[，,、。；;！!？?\n]")
_LIABILITY_CONJUNCTION_RE = re.compile(
    r"(?:并且|以及|并|且|(?<![涉波触提普])及(?!时))"
    r"(?=[^，,。；;]{0,64}?(?:违约金|赔偿金|滞纳金|罚息|罚款|赔偿损失))"
)
_PAYMENT_CONJUNCTION_RE = re.compile(
    r"(?:并且|以及|并|且|(?<![涉波触提普])及(?!时))"
    r"(?=[^，,。；;]{0,64}?(?:付款|支付|账期|结算|价款|货款|款项|尾款|进度款|"
    r"服务费|预付款|首付款|余款|合同总价|总价|金额|费用|全款|工程款|劳务费|"
    r"债务|欠款|结清|付清|清偿|缴纳))"
)


def _heading_segment(raw_text: str) -> str:
    """取标题段（无冒号标题的兜底）：raw 首行、剥「第X条」与紧随冒号，
    按句读/空白切第一段；顿号保留，多主题标题不被截断。"""
    first_line = next((line for line in raw_text.splitlines() if line.strip()), "")
    body = _CLAUSE_NUMBER_PREFIX_RE.sub("", first_line, count=1).lstrip(":：").lstrip()
    return re.split(r"[:：，,。；;\s]+", body, maxsplit=1)[0][:80]


def _full_title(raw_text: str) -> str | None:
    """标题全文（可跨行、含顿号）：取第一个非「第X条后冒号」的分隔冒号之前。

    无分隔冒号、标题含句号/分号/逗号或过长（>120 字）时返回 None，避免
    把正文前言当标题（评审 A 长标题/正文冒号回归、评审 B D14 R1）。
    """
    if not raw_text:
        return None
    match = _CLAUSE_NUMBER_PREFIX_RE.match(raw_text)
    start = match.end() if match else 0
    if start < len(raw_text) and raw_text[start] in ":：":
        start += 1
    colon = _HEADING_SPLIT_RE.search(raw_text, start)
    if colon is None:
        return None
    head = raw_text[: colon.start()]
    if any(char in head for char in "。；;"):
        return None
    normalized = normalize_clause_text(head)
    body = _CLAUSE_NUMBER_PREFIX_RE.sub("", normalized, count=1).lstrip(":：").strip()
    if not body or len(body) > 120:
        return None
    # 逗号只在长前言（>80 字）时视为正文特征；短混合标题（违约责任，付款期限）
    # 仍按标题处理，避免整条被责任排除（评审 B D14 R2）。
    if len(body) > 80 and any(char in body for char in "，,"):
        return None
    if _is_liability_piece(body) and any(cue in body for cue in _LIABILITY_PREFIX_CUES):
        # 责任前缀（甲方逾期付款的，应支付违约金）不是标题：留给正文冒号切分。
        # 真实标题「逾期付款违约金」不含主语/谓语线索，仍按标题处理。
        return None
    return body


def _heading_end(text: str, heading_hint: str | None = None) -> int:
    """标题结束位置（含分隔冒号）。用 raw 标题 hint 定位；无 hint 返回 0。

    start/acceptance 哈希会先屏蔽付款期限，标题里的「30日」变成掩码，
    raw hint 可能失配；此时按当前文本重新提取标题（评审 B B2）。hint 只在
    紧邻「第X条」之后（前 20 字内）出现时才可信。
    """
    if not heading_hint:
        return 0
    index = text.find(heading_hint)
    if index == -1:
        heading_hint = _full_title(text)
        if not heading_hint:
            return 0
        index = text.find(heading_hint)
    if index == -1 or index > 20:
        return 0
    end = index + len(heading_hint)
    if text[end : end + 1] in ":：":
        end += 1
    return end


def _is_liability_article(clause: Clause) -> bool:
    """标题为违约/赔偿/罚则的条款：起算词是责任成立条件，不是付款起算。

    标题同时含付款语义（付款期限及违约责任 / 逾期付款违约金）时不排除，
    否则整条付款条款会被踢出起算（评审 B B1）；标题内的违约金片段与比例
    由 `_mask_liability_sentences` 在事件与哈希层屏蔽（评审 A 阻断 1）。
    无冒号标题用 raw 首行识别（评审 A 阻断 2）。
    """
    raw = clause.raw_text or clause.text
    heading = _full_title(raw) or _heading_segment(raw)
    if any(keyword in heading for keyword in PAYMENT_KEYWORDS):
        return False
    return any(term in heading for term in _LIABILITY_HEADING_TERMS)


def _is_liability_piece(piece: str) -> bool:
    """责任片段：同时出现责任词与违约金/赔偿类词，期限/起算不归付款或验收。"""
    return any(term in piece for term in _LIABILITY_SENTENCE_TERMS) and any(
        term in piece for term in _PENALTY_TERMS
    )


def _contains_duration(text: str) -> bool:
    return any(
        pattern.search(text) for pattern in (DURATION_RE, MONTH_RE, CN_DURATION_RE, CN_MONTH_RE)
    )


def _liability_colon_replacement(piece: str) -> str | None:
    """责任片段内「责任：付款/起算」正文冒号：屏蔽前缀、保留后缀。

    「应支付违约金：付款期限为验收合格后30天」的验收/付款子句必须保留；
    「违约金：按日万分之五」的后缀无付款/起算信息，整段仍屏蔽。
    """
    colon = _HEADING_SPLIT_RE.search(piece)
    if colon is None:
        return None
    suffix = piece[colon.end() :]
    if not suffix:
        return None
    head = piece[: colon.start()]
    # 责任头 + 罚则缴纳（「违约金：相关费用应在合同生效后10日内缴纳」）不得
    # 保留成付款子句；混合标签含严格付款关键词（「逾期付款违约金：…」）或
    # 冒号后定义付款期限（「违约金：付款期限为验收合格后30天」）时继续保留
    # （评审 A D15 R2/B3）。
    if (
        any(term in head for term in _PENALTY_TERMS)
        and not any(keyword in head for keyword in PAYMENT_KEYWORDS)
        and not any(
            term in suffix for term in ("付款期限", "付款时间", "付款方式", "付款条件", "账期")
        )
    ):
        return None
    # 必须同时有强付款名词与付款动词：仅起算事件/期限不构成付款子句
    # （罚则支付起算不得污染四项，评审 B D14 R6）；「费用/金额」等宽泛名词
    # 也不构成付款定义（验收费用/差旅费用/社保费用，评审 B D15 R4）。
    has_payment_context = any(noun in suffix for noun in _COLON_STRONG_PAYMENT_NOUNS) and any(
        verb in suffix for verb in _PAYMENT_VERBS
    )
    if not has_payment_context:
        return None
    if any(term in suffix for term in _PENALTY_TERMS):
        return None
    if any(term in suffix for term in _SUFFIX_LIABILITY_TERMS):
        return None
    if any(term in suffix for term in _COLON_REJECT_TERMS):
        return None
    return _MASK + colon.group(0) + suffix


def _has_nonpayment_object(text: str) -> bool:
    """付款谓语的宾语是否含真正的非付款对象（定语化排除词不算，评审 B N4）。"""
    return _object_exclusion_present(text)


def _leading_subject(prefix: str) -> str:
    """责任前缀开头的付款主体：主体变化必须能被文本哈希检出（评审 A S1）。"""
    stripped = prefix.lstrip()
    for subject in _CONTINUATION_SUBJECTS:
        if stripped.startswith(subject):
            return subject
    return ""


def _mask_liability_sentences(
    text: str,
    *,
    mask_leading_bare: bool = False,
    heading_hint: str | None = None,
    preserve_subject: bool = True,
) -> str:
    """按逗号/句读片段屏蔽责任片段（保留标题与付款片段）。

    整句屏蔽会吞掉同句内的付款义务（「…支付货款，逾期付款的按日支付违约
    金」），因此只在片段级替换：片段同时含责任词与违约金类词才屏蔽；同片段
    无标点连词（「支付货款并按日…违约金」）只屏蔽连词后的责任子句。
    mask_leading_bare=True 时，紧邻纯责任片段之前、且不含付款锚点/期限的过渡
    片段（如「合同生效后」）也屏蔽，供起算事件抽取使用。
    """
    head_end = _heading_end(text, heading_hint)
    head, body = text[:head_end], text[head_end:]

    pieces: list[tuple[int, int]] = []
    separators: list[str] = []
    cursor = 0
    for match in _LIABILITY_BOUNDARY_RE.finditer(body):
        pieces.append((cursor, match.start()))
        separators.append(match.group(0))
        cursor = match.end()
    pieces.append((cursor, len(body)))
    separators.append("")

    replacements: list[str] = []
    pure_liability: list[bool] = []
    for start, end in pieces:
        piece = body[start:end]
        if not _is_liability_piece(piece):
            replacements.append(piece)
            pure_liability.append(False)
            continue
        colon_replacement = _liability_colon_replacement(piece)
        if colon_replacement is not None:
            replacements.append(colon_replacement)
            pure_liability.append(False)
            continue
        conjunction = _LIABILITY_CONJUNCTION_RE.search(piece)
        if conjunction is None:
            # 反向语序：连词后是付款锚点（责任在前、付款在后）。
            conjunction = _PAYMENT_CONJUNCTION_RE.search(piece)
        prefix = piece[: conjunction.start()] if conjunction else ""
        suffix = piece[conjunction.end() :] if conjunction else ""
        prefix_is_payment = (
            any(noun in prefix for noun in _PAYMENT_NOUNS)
            and any(verb in prefix for verb in _PAYMENT_VERBS)
            and not any(term in prefix for term in _PENALTY_TERMS)
            and not _has_nonpayment_object(prefix)
        )
        suffix_is_payment = (
            any(noun in suffix for noun in _PAYMENT_NOUNS)
            and any(verb in suffix for verb in _PAYMENT_VERBS)
            and not any(term in suffix for term in _PENALTY_TERMS)
            and not any(term in suffix for term in _SUFFIX_LIABILITY_TERMS)
            and not _has_nonpayment_object(suffix)
        )
        if conjunction is not None and conjunction.start() > 0 and prefix_is_payment:
            # 同片段无标点连词：「支付货款并按日…违约金」只屏蔽连词后的责任子句。
            # 前缀本身含违约金/赔偿类词时（「支付违约金及赔偿损失」）整片段屏蔽，
            # 否则比例/金额变化会重新污染四项（评审 B B1）。
            replacements.append(prefix + _MASK)
            pure_liability.append(False)
        elif conjunction is not None and suffix_is_payment:
            # 反向语序：责任在前、付款在后（支付违约金并在验收合格后30天内付款）。
            # 付款主体留在掩码外，主体变化才可检出（起算/验收项不保留，避免
            # 主体变化把与付款无关的项也报 modified）。
            subject = _leading_subject(prefix) if preserve_subject else ""
            replacements.append(subject + _MASK + conjunction.group(0) + suffix)
            pure_liability.append(False)
        else:
            replacements.append(_MASK)
            pure_liability.append(True)

    if mask_leading_bare:
        for index in range(len(pieces) - 1):
            if not pure_liability[index + 1] or pure_liability[index]:
                continue
            fragment = body[pieces[index][0] : pieces[index][1]]
            if any(keyword in fragment for keyword in PAYMENT_ANCHOR_KEYWORDS):
                continue
            if _contains_duration(fragment):
                continue
            replacements[index] = _MASK

    parts: list[str] = [head]
    for index in range(len(pieces)):
        parts.append(replacements[index])
        parts.append(separators[index])
    return "".join(parts)


def _mask_item_noise(text: str, item_key: str, heading_hint: str | None = None) -> str:
    """屏蔽“属于其它核验项”的词元，避免共享条款的文本哈希互相污染。"""
    if item_key == "payment_term":
        text = _mask_liability_sentences(text, heading_hint=heading_hint)
        for term in sorted(START_EVENTS + ACCEPTANCE_TERMS, key=len, reverse=True):
            text = text.replace(term, _MASK)
        return _collapse_mask(text)
    if item_key in ("start_condition", "acceptance_invoice"):
        return _collapse_mask(
            _mask_liability_sentences(
                _mask_payment_durations(text),
                heading_hint=heading_hint,
                preserve_subject=False,
            )
        )
    # exception：不屏蔽任何期限——“顺延30天→15天”本身就是例外项的变化。
    return text


def _content_sha_for(clause: Clause, item_key: str) -> str:
    content = _CLAUSE_NUMBER_PREFIX_RE.sub("", clause.text, count=1)
    heading_hint = _full_title(clause.raw_text or clause.text)
    if item_key == "payment_term" and not any(
        keyword in clause.text for keyword in PAYMENT_KEYWORDS
    ):
        # 仅经引用纳入付款项的条款：起算词不屏蔽（否则 合同生效→合同签订生效
        # 会被付款屏蔽与起算不扫引用条款同时吞掉，评审 A B1）；验收词仍屏蔽，
        # 避免验收词变化把付款项一起报 modified（评审 B N7）。
        content = _mask_liability_sentences(content, heading_hint=heading_hint)
        for term in sorted(ACCEPTANCE_TERMS, key=len, reverse=True):
            content = content.replace(term, _MASK)
        content = _collapse_mask(content)
        return hashlib.sha256(content.encode("utf-8")).hexdigest()
    content = _mask_item_noise(content, item_key, heading_hint=heading_hint)
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _matched_text_sha_for(clauses: list[Clause], item_key: str) -> str:
    unique = {clause.chunk_id: clause for clause in clauses}
    return hashlib.sha256(
        "|".join(sorted(_content_sha_for(c, item_key) for c in unique.values())).encode()
    ).hexdigest()


def _clause_no_union(clauses: list[Clause]) -> list[int]:
    return sorted({number for clause in clauses for number in clause.clause_no})


def _locator_nos(facts: dict[str, Any]) -> list[int]:
    """对齐用的条款号集合：只取参与 payload 的条款（证据展示用的 union 另存）。"""
    return (
        facts.get("payload_clause_no")
        or facts.get("clause_no_union")
        or facts.get("clause_no")
        or []
    )


def _dedupe_terms(text: str, terms: tuple[str, ...]) -> list[str]:
    """同一条款里取最长命中词，避免「对账单」同时命中「对账」。"""
    matched = [term for term in terms if term in text]
    result: list[str] = []
    for term in matched:
        if any(term != other and term in other for other in matched):
            continue
        if term not in result:
            result.append(term)
    return result


def _primary_locator(clause: Clause) -> dict[str, Any]:
    return {
        "chunk_id": clause.chunk_id,
        "chunk_index": clause.chunk_index,
        "clause_no": list(clause.clause_no),
        "section_no": list(clause.section_no),
        "page_number": clause.page_number,
    }


def _iter_sentences(text: str):
    start = 0
    for match in SENTENCE_SPLIT_RE.finditer(text):
        yield text[start : match.start()]
        start = match.end()
    yield text[start:]


def _anchor_distance(sentence: str, start: int, end: int, anchors: tuple[str, ...]) -> int | None:
    """最近的锚点到 [start, end) 的字符距离；锚点在数字前后都算。"""
    best: int | None = None
    for anchor in anchors:
        index = sentence.find(anchor)
        while index != -1:
            anchor_start, anchor_end = index, index + len(anchor)
            if anchor_end <= start:
                distance = start - anchor_end
            elif anchor_start >= end:
                distance = anchor_start - end
            else:  # 理论上不会与纯数字区间重叠
                distance = 0
            if best is None or distance < best:
                best = distance
            index = sentence.find(anchor, index + 1)
    return best


def _iter_fragments(sentence: str):
    """按逗号/顿号切分句内片段，yield (片段文本, 起始偏移)。"""
    start = 0
    for match in FRAGMENT_SPLIT_RE.finditer(sentence):
        yield sentence[start : match.start()], start
        start = match.end()
    yield sentence[start:], start


def _adjacent_to_exclusion(fragment: str, start: int, end: int) -> bool:
    for exclusion in NON_PAYMENT_CONTEXT:
        index = fragment.find(exclusion)
        while index != -1:
            exclusion_start, exclusion_end = index, index + len(exclusion)
            if start <= exclusion_end + 1 and exclusion_start <= end + 1:
                # 定语化的领域排除词（含增值税的合同价款）不否决邻近付款锚点
                # （评审 B N4）。
                if exclusion in NON_PAYMENT_OBJECT_TERMS and _object_exclusion_is_modifier(
                    fragment, exclusion, exclusion_start, exclusion_end
                ):
                    index = fragment.find(exclusion, index + 1)
                    continue
                return True
            index = fragment.find(exclusion, index + 1)
    return False


# 领域排除词与付款名词之间的结构标记：出现其一说明付款名词是独立宾语，
# 而非排除词自身的复合中心语（「社保费用」不算，「含税费的合同价款」算）。
_EXCLUSION_HEAD_MARKERS = (
    "的",
    "并",
    "且",
    "同时",
    "和",
    "与",
    "及",
    "、",
    "以及",
    "所列",
    "凭",
    "根据",
    "按照",
    "依据",
    "按",
) + _PAYMENT_VERBS
_EXCLUSION_HEAD_WINDOW = 20
# 弱支付动词宾语的边界与窗口：宾语里没有付款名词即视为非付款（评审 A N3）。
_WEAK_OBJECT_STOPS = (
    "，",
    "。",
    "；",
    "：",
    "、",
    ",",
    ".",
    ";",
    ":",
    "!",
    "?",
    "！",
    "？",
    "（",
    "）",
    "(",
    ")",
    "\n",
    " ",
    "后",
    "前",
    "时",
    "并",
    "且",
)
_WEAK_OBJECT_WINDOW = 12


def _weak_anchor_object_ok(fragment: str, anchor_end: int) -> bool:
    """弱支付动词的宾语是否像付款宾语。

    「结清尾款」「付清后办理」可作付款锚点；「结清关系」「结清全部账目」
    「缴纳相关税费」的宾语没有付款名词，不得吸成付款（评审 A D15 R2）。
    """
    window = fragment[anchor_end : anchor_end + _WEAK_OBJECT_WINDOW]
    cut = len(window)
    for stop in _WEAK_OBJECT_STOPS:
        index = window.find(stop)
        if index != -1 and index < cut:
            cut = index
    obj = window[:cut]
    if not obj:
        return True
    object_term_hit = False
    for term in NON_PAYMENT_OBJECT_TERMS:
        index = obj.find(term)
        if index == -1:
            continue
        object_term_hit = True
        after = obj[index + len(term) :]
        for noun in _PAYMENT_NOUNS:
            nindex = after.find(noun)
            while nindex != -1:
                between = after[:nindex]
                if between == "的":
                    between = ""
                if any(marker in between for marker in _EXCLUSION_HEAD_MARKERS):
                    return True
                nindex = after.find(noun, nindex + 1)
    if object_term_hit:
        return False
    return any(noun in obj for noun in _PAYMENT_NOUNS)


def _inside_parentheses(fragment: str, start: int, end: int) -> bool:
    before = fragment[:start]
    open_index = max(before.rfind("（"), before.rfind("("))
    if open_index == -1:
        return False
    close_index = max(before.rfind("）"), before.rfind(")"))
    if close_index > open_index:
        return False
    return any(char in fragment[end:] for char in "）)")


def _payment_precedes(fragment: str, start: int) -> bool:
    """排除词前同片段是否已有付款谓语+宾语（「结清尾款并缴纳增值税」）。

    弱动词（结清/付清/清偿/缴纳）与强动词（支付/付款/结算）一视同仁：
    任一「付款动词+12 字内付款名词」序列都说明排除词只是并列义务；同一
    动词的每一次出现都要检查（「支付货款并支付相关税费」里最后一次支付的
    宾语为空，第一次的宾语是货款，评审 A D15 B1/R4）。
    """
    head = fragment[:start]
    for verb in _PAYMENT_VERBS:
        index = head.find(verb)
        while index != -1:
            object_tail = head[index + len(verb) : index + len(verb) + _WEAK_OBJECT_WINDOW]
            if any(noun in object_tail for noun in _PAYMENT_NOUNS):
                return True
            index = head.find(verb, index + 1)
    return False


def _object_exclusion_is_modifier(fragment: str, term: str, start: int, end: int) -> bool:
    """领域排除词只是付款宾语的定语/括号注释，而非期限的真正归属。"""
    if _inside_parentheses(fragment, start, end):
        return True
    # 同片段前文已有付款谓语+宾语（「结清尾款并缴纳增值税」）：排除词只是
    # 并列的另一项义务，期限仍归前文的付款谓语。
    if _payment_precedes(fragment, start):
        return True
    tail = fragment[end : end + _EXCLUSION_HEAD_WINDOW]
    for noun in _PAYMENT_NOUNS:
        index = tail.find(noun)
        while index != -1:
            between = tail[:index]
            # 「社会保险的费用」：的费用是排除词短语自身的中心语，不算付款宾语；
            # 「往来账目中的货款」的 中的 是结构标记，仍算定语化。
            if between == "的":
                between = ""
            if any(marker in between for marker in _EXCLUSION_HEAD_MARKERS):
                return True
            index = tail.find(noun, index + 1)
    return False


def _object_exclusion_present(fragment: str) -> bool:
    """片段内是否有真正的领域型非付款语境（税费/社保/往来账目…）。

    与期限同片段且未被付款宾语化的排除词一律否决（评审 B N1、评审 A N1）。
    """
    for term in NON_PAYMENT_OBJECT_TERMS:
        index = fragment.find(term)
        while index != -1:
            if not _object_exclusion_is_modifier(fragment, term, index, index + len(term)):
                return True
            index = fragment.find(term, index + 1)
    return False


_COLON_PAYMENT_DEFINITION_TERMS = ("付款期限", "付款时间", "付款方式", "付款条件", "账期")


def _penalty_colon_scope(fragment: str) -> bool:
    """责任头冒号后的期限归责任（「违约金：相关费用应在…缴纳」）。

    冒号前的标签段含责任/罚则词、且冒号后未定义强付款宾语/付款期限的，整
    片段期限不归付款；混合标题「逾期付款违约金：…」只有在冒号后含强付款
    宾语（货款/价款/合同总价…）时才不受此限（D14 回归教训；评审 A D15 R2、
    评审 B D15 R4）。
    """
    previous = 0
    for match in re.finditer(r"[:：]", fragment):
        label = fragment[previous : match.start()]
        previous = match.end()
        if not any(term in label for term in _PENALTY_TERMS):
            continue
        tail = fragment[match.end() :]
        # 混合标签（逾期付款违约金）只有在冒号后含强付款宾语时才是付款定义；
        # 仅「相关费用/验收费用…缴纳」仍按罚则处理（评审 B D15 R4）。
        if any(keyword in label for keyword in PAYMENT_KEYWORDS) and any(
            noun in tail for noun in _COLON_STRONG_PAYMENT_NOUNS
        ):
            continue
        if any(term in tail for term in _COLON_PAYMENT_DEFINITION_TERMS):
            continue
        return True
    return False


def _payment_anchor_distance(fragment: str, start: int, end: int) -> int | None:
    """最近的付款锚点距离。

    与排除锚点相邻的付款词不算（「逾期付款」）；与已跳过付款词相邻的复合词
    同样跳过（「逾期支付货款」里的「货款」），避免复合语境被任一近义词带回。
    """
    spans: list[tuple[int, int]] = []
    for anchor in PAYMENT_ANCHOR_KEYWORDS:
        index = fragment.find(anchor)
        while index != -1:
            spans.append((index, index + len(anchor)))
            index = fragment.find(anchor, index + 1)
    skipped = {
        (s0, s1)
        for s0, s1 in spans
        if _adjacent_to_exclusion(fragment, s0, s1)
        or (fragment[s0:s1] in _PAYMENT_WEAK_ANCHORS and not _weak_anchor_object_ok(fragment, s1))
    }
    changed = True
    while changed:
        changed = False
        for s0, s1 in spans:
            if (s0, s1) in skipped:
                continue
            if any(s0 <= k1 + 1 and k0 <= s1 + 1 for k0, k1 in skipped):
                skipped.add((s0, s1))
                changed = True
    best: int | None = None
    for s0, s1 in spans:
        if (s0, s1) in skipped:
            continue
        if s1 <= start:
            distance = start - s1
        elif s0 >= end:
            distance = s0 - end
        else:
            distance = 0
        if best is None or distance < best:
            best = distance
    return best


def _has_payment_anchor(fragment: str) -> bool:
    return _payment_anchor_distance(fragment, len(fragment), len(fragment)) is not None


def _duration_context_ok(sentence: str, start: int, end: int) -> bool:
    """期限只归属它所在的分句片段（中文「保修期为12个月，付款时扣留」
    里的付款动作不能把保修期认成账期）。

    - 片段内有付款锚点：与排除锚点（保修/逾期/违约…）按距离裁决，付款
      更近或没有排除锚点才接受——覆盖「收到发票后 30 天内支付」这类
      付款动词在数字之后的常见语序；
    - 片段内没有付款锚点：仅当上一分句有付款锚点且本片段没有排除锚点
      时接受（如「关于付款，期限为 30 天」）。
    """
    fragments = list(_iter_fragments(sentence))
    for index, (fragment, offset) in enumerate(fragments):
        fragment_end = offset + len(fragment)
        if not (start >= offset and end <= fragment_end):
            continue
        local_start, local_end = start - offset, end - offset
        if _object_exclusion_present(fragment) or _penalty_colon_scope(fragment):
            return False
        payment = _payment_anchor_distance(fragment, local_start, local_end)
        excluded = _anchor_distance(
            fragment, local_start, local_end, NON_PAYMENT_CONTEXT_NON_OBJECT
        )
        if payment is not None:
            if excluded is None:
                return True
            if payment < excluded:
                return True
            if payment == excluded:
                # 等距时区分语义：「到期后 30 天内付款」是付款截止期；
                # 「逾期 30 天支付」是违约条件，阈值语境等距时应拒绝。
                threshold = _anchor_distance(fragment, local_start, local_end, THRESHOLD_CONTEXT)
                return threshold is None or threshold > payment
            return False
        if excluded is not None:
            return False
        # 付款动作可以在相邻分句（中文常见：「…后 30 日内，向乙方支付…」）。
        previous_text = fragments[index - 1][0] if index > 0 else ""
        next_text = fragments[index + 1][0] if index + 1 < len(fragments) else ""
        return _has_payment_anchor(previous_text) or _has_payment_anchor(next_text)
    return False


def _is_date_fragment(text: str, start: int, unit_raw: str) -> bool:
    """排除日期片段：2025年3月、3月15日中的「3月」「15日」。"""
    before = text[:start].rstrip()
    if unit_raw == "月":
        return before.endswith("年")
    if unit_raw in ("日", "天"):
        return before.endswith("月") or before.endswith("年")
    return False


def _clause_number(raw: str) -> int | None:
    raw = raw.strip()
    if raw.isdigit():
        return int(raw)
    return _cn_to_int(raw)


def _reference_numbers(text: str) -> list[int]:
    """引用短语里的全部条款号（含 第X条至第Y条 的区间展开）。"""
    numbers: list[int] = []
    for match in _CLAUSE_NO_RE.finditer(text):
        number = _clause_number(match.group(1))
        if number is not None:
            numbers.append(number)
    for match in _REF_RANGE_RE.finditer(text):
        start = _clause_number(match.group(1))
        end = _clause_number(match.group(2))
        if start is None or end is None or not 0 < end - start <= 20:
            continue
        numbers.extend(range(start, end + 1))
    return list(dict.fromkeys(numbers))


def _payment_reference_clauses(
    clauses: list[Clause], payment_clauses: list[Clause]
) -> tuple[list[Clause], bool]:
    """付款条款显式引用其它条款时，把被引用条款纳入付款期限抽取（只跟一层）。

    仅跟随付款语境同片段的引用；目标必须是本文件内的非例外条款，且未被
    付款关键词直接命中（后者本来就在抽取范围内）。同一短语的并列/范围目标
    全部跟随；引用了不存在的条款号时返回 unresolved=True，付款期限无法完整
    判定，调用方须降级 ambiguous（不得只报第一个目标的值）。
    """
    by_no: dict[int, Clause] = {}
    for clause in clauses:
        for number in clause.clause_no or []:
            by_no.setdefault(int(number), clause)
    known = {clause.chunk_id for clause in payment_clauses}
    referenced: list[Clause] = []
    unresolved = False
    for clause in payment_clauses:
        for match in _PAYMENT_REF_RE.finditer(clause.text):
            for target_no in _reference_numbers(match.group(0)):
                target = by_no.get(target_no)
                if target is None:
                    unresolved = True
                    continue
                if target.chunk_id in known or _is_exception_article(target):
                    continue
                known.add(target.chunk_id)
                referenced.append(target)
    return referenced, unresolved


# 被引用条款里，期限后若接动作谓语（完成验收/开具发票/提交对账单/赔偿…），
# 期限约束的是该动作，不是付款：引用路径必须拒绝（宁漏不猜）。
_REFERENCED_ACTION_VERBS = (
    "完成",
    "开具",
    "提交",
    "审批",
    "用印",
    "发起",
    "办理",
    "提出",
    "通知",
    "归档",
    "签署",
    "盖章",
    "赔偿",
    "整改",
    "维修",
    "安装",
    "调试",
    "培训",
    "出具",
    "申请",
    "催告",
    "履行",
    "确认",
    "对账",
    "验收",
    "开票",
    "交货",
    "交付",
    "供货",
    "发货",
)


def _referenced_duration_ok(sentence: str, start: int, end: int) -> bool:
    """被显式引用的条款没有付款锚点，引用本身提供付款语境。

    排除两类：保修/逾期等非付款语境片段；期限后接动作谓语（完成验收、
    开具发票、提交对账单…）——此时期限约束动作而非付款。
    """
    for fragment, offset in _iter_fragments(sentence):
        if start >= offset and end <= offset + len(fragment):
            local_start, local_end = start - offset, end - offset
            if _object_exclusion_present(fragment) or _penalty_colon_scope(fragment):
                return False
            if (
                _anchor_distance(fragment, local_start, local_end, NON_PAYMENT_CONTEXT_NON_OBJECT)
                is not None
            ):
                return False
            tail = fragment[local_end:]
            return not any(verb in tail for verb in _REFERENCED_ACTION_VERBS)
    return False


def extract_payment_term(clauses: list[Clause]) -> dict[str, Any]:
    # 标题为「例外」的独立条款归 exception 项：其顺延期限不参与付款基线判定。
    payment_clauses = [
        c
        for c in clauses
        if any(k in c.text for k in PAYMENT_KEYWORDS)
        and not _is_exception_article(c)
        and not _is_liability_article(c)
    ]
    referenced_clauses, unresolved_reference = _payment_reference_clauses(clauses, payment_clauses)
    referenced_ids = {clause.chunk_id for clause in referenced_clauses}

    def _context_ok(clause: Clause, sentence: str, start: int, end: int) -> bool:
        if _duration_context_ok(sentence, start, end):
            return True
        return clause.chunk_id in referenced_ids and _referenced_duration_ok(sentence, start, end)

    hits: list[dict[str, Any]] = []
    for clause in payment_clauses + referenced_clauses:
        for sentence in _iter_sentences(clause.text):
            for match in DURATION_RE.finditer(sentence):
                unit_raw = match.group(3)
                if not _context_ok(clause, sentence, match.start(), match.end()):
                    continue
                if _is_date_fragment(sentence, match.start(), unit_raw):
                    continue
                hits.append(
                    {
                        "value": int(match.group(1)),
                        "unit": UNIT_MAP.get(unit_raw),
                        "unit_raw": unit_raw,
                        "raw": match.group(0),
                        "_sentence": sentence,
                        "_start": match.start(),
                        "_end": match.end(),
                        "_clause": clause,
                    }
                )
            for match in MONTH_RE.finditer(sentence):
                if not _context_ok(clause, sentence, match.start(), match.end()):
                    continue
                if _is_date_fragment(sentence, match.start(), "月"):
                    continue
                if match.start() > 0 and sentence[match.start() - 1] in "第年月日同唯统数几千万":
                    continue
                if re.match(r"\s*\d+\s*[日号]", sentence[match.end() :]):
                    continue
                hits.append(
                    {
                        "value": int(match.group(1)),
                        "unit": "month",
                        "unit_raw": "月",
                        "raw": match.group(0),
                        "_sentence": sentence,
                        "_start": match.start(),
                        "_end": match.end(),
                        "_clause": clause,
                    }
                )
            for match in CN_MONTH_RE.finditer(sentence):
                value = _cn_to_int(match.group(1))
                if value is None:
                    continue
                if not _context_ok(clause, sentence, match.start(), match.end()):
                    continue
                if match.start() > 0 and sentence[match.start() - 1] in "第年月日同唯统数几千万":
                    continue
                # 「三月十五日」是日期，不是三个月期限。
                if re.match(
                    r"\s*(?:\d+|[一二三四五六七八九十]+)\s*[日号]", sentence[match.end() :]
                ):
                    continue
                hits.append(
                    {
                        "value": value,
                        "unit": "month",
                        "unit_raw": "月",
                        "raw": match.group(0),
                        "_sentence": sentence,
                        "_start": match.start(),
                        "_end": match.end(),
                        "_clause": clause,
                    }
                )
            for match in CN_DURATION_RE.finditer(sentence):
                value = _cn_to_int(match.group(1))
                unit_raw = match.group(3)
                if value is None:
                    continue
                if not _context_ok(clause, sentence, match.start(), match.end()):
                    continue
                if _is_date_fragment(sentence, match.start(), unit_raw):
                    continue
                # 同一日 / 唯一日期 / 统一日 / 数十日 / 一千二百 等复合词或
                # 约数里的数字不是期限，也不允许静默截半。
                if match.start() > 0 and sentence[match.start() - 1] in "第月年同唯统数几千万":
                    continue
                hits.append(
                    {
                        "value": value,
                        "unit": UNIT_MAP.get(unit_raw),
                        "unit_raw": unit_raw,
                        "raw": match.group(0),
                        "_sentence": sentence,
                        "_start": match.start(),
                        "_end": match.end(),
                        "_clause": clause,
                    }
                )
    hits = [
        hit
        for hit in hits
        if not _duration_owned_by_delivery(hit["_sentence"], hit["_start"], hit["_end"])
    ]
    if not hits:
        if unresolved_reference:
            # 引用了本文件不存在的条款：无法完整判定，不假装未识别。
            return {"status": "ambiguous", "reason": "reference_unresolved", "candidates": []}
        reason = "no_duration" if payment_clauses else "no_payment_clause"
        return {"status": "not_found", "reason": reason}
    ambiguous_units = [hit for hit in hits if hit["unit"] is None]
    distinct: list[dict[str, Any]] = []
    for hit in hits:
        # 单位已明确时按映射后单位去重（30天 / 30个自然日 是同一事实）；
        # 单位不明（「日」）保留原文单位参与去重，避免掩盖歧义。
        key = (
            (hit["value"], hit["unit"])
            if hit["unit"] is not None
            else (hit["value"], None, hit["unit_raw"])
        )
        if all(
            (
                (d["value"], d["unit"])
                if d["unit"] is not None
                else (d["value"], None, d["unit_raw"])
            )
            != key
            for d in distinct
        ):
            distinct.append(hit)
    matched_clauses = [hit["_clause"] for hit in hits]
    # 例外条款里的顺延期限归 exception 项：不参与付款基线（标题含例外词才排除，
    # 付款条款正文里出现「除外/另行约定」不会让整条付款文本失去主体/否定保护）。
    text_sha = _matched_text_sha_for(matched_clauses, "payment_term")
    clause_no_union = _clause_no_union(matched_clauses)
    if len(distinct) == 1 and not ambiguous_units and not unresolved_reference:
        hit = distinct[0]
        return {
            "status": "identified",
            "value": hit["value"],
            "unit": hit["unit"],
            "raw": hit["raw"],
            "text_sha256": text_sha,
            **_primary_locator(hit["_clause"]),
            "clause_no_union": clause_no_union,
        }
    reasons: list[str] = []
    if ambiguous_units:
        reasons.append("unit_unclear")
    if len(distinct) > 1:
        reasons.append("multiple_durations")
    if unresolved_reference:
        reasons.append("reference_unresolved")
    return {
        "status": "ambiguous",
        "reason": "+".join(reasons),
        "candidates": [
            {key: hit[key] for key in ("value", "unit", "unit_raw", "raw")} for hit in distinct
        ],
        "text_sha256": text_sha,
        **_primary_locator(distinct[0]["_clause"]),
        "clause_no_union": clause_no_union,
    }


def _non_overlapping_events(text: str, events: tuple[str, ...]) -> set[str]:
    """同一处文字命中多个事件时只保留一个（「合同生效之日起」不应同时是
    合同生效 + 生效之日）；按起点优先、同起点取较长者。"""
    spans: list[tuple[int, int, str]] = []
    for event in events:
        start = text.find(event)
        while start != -1:
            spans.append((start, start + len(event), event))
            start = text.find(event, start + 1)
    spans.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    kept: list[tuple[int, int, str]] = []
    for span in spans:
        start, end, _ = span
        if any(start < kept_end and kept_start < end for kept_start, kept_end, _ in kept):
            continue
        kept.append(span)
    return {name for _, _, name in kept}


def extract_start_condition(clauses: list[Clause]) -> dict[str, Any]:
    # 独立例外条款里的起算事件是顺延条件，不是付款起算条件本身；
    # 违约/赔偿条款里的起算词是责任成立条件，同样不是付款起算。
    payment_clauses = [
        c
        for c in clauses
        if any(k in c.text for k in PAYMENT_KEYWORDS)
        and not _is_exception_article(c)
        and not _is_liability_article(c)
    ]
    events: list[dict[str, Any]] = []
    for clause in payment_clauses:
        clause_events = _non_overlapping_events(
            _mask_liability_sentences(
                clause.text,
                mask_leading_bare=True,
                heading_hint=_full_title(clause.raw_text or clause.text),
                preserve_subject=False,
            ),
            START_EVENTS,
        )
        for event in START_EVENTS:
            if event in clause_events and all(e["event"] != event for e in events):
                events.append({"event": event, "_clause": clause, **_primary_locator(clause)})
    if not events:
        reason = "no_start_event" if payment_clauses else "no_payment_clause"
        return {"status": "not_found", "reason": reason}
    first = events[0]
    locator = {
        key: first[key]
        for key in ("chunk_id", "chunk_index", "clause_no", "section_no", "page_number")
    }
    matched_clauses = [event["_clause"] for event in events]
    return {
        "status": "identified",
        "events": [event["event"] for event in events],
        "text_sha256": _matched_text_sha_for(matched_clauses, "start_condition"),
        **locator,
        "clause_no_union": _clause_no_union(matched_clauses),
    }


def _heading_contains(clause: Clause, terms: tuple[str, ...]) -> bool:
    """条款标题是否命中给定术语；标题必须有冒号分隔。

    用 `_full_title` 取完整标题（可跨行、含顿号），不再按顿号切首段——
    「交付、验收与付款」这类多主题标题下验收词仍在标题内（评审 A 回退 3）。
    """
    heading = _full_title(clause.raw_text or clause.text)
    if not heading:
        return False
    return any(term in heading for term in terms)


def _primary_term_hit(
    hits: list[dict[str, Any]],
    term_clauses: list[Clause],
    terms: tuple[str, ...],
) -> Clause:
    """静态主证据（无变化/无法判定时的回退）：标题命中优先，否则首个命中。

    变化项由 `refine_primary_locator` 在拿到两侧事实后指向实际变化条款；
    静态路径不再做概念重定向（未变化项指向标题条款才是用户期望的证据）。
    """
    heading_clauses = [clause for clause in term_clauses if _heading_contains(clause, terms)]
    return heading_clauses[0] if heading_clauses else hits[0]["_clause"]


def refine_primary_locator(
    item_key: str,
    base_facts: dict[str, Any],
    revised_facts: dict[str, Any],
    change_type: str,
    *,
    base_clauses: list[Clause],
    revised_clauses: list[Clause],
) -> None:
    """差异感知的主证据修正：该项确有变化时，把主定位指向“它的视角下文本
    实际变化”的那一条；无变化/无法判定时保留静态回退（标题/概念）结果。

    对验收/起算项，付款期限等噪音已被按项屏蔽，因此“付款天数变化”不会把
    主证据吸到付款条款；而“发票/对账新增”“验收期限变化”会把主证据移到真正
    变化的那一条。对付款项，起算/验收词元已屏蔽，主体/否定变化仍可检测。
    """
    if change_type not in ("modified", "added", "removed"):
        return
    side = "base" if change_type == "removed" else "revised"
    facts = base_facts if side == "base" else revised_facts
    side_clauses = base_clauses if side == "base" else revised_clauses
    other_clauses = revised_clauses if side == "base" else base_clauses

    other_counts: dict[str, int] = {}
    for clause in other_clauses:
        digest = _content_sha_for(clause, item_key)
        other_counts[digest] = other_counts.get(digest, 0) + 1
    candidates: list[Clause] = []
    for clause in side_clauses:
        digest = _content_sha_for(clause, item_key)
        if other_counts.get(digest, 0) <= 0:
            candidates.append(clause)
    if item_key != "exception":
        # 独立例外条款归 exception 项：不能劫持验收/付款/起算的证据。
        candidates = [c for c in candidates if not _is_exception_article(c)]
    if not candidates:
        return

    allowed = set(facts.get("clause_no_union") or facts.get("clause_no") or [])
    if not allowed:
        # section-numbered / 无编号文档没有 clause_no 可收敛；保留静态回退，
        # 绝不在整篇里按“第一个变化条款”乱移主证据。
        return
    scoped = [clause for clause in candidates if set(clause.clause_no) & allowed]
    static_chunk = facts.get("chunk_id")
    if static_chunk and any(clause.chunk_id == static_chunk for clause in scoped):
        # 静态主证据本身就在变化候选里：它已经是“变化的那一条”，不要被更早的
        # 其它变化条款（如新增的前部例外条款）劫持。
        return
    chosen = (scoped or candidates)[0]
    locator = _primary_locator(chosen)
    for key in ("chunk_id", "chunk_index", "clause_no", "section_no", "page_number"):
        facts[key] = locator[key]


EXCEPTION_FILTERED_ITEMS = frozenset({"payment_term", "start_condition", "acceptance_invoice"})
"""需要跳过「例外/暂缓」条款的项。

这些项的语义是"主条款"：`例外：验收合格且发票齐全时另行付款` 里的付款字样不应成为
主付款/验收项的事实词元。**配置项不在此列** —— 通用关键词抽取器若继承这个过滤器，
只要命中文字出现在标题含「例外/暂缓/除外」的条款里就会被报成 not_found（假阴性）。
"""


def _collect_terms(
    clauses: list[Clause],
    terms: tuple[str, ...],
    item_key: str = "acceptance_invoice",
) -> dict[str, Any]:
    hits: list[dict[str, Any]] = []
    for clause in clauses:
        # 例外条款的术语归 exception 项：它的「验收合格/发票」是顺延条件，
        # 不应成为验收/起算项的事实词元（否则新增例外会误报 modified）。
        if item_key in EXCEPTION_FILTERED_ITEMS and _is_exception_article(clause):
            continue
        for term in _dedupe_terms(clause.text, terms):
            if all(hit["term"] != term for hit in hits):
                hits.append({"term": term, "_clause": clause, **_primary_locator(clause)})
    if not hits:
        return {"status": "not_found", "reason": "no_terms"}
    contributing_clauses = [hit["_clause"] for hit in hits]
    all_term_clauses = [
        clause
        for clause in clauses
        if any(term in clause.text for term in terms)
        and (item_key not in EXCEPTION_FILTERED_ITEMS or not _is_exception_article(clause))
    ]
    primary_clause = _primary_term_hit(hits, all_term_clauses, terms)
    # 验收项：同术语的第二条款也要参与变更检测（S1）；独立例外条款归例外项，
    # 不参与验收文本哈希（否则新增例外条款会误报验收 modified）。
    hash_clauses = contributing_clauses
    if item_key == "acceptance_invoice":
        hash_clauses = [c for c in all_term_clauses if not _is_exception_article(c)]
    return {
        "status": "identified",
        "terms": [hit["term"] for hit in hits],
        "text_sha256": _matched_text_sha_for(hash_clauses, item_key),
        **_primary_locator(primary_clause),
        "payload_clause_no": _clause_no_union(contributing_clauses),
        "clause_no_union": _clause_no_union(all_term_clauses),
    }


def extract_cross_refs(clauses: list[Clause]) -> list[str]:
    refs: list[str] = []
    for clause in clauses:
        for match in CROSS_REF_RE.finditer(clause.text):
            if match.group(0) not in refs:
                refs.append(match.group(0))
    return refs


def extract_acceptance_invoice(clauses: list[Clause]) -> dict[str, Any]:
    return _collect_terms(clauses, ACCEPTANCE_TERMS)


def extract_exception(clauses: list[Clause]) -> dict[str, Any]:
    facts = _collect_terms(clauses, EXCEPTION_TERMS, item_key="exception")
    refs = extract_cross_refs(clauses)
    facts["cross_refs"] = refs
    if facts["status"] == "identified" and refs:
        matched: dict[str, Clause] = {}
        for clause in clauses:
            if any(term in clause.text for term in facts.get("terms") or ()):
                matched[clause.chunk_id] = clause
            if any(ref in clause.text for ref in refs):
                matched[clause.chunk_id] = clause
        if matched:
            clauses_matched = list(matched.values())
            facts["text_sha256"] = _matched_text_sha(clauses_matched)
            # 交叉引用条款的“只改编号”也要能被 renumber 判定看到：payload 与
            # 展示 union 都纳入术语条款与交叉引用条款。
            ref_numbers = _clause_no_union(clauses_matched)
            facts["payload_clause_no"] = sorted(
                set(facts.get("payload_clause_no") or []) | set(ref_numbers)
            )
            facts["clause_no_union"] = sorted(
                set(facts.get("clause_no_union") or []) | set(ref_numbers)
            )
    return facts


EXTRACTORS = {
    "payment_term": extract_payment_term,
    "start_condition": extract_start_condition,
    "acceptance_invoice": extract_acceptance_invoice,
    "exception": extract_exception,
}

Extractor = Callable[[list[Clause]], dict[str, Any]]


def register_extractor(item_key: str, *, replace: bool = False):
    """注册一个专用抽取器（默认 4 项由上面的字典提供，行为不变）。

    给后续"按合同类型扩展清单"留口子：第三方/业务方可以注册自己的抽取器，
    而不必改这个文件。
    """

    def decorator(func: Extractor) -> Extractor:
        if item_key in EXTRACTORS and not replace:
            raise ValueError(f"抽取器已存在: {item_key}（如需覆盖请传 replace=True）")
        EXTRACTORS[item_key] = func
        return func

    return decorator


_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_CN_PERCENT_RE = re.compile(r"百分之([零一二三四五六七八九十]+)")
_CN_DIGITS = {
    "零": 0,
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}


def _cn_percent_to_number(text: str) -> list[float]:
    """「百分之十/二十/三十」→ 10/20/30；「百分之十五」→ 15（十位组合足够合同用语）。"""
    out: list[float] = []
    for match in _CN_PERCENT_RE.finditer(text):
        cn = match.group(1)
        if cn == "十":
            out.append(10.0)
        elif "十" in cn:
            head, _, tail = cn.partition("十")
            tens = _CN_DIGITS.get(head, 1) if head else 1
            ones = _CN_DIGITS.get(tail, 0) if tail else 0
            out.append(float(tens * 10 + ones))
        elif cn in _CN_DIGITS:
            out.append(float(_CN_DIGITS[cn]))
    return out


def _extract_numbers(text: str) -> tuple[float, ...]:
    """抽取条款里的数值：阿拉伯数字/百分比 + 中文百分比。排序后作为语义对比键之一。"""
    numbers: list[float] = []
    seen: set[str] = set()
    for match in _NUMBER_RE.finditer(text):
        raw = match.group(0)
        if raw in seen:
            continue
        seen.add(raw)
        numbers.append(float(raw))
    for value in _cn_percent_to_number(text):
        if value not in numbers:
            numbers.append(value)
    return tuple(sorted(numbers))


def make_keyword_extractor(keywords: tuple[str, ...]) -> Extractor:
    """通用抽取器：命中关键词即 identified，否则 not_found。

    为什么需要：`REVIEW_CHECKLIST_JSON` 追加的项没有专用抽取器，
    以前会被直接跳过、永远 undetermined —— 用户配了项却永远得不到结论。
    传入 `item_key` 是为了**不继承**「主条款」的例外条款过滤器（见 EXCEPTION_FILTERED_ITEMS）。
    """

    terms = tuple(keywords)

    def _extract(clauses: list[Clause]) -> dict[str, Any]:
        facts = _collect_terms(clauses, terms, item_key="__configured__")
        if facts["status"] == "identified":
            # 数值进 facts：语义比较用（金额/期限变了才算 modified），
            # 纯措辞调整（同数值）不再因为 text_sha 不同而误报 modified（issue #716）。
            # 数值取自**全部命中条款的原文**（`_collect_terms` 不返回 raw）。
            numbers: list[float] = []
            for clause in clauses:
                if any(term in clause.text for term in terms):
                    numbers.extend(_extract_numbers(clause.text))
            facts["numbers"] = tuple(sorted(set(numbers)))
        return facts

    return _extract


def resolve_extractor(
    item_key: str, *, keywords: tuple[str, ...] | None = None
) -> Extractor | None:
    """取该项的抽取器：专用优先，其次按键词兜底；都没有返回 None。"""
    specialized = EXTRACTORS.get(item_key)
    if specialized is not None:
        return specialized
    if keywords:
        return make_keyword_extractor(tuple(keywords))
    return None


def _semantic_payload(item_key: str, facts: dict[str, Any]) -> Any:
    if facts["status"] != "identified":
        return None
    if item_key == "payment_term":
        return (facts.get("value"), facts.get("unit"))
    if item_key == "exception":
        # 例外项的事实包括命中的例外词与交叉引用；只看 terms 会把
        # 「详见第12条 → 详见第15条」这类实质变化报成无差异。
        return (
            tuple(sorted(facts.get("terms") or ())),
            tuple(sorted(facts.get("cross_refs") or ())),
        )
    # 集合语义：条款/事件的先后顺序不是事实差异（顺序变化由主条款文本哈希体现）。
    # 配置项（关键词抽取器）：数值 + 词元一起做语义键。
    # 只有 terms 的话，base/revised 关键词必然相同 → 落到 text_sha 对比，
    # 纯措辞调整（应赔偿→应当赔偿）也会误报 modified（issue #716）。
    if "numbers" in facts:
        return (
            tuple(sorted(facts.get("terms") or ())),
            tuple(sorted(facts["numbers"])),
        )
    return tuple(sorted(facts.get("events") or facts.get("terms") or ()))


ADDED_MIN_CHARS = 12
"""新增条款的最小长度：太短的多为页眉/页码/碎片，收进来只会制造噪音。"""

ADDED_MAX_ITEMS = 10
"""每次分析最多补充的新增条款数：清单外条款无上限会让核验单失控。"""


ADDED_SIMILARITY_THRESHOLD = 0.75
"""与 base 某行相似度达到该值即视为「对既有条款的修改」，不再报为新增。

为什么需要：真实 markdown 类文档没有「第N条」编号，clause_no 为空，行级比较失去
条号依据；此时凡是文本有差异的行都会被误报为新增（实测：只改了一个数字，却多出
3 条假新增）。用相似度兜底把「改了几个字」和「真的多了一段」区分开。
"""


def _split_clause_segments(clause: Clause) -> list[Clause]:
    """把块级 Clause 拆成行级片段（按「第X条」逐条比较）。

    小文档常被切成 1 个 chunk，整篇正文落在一个 Clause 里；此时整块文本在 base/revised
    必然不同、条号又必然有交集，按块比较会把新增条款误判成"修改"，必须下沉到行级。
    注意 Clause.text 已归一化（空白/换行可能被折叠），行级切分必须基于 raw_text。

    行级条号**复用 `extract_clause_fields`**（#188：条号解析全仓单一来源），不再自带
    一套正则。原先用 ``第\\s*(\\d+)\\s*条`` 只认阿拉伯数字，中文条号（「第九条」）匹配不到
    就继承整个 chunk 的条号 —— 于是「第九条 违约金」被标成 chunk 里所有条号（实测得到
    ``[1, 9]``），审核人拿这个定位回溯不到原文。正文中间的引用（「依据第7条」）也不会
    再被误当成定义位。
    """
    source = clause.raw_text or clause.text
    lines = [line.strip() for line in source.splitlines() if line.strip()]
    if len(lines) <= 1:
        return [clause]
    segments: list[Clause] = []
    for line in lines:
        fields = extract_clause_fields(line)
        segments.append(
            Clause(
                chunk_id=clause.chunk_id,
                chunk_index=clause.chunk_index,
                text=line,
                raw_text=line,
                # 该行没有条号定义位（续行）时沿用整块的条号，保持"挂在同一块上"的语义
                clause_no=fields["clause_no"] or list(clause.clause_no),
                section_no=fields["section_no"] or list(clause.section_no),
                page_number=clause.page_number,
                char_start=clause.char_start,
                char_end=clause.char_end,
            )
        )
    return segments


_SENTENCE_BREAK = re.compile(r"[。；;!?！？\n]")


def _split_sentences(text: str) -> list[str]:
    """按句末标点切句（够用即可：中文合同以 。；为主）。"""
    return [part.strip() for part in _SENTENCE_BREAK.split(text) if part.strip()]


# 句式比对时忽略的标点/空白：只改标点（，→。）不是内容变化（issue #756）。
_SENTENCE_NOISE = re.compile(r"""[\s，。；、,.;:：!?！？…—\-"“”'‘’（）()《》\[\]【】]""")


def _sentence_key(text: str) -> str:
    """句式键：归一化后去掉标点/空白，用于判断"这一句 base 里已经有了"。

    必须去标点：把一句的逗号改成句号会把它拆成两句，两段的文本都与原句不等，
    但内容一个字没变 —— 不去标点就会把这种纯排版差异报成新增。
    """
    return _SENTENCE_NOISE.sub("", normalize_clause_text(text))


def _new_sentences(segment: Clause, base_sentences: list[str]) -> list[str]:
    """该行里「base 完全没有」的句子（长度与相似度双阈值，避免同义改写噪音）。"""
    fresh: list[str] = []
    for sentence in _split_sentences(segment.text):
        if len(sentence) < ADDED_MIN_CHARS:
            continue
        best = 0.0
        for existing in base_sentences:
            if abs(len(existing) - len(sentence)) > max(len(sentence), 24):
                continue
            ratio = SequenceMatcher(None, sentence, existing).ratio()
            if ratio > best:
                best = ratio
                if best >= ADDED_SIMILARITY_THRESHOLD:
                    break
        if best < ADDED_SIMILARITY_THRESHOLD:
            fresh.append(sentence)
    return fresh


def _covered_refs(items: list[ReviewItem]) -> set[tuple[str, int | None]]:
    """清单项已识别到的位置：`(chunk_id, clause_no)`；无条款号时用 `(chunk_id, None)`。

    用条款行级引用而不是整块，是因为单 chunk 文档里同一块可能既有已识别条款、
    又有真正新增的条款 —— 整块排除会把新增一起吞掉（issue #711）。

    但**条号并集不是逐条命中**：整篇被解析成 1 个 chunk 时（小 .txt 合同常见），
    `clause_no` 是该块全部条号的并集（实测 V1=[1,2,3,4]、V2=[1,2,3,4,5]）。
    若按并集展开成逐条排除，新增的第5条会被当成「已识别」而永远不报（issue #761）。
    所以并集一律退回块级 `(chunk_id, None)`，交给 `_covered_terms` + 句子级排除。
    """
    refs: set[tuple[str, int | None]] = set()
    for item in items:
        for side_facts in (item.facts or {}).values():
            if not isinstance(side_facts, dict):
                continue
            chunk_id = side_facts.get("chunk_id")
            if not chunk_id:
                continue
            numbers = [n for n in (side_facts.get("clause_no") or []) if isinstance(n, int)]
            if len(numbers) == 1:
                refs.add((chunk_id, numbers[0]))
            else:
                refs.add((chunk_id, None))
    return refs


def _covered_terms(items: list[ReviewItem]) -> dict[str, tuple[str, ...]]:
    """已识别项在「块级排除」位置命中的词 —— 供句子级排除用（issue #748 / #761）。

    收集两类位置：无条款号（无编号文档），以及条号是**并集**（整篇一个 chunk，
    条号不能代表逐条命中）。单条号时 `_covered_refs` 已精确到行，不需要词表。
    专用抽取器（payment_term 等）不一定给 `terms`；缺词的结果是退回整块排除，
    与修复前一致（保守方向，不会因此多报）。
    """
    terms: dict[str, set[str]] = {}
    for item in items:
        for side_facts in (item.facts or {}).values():
            if not isinstance(side_facts, dict):
                continue
            chunk_id = side_facts.get("chunk_id")
            if not chunk_id:
                continue
            numbers = [n for n in (side_facts.get("clause_no") or []) if isinstance(n, int)]
            if len(numbers) == 1:
                # 单条号：行级排除足够精确，词表不插手
                continue
            hits = [t for t in (side_facts.get("terms") or []) if isinstance(t, str) and t]
            if hits:
                terms.setdefault(chunk_id, set()).update(hits)
    return {chunk_id: tuple(sorted(words)) for chunk_id, words in terms.items()}


def _fresh_sentences_in_existing_clause(
    segment: Clause,
    base_numbers: set[int],
    base_sents_by_no: dict[int, list[str]],
    base_texts_by_no: dict[int, list[str]],
) -> list[str]:
    """条号已存在的行里，「base 完全没有」的句子（issue #722）。

    命中条号只说明「这是被改写的既有条款」，不等于「没有新增内容」：新义务经常
    被直接追加到既有条款里（…。此外，逾期未对账的视为确认。）。整行按改写跳过，
    这些义务就既不在清单覆盖内、也不作为新增报出，等于对审核人静默隐藏。

    只报句子级新内容，因为整行报出去等于把旧条款再贴一遍。

    子串守卫：改写标点（，→。）会把一句拆成两句，两段都是 base 原文的**子串** ——
    它们不是新增，只是排版不同；单靠相似度阈值拦不住（拆短后相似度会掉到阈值以下）。
    """
    numbers = set(segment.clause_no) & base_numbers
    pool = [sent for number in numbers for sent in base_sents_by_no.get(number, ())]
    texts = [text for number in numbers for text in base_texts_by_no.get(number, ())]
    if not pool:
        return []
    return [
        sentence
        for sentence in _new_sentences(segment, pool)
        if not any(sentence in text for text in texts)
    ]


def detect_added_clauses(
    base: list[Clause],
    revised: list[Clause],
    *,
    limit: int = ADDED_MAX_ITEMS,
    exclude_chunk_ids: set[str] | None = None,
    exclude_refs: set[tuple[str, int | None]] | None = None,
    exclude_terms_by_chunk: dict[str, tuple[str, ...]] | None = None,
) -> list[Clause]:
    """找出「revised 有、base 无」的条款（清单外的真正新增）。

    判定规则（逐行比较）：
    - 归一化文本在 base 里出现过 → 不是新增（只是排版差异）；
    - 该片段的条号在 base 里已存在 → 属于「修改既有条款」，交给清单抽取器，不重复报；
    - 太短（< ADDED_MIN_CHARS）或重复文本跳过；最多 limit 条。

    ``exclude_terms_by_chunk``：无编号文档没有条款号可用来做行级排除，
    ``exclude_refs={ (chunk_id, None) }`` 只能整块排除 —— 于是「该块里已识别到验收/付款义务」
    会把同块里新增的违约金条款一起吞掉。传入该项在该块命中的词后，排除下沉到**句子级**：
    只有含命中词的句子算已识别，其余句子仍参与新增检测（issue #748）。
    拿不到命中词时退回整块排除（保守：宁可漏，也不做没有依据的重复报）。

    为什么需要：核验原先只跑固定 4 项清单（见 EXTRACTORS），清单之外的**新增条款**
    （例如 V2 多了「违约金」）完全不会出现在结果里 —— 而多出一条不利条款正是合同核验
    最主要的风险场景（2026-11-15 实测，docs/review-quality-baseline.md）。
    """
    base_segments = [seg for clause in base for seg in _split_clause_segments(clause)]
    base_norms = {normalize_clause_text(seg.text) for seg in base_segments}
    base_numbers = {number for seg in base_segments for number in seg.clause_no}
    base_norm_list = sorted(base_norms)

    def _is_variant_of_existing(norm: str) -> bool:
        """与 base 某行高度相似 → 属于修改，不是新增。"""
        for candidate in base_norm_list:
            if abs(len(candidate) - len(norm)) > max(len(norm), 24):
                continue
            if SequenceMatcher(None, norm, candidate).ratio() >= ADDED_SIMILARITY_THRESHOLD:
                return True
        return False

    # 句级池：判为「改写」时用它找出行内**真正新增的句子**（issue #714）。
    base_sentences = [sent for seg in base_segments for sent in _split_sentences(seg.text)]
    # 句式键池（去标点/空白）：判断"这一句 base 里已经有了"（issue #756）。
    base_sent_keys = {_sentence_key(sent) for sent in base_sentences}
    base_seg_keys = {_sentence_key(seg.text) for seg in base_segments}

    # 按条号归集的 base 句子池/原文：条号已存在的行要判断「是改写还是追加」（issue #722）。
    base_sents_by_no: dict[int, list[str]] = {}
    base_texts_by_no: dict[int, list[str]] = {}
    for seg in base_segments:
        for number in seg.clause_no:
            base_sents_by_no.setdefault(number, []).extend(_split_sentences(seg.text))
            base_texts_by_no.setdefault(number, []).append(seg.text)

    revised_segments = [seg for clause in revised for seg in _split_clause_segments(clause)]
    excluded = exclude_chunk_ids or set()
    # 条款行级排除：`(chunk_id, clause_no)` 精确排除已识别条款；
    # `(chunk_id, None)` 表示该块无条款号可用（无编号文档）—— 有命中词时下沉到
    # 句子级排除（见下），拿不到命中词才退回整块排除（issue #711 / #748）。
    excluded_refs = exclude_refs or set()
    covered_terms = exclude_terms_by_chunk or {}

    def _is_line_excluded(segment: Clause) -> bool:
        if segment.chunk_id in excluded:
            return True
        return any((segment.chunk_id, number) in excluded_refs for number in segment.clause_no)

    # base 全文：句子若**原样**出现在 base 任意位置，就不是新增（标点拆分守卫）。
    # 只改标点（，→。）会把一句拆成两段，两段都是 base 原文的子串；拆短后相似度会掉到
    # 0.75 以下，单靠 `_new_sentences` 的阈值拦不住。
    base_corpus = "".join(seg.text for seg in base_segments)

    out: list[Clause] = []
    seen: set[str] = set()
    for segment in revised_segments:
        if _is_line_excluded(segment):
            # 该条款已被某个清单项识别（例如配置的 confidentiality），不再重复报为新增；
            # 但同 chunk 的**其它**条款仍要参与检测，否则真正的新增会被一起吞掉。
            continue
        covered = covered_terms.get(segment.chunk_id) or ()
        chunk_wide_excluded = (segment.chunk_id, None) in excluded_refs
        if chunk_wide_excluded and not covered:
            # 无编号块且拿不到命中词：保底整块排除
            continue
        norm = normalize_clause_text(segment.text)
        if len(norm) < ADDED_MIN_CHARS or norm in base_norms or norm in seen:
            continue
        # 去标点后与 base 某段/某句完全相同 → 只是排版差异（，→。拆句），不是新增。
        # 必须放在分支之前：这类片段会被判成"与 base 高度相似"，进而走句级分支，
        # 拆出来的短句相似度跌破阈值后会被误报成新增（issue #756）。
        seg_key = _sentence_key(segment.text)
        if seg_key in base_seg_keys or seg_key in base_sent_keys:
            continue

        # 需要作为「句子级新增」报出的文本；None 表示整行都是新增。
        fresh_text: str | None = None
        if chunk_wide_excluded:
            # 无编号块命中了清单项：只有「含命中词」的句子算已识别，
            # 其余句子若 base 里完全没有，就是真正的新增（issue #748）。
            fresh = [
                sentence
                for sentence in _new_sentences(segment, base_sentences)
                if not any(term in sentence for term in covered) and sentence not in base_corpus
            ]
            if not fresh:
                continue
            fresh_text = "。".join(fresh)
        elif set(segment.clause_no) & base_numbers:
            # 条号已存在 → 属于「改写既有条款」，交给清单抽取器；
            # 但改写可能顺带追加新义务，句子级新内容仍要报出（issue #722）。
            fresh = _fresh_sentences_in_existing_clause(
                segment, base_numbers, base_sents_by_no, base_texts_by_no
            )
            if not fresh:
                continue
            fresh_text = "。".join(fresh)
        elif _is_variant_of_existing(norm):
            # 与 base 高度相似 ≠ 没有新增：新内容常被并入既有段落（…。此外，双方应…）。
            # 此时只把**句子级**的新增内容报出来，避免把整段旧文本当新增（issue #714）。
            fresh = _new_sentences(segment, base_sentences)
            if not fresh:
                continue
            fresh_text = "。".join(fresh)

        if fresh_text is None:
            # 「整条新增」前的最后一道判断（issue #756）：这一段里只要有一句是 base 已有的原句，
            # 就说明它是「旧内容 + 追加」，只报追加的句子 —— 整段贴上会让审核人以为旧条款也变了。
            if any(
                _sentence_key(sent) in base_sent_keys for sent in _split_sentences(segment.text)
            ):
                fresh = _new_sentences(segment, base_sentences)
                if not fresh:
                    continue
                fresh_text = "。".join(fresh)

        if fresh_text is None:
            seen.add(norm)
            out.append(segment)
        else:
            if fresh_text in seen:
                continue
            seen.add(fresh_text)
            out.append(
                Clause(
                    chunk_id=segment.chunk_id,
                    chunk_index=segment.chunk_index,
                    text=fresh_text,
                    raw_text=fresh_text,
                    clause_no=list(segment.clause_no),
                    section_no=segment.section_no,
                    page_number=segment.page_number,
                    char_start=segment.char_start,
                    char_end=segment.char_end,
                )
            )
        if len(out) >= limit:
            break
    return out


def align_item(
    item_key: str,
    base: dict[str, Any],
    revised: dict[str, Any],
    *,
    scan_truncated: bool = False,
) -> str:
    """只比较文本事实 + 归一化主条款文本；无法判定时不报「无差异」。"""
    base_found = base["status"] != "not_found"
    revised_found = revised["status"] != "not_found"
    result: str
    if not base_found and not revised_found:
        result = "unidentified"
    elif base["status"] == "ambiguous" and revised["status"] == "ambiguous":
        # 单位不明但数值可确定：候选集合相同 → 视为 payload 相同继续比较文本；
        # 候选集合不同 → modified；空候选 → unidentified（不猜）。
        def _candidates(facts: dict) -> set[tuple]:
            return {(c["value"], c["unit"], c["unit_raw"]) for c in (facts.get("candidates") or [])}

        base_candidates = _candidates(base)
        revised_candidates = _candidates(revised)
        if base_candidates and base_candidates == revised_candidates:
            base_sha = base.get("text_sha256")
            revised_sha = revised.get("text_sha256")
            if base_sha and revised_sha and base_sha != revised_sha:
                result = "modified"
            elif _locator_nos(base) != _locator_nos(revised):
                result = "renumbered"
            else:
                result = "unchanged"
        elif base_candidates and revised_candidates:
            result = "modified"
        else:
            result = "unidentified"
    elif base["status"] == "ambiguous" or revised["status"] == "ambiguous":
        # 一侧未识别时不能把另一侧断言成「新增/删除」。
        result = "unidentified"
    elif not base_found:
        result = "added"
    elif not revised_found:
        result = "removed"
    elif _semantic_payload(item_key, base) == _semantic_payload(item_key, revised):
        base_sha = base.get("text_sha256")
        revised_sha = revised.get("text_sha256")
        if base_sha and revised_sha and base_sha != revised_sha:
            # 事实词元相同但文本变了（否定/主体/限定语）：必须报差异。
            # 例外：配置项（关键词抽取器）已经把**数值**纳入语义键 —— 数值相同而文本
            # 不同，多为纯措辞调整（应赔偿→应当赔偿）。此时报 modified 是噪音，
            # 会让「已判清楚的案件」被标成需人工复核（issue #716）。
            if "numbers" in base or "numbers" in revised:
                result = "unchanged"
            else:
                result = "modified"
        elif _locator_nos(base) != _locator_nos(revised):
            result = "renumbered"
        else:
            result = "unchanged"
    else:
        result = "modified"
    if scan_truncated and result != "modified":
        # 扫描被截断时不能宣称「无差异/仅重编号/新增/缺失」这类需要全量的结论。
        return "unidentified"
    return result


async def _load_clauses(
    session: AsyncSession, document: Document, side: str
) -> tuple[list[Clause], dict[str, Any]]:
    """读取一方的 parser 原文条款；未索引/无分块/混 legacy 都显式拒绝。"""
    if document.status != DocumentStatus.INDEXED:
        raise ConflictError(
            "案件文档当前不可用于分析（未索引或解析失败）",
            error_code="REVIEW_DOCUMENT_NOT_READY",
            detail={"side": side, "status": document.status.value},
        )
    total = int(
        (
            await session.execute(
                select(func.count(DocumentChunk.id)).where(
                    DocumentChunk.document_id == document.id,
                    DocumentChunk.role != "parent",
                )
            )
        ).scalar()
        or 0
    )
    if total == 0:
        raise ConflictError(
            "案件文档没有可分析的分块",
            error_code="REVIEW_DOCUMENT_NOT_READY",
            detail={"side": side, "reason": "no_chunks"},
        )
    clauses: list[Clause] = []
    scanned = 0
    legacy = 0
    async for chunk in iter_chunks(session, document.id, max_chunks=MAX_EVIDENCE_SCAN_CHUNKS):
        scanned += 1
        raw = chunk_original_text(chunk)
        if raw is None:
            legacy += 1
            continue
        fields = extract_clause_fields(raw)
        clauses.append(
            Clause(
                chunk_id=chunk.id,
                chunk_index=chunk.chunk_index,
                text=normalize_clause_text(raw),
                raw_text=raw,
                clause_no=fields["clause_no"],
                section_no=fields["section_no"],
                page_number=chunk.page_number,
                char_start=chunk.start_pos,
                char_end=chunk.end_pos,
            )
        )
    if legacy > 0:
        # 混有未迁移分块 = 证据覆盖不完整；与 Batch 1 readiness 的 legacy_unverified 同口径。
        raise SourceProvenanceUnavailableError([document.id], unverified_count=legacy)
    return clauses, {
        "scanned_chunks": scanned,
        "truncated": scanned >= MAX_EVIDENCE_SCAN_CHUNKS and scanned < total,
    }


def _clause_by_locator(clauses: list[Clause], facts: dict[str, Any]) -> Clause | None:
    chunk_id = facts.get("chunk_id")
    if not chunk_id:
        return None
    for clause in clauses:
        if clause.chunk_id == chunk_id:
            return clause
    return None


async def _lock_case(session: AsyncSession, case: ReviewCase) -> ReviewCase:
    """与 review_export_service._lock_case 同口径：先结束只读事务再加锁。"""
    await session.commit()
    fresh = (
        await session.execute(select(ReviewCase).where(ReviewCase.id == case.id).with_for_update())
    ).scalar_one_or_none()
    if fresh is None:
        raise ConflictError("核验案件已被删除", error_code="REVIEW_CASE_NOT_FOUND")
    await session.refresh(fresh)
    return fresh


async def analyze_case(session: AsyncSession, case: ReviewCase) -> dict[str, Any]:
    """对 ready/in_review 案件做确定性抽取与对齐，更新 items 并快照主条款证据。"""
    case = await _lock_case(session, case)
    if case.archived_at is not None:
        raise ConflictError(
            "案件已归档：不能再执行核验分析",
            error_code="REVIEW_CASE_ARCHIVED",
            detail={"case_id": case.id, "status": case.status},
        )
    if case.status not in ("ready", "in_review"):
        raise ConflictError(
            "当前案件状态不允许执行核验分析",
            error_code="REVIEW_CASE_NOT_READY",
            detail={"status": case.status},
        )

    side_docs = {
        "policy": case.policy_document_id,
        "base": case.base_document_id,
        "revised": case.revised_document_id,
    }
    clauses: dict[str, list[Clause]] = {}
    scans: dict[str, dict[str, Any]] = {}
    metas = {}
    for side, document_id in side_docs.items():
        document = await session.get(Document, document_id)
        if document is None or document.organization_id != case.organization_id:
            raise ConflictError(
                "案件引用的文档已不存在，无法分析",
                error_code="REVIEW_DOCUMENT_UNAVAILABLE",
                detail={"document_id": document_id, "side": side},
            )
        clauses[side], scans[side] = await _load_clauses(session, document, side)
        metas[side] = await get_review_meta(session, document_id)
        if metas[side] is None:
            raise ConflictError(
                "案件文档缺少核验身份，无法分析",
                error_code="REVIEW_META_MISSING",
                detail={"document_id": document_id, "side": side},
            )

    items = (
        (
            await session.execute(
                select(ReviewItem)
                .where(ReviewItem.case_id == case.id)
                .order_by(ReviewItem.ordinal.asc(), ReviewItem.id.asc())
            )
        )
        .scalars()
        .all()
    )
    try:
        # 配置项没有专用抽取器时，用它的关键词走通用抽取器（否则永远是 undetermined）。
        # 旧案件无快照时回落当前 checklist，行为与父版本一致。
        checklist_keywords = {
            entry.key: entry.keywords for entry in await resolve_case_rules(session, case)
        }
        for item in items:
            extractor = resolve_extractor(
                item.item_key, keywords=checklist_keywords.get(item.item_key)
            )
            if extractor is None:
                continue
            facts_by_side = {side: extractor(clauses[side]) for side in side_docs}
            scan_truncated = scans["base"]["truncated"] or scans["revised"]["truncated"]
            change_type = align_item(
                item.item_key,
                facts_by_side["base"],
                facts_by_side["revised"],
                scan_truncated=scan_truncated,
            )
            # 差异感知主证据：有变化时指向该项视角下实际变化的条款；
            # 无变化/无法判定时保留 extractor 的静态回退（标题/概念）。
            refine_primary_locator(
                item.item_key,
                facts_by_side["base"],
                facts_by_side["revised"],
                change_type,
                base_clauses=clauses["base"],
                revised_clauses=clauses["revised"],
            )
            item.facts = {
                "extractor_version": EXTRACTOR_VERSION,
                "scan": {side: dict(scan) for side, scan in scans.items()},
                **facts_by_side,
            }
            item.change_type = change_type
            for side in side_docs:
                facts = facts_by_side[side]
                if facts["status"] == "not_found":
                    continue
                clause = _clause_by_locator(clauses[side], facts)
                if clause is None or metas[side] is None:
                    continue
                await ensure_candidate_evidence(
                    session,
                    case,
                    item,
                    side=side,
                    document_id=side_docs[side],
                    meta=metas[side],
                    chunk_id=clause.chunk_id,
                    chunk_index=clause.chunk_index,
                    quote=clause.raw_text,
                    page_number=clause.page_number,
                    char_start=clause.char_start,
                    char_end=clause.char_end,
                )
        # 清单外的新增条款：生成 change_type=added 的核验项，交给人工决策。
        # 已被清单项识别过的 chunk 要排除，否则同一条款会在核验单上出现两次。
        added_clauses = detect_added_clauses(
            clauses["base"],
            clauses["revised"],
            exclude_refs=_covered_refs(items),
            exclude_terms_by_chunk=_covered_terms(items),
        )
        if added_clauses:
            existing_keys = {it.item_key for it in items}
            next_ordinal = max((it.ordinal for it in items), default=0)
            # chunk_id -> 该 chunk 的 parser 原文：证据快照必须用它（见下）。
            raw_by_chunk = {clause.chunk_id: clause.raw_text for clause in clauses["revised"]}
            for idx, clause in enumerate(added_clauses, start=1):
                item_key = f"added_{clause.chunk_index}_{idx}"[:32]
                if item_key in existing_keys:
                    continue
                added_item = ReviewItem(
                    id=str(uuid4()),
                    case_id=case.id,
                    item_key=item_key,
                    ordinal=next_ordinal + idx,
                    change_type="added",
                    status="pending",
                    facts={
                        "extractor_version": EXTRACTOR_VERSION,
                        "detector": "unlisted_added",
                        "revised": {
                            "status": "identified",
                            "chunk_id": clause.chunk_id,
                            "source": "unlisted_clause",
                            # 新增了什么、在哪一条：没有这两项，核验单只能显示
                            # 「— → 无」且没有定位，审核人看不出到底新增了什么
                            # （2026-11-18 实测：added 项 facts 只有 status/chunk_id）。
                            "text": clause.text,
                            "clause_no": list(clause.clause_no),
                            "section_no": list(clause.section_no),
                            "page_number": clause.page_number,
                        },
                    },
                )
                session.add(added_item)
                if metas["revised"] is not None:
                    # 证据 quote 必须是**所在 chunk 的 parser 原文**，不能用行级/句级片段：
                    # ① 片段不是「原文」，标 parser_original 属于来源谎报；
                    # ② char 区间取自整个 chunk，片段与之自相矛盾；
                    # ③ `evidence_detail` 用 `sha256(chunk.original_text)` 比对 quote 哈希，
                    #    片段永远对不上 → 新增条款的证据恒定显示「原文已变更」。
                    # 精确到条/句的新增内容放在 facts.revised.text，不进 quote。
                    await ensure_candidate_evidence(
                        session,
                        case,
                        added_item,
                        side="revised",
                        document_id=side_docs["revised"],
                        meta=metas["revised"],
                        chunk_id=clause.chunk_id,
                        chunk_index=clause.chunk_index,
                        quote=raw_by_chunk.get(clause.chunk_id, clause.raw_text),
                        page_number=clause.page_number,
                        char_start=clause.char_start,
                        char_end=clause.char_end,
                    )

        # 派生展示元数据：只读 facts/change_type/item_key/证据 id，
        # 不改 facts 与判定，也不触碰任何哈希/过期语义。
        derived_rows = (
            (await session.execute(select(ReviewItem).where(ReviewItem.case_id == case.id)))
            .scalars()
            .all()
        )
        evidence_by_item: dict[str, dict[str, list[dict[str, Any]]]] = {}
        for row in (
            (
                await session.execute(
                    select(ReviewEvidence)
                    .where(ReviewEvidence.case_id == case.id)
                    .order_by(ReviewEvidence.id)
                )
            )
            .scalars()
            .all()
        ):
            item_evidence = evidence_by_item.setdefault(row.item_id, {})
            item_evidence.setdefault(row.side, []).append(
                {"id": row.id, "selected": row.selected, "role": row.role}
            )
        for derived in derived_rows:
            # 每次重算，绝不把旧 severity/explanation 当覆盖值透传。
            derived.severity = derive_severity(
                derived.facts,
                item_key=derived.item_key,
                change_type=derived.change_type,
            )
            derived.explanation = derive_explanation(
                derived.facts,
                item_key=derived.item_key,
                change_type=derived.change_type,
                evidence=evidence_by_item.get(derived.id, {}),
            )
        await session.commit()
    except IntegrityError as exc:
        # 并发两次 analyze 同时补同一 (item, side, chunk)：唯一约束最后兜底。
        # IntegrityError 可能在任何后续 SELECT 的 autoflush 阶段抛出，因此
        # try 覆盖整个写入循环 + commit，而不是只包住 commit。
        await session.rollback()
        raise ConflictError(
            "核验分析并发冲突，请重试", error_code="REVIEW_CASE_ANALYSIS_CONFLICT"
        ) from exc
    # commit 后 onupdate 列（updated_at）可能处于过期状态；在**当前会话**里重载
    # 案件再组装详情，避免对游离对象 refresh 或同步属性访问触发隐式 IO。
    fresh = (
        await session.execute(select(ReviewCase).where(ReviewCase.id == case.id).with_for_update())
    ).scalar_one_or_none()
    if fresh is None:
        raise ConflictError("核验案件已被删除", error_code="REVIEW_CASE_NOT_FOUND")
    await session.refresh(fresh)
    return await case_detail(session, fresh)
