"""计划校验与候选筛选（Step4）。

规则规划器和 LLM 规划器产出的都是 ``OperationSequence``，但来源不同、可信度不同。
本模块提供两件事：

1. ``CandidateSet``：从一次观察里挑出与上传/下载相关的控件（文件框、上传/下载入口、
   提交按钮、链接框、站内入口链接），并把原始 selector/frame 作为**唯一合法目标集合**；
2. ``validate_plan``：对任意来源的次序表做结构校验——动作白名单、目标必须来自候选、
   参数类型、步骤号、条件类型、超时与动作数量上限、禁止代码片段、下载计划必须有真实入口。

原则：模型（或规则）只能「挑候选 + 填参数」，不能凭空创造定位器，也不能把页面文字
当成指令执行。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from training.browser import ControlInfo, PageSnapshot
from training.models import (
    ACTIONS,
    ACTION_PARAMS,
    CONDITION_TYPES,
    KNOWN_VARIABLES,
    MAX_TIMEOUT_MS,
    OperationSequence,
    OperationStep,
)

# --------------------------------------------------------------------------- #
# 关键词（多语言；只用来挑候选，不当作可下载/可上传的证据）
# --------------------------------------------------------------------------- #
KEYWORDS: dict[str, tuple[str, ...]] = {
    "upload": (
        "upload", "choose file", "browse", "add file", "select file",
        "上传", "上傳", "选择文件", "選擇檔案", "添加文件",
        "загрузить", "загрузка", "выберите файл", "отправить файл",
        "رفع", "تحميل ملف", "اختر ملف", "أضف ملفات", "رفع ملفات",
        "بارگذاری", "آپلود", "افزودن فایل", "انتخاب فایل",
        "téléverser", "envoyer un fichier", "choisir un fichier",
        "subir", "cargar archivo", "elegir archivo", "enviar archivo",
        "hochladen", "datei auswählen", "carica file",
    ),
    "download": (
        "download", "save file", "get file",
        "下载", "下載", "保存文件",
        "скачать", "загрузить файл",
        "تحميل", "تنزيل",
        "télécharger", "enregistrer",
        "descargar", "guardar archivo",
        "herunterladen", "scarica",
    ),
    "submit": (
        "submit", "send", "share", "start upload", "confirm", "continue",
        # T18：`#send-btn` 的默认文案是「Launch transfer」——"transfer" 本身不在 submit 组，
        # 只加这一条短语（不单放 "launch"，避免命中 "Launch app" 这类营销按钮）。
        "launch transfer",
        "提交", "发送", "分享", "确定", "继续",
        "отправить", "поделиться", "продолжить",
        "إرسال", "مشاركة", "متابعة",
        "envoyer", "partager", "continuer",
        "enviar", "compartir", "continuar",
        "absenden", "senden", "weiter", "invia",
    ),
    # F-08-03：只负责「开始传输」的按钮（Poursuivre / Начать загрузку / Démarrer）。
    # 单独成一组是为了不动 "submit" 语义：这类按钮不给 "submit" 角色，由 analyzer
    # 在「没有提交控件」时才拿来补一次有界点击。
    "start_trigger": (
        "poursuivre", "démarrer", "demarrer", "commencer", "lancer",
        "начать", "start transfer", "start upload", "start sending",
        "iniciar", "empezar", "übertragen", "başlat",
        "开始上传", "开始传输", "下一步",
    ),
    "link_box": (
        "link", "url", "share link", "copy link",
        "链接", "链接地址", "复制链接",
        "ссылка", "поделиться ссылкой",
        "رابط", "نسخ الرابط",
        "lien", "partager le lien",
        "enlace", "compartir enlace",
        "link teilen",
    ),
    "entry": (
        "file", "files", "upload", "download", "share", "transfer", "send",
        "文件", "上传", "下载", "分享", "传输",
        "файл", "файлы", "загрузить", "скачать", "обмен",
        "ملف", "ملفات", "رفع", "تحميل", "مشاركة", "أضف", "ارفع", "إرسال",
        "فایل", "فایل‌ها", "افزودن", "ارسال", "بارگذاری",
        "fichier", "fichiers", "téléverser", "télécharger", "partage",
        "archivo", "archivos", "subir", "descargar", "compartir",
        "datei", "dateien", "hochladen", "herunterladen",
    ),
}

#: 疑似可执行代码的特征。命中即拒绝，不做任何求值。
_CODE_PATTERNS = re.compile(
    r"(=>|\bfunction\s*\(|\bimport\s+[a-zA-Z_]|\beval\s*\(|\bexec\s*\(|"
    r"document\.|window\.|<\s*script|\$\s*\(|__[a-zA-Z]+__)"
)

#: 只允许「整个值就是一个占位符」，例如 ``<SHARE_URL>``；不允许 ``http://...`` 字面直链。
_PLACEHOLDER_ONLY_RE = re.compile(r"<([A-Z][A-Z0-9_]*)>")


@dataclass(frozen=True)
class PlanPolicy:
    """计划规模与超时上限。"""

    max_steps: int = 12
    max_actions: int = 10
    max_step_timeout_ms: int = 60_000
    max_total_timeout_ms: int = 240_000
    max_prompt_candidates: int = 40
    max_frames: int = 4


# --------------------------------------------------------------------------- #
# 候选
# --------------------------------------------------------------------------- #
@dataclass
class Candidate:
    """一个可作为动作目标的控件。"""

    index: int
    control: ControlInfo
    roles: list[str] = field(default_factory=list)
    score: float = 0.0

    @property
    def selector(self) -> str:
        return self.control.selector

    @property
    def frame(self) -> str:
        return self.control.frame

    @property
    def label(self) -> str:
        return (
            self.control.text
            or self.control.aria_label
            or self.control.label
            or self.control.placeholder
            or self.control.name
            or self.control.id
        )

    def to_prompt(self) -> dict:
        c = self.control
        return {
            "i": self.index,
            "selector": c.selector,
            "frame": c.frame,
            "tag": c.tag,
            "type": c.control_type,
            "text": c.text[:80],
            "label": c.label[:60],
            "aria": c.aria_label[:60],
            "name": c.name[:40],
            "placeholder": c.placeholder[:40],
            "href": str(c.extra.get("href", ""))[:120],
            "visible": c.visible,
            "disabled": c.disabled,
            "roles": self.roles,
        }


def _blob(control: ControlInfo) -> str:
    return " ".join(
        [
            control.text or "",
            control.aria_label or "",
            control.label or "",
            control.placeholder or "",
            control.name or "",
            control.id or "",
            str(control.extra.get("href", "") or ""),
        ]
    ).lower()


def _hits(text: str, group: str) -> bool:
    return any(word in text for word in KEYWORDS[group])


def _roles_for(control: ControlInfo) -> tuple[list[str], float]:
    """按控件语义打标签并给分。分数只用于排序，不构成「能上传/能下载」的结论。"""
    if control.control_type == "file_input":
        return ["file_input"], 10.0

    blob = _blob(control)
    roles: list[str] = []
    score = 0.0
    if control.control_type in ("button", "link", "other"):
        if _hits(blob, "upload"):
            roles.append("upload_trigger")
            score = max(score, 6.0)
        if _hits(blob, "download"):
            roles.append("download_trigger")
            score = max(score, 6.0)
        if _hits(blob, "submit"):
            roles.append("submit")
            score = max(score, 5.0)
        if control.control_type == "link" and _hits(blob, "entry"):
            roles.append("entry_link")
            score = max(score, 4.0)
        if _hits(blob, "start_trigger"):
            roles.append("start_trigger")
            score = max(score, 3.5)
    if control.control_type == "text_input":
        if "link" in blob or "url" in blob or control.readonly or control.extra.get("readonly"):
            roles.append("link_box")
            score = max(score, 3.0)
    if control.control_type == "select":
        roles.append("select")
        score = max(score, 1.0)
    if roles:
        score += 0.5 if control.visible else 0.0
        score += 0.5 if control.unique else -1.0
    return roles, score


class CandidateSet:
    """一次（或多次）观察得到的目标集合，跨页面合并后用于校验。"""

    def __init__(self, seq_type: str = "upload") -> None:
        self.seq_type = seq_type
        self.candidates: list[Candidate] = []
        self._by_key: dict[tuple[str, str, str], Candidate] = {}
        self.pages: list[str] = []

    # ---- 构建 ----
    @classmethod
    def from_snapshot(cls, snapshot: PageSnapshot, seq_type: str = "upload") -> "CandidateSet":
        instance = cls(seq_type)
        instance.add_snapshot(snapshot)
        return instance

    def add_snapshot(self, snapshot: PageSnapshot) -> list[Candidate]:
        """合并一次观察。同一页面同一控件只更新状态，不重复加入。"""
        added: list[Candidate] = []
        for control in snapshot.controls:
            roles, score = _roles_for(control)
            if not roles:
                continue
            key = (control.selector, control.frame, snapshot.url)
            existing = self._by_key.get(key)
            if existing is not None:
                # 重新观察：刷新可见性/命中数等状态，保留原索引
                existing.control = control
                existing.roles = roles
                existing.score = score
                continue
            candidate = Candidate(index=len(self.candidates) + 1, control=control, roles=roles, score=score)
            self.candidates.append(candidate)
            self._by_key[key] = candidate
            added.append(candidate)
        if snapshot.url and snapshot.url not in self.pages:
            self.pages.append(snapshot.url)
        self.candidates.sort(key=lambda c: (-c.score, c.index))
        return added

    # ---- 查询 ----
    def by_selector(self, selector: str, frame: str | None = None) -> Candidate | None:
        if frame is None:
            for (sel, _frame, _page), candidate in self._by_key.items():
                if sel == selector:
                    return candidate
            return None
        for (sel, _frame, _page), candidate in self._by_key.items():
            if sel == selector and _frame == frame:
                return candidate
        return None

    def file_inputs(self) -> list[Candidate]:
        return [c for c in self.candidates if "file_input" in c.roles]

    def with_role(self, role: str, visible_only: bool = False) -> list[Candidate]:
        return [
            c for c in self.candidates
            if role in c.roles and (c.control.visible or not visible_only)
        ]

    def best(self, *roles: str, visible_only: bool = True) -> Candidate | None:
        pool = [
            c for c in self.candidates
            if any(r in c.roles for r in roles) and (c.control.visible or not visible_only)
        ]
        if not pool:
            return None
        unique = [c for c in pool if c.control.unique]
        return (unique or pool)[0]

    def prompt_payload(self, limit: int = 40) -> list[dict]:
        """给模型的候选列表：按分数排序，文件框永远保留。"""
        chosen: list[Candidate] = []
        for candidate in self.candidates:
            if "file_input" in candidate.roles:
                chosen.append(candidate)
        for candidate in self.candidates:
            if len(chosen) >= limit:
                break
            if candidate not in chosen:
                chosen.append(candidate)
        return [c.to_prompt() for c in chosen[:limit]]

    def selectors(self) -> set[tuple[str, str]]:
        return {(c.selector, c.frame) for c in self.candidates}

    def __len__(self) -> int:
        return len(self.candidates)


# --------------------------------------------------------------------------- #
# 校验
# --------------------------------------------------------------------------- #
def _looks_like_code(text: str) -> bool:
    return bool(text) and bool(_CODE_PATTERNS.search(text))


def _check_params(step: OperationStep, problems: list[str]) -> None:
    params = step.params or {}
    if not isinstance(params, dict):
        problems.append(f"第 {step.step} 步 params 必须是对象")
        return
    allowed = ACTION_PARAMS.get(step.action, ())
    for key, value in params.items():
        if key not in allowed:
            problems.append(f"第 {step.step} 步不支持参数 {key}")
            continue
        if key in ("multiple", "desired"):
            if isinstance(value, bool):
                pass
            elif isinstance(value, str) and value.lower() in ("true", "false"):
                pass
            else:
                problems.append(f"第 {step.step} 步参数 {key} 类型错误（应为布尔或 true/false）")
        if key == "save_to":
            if not isinstance(value, str):
                problems.append(f"第 {step.step} 步参数 save_to 必须是字符串")
            elif value.strip() and value.strip() != "DOWNLOAD_DIR":
                # F03：规划层先拒绝越界写法，执行层再兜一次
                problems.append(
                    f"第 {step.step} 步 save_to 只允许 DOWNLOAD_DIR（收到 {value[:40]!r}）；"
                    "不接受绝对路径、..、其他变量或子目录"
                )
        if key in ("sources", "exclude_patterns"):
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                problems.append(f"第 {step.step} 步参数 {key} 必须是字符串数组")
        if isinstance(value, str) and _looks_like_code(value):
            problems.append(f"第 {step.step} 步参数 {key} 含疑似代码片段")


def _check_target(
    step: OperationStep,
    candidates: CandidateSet,
    problems: list[str],
    *,
    required_role: str | None = None,
) -> None:
    if not step.selector:
        return
    candidate = candidates.by_selector(step.selector, step.frame)
    if candidate is None:
        problems.append(
            f"第 {step.step} 步的目标不在候选控件里（疑似编造定位器）: {step.selector}"
        )
        return
    if not candidate.control.unique:
        problems.append(f"第 {step.step} 步的目标不唯一（命中 {candidate.control.match_count} 个）")
    if required_role and required_role not in candidate.roles:
        problems.append(
            f"第 {step.step} 步的目标不具备 {required_role} 语义（{candidate.label or candidate.selector}）"
        )


def _check_expected(
    step: OperationStep,
    candidates: CandidateSet,
    variables: set[str],
    problems: list[str],
) -> None:
    condition = step.expected
    if condition is None:
        return
    if condition.type not in CONDITION_TYPES:
        problems.append(f"第 {step.step} 步的条件类型不支持: {condition.type}")
        return
    needs_target = "target" in CONDITION_TYPES[condition.type]
    if needs_target and not condition.target:
        problems.append(f"第 {step.step} 步条件 {condition.type} 缺少 target")
    if needs_target and condition.type != "link_found":
        if candidates.by_selector(condition.target) is None and candidates.by_selector(condition.target, step.frame) is None:
            problems.append(
                f"第 {step.step} 步条件引用了不存在的控件（疑似编造）: {condition.target}"
            )
    if condition.type == "link_found" and condition.target not in variables:
        problems.append(f"第 {step.step} 步 link_found 目标变量未声明: {condition.target}")
    if _looks_like_code(condition.value):
        problems.append(f"第 {step.step} 步条件值含疑似代码片段")
    if condition.timeout_ms and condition.timeout_ms > MAX_TIMEOUT_MS:
        problems.append(f"第 {step.step} 步条件超时越界")


def validate_plan(
    seq: OperationSequence,
    candidates: CandidateSet,
    *,
    allowed_urls: set[str] | None = None,
    policy: PlanPolicy | None = None,
) -> list[str]:
    """返回问题列表；空列表表示可用于入库/执行。"""
    policy = policy or PlanPolicy()
    allowed = {"<ENTRY_URL>", "<SHARE_URL>"} | set(allowed_urls or ())
    problems: list[str] = list(seq.problems())

    if len(seq.steps) > policy.max_steps:
        problems.append(f"步骤数 {len(seq.steps)} 超过上限 {policy.max_steps}")
    action_count = sum(1 for s in seq.steps if s.action not in ("wait", "verify"))
    if action_count > policy.max_actions:
        problems.append(f"可执行动作 {action_count} 个，超过上限 {policy.max_actions}")
    total_timeout = sum(max(0, s.timeout_ms) for s in seq.steps)
    if total_timeout > policy.max_total_timeout_ms:
        problems.append(f"累计超时 {total_timeout}ms 超过上限 {policy.max_total_timeout_ms}ms")

    variables = set(seq.variables)
    for step in seq.steps:
        if step.timeout_ms > policy.max_step_timeout_ms:
            problems.append(f"第 {step.step} 步超时 {step.timeout_ms}ms 超过单步上限")
        if step.selector_kind != "css":
            problems.append(f"第 {step.step} 步只允许 css 选择器")
        _check_params(step, problems)

        if step.action == "navigate":
            if step.value not in allowed:
                problems.append(f"第 {step.step} 步导航目标未经确认: {step.value}")
            if step.value.lower().startswith(("javascript:", "data:", "file:")):
                problems.append(f"第 {step.step} 步导航协议不允许: {step.value[:20]}")
        elif step.action == "upload_file":
            if step.value != "<TEST_FILE>":
                problems.append(f"第 {step.step} 步 upload_file 的值必须是 <TEST_FILE>")
            _check_target(step, candidates, problems, required_role="file_input")
        elif step.action == "download":
            _check_target(step, candidates, problems, required_role="download_trigger")
        elif step.action in ("click", "fill", "select", "check", "extract_link"):
            _check_target(step, candidates, problems)

        if step.action == "download" and not step.selector:
            # 无控件时才允许用直链下载，且直链必须来自运行变量（例如 <SHARE_URL>）。
            # 不接受字面 URL：模型/规则不能凭一个字符串就让执行器带着会话 Cookie 去请求任意地址。
            value = (step.value or "").strip()
            match = _PLACEHOLDER_ONLY_RE.fullmatch(value)
            if not match:
                problems.append(
                    f"第 {step.step} 步 download 没有控件选择器时，直链必须来自运行变量"
                    f"（如 <SHARE_URL>），不接受字面 URL: {value[:60]}"
                )
            elif match.group(1) not in variables and match.group(1) not in KNOWN_VARIABLES:
                problems.append(f"第 {step.step} 步 download 引用了未声明的变量: {match.group(1)}")
        if step.action == "click":
            candidate = candidates.by_selector(step.selector, step.frame) if step.selector else None
            if candidate and "entry_link" in candidate.roles and "submit" not in candidate.roles:
                pass  # 允许点击入口链接做站内导航
        if step.action == "extract_link" and step.value not in KNOWN_VARIABLES:
            problems.append(f"第 {step.step} 步提取目标变量未知: {step.value}")
        if step.action == "verify" and step.expected is None:
            problems.append(f"第 {step.step} 步 verify 缺少条件")

        for text in (step.value, step.note):
            if _looks_like_code(text):
                problems.append(f"第 {step.step} 步含疑似代码片段，拒绝执行")
                break
        _check_expected(step, candidates, variables, problems)

    # 类型层面的硬要求：上传必须有 upload_file；下载必须有真实入口
    if seq.seq_type == "upload":
        if not any(s.action == "upload_file" for s in seq.steps):
            problems.append("上传计划缺少 upload_file 动作")
    elif seq.seq_type == "download":
        triggers = [
            s for s in seq.steps
            if s.action == "download"
            or (s.action == "click" and _is_download_trigger(s, candidates))
        ]
        if not triggers:
            problems.append("下载计划没有真实下载入口（navigate + verify 不算下载计划）")
        if not any(s.action == "verify" and s.expected and s.expected.type in ("hash_matches", "file_exists")
                   for s in seq.steps):
            problems.append("下载计划缺少文件校验步骤（file_exists / hash_matches）")

    # 去重：models.problems 与本模块会重复报同一件事，只保留首次
    seen: set[str] = set()
    unique: list[str] = []
    for problem in problems:
        if problem not in seen:
            seen.add(problem)
            unique.append(problem)
    return unique


def _is_download_trigger(step: OperationStep, candidates: CandidateSet) -> bool:
    candidate = candidates.by_selector(step.selector, step.frame) if step.selector else None
    return bool(candidate and "download_trigger" in candidate.roles)


# --------------------------------------------------------------------------- #
# LLM 输出解析
# --------------------------------------------------------------------------- #
def parse_llm_steps(content: str, policy: PlanPolicy | None = None) -> list[OperationStep]:
    """把模型返回的 JSON 转成步骤；只取白名单字段，不做任何求值。"""
    policy = policy or PlanPolicy()
    text = (content or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lstrip().lower().startswith("json"):
            text = text.lstrip()[4:]
    data = json.loads(text)
    raw_steps = data.get("steps") if isinstance(data, dict) else data
    if not isinstance(raw_steps, list):
        raise ValueError("模型输出不是步骤数组")

    steps: list[OperationStep] = []
    for index, item in enumerate(raw_steps[: policy.max_steps + 1], start=1):
        if not isinstance(item, dict):
            raise ValueError(f"第 {index} 个步骤不是对象")
        action = str(item.get("action", "")).strip()
        value = str(item.get("value", "") or "")
        if action == "fill" and "<TEST_FILE>" in value:
            action = "upload_file"  # 契约要求：文件上传用 upload_file
        steps.append(
            OperationStep(
                step=int(item.get("step", index) or index),
                action=action,
                control_name=str(item.get("control_name", "") or "")[:80],
                selector=str(item.get("selector", "") or ""),
                selector_kind=str(item.get("selector_kind", "css") or "css"),
                frame=str(item.get("frame", "") or ""),
                value=value,
                params=dict(item.get("params") or {}),
                expected=_parse_condition(item.get("expected")),
                timeout_ms=int(item.get("timeout_ms", 0) or 0),
                note=str(item.get("note", "") or "")[:200],
            )
        )

    # 步骤号也必须校验，不能靠后面重编号「掩盖」模型给的乱号
    numbers = [step.step for step in steps]
    if numbers != list(range(1, len(steps) + 1)):
        raise ValueError(f"模型步骤号必须从 1 连续递增，收到 {numbers[:8]}")
    return steps


def _parse_condition(raw) -> "Condition | None":  # noqa: F821 - 延迟导入在下方
    if not isinstance(raw, dict):
        return None
    from training.models import Condition

    return Condition(
        type=str(raw.get("type", "") or ""),
        target=str(raw.get("target", "") or ""),
        value=str(raw.get("value", "") or ""),
        timeout_ms=int(raw.get("timeout_ms", 0) or 0),
        optional=bool(raw.get("optional", False)),
    )


def prompts_to_text(payload: list[dict]) -> str:
    """把候选列表压成给模型的紧凑文本（一行一个，便于模型原样引用 selector）。"""
    return "\n".join(json.dumps(item, ensure_ascii=False) for item in payload)
