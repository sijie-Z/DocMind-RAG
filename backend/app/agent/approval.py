"""HITL 审批门 —— 工具执行前的人工审批判定表与决策协议。

背景（对应 `_decisions-need-you.md` 第 8 条的最终处置）：
- 旧 `escalation.py` 是"构造即丢"的死配置（定义完整、全仓零读取），第 8 条
  默认建议是删。本模块把"人在环"补成真：**审批门是活实现**，旧文件的语义
  里仍然成立的部分（人类的决定是正常结局、超时不是拒绝）在下方协议中显式
  承接，文件本身删除（`git show 81f6509` 可完整取回，设计文档 §4/§7.4 契约
  仍在 `backend/docs/agent-reliability-design.md`）。
- 本模块**不引入**旧文件的失败计数阈值（consecutive_tool_failures 等）：
  那些阈值对应的"失败→升级人工"通道没有被接线，复活它们等于再造一批死旋钮。

协议（与 loop/executor/checkpoint/端点的接线见各处 docstring）：

- ``approval_mode`` ∈ {never, risky, always}（`AgentConfig.approval_mode`）：
    never  — 不审批（完全旧行为）；
    risky  — **high** 风险工具需审批（默认值）；
    always — 所有工具调用需审批。
- 风险判定 = ``tool_risk_level()``：工具在注册表**声明**的 ``risk_level``
  优先（装饰元数据真实化），未声明回落到本模块的集中判定表
  ``TOOL_RISK_LEVELS``；mutating / long_running 语义兜底 medium。
- 审批**绑定到具体行动**：``(tool_name, args_fingerprint)``。人类批准的/
  拒绝的不是"某工具"，而是"这次工具+这组参数"。同一 run 内对同一
  (tool, args) 的决定**粘滞**（批准后重跑步骤再发同一调用不再打扰、
  拒绝后同类调用直接结构化失败），既不重复打扰、也不放行换参数的调用。
- 人类决定是正常结局：拒绝（deny）**不是**工具错误语义上的"执行失败"，
  而是以 ``approval_denied`` 结构化失败喂给反思器（reflector 让它继续/收敛）；
  审批超时**绝不**伪造成拒绝（见 `AgentConfig.approval_timeout_seconds`：
  默认 0 = 无限等待；>0 时在读取/应答点惰性判定，如实置 failed + 原因
  ``approval_timeout``，不落任何假"用户拒绝了"的记录）。

控制流异常（executor 抛、loop 捕获后收尾）：
- ``ApprovalRequired``：审批回调已把暂停状态**持久化完成**（快照 + 任务态
  ``waiting_approval``）之后才抛出。SDK/loop 见到它 = 平静结束本 run，等待
  人类应答——绝不继续执行、绝不置终态。
- ``RunCancelled``：协作式取消的收敛信号（步间/工具前检查点观察到取消旗）。
"""

from __future__ import annotations

import hashlib
import heapq
import itertools
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Literal

ApprovalMode = Literal["never", "risky", "always"]
ApprovalDecision = Literal["approve", "deny"]

VALID_RISK_LEVELS = ("low", "medium", "high")

# ── 集中判定表（单一事实源）──────────────────────────────────────────────────
# 判定原则：**host 侧副作用 / 越过沙箱边界 / 执行任意代码** 的工具才配 high。
# 与 config.DEFAULT_DISABLED_TOOLS 的"高危"标注同源（那三个工具本就默认禁单
# 挡住——审批门在它们被显式启用之后生效；默认配置下 risky 模式的审批量 = 0，
# 既有演示/测试流零扰动，见测试 test_approval_default_risky_gates_only_high）。
TOOL_RISK_LEVELS: dict[str, str] = {
    # ── high：执行任意代码 / 任意 SQL / 子进程 MCP（宿主/外联副作用面）──
    "execute_python": "high",
    "execute_sql": "high",
    "mcp_call": "high",
    # ── medium：跨信任边界或昂贵（只读，但外部网络 / 长任务 / 扇出）──
    # risky 模式不拦（读操作，且为常见演示流）；always 模式拦；供 UI 徽标与
    # 后续分级策略（allow 规则）消费。
    "fetch_webpage": "medium",
    "web_search": "medium",
    "deep_research": "medium",
    "delegate_subtask": "medium",
}
# 未列出 + 未声明 → low（知识库只读面是绝大多数工具）。


def tool_risk_level(name: str) -> str:
    """工具的风险等级：注册表声明 > 集中判定表 > 语义兜底 > low。

    - 注册表声明（``ToolEntry.risk_level``，v2.2 字段）：工具作者在 ``@register_tool``
      上显式声明的等级（"low"/"medium"/"high"），最高优先——这是"把装饰元数据
      接成判定表"的接线点；
    - 集中判定表（``TOOL_RISK_LEVELS``）：内置工具的显式分级；
    - semantic 兜底：``type`` 为 mutating / long_running 的工具至少 medium
      （判定表漏登记时不会静默放行一个写操作）；
    - 其余 → low。

    issue #509：入口先 canonicalize 别名——旧名 ``calculate`` 若指向 high 的规范
    工具，这里必须按规范名返回 high（否则审批门会被别名绕过）。
    """
    from app.agent.registry import canonical_tool_name, tool_registry

    name = canonical_tool_name(name)
    entry = None
    try:
        entry = tool_registry.get(name)
    except Exception:  # pragma: no cover — 注册表不可用不是执行路径
        entry = None

    if entry is not None:
        declared = getattr(entry, "risk_level", "") or ""
        if declared in VALID_RISK_LEVELS:
            return declared

    if name in TOOL_RISK_LEVELS:
        return TOOL_RISK_LEVELS[name]

    semantic = getattr(entry, "semantic", None) if entry is not None else None
    if isinstance(semantic, dict) and semantic.get("type") in ("mutating", "long_running"):
        return "medium"

    return "low"


def is_terminal_tool(name: str) -> bool:
    """是否 terminal 族工具（按注册表 tag/category 判定，不靠名字前缀）。

    issue #509：旧实现用 ``startswith("terminal_")``，伞形名（如 ``terminal`` 或
    任何未来别名/包装名）会漏掉强制审批。判定改为：规范名对应的注册条目
    ``category == "terminal"`` 或 tags 含 ``terminal``。未注册的名字（如直接
    构造的调用）回退到前缀判定，保持 #477 的 fail-closed 语义。
    """
    from app.agent.registry import canonical_tool_name, tool_registry

    canonical = canonical_tool_name(name)
    try:
        entry = tool_registry.get(canonical)
    except Exception:  # pragma: no cover
        entry = None
    if entry is not None:
        return getattr(entry, "category", "") == "terminal" or "terminal" in (
            getattr(entry, "tags", None) or []
        )
    return canonical.startswith("terminal_") or canonical == "terminal"


def requires_approval(mode: str, tool_name: str) -> bool:
    """该模式 × 该工具是否需要执行前审批（别名先 canonicalize）。"""
    if mode == "never":
        return False
    if mode == "always":
        return True
    # risky：只拦 high。medium 是"值得展示的等级"，不是判决。
    return tool_risk_level(tool_name) == "high"


def args_fingerprint(args: dict[str, Any] | None) -> str:
    """参数指纹：规范化 JSON 的 sha256 前 16 位。

    人类审批的对象是"这次调用"= 工具名 + 这组参数；重跑时模型若发出**不同**
    参数（哪怕同名工具），指纹不同 → 需要新的决定（绝不放行未审批过的行动）。
    """
    canonical = json.dumps(args or {}, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def find_decision(
    decisions: list[dict[str, Any]] | None,
    tool_name: str,
    args: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """在决定账本里找 (tool, args) 的粘滞决定；后写覆盖先写。"""
    fp = args_fingerprint(args)
    found: dict[str, Any] | None = None
    for d in decisions or []:
        if not isinstance(d, dict):
            continue
        if d.get("tool_name") == tool_name and d.get("args_hash") == fp:
            found = d
    return found


# ── 审批请求 / 决定记录（快照 run_state 的序列化形状）──────────────────────


@dataclass
class ApprovalRequest:
    """一个待审批的具体行动（暂停时冻结进快照 run_state.pending_approval）。"""

    tool_name: str
    tool_args: dict[str, Any] = field(default_factory=dict)
    tool_call_id: str = ""
    risk_level: str = "high"
    reason: str = ""
    # 机器可读理由（i18n）：前端按 reason_code 走词条渲染，reason 原文仅作
    # 旧前端/未知 code 的兜底。reason_params 供词条插值（tool/risk）。
    reason_code: str = ""
    reason_params: dict[str, Any] = field(default_factory=dict)
    step_id: str = ""
    plan_id: str = ""
    requested_at: float = field(default_factory=time.time)
    # 审批时限（`AgentConfig.approval_timeout_seconds` > 0 时非空；epoch 秒）。
    # 超时的诚实语义见模块头：绝不伪装成"拒绝"。
    expires_at: float | None = None
    # 同一轮里还有几个同时待审批的调用（只为提示人类"还有后手"，不拆分单个请求）。
    more_pending: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool_name": self.tool_name,
            "tool_args": self.tool_args,
            "tool_call_id": self.tool_call_id,
            "args_hash": args_fingerprint(self.tool_args),
            "risk_level": self.risk_level,
            "reason": self.reason,
            "reason_code": self.reason_code,
            "reason_params": self.reason_params,
            "step_id": self.step_id,
            "plan_id": self.plan_id,
            "requested_at": self.requested_at,
            "expires_at": self.expires_at,
            "more_pending": self.more_pending,
        }


def build_approval_reason(mode: str, tool_name: str, risk_level: str) -> str:
    """人类可读的审批理由（进 SSE content 与任务状态视图；中文兜底文本）。

    i18n 主路径是 build_approval_reason_code：前端按 reason_code 渲染本语
    文案，本函数的中文串仅服务不识别 reason_code 的旧前端/状态视图兜底。
    """
    if mode == "always":
        return f"审批模式 always：调用工具 {tool_name}（风险 {risk_level}）需人工确认后执行"
    return f"高风险工具 {tool_name}（风险等级 {risk_level}）执行前需人工审批"


def build_approval_reason_code(mode: str, tool_name: str, risk_level: str) -> dict[str, Any]:
    """机器可读审批理由：reason_code + 词条插值参数（见 ApprovalRequest 字段注释）。"""
    if mode == "always":
        return {
            "reason_code": "approval_mode_always",
            "reason_params": {"tool": tool_name, "risk": risk_level},
        }
    return {
        "reason_code": "high_risk_tool",
        "reason_params": {"tool": tool_name, "risk": risk_level},
    }


def approval_expired(pending: dict[str, Any] | None, *, now: float | None = None) -> bool:
    """待审批是否已过时限（expires_at 为空 = 无限等待，永不超时）。"""
    if not isinstance(pending, dict):
        return False
    expires_at = pending.get("expires_at")
    if not isinstance(expires_at, (int, float)) or isinstance(expires_at, bool):
        return False
    return (now or time.time()) > float(expires_at)


# ── 审批参数摘要（组织级收件箱批次五十六）──────────────────────────────────
#
# 收件箱是**跨会话的只读投影**：列表/详情绝不能把 pending_approval.tool_args
# 原样带出（参数里可能有 API key、DB 密码、Bearer token、连接串）。这里提供
# 唯一的脱敏/截断实现：
#   - 敏感键（password/secret/token/api_key/authorization/...）值一律 [REDACTED]；
#   - 字符串里内嵌的密钥形态（Bearer、sk-、长 hex/base64、user:pass@）再脱敏；
#   - 每个值截断、条目数/总长有界——摘要永远不是完整参数。
# 决策写路径把摘要冻结进 approval_decisions（历史决定可回看），列表读路径对
# 当前 pending 现算摘要。两侧共用本函数，避免两套脱敏逻辑漂移。

_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|"
    r"private[_-]?key|authorization|cookie|credential|client[_-]?secret|"
    r"refresh[_-]?token|bearer|signature|connection[_-]?string|"
    r"(?:^|[_-])auth(?:$|[_-]))"
)

# 顺序有语义：先处理 key=value / URL userinfo / JWT，再处理独立 token 形态。
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
    re.compile(
        r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|"
        r"private[_-]?key|client[_-]?secret|authorization|cookie|signature)"
        r"\s*[=:]\s*[^\s,;]+"
    ),
    re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"),
    # Stripe live key（sk_live_ 不是 sk- 前缀的变体，必须单独匹配）。
    re.compile(r"(?i)\bsk_live_[A-Za-z0-9]{8,}"),
    re.compile(r"(?i)\bsk-[A-Za-z0-9_-]{6,}"),
    # 裸 JWT（三段 base64url）；放在通用 base64 之前，避免只脱敏其中一段。
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
    # URL userinfo：用户名可以为空（redis://:password@... / mongodb://:pw@...）。
    re.compile(r"(?i)(://[^/\s:@]*:)[^@\s/]+@"),
    re.compile(r"\b[0-9a-fA-F]{32,}\b"),
    re.compile(r"\b[A-Za-z0-9+/]{40,}={0,2}\b"),
)

_MAX_ARGS_ENTRIES = 8
_MAX_ENTRY_CHARS = 120
_MAX_SUMMARY_CHARS = 600
_MAX_VALUE_CHARS = 80
_MAX_NESTED_ITEMS = 3
_MAX_DEPTH = 2
# 防御性上限：超大字符串/超大 dict 绝不整段跑正则或全量排序（50MB 参数会在
# 秒级 CPU 上烧掉请求）；只扫描前 64KB / 前 64 个键，其余如实标记截断。
_MAX_SCAN_CHARS = 64 * 1024
_MAX_SCAN_ITEMS = 64
# 键名超过该长度时不再跑正则：直接按敏感处理（不展示其值），既防超长键
# 扫描 DoS，也避免敏感词藏在任意深处时被截断匹配漏过。
_MAX_KEY_SCAN_CHARS = 512


def _redact_text(value: str) -> tuple[str, bool]:
    """字符串脱敏 + 截断；返回 (预览, 是否发生脱敏/截断)。"""
    redacted = False
    text = value
    if len(text) > _MAX_SCAN_CHARS:
        text = text[:_MAX_SCAN_CHARS]
        redacted = True
    text = text.replace("\r", " ").replace("\n", " ").strip()
    for pattern in _SECRET_PATTERNS:
        replaced = pattern.sub("[REDACTED]", text)
        if replaced != text:
            redacted = True
            text = replaced
    if len(text) > _MAX_VALUE_CHARS:
        text = text[:_MAX_VALUE_CHARS] + "…"
        redacted = True
    return text, redacted


def _preview_value(value: Any, depth: int = 0) -> tuple[str, bool]:
    """单值预览：标量脱敏；容器有界递归（深度/条目上限）。"""
    if value is None:
        return "null", False
    if isinstance(value, bool):
        return ("true" if value else "false"), False
    if isinstance(value, (int, float)):
        return str(value), False
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, dict):
        if depth >= _MAX_DEPTH:
            return f"{{…{len(value)} keys}}", bool(value)
        parts: list[str] = []
        redacted = len(value) > _MAX_NESTED_ITEMS
        for key, item in heapq.nsmallest(
            _MAX_NESTED_ITEMS,
            itertools.islice(value.items(), _MAX_SCAN_ITEMS),
            key=lambda kv: str(kv[0])[:_MAX_KEY_SCAN_CHARS],
        ):
            raw_key = str(key)
            key_text = raw_key[:40]
            # 敏感键判定必须用**完整键名**：截断后匹配会让超长键（敏感词落在
            # 第 40 字符之后）漏过，值原样进入摘要；超长键直接按敏感处理。
            if len(raw_key) > _MAX_KEY_SCAN_CHARS or _SENSITIVE_KEY_RE.search(raw_key):
                parts.append(f"{key_text}=[REDACTED]")
                redacted = True
                continue
            preview, item_redacted = _preview_value(item, depth + 1)
            redacted = redacted or item_redacted
            parts.append(f"{key_text}: {preview}")
        text = "{" + ", ".join(parts)
        if len(value) > _MAX_NESTED_ITEMS:
            text += f", +{len(value) - _MAX_NESTED_ITEMS} more"
        return text + "}", redacted
    if isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
        if depth >= _MAX_DEPTH:
            return f"[…{len(items)} items]", bool(items)
        parts = []
        redacted = len(items) > _MAX_NESTED_ITEMS
        for item in items[:_MAX_NESTED_ITEMS]:
            preview, item_redacted = _preview_value(item, depth + 1)
            redacted = redacted or item_redacted
            parts.append(preview)
        text = "[" + ", ".join(parts)
        if len(items) > _MAX_NESTED_ITEMS:
            text += f", +{len(items) - _MAX_NESTED_ITEMS} more"
        return text + "]", redacted
    return _redact_text(str(value))


def summarize_tool_args(args: Any) -> dict[str, Any]:
    """工具参数 → 有界、脱敏的摘要（收件箱列表/详情与决策账本共用）。

    返回 ``{"args_summary": [str, ...], "args_redacted": bool}``。摘要只含
    ``key=preview`` 条目，不是可还原参数的 JSON；任何敏感键/密钥形态都会被
    替换为 ``[REDACTED]``，发生脱敏或截断时 ``args_redacted=True``。
    """
    if not isinstance(args, dict) or not args:
        return {"args_summary": [], "args_redacted": bool(args)}
    entries: list[str] = []
    redacted = False
    items = heapq.nsmallest(
        _MAX_ARGS_ENTRIES,
        itertools.islice(args.items(), _MAX_SCAN_ITEMS),
        key=lambda kv: str(kv[0])[:_MAX_KEY_SCAN_CHARS],
    )
    for key, value in items:
        raw_key = str(key)
        key_text = raw_key[:40]
        # 同嵌套分支：用完整键名判定敏感键，再截断显示；超长键按敏感处理。
        if len(raw_key) > _MAX_KEY_SCAN_CHARS or _SENSITIVE_KEY_RE.search(raw_key):
            entries.append(f"{key_text}=[REDACTED]")
            redacted = True
            continue
        preview, preview_redacted = _preview_value(value)
        redacted = redacted or preview_redacted
        entry = f"{key_text}={preview}"
        if len(entry) > _MAX_ENTRY_CHARS:
            entry = entry[:_MAX_ENTRY_CHARS] + "…"
            redacted = True
        entries.append(entry)
    if len(args) > len(items):
        entries.append(f"+{len(args) - len(items)} more")
        redacted = True
    bounded: list[str] = []
    used = 0
    for entry in entries:
        if used + len(entry) > _MAX_SUMMARY_CHARS:
            redacted = True
            break
        bounded.append(entry)
        used += len(entry) + 2
    if len(bounded) < len(entries):
        redacted = True
    return {"args_summary": bounded, "args_redacted": redacted}


# ── 控制流异常（executor → loop）────────────────────────────────────────────


class ApprovalRequired(Exception):
    """执行器已停在审批点上：暂停状态（快照 + 任务态）已持久化，等待人类应答。

    只在审批回调返回 "paused"（持久化成功）后抛出——回调失败时执行器走
    结构化降级（approval_unavailable），绝不抛本异常让 run 悬空。
    """

    def __init__(self, request: ApprovalRequest):
        self.request = request
        super().__init__(f"approval required: {request.tool_name}")


class RunCancelled(Exception):
    """协作式取消在检查点被观察到：本 run 收敛为 cancelled（诚实终态）。"""

    def __init__(self, reason: str = "user_cancelled"):
        self.reason = reason
        super().__init__(reason)
