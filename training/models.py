"""数据契约：操作次序表的结构、动作/条件白名单与校验（schema_version = 2）。

本文件是训练阶段产物与执行阶段输入之间的唯一契约。**改字段必须先改
``training/data_interface.md``**，否则执行器、回放和导出会读到不一致的数据。

约定要点：

- 动作只有 10 种（``ACTIONS``），文件上传用 ``upload_file``，不再与文本 ``fill`` 混用。
- 等待和校验只用结构化条件（``Condition``），类型受 ``CONDITION_TYPES`` 限制，
  **不接受模型生成的 Python / JS / shell 片段**。
- 可复用的次序表里只保存占位符（``<TEST_FILE>`` 等），真实路径、链接和哈希
  写入某次 ``runs`` / ``artifacts`` 记录。
- 只有经过真实上传/下载并用哈希核对过的次序表才能标 ``verified``；生成即 ``generated``，
  页面失效后标 ``stale``。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

#: 当前契约版本。加载旧 JSON 时按此字段判断是否需要迁移。
SCHEMA_VERSION = 2

#: 受支持的契约版本。未知版本必须显式拒绝：按当前版本语义执行未来格式
#: 会把不认识的字段/动作当成默认值，属于静默误读。
SUPPORTED_SCHEMA_VERSIONS = (SCHEMA_VERSION,)


class UnsupportedSchemaVersion(ValueError):
    """解析到不在 ``SUPPORTED_SCHEMA_VERSIONS`` 内的版本。

    解析阶段就抛出，避免对象被当成当前版本继续执行；调用方应把它
    转换成 ``PlanValidationError`` 或输入错误，而不是吞掉。
    """

    def __init__(self, version: Any) -> None:
        self.version = version
        super().__init__(
            f"不支持的 schema_version: {version!r}"
            f"（当前仅支持 {', '.join(str(v) for v in SUPPORTED_SCHEMA_VERSIONS)}）"
        )

SEQ_TYPES = ("upload", "download")

#: 次序表状态。generated=已生成未验证；verified=真实跑通并校验；stale=曾通过但已失效
SEQ_STATUSES = ("generated", "verified", "stale")

#: 运行终态（pending/running 仅用于执行过程中）
RUN_STATUSES = ("pending", "running", "succeeded", "failed", "blocked", "skipped")

#: 错误码：失败原因单独记录，不塞进状态字段
ERROR_CODES = (
    "NO_UPLOAD_ENTRY",
    "TOOL_FRAME_ERROR",   # T14：读不到内嵌 iframe（工具受限，不是站点无入口）
    "TOOL_DOM_UNREADABLE",  # T15：closed shadow root / 跨域区域读不到（同上）
    "SUBMIT_FORM_MISMATCH",  # T17：提交按钮不属于含文件框的表单（R7 护栏）
    "SUBMIT_CONTROL_DISABLED",  # T18：等 3s 仍 disabled（选文件未被接受/结构变了）
    "NO_DOWNLOAD_ENTRY",
    "LINK_NOT_FOUND",
    "SHARE_LINK_NOT_VERIFIED",
    "SHARE_LINK_UNREACHABLE",
    "LINK_CONSUMED",
    "MISSING_ARTIFACT",
    "INVALID_FILE",
    "SIZE_MISMATCH",
    "HASH_MISMATCH",
    "AUTH_REQUIRED",
    "CAPTCHA_REQUIRED",
    "PAYMENT_REQUIRED",
    "TIMEOUT",
    "NETWORK_ERROR",
    "INVALID_PLAN",
    "ACTION_INVALID",
    "LOCATOR_NOT_FOUND",
    "LOCATOR_AMBIGUOUS",
    "MISSING_VARIABLE",
    "EXECUTION_ERROR",
    "LLM_ERROR",
    # Step7：回放前置条件与失效
    "SEQUENCE_NOT_VERIFIED",
    "NO_REPLAY_CANDIDATE",
    "REPLAY_SAME_FILE",
    "REPLAY_REUSED_LINK",
)

#: 动作白名单，以及每个动作必填的字段
ACTIONS: dict[str, tuple[str, ...]] = {
    "navigate": ("value",),                                   # value = URL 或 <ENTRY_URL>
    "upload_file": ("selector", "value"),                     # value = <TEST_FILE>
    "fill": ("selector", "value"),
    "click": ("selector",),
    "select": ("selector", "value"),
    "check": ("selector",),                                   # value 可为 true/false，空=true
    "wait": ("timeout_ms",),
    "extract_link": ("value",),                               # value = 变量名，如 SHARE_URL
    "download": (),                                           # selector 或 value(URL) 至少一个
    "verify": ("expected",),
}

#: 每个动作允许出现的额外参数键，防止 params 变成任意 JSON 口袋
ACTION_PARAMS: dict[str, tuple[str, ...]] = {
    "navigate": (),
    "upload_file": ("multiple",),
    "fill": (),
    "click": ("submit_guard",),
    "select": (),
    "check": ("desired",),
    "wait": (),
    "extract_link": ("sources", "exclude_patterns"),
    "download": ("save_to",),
    "verify": (),
}

#: 条件类型 → 必填字段。统一形状 (type, target, value, timeout_ms, optional)
CONDITION_TYPES: dict[str, tuple[str, ...]] = {
    "url_changed": (),                    # 与进入本步前的 URL 不同
    "url_matches": ("value",),            # 正则匹配当前 URL
    "element_visible": ("target",),       # 选择器命中且可见
    "element_hidden": ("target",),
    # T21（F-R7-01）：元素已挂载即可，不论可见/隐藏。用于「隐藏 file input +
    # 执行期可能把它渲染成可见」的场景——element_hidden 会因为后者永远等不到。
    "element_present": ("target",),
    "element_enabled": ("target",),       # 可见且未 disabled
    "text_visible": ("value",),           # 页面可见文本包含
    "text_absent": ("value",),
    "link_found": ("target",),            # extract_link 写出的变量非空
    "value_equals": ("target", "value"),  # 控件值等于（只读输入框取分享链接）
    "download_started": (),               # 浏览器触发下载事件
    "file_exists": ("value",),            # 落盘文件存在（value 可含 <VAR>）
    "hash_matches": ("value",),           # SHA-256 与 <ORIGINAL_SHA256> 或字面量一致
}

#: 条件类型的中文说明，用于导出四列表的「预期结果」列
CONDITION_LABELS: dict[str, str] = {
    "url_changed": "页面地址发生变化",
    "url_matches": "页面地址匹配 {value}",
    "element_visible": "元素可见：{target}",
    "element_hidden": "元素隐藏：{target}",
    "element_present": "元素已挂载：{target}",
    "element_enabled": "元素可交互：{target}",
    "text_visible": "页面出现文本：{value}",
    "text_absent": "页面不含文本：{value}",
    "link_found": "已提取到变量 {target}",
    "value_equals": "控件 {target} 的值等于 {value}",
    "download_started": "浏览器触发下载事件",
    "file_exists": "文件已落盘：{value}",
    "hash_matches": "SHA-256 与 {value} 一致",
}

#: 运行期由执行器提供的变量。次序表里只能出现这些占位符。
#: TEST_FILE / SHARE_URL / DOWNLOAD_DIR 是 Step2 明确要求的三个。
KNOWN_VARIABLES: dict[str, str] = {
    "TEST_FILE": "本次上传的测试文件绝对路径（执行器生成，文件名含唯一标识）",
    "SHARE_URL": "上传后提取到的分享落地页 URL（本次运行产生）",
    "DOWNLOAD_DIR": "本次运行的独立下载目录",
    "ORIGINAL_SHA256": "测试文件原始 SHA-256",
    "ENTRY_URL": "服务入口 URL（来自 services.entry_url）",
    "DOWNLOADED_FILE": "下载完成后落盘文件的绝对路径",
    "RUN_ID": "本次运行的 run_id",
    "SERVICE_ID": "稳定服务 ID",
    "ARTIFACT_ID": "本次测试文件的 artifact_id",
}

_PLACEHOLDER_RE = re.compile(r"<([A-Z][A-Z0-9_]*)>")

SELECTOR_KINDS = ("css", "xpath")

#: 单步超时上限（毫秒）。超过这个值视为规划异常，而不是「更保险」。
MAX_TIMEOUT_MS = 180_000


# --------------------------------------------------------------------------- #
# 条件
# --------------------------------------------------------------------------- #
@dataclass
class Condition:
    """机器可判定的等待/校验条件。

    只描述「检查什么」，不携带可执行代码。执行器（Step5 起）负责实现每种类型，
    遇到未知类型必须报错而不是忽略。
    """

    type: str
    target: str = ""       # 选择器或变量名
    value: str = ""        # 期望值/正则/哈希/文本，可含 <VAR>
    timeout_ms: int = 0    # 0 表示沿用所在步骤的超时
    optional: bool = False  # 仅记录结果，不因失败中断

    def to_dict(self) -> dict:
        return {
            "type": self.type,
            "target": self.target,
            "value": self.value,
            "timeout_ms": self.timeout_ms,
            "optional": self.optional,
        }

    @classmethod
    def from_dict(cls, data: dict | None) -> "Condition | None":
        if not data:
            return None
        return cls(
            type=str(data.get("type", "")),
            target=str(data.get("target", "") or ""),
            value=str(data.get("value", "") or ""),
            timeout_ms=int(data.get("timeout_ms", 0) or 0),
            optional=bool(data.get("optional", False)),
        )

    def describe(self) -> str:
        if self.type not in CONDITION_LABELS:
            return f"未知条件：{self.type}"
        text = CONDITION_LABELS[self.type].format(target=self.target, value=self.value)
        return text + ("（可选）" if self.optional else "")

    def problems(self, timeout_ms: int = 0) -> list[str]:
        out: list[str] = []
        if self.type not in CONDITION_TYPES:
            return [f"条件类型不在白名单: {self.type or '(空)'}"]
        for name in CONDITION_TYPES[self.type]:
            if name == "expected":
                continue
            if not getattr(self, name, ""):
                out.append(f"条件 {self.type} 缺少必填字段 {name}")
        effective = self.timeout_ms or timeout_ms
        if effective < 0 or effective > MAX_TIMEOUT_MS:
            out.append(f"条件超时越界: {effective}ms")
        return out


# --------------------------------------------------------------------------- #
# 步骤
# --------------------------------------------------------------------------- #
@dataclass
class OperationStep:
    """操作次序表中的一步。字段与 ``data_interface.md`` 一一对应。"""

    step: int                              # 步骤号，从 1 连续
    action: str                            # 见 ACTIONS
    control_name: str = ""                 # 控件名称（人读）
    selector: str = ""                     # 定位表达式
    selector_kind: str = "css"             # css / xpath
    frame: str = ""                        # iframe 链路，如 "iframe#main >> iframe#editor"
    value: str = ""                        # 操作数：URL/文本/选项/变量名/占位符
    params: dict = field(default_factory=dict)   # 受 ACTION_PARAMS 限制的附加参数
    expected: Condition | None = None      # 本步完成的可判定条件
    timeout_ms: int = 0                    # 本步超时
    note: str = ""

    def to_dict(self) -> dict:
        return {
            "step": self.step,
            "action": self.action,
            "control_name": self.control_name,
            "selector": self.selector,
            "selector_kind": self.selector_kind,
            "frame": self.frame,
            "value": self.value,
            "params": dict(self.params or {}),
            "expected": self.expected.to_dict() if self.expected else None,
            "timeout_ms": self.timeout_ms,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "OperationStep":
        return cls(
            step=int(data.get("step", 0) or 0),
            action=str(data.get("action", "")),
            control_name=str(data.get("control_name", "") or ""),
            selector=str(data.get("selector", "") or ""),
            selector_kind=str(data.get("selector_kind", "css") or "css"),
            frame=str(data.get("frame", "") or ""),
            value=str(data.get("value", "") or ""),
            params=dict(data.get("params") or {}),
            expected=Condition.from_dict(data.get("expected")),
            timeout_ms=int(data.get("timeout_ms", 0) or 0),
            note=str(data.get("note", "") or ""),
        )

    def expected_text(self) -> str:
        if self.expected:
            return self.expected.describe()
        if self.action == "wait":
            return f"最多等待 {self.timeout_ms}ms"
        if self.action == "navigate":
            return "页面加载完成"
        return ""

    def to_row(self) -> dict:
        """导出四列表：步骤 / 目标控件 / 操作 / 预期结果。"""
        return {
            "步骤": self.step,
            "目标控件": self.control_name or self.selector,
            "操作": _action_text(self),
            "预期结果": self.expected_text(),
        }

    def problems(self) -> list[str]:
        out: list[str] = []
        tag = f"第 {self.step} 步({self.action or '空动作'})"
        if self.action not in ACTIONS:
            return [f"{tag} 动作不在白名单"]
        for name in ACTIONS[self.action]:
            if name == "expected":
                if not self.expected:
                    out.append(f"{tag} 缺少 expected 条件")
                continue
            if not getattr(self, name, ""):
                out.append(f"{tag} 缺少必填字段 {name}")
        if self.selector_kind not in SELECTOR_KINDS:
            out.append(f"{tag} selector_kind 非法: {self.selector_kind}")
        allowed = ACTION_PARAMS[self.action]
        for key in (self.params or {}):
            if key not in allowed:
                out.append(f"{tag} 不支持的参数 {key}")
        if self.action == "download" and not (self.selector or self.value):
            out.append(f"{tag} download 需要 selector 或 value")
        if self.action == "extract_link" and self.value not in KNOWN_VARIABLES:
            out.append(f"{tag} extract_link 目标变量未知: {self.value}")
        if self.timeout_ms < 0 or self.timeout_ms > MAX_TIMEOUT_MS:
            out.append(f"{tag} 超时越界: {self.timeout_ms}ms")
        if self.expected:
            out.extend(f"{tag} {msg}" for msg in self.expected.problems(self.timeout_ms))
        return out


def _action_text(step: OperationStep) -> str:
    """把一步操作翻译成人能读的一句（用于四列表）。"""
    if step.action == "navigate":
        return f"打开 {step.value}"
    if step.action == "upload_file":
        return f"选择文件 {step.value}"
    if step.action == "fill":
        return f"填写 {step.value}"
    if step.action == "click":
        return "点击"
    if step.action == "select":
        return f"选择 {step.value}"
    if step.action == "check":
        return "勾选" if str(step.params.get("desired", "true")).lower() != "false" else "取消勾选"
    if step.action == "wait":
        return f"等待（≤{step.timeout_ms}ms）"
    if step.action == "extract_link":
        return f"提取链接 → {step.value}"
    if step.action == "download":
        return "下载文件"
    if step.action == "verify":
        return "校验"
    return step.action


# --------------------------------------------------------------------------- #
# 次序表
# --------------------------------------------------------------------------- #
@dataclass
class OperationSequence:
    """一张完整的操作次序表（上传或下载）。"""

    site_url: str
    domain: str
    seq_type: str                                  # upload / download
    steps: list[OperationStep] = field(default_factory=list)
    source: str = "rule"                           # rule / llm / manual / legacy_migration
    status: str = "generated"                      # generated / verified / stale
    sequence_id: str = ""
    service_id: str = ""
    version: int = 0
    schema_version: int = SCHEMA_VERSION
    variables: list[str] = field(default_factory=list)
    created_at: str = ""
    verified_at: str = ""
    last_passed_at: str = ""
    note: str = ""

    # ---- 序列化 ----
    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "sequence_id": self.sequence_id,
            "service_id": self.service_id,
            "site_url": self.site_url,
            "domain": self.domain,
            "seq_type": self.seq_type,
            "version": self.version,
            "source": self.source,
            "status": self.status,
            "variables": list(self.variables),
            "created_at": self.created_at,
            "verified_at": self.verified_at,
            "last_passed_at": self.last_passed_at,
            "note": self.note,
            "steps": [s.to_dict() for s in self.steps],
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    @classmethod
    def from_dict(cls, data: dict) -> "OperationSequence":
        raw_version = data.get("schema_version", SCHEMA_VERSION)
        try:
            version = int(raw_version) if raw_version not in (None, "") else SCHEMA_VERSION
        except (TypeError, ValueError):
            raise UnsupportedSchemaVersion(raw_version) from None
        if version not in SUPPORTED_SCHEMA_VERSIONS:
            raise UnsupportedSchemaVersion(version)
        return cls(
            site_url=str(data.get("site_url", "") or ""),
            domain=str(data.get("domain", "") or ""),
            seq_type=str(data.get("seq_type", "") or ""),
            steps=[OperationStep.from_dict(x) for x in (data.get("steps") or [])],
            source=str(data.get("source", "rule") or "rule"),
            status=str(data.get("status", "generated") or "generated"),
            sequence_id=str(data.get("sequence_id", "") or ""),
            service_id=str(data.get("service_id", "") or ""),
            version=int(data.get("version", 0) or 0),
            schema_version=version,
            variables=list(data.get("variables") or []),
            created_at=str(data.get("created_at", "") or ""),
            verified_at=str(data.get("verified_at", "") or ""),
            last_passed_at=str(data.get("last_passed_at", "") or ""),
            note=str(data.get("note", "") or ""),
        )

    @classmethod
    def from_json(cls, text: str) -> "OperationSequence":
        return cls.from_dict(json.loads(text))

    # ---- 人读导出 ----
    def to_table(self) -> list[dict]:
        return [s.to_row() for s in self.steps]

    def to_markdown(self) -> str:
        head = (
            f"### {self.domain} · {'上传' if self.seq_type == 'upload' else '下载'}次序表 "
            f"(v{self.version or '?'} / {self.status})\n\n"
            "| 步骤 | 目标控件 | 操作 | 预期结果 |\n| --- | --- | --- | --- |\n"
        )
        rows = [
            f"| {r['步骤']} | {_cell(r['目标控件'])} | {_cell(r['操作'])} | {_cell(r['预期结果'])} |"
            for r in self.to_table()
        ]
        return head + "\n".join(rows) + "\n"

    # ---- 校验 ----
    def declared_variables(self) -> list[str]:
        """按出现顺序收集本表用到的占位符。"""
        found: list[str] = []

        def scan(text: str) -> None:
            for name in _PLACEHOLDER_RE.findall(text or ""):
                if name not in found:
                    found.append(name)

        for step in self.steps:
            scan(step.value)
            if step.expected:
                scan(step.expected.value)
                scan(step.expected.target)
            for v in (step.params or {}).values():
                if isinstance(v, str):
                    scan(v)
            # extract_link 的目标、download 的 save_to 是变量名（不带尖括号），也要算作使用
            if step.action == "extract_link" and step.value and step.value not in found:
                found.append(step.value)
            save_to = (step.params or {}).get("save_to")
            if isinstance(save_to, str) and save_to and save_to not in found:
                found.append(save_to)
        return found

    def problems(self) -> list[str]:
        out: list[str] = []
        # F10：版本是执行语义的一部分。未知版本按 v2 跑等于猜，必须先拒绝。
        if self.schema_version not in SUPPORTED_SCHEMA_VERSIONS:
            out.append(
                f"不支持的 schema_version: {self.schema_version!r}"
                f"（当前仅支持 {', '.join(str(v) for v in SUPPORTED_SCHEMA_VERSIONS)}）"
            )
        if self.seq_type not in SEQ_TYPES:
            out.append(f"seq_type 非法: {self.seq_type}")
        if self.status not in SEQ_STATUSES:
            out.append(f"status 非法: {self.status}")
        if not self.steps:
            out.append("步骤为空")
        expected_numbers = list(range(1, len(self.steps) + 1))
        if [s.step for s in self.steps] != expected_numbers:
            out.append("步骤号必须从 1 连续递增")
        for step in self.steps:
            out.extend(step.problems())
            # F03：落盘目录只允许本次运行的 DOWNLOAD_DIR。放在契约层校验，
            # 这样手写 JSON、replay 加载、入库前都会拒绝越界写法，而不只是执行时。
            if step.action == "download":
                save_to = (step.params or {}).get("save_to")
                if save_to is not None and (
                    not isinstance(save_to, str)
                    or (save_to.strip() and save_to.strip() != "DOWNLOAD_DIR")
                ):
                    out.append(
                        f"第 {step.step} 步 download.save_to 只允许 DOWNLOAD_DIR"
                        f"（收到 {str(save_to)[:40]!r}）"
                    )

        used = self.declared_variables()
        for name in used:
            if name not in KNOWN_VARIABLES:
                out.append(f"未定义的占位符 <{name}>")
            elif name not in self.variables:
                out.append(f"占位符 <{name}> 未在 variables 中声明")
        for name in self.variables:
            if name not in KNOWN_VARIABLES:
                out.append(f"variables 中出现未知占位符 {name}")
        return out

    def is_valid(self) -> bool:
        return not self.problems()

    def is_executable(self) -> bool:
        """只有真实校验通过的次序表才允许进入实际传输（Step7 回放）。"""
        return self.status == "verified" and self.is_valid()


def _cell(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ") or "-"


# --------------------------------------------------------------------------- #
# 变量替换
# --------------------------------------------------------------------------- #
class MissingVariableError(KeyError):
    """执行时缺少必需的运行变量。"""


def render(text: str, variables: dict[str, Any]) -> str:
    """把 ``<VAR>`` 替换成运行值；缺变量直接报错，绝不静默留空。"""

    def repl(match: re.Match) -> str:
        name = match.group(1)
        if name not in variables or variables[name] in (None, ""):
            raise MissingVariableError(name)
        return str(variables[name])

    return _PLACEHOLDER_RE.sub(repl, text or "")


def validate_sequence(seq: OperationSequence) -> list[str]:
    """对外暴露的校验入口，返回问题列表（空列表 = 通过）。"""
    return seq.problems()
