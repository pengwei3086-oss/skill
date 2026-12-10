"""Step5：通用动作执行器与真实上传训练。

职责边界：

- **执行器**（``execute_sequence``）只负责「按次序表动作 + 校验条件 + 记录日志」，
  不判断站点是否真的托管了文件。任何一步失败都返回失败，绝不把「点了按钮」当成成功。
- **上传训练**（``train_upload``）负责：生成/加载测试文件 → 规划 → 执行 → 提取分享链接
  → 在**新的隔离上下文**里验证链接 → 分类存储形态 → 写 ``runs`` / ``artifacts`` / ``observations``。
- 上传成功**不等于**次序表 ``verified``：只有 Step6 下载并用哈希核对后才可以标记。
- 需要账号、验证码、付费或 P2P 在线发送的流程单独分类记录，不让整批任务崩溃。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

from training.config import CONFIG
from training.errors import (
    ActionValidationError,
    AmbiguousLocatorError,
    BrowserError,
    ConditionTimeout,
    DownloadError,
    HashMismatchError,
    InvalidDownloadError,
    LinkConsumedError,
    LinkNotFoundError,
    LocatorNotFoundError,
    NotImplementedStepError,
    PlanValidationError,
    SizeMismatchError,
    TrainingError,
    UnsupportedScenario,
)
from training.models import (
    KNOWN_VARIABLES,
    Condition,
    MissingVariableError,
    OperationSequence,
    OperationStep,
    render,
)
from training.submit_policy import can_submit
from training.link_policy import installer_reason, share_token_evidence, slug_reason
from training.auth_policy import classify_auth_signals, collect_auth_signals

#: 测试文件前缀；文件名里带时间戳与随机标识，便于在分享页上核对
TEST_FILE_PREFIX = "trainprobe"

#: 测试文件上限：小体积，避免给站点造成负担
MAX_TEST_FILE_BYTES = 256 * 1024

#: HTML 探测只读头部这么多字节，不做整文件解析（F13）
HTML_PROBE_BYTES = 512

#: 直链下载的默认字节上限（64MB）；环境变量可覆盖，0 表示不限
DEFAULT_MAX_DIRECT_DOWNLOAD_BYTES = 64 * 1024 * 1024
DOWNLOAD_LIMIT_ENV = "TRAIN_MAX_DOWNLOAD_BYTES"


def _read_byte_limit(name: str, default: int) -> int:
    """读取字节上限环境变量，非法值不拖垮 import（F13 边界）。

    - 未设置 / 空串 / 非法 / 负数 → ``default``；非法与负数向 stderr 告警一次；
    - ``"0"`` → 0，表示不限；
    - 正整数 → 原值。

    旧实现 ``int(os.environ.get(...) or 0)`` 会在 ``TRAIN_MAX_DOWNLOAD_BYTES=abc`` 时
    让 import 直接抛 ``ValueError``，而空串会被当成 0 静默关闭上限。
    """
    fallback = max(0, int(default))
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return fallback
    text = str(raw).strip()
    try:
        value = int(text)
    except (TypeError, ValueError):
        print(
            f"[警告] {name}={text!r} 不是整数，回落到默认上限 {fallback} 字节",
            file=sys.stderr,
        )
        return fallback
    if value < 0:
        print(
            f"[警告] {name}={text!r} 为负数，回落到默认上限 {fallback} 字节",
            file=sys.stderr,
        )
        return fallback
    return value


#: 直链下载的字节上限与落盘分块；0=不限（显式设置时）
MAX_DIRECT_DOWNLOAD_BYTES = _read_byte_limit(
    DOWNLOAD_LIMIT_ENV, DEFAULT_MAX_DIRECT_DOWNLOAD_BYTES
)
DOWNLOAD_CHUNK_BYTES = 256 * 1024

#: 写入前要求的最小剩余空间（在文件大小之外预留）
DISK_SPACE_MARGIN_BYTES = 16 * 1024 * 1024

#: 上传后等待分享链接出现的默认时长（毫秒）
DEFAULT_LINK_WAIT_MS = 30_000

#: 新上下文验证分享页的默认超时
DEFAULT_SHARE_VERIFY_MS = 20_000

#: 选择器类动作
SELECTOR_ACTIONS = ("upload_file", "fill", "click", "select", "check")

#: 站点存储形态（写入 artifacts.storage_policy）
STORAGE_POLICIES = (
    "anonymous_hosted",
    "p2p_sender_online",
    "requires_auth",
    "captcha_required",
    "payment_required",
    "unknown",
)


# --------------------------------------------------------------------------- #
# 测试文件
# --------------------------------------------------------------------------- #
@dataclass
class TestFile:
    """本次上传使用的测试文件及其指纹。"""

    path: str
    filename: str
    size_bytes: int
    sha256: str
    token: str
    generated: bool = False

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "filename": self.filename,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "token": self.token,
            "generated": self.generated,
        }


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def make_test_file(
    directory: str | Path,
    *,
    token: str = "",
    target_bytes: int = 2048,
) -> TestFile:
    """生成一个不含敏感信息的小型测试文件。

    文件名带唯一标识（时间戳 + 随机串），内容是可读说明 + 确定性填充，
    既方便在分享页上肉眼核对，也方便用 SHA-256 做下载一致性校验。
    """
    token = token or uuid.uuid4().hex
    target_bytes = max(512, min(int(target_bytes), MAX_TEST_FILE_BYTES))
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    filename = f"{TEST_FILE_PREFIX}-{stamp}-{token[:8]}.txt"
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / filename

    header = (
        "TRAINING TEST FILE - NOT REAL DATA\n"
        f"marker: {token}\n"
        f"created: {datetime.now().isoformat(timespec='seconds')}\n"
        "purpose: upload/download round-trip check for the training pipeline\n"
        "content: deterministic filler below, safe to publish\n"
        "---\n"
    ).encode("utf-8")
    filler_unit = hashlib.sha256(token.encode("utf-8")).hexdigest()
    filler = (filler_unit * ((target_bytes // len(filler_unit)) + 1)).encode("ascii")
    payload = header + filler[: max(0, target_bytes - len(header))]
    path.write_bytes(payload)

    return TestFile(
        path=str(path),
        filename=filename,
        size_bytes=path.stat().st_size,
        sha256=_sha256_file(path),
        token=token,
        generated=True,
    )


def load_test_file(path: str | Path) -> TestFile:
    """使用明确指定的测试文件；不存在或为空直接报错，不静默造一个替代品。"""
    p = Path(path).expanduser()
    if not p.is_file():
        raise ActionValidationError(
            f"指定的测试文件不存在: {p}",
            "只接受本任务生成的文件或明确给出的现有文件",
        )
    if p.stat().st_size == 0:
        raise ActionValidationError(f"测试文件为空: {p}", "空文件无法验证上传与下载")
    if p.stat().st_size > MAX_TEST_FILE_BYTES:
        raise ActionValidationError(
            f"测试文件过大: {p.stat().st_size} 字节",
            f"请控制在 {MAX_TEST_FILE_BYTES} 字节以内，避免给站点造成负担",
        )
    token = ""
    try:
        head = p.read_text(encoding="utf-8", errors="ignore")[:4096]
        match = re.search(r"marker:\s*([0-9a-zA-Z_-]{6,})", head)
        token = match.group(1) if match else ""
    except Exception:
        token = ""
    return TestFile(
        path=str(p.resolve()),
        filename=p.name,
        size_bytes=p.stat().st_size,
        sha256=_sha256_file(p),
        token=token,
        generated=False,
    )


# --------------------------------------------------------------------------- #
# 分享链接：采集、过滤、打分
# --------------------------------------------------------------------------- #
_AD_HOSTS = (
    "doubleclick.net",
    "googlesyndication.com",
    "googleadservices.com",
    "google-analytics.com",
    "googletagmanager.com",
    "gstatic.com",
    "facebook.com",
    "adservice.google.com",
    "amazon-adsystem.com",
    "taboola.com",
    "outbrain.com",
)

#: 明显不是「文件分享落地页」的路径词
_EXCLUDE_PATH_WORDS = (
    "/help",
    "/faq",
    "/support",
    "/terms",
    "/privacy",
    "/about",
    "/contact",
    "/login",
    "/signin",
    "/sign-in",
    "/signup",
    "/register",
    "/pricing",
    "/plans",
    "/blog",
    "/news",
    "/docs",
    "/advert",
    "/ads/",
    "/ad/",
    "/cookie",
)

_TRACKER_PARAMS = ("utm_", "gclid", "fbclid", "yclid", "mc_cid", "mc_eid")

#: T21（F-R7-05）：社交平台「分享按钮」的域名。R7-A 的 filexl 抓到的是
#: ``https://t.me/share/url?url=<真实链接>&text=…``——地址里带文件名，旧规则
#: 给了它 6 分并当成分享链接，结果下载的是 Telegram 页面。
_SOCIAL_HOSTS = (
    "t.me", "telegram.me", "telegram.org", "telegram.dog",
    "twitter.com", "x.com", "facebook.com", "fb.com", "fb.me",
    "linkedin.com", "wa.me", "api.whatsapp.com", "whatsapp.com",
    "reddit.com", "pinterest.com", "tumblr.com", "vk.com", "ok.ru",
    "threads.net", "bsky.app", "mastodon.social", "getpocket.com",
    "flipboard.com", "news.ycombinator.com", "buffer.com", "hootsuite.com",
)

#: T21（F-R7-05）：站点自身「通用页」的最后一段。这些页面在地址栏里长得像
#: 随机 token（``/dashboard`` 9 个字母），旧规则会当成分享页——kipmi 就是这么
#: 把 ``/dashboard`` 记成 `share_url` 并通过了校验。
_GENERIC_SEGMENTS = frozenset({
    "dashboard", "home", "index", "account", "accounts", "login", "signin",
    "sign-in", "signup", "sign-up", "register", "profile", "settings",
    "upload", "uploads", "admin", "logout", "help", "faq", "pricing",
    "about", "contact", "support", "terms", "privacy", "my", "user", "users",
    "transfer", "send", "share", "download", "dl",
})

#: 下载端点：路径里出现这些片段才算「这是取文件的地址」。
_DOWNLOAD_PATH_RE = re.compile(
    r"/(?:download|downloads|dl|file|files|share|shares|s|d|f|get|transfer|t)/", re.I
)

#: 营销/对比/功能页路径：同域、但不是分享落地页（F-07-01）。
#: 命中这些片段时，只有「token / 文件名」这类分享特征出现在地址里才放行，
#: 仅凭「最后一段像随机串」不算证据——``/en/compare/filemail`` 就是反例。
_MARKETING_PATH_WORDS = (
    "alternative",
    "alternatives",
    "compare",
    "comparison",
    "vs",
    "feature",
    "features",
    "use-case",
    "use-cases",
    "solutions",
    "integration",
    "integrations",
    "app",
    "apps",
)

#: 候选分享链接的最低分。低于此分的多是导航链接（/partners、/features）。
MIN_SHARE_SCORE = 6

#: 路径里出现这些片段，才认为「像分享/文件地址」
_SHARE_PATH_RE = re.compile(r"/(?:d|s|f|file|files|share|shares|download|dl|u|view|v)/", re.I)

_BARE_HOST_RE = re.compile(r"^(?:[a-z0-9-]+\.)+[a-z]{2,}(?::\d+)?(?:[/?#].*)?$", re.I)
_FILE_EXT_RE = re.compile(
    r"\.(?:txt|bin|dat|zip|rar|7z|tar|gz|pdf|csv|json|xml|png|jpe?g|gif|webp|docx?|xlsx?|pptx?|mp4|mp3|wav)$",
    re.I,
)
#: 资源类扩展名：出现在链接里只说明是页面素材（logo/样式/脚本），不是文件下载入口。
_ASSET_EXT_RE = re.compile(
    r"\.(?:png|jpe?g|gif|webp|svg|ico|bmp|css|m?js|woff2?|ttf|otf|eot|map)$", re.I
)

_JS_EXTRACT = r"""() => {
  const items = [];
  const push = (raw, source) => {
    if (raw === null || raw === undefined) return;
    const v = String(raw).trim();
    if (!v || v.length > 500) return;
    items.push({raw: v, source: source});
  };
  document.querySelectorAll('a[href]').forEach(a => {
    push(a.getAttribute('href'), 'anchor');
    push(a.getAttribute('data-clipboard-text'), 'clipboard');
  });
  document.querySelectorAll('input, textarea').forEach(i => {
    if (i.value) push(i.value, (i.readOnly || i.hasAttribute('readonly')) ? 'readonly_input' : 'input_value');
  });
  document.querySelectorAll('[data-url], [data-link], [data-share-url]').forEach(el => {
    push(el.getAttribute('data-url') || el.getAttribute('data-link') || el.getAttribute('data-share-url'), 'data_attr');
  });
  const text = document.body ? (document.body.innerText || '') : '';
  const re = /(https?:\/\/[^\s<>"'）)，。]+|\/\/[^\s<>"'）)，。]+)/g;
  let m, n = 0;
  while ((m = re.exec(text)) && n < 50) { push(m[1], 'text'); n++; }
  return {url: location.href, title: document.title, items: items, text: text.slice(0, 20000)};
}"""

_JS_PAGE_SIGNALS = r"""() => {
  const text = (document.body ? (document.body.innerText || '') : '').toLowerCase();
  return {
    url: location.href,
    title: document.title,
    text: text.slice(0, 20000),
    password: !!document.querySelector('input[type=password]'),
    captcha: !!document.querySelector(
      'iframe[src*="recaptcha"], iframe[src*="hcaptcha"], iframe[src*="turnstile"], ' +
      '[class*="captcha"], [id*="captcha"], [data-sitekey]'
    ),
    download_links: Array.from(document.querySelectorAll('a[href]')).map(a => ({
      href: a.href, download: a.hasAttribute('download'),
      text: ((a.innerText || '') + '').trim().slice(0, 60)
    })).slice(0, 60)
  };
}"""


@dataclass
class LinkCandidate:
    """一条候选分享链接及其入选/排除理由。"""

    url: str
    source: str
    raw: str
    score: int = 0
    reasons: list[str] = field(default_factory=list)
    origin: str = ""

    def to_dict(self) -> dict:
        return {
            "url": self.url,
            "source": self.source,
            "raw": self.raw,
            "score": self.score,
            "reasons": list(self.reasons),
            "origin": self.origin,
        }


def _normalize_url(url: str) -> str:
    """小写化 host、去掉 fragment；根路径去掉多余尾斜杠，仅用于比较与去重。"""
    parts = urlsplit(url)
    path = parts.path or "/"
    if path == "/":
        path = ""
    return urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), path, parts.query, "")
    )


def _same_url(a: str, b: str) -> bool:
    return bool(a and b) and _normalize_url(a) == _normalize_url(b)


def resolve_candidate(raw: str, base_url: str, *, source: str = "") -> str:
    """把相对路径、无协议地址、协议相对地址统一解析成绝对 URL。

    非 HTTP(S) 协议（``javascript:`` / ``blob:`` / ``data:`` / ``mailto:``）
    一律返回空串，不进入候选。
    """
    value = (raw or "").strip().strip("\"'")
    if not value:
        return ""
    low = value.lower()
    if low.startswith(("javascript:", "blob:", "data:", "mailto:", "tel:", "about:", "#")):
        return ""
    if low.startswith("//"):
        return f"{urlsplit(base_url).scheme or 'https'}:{value}"
    if low.startswith(("http://", "https://")):
        return value
    if value.startswith("/"):
        return urljoin(base_url, value)
    # 无协议地址：example.com/path 或 127.0.0.1:8000/s/x，沿用当前页协议
    if _BARE_HOST_RE.match(value) and ("/" in value or "?" in value):
        scheme = urlsplit(base_url).scheme or "https"
        return f"{scheme}://{value}"
    # 纯相对路径：必须看起来真的是个地址（含 / 或 ?，且不含空白）。
    # 只读框/剪贴板里也常是「Download」「复制链接」这类文案，不能直接拼成 URL。
    if re.search(r"[/?]", value) and not re.search(r"\s", value):
        if source in ("anchor", "readonly_input", "input_value", "data_attr", "clipboard"):
            return urljoin(base_url, value)
    return ""


def _is_marketing_path(path: str) -> bool:
    """按路径分段判断是否为营销/对比页。

    整段命中、或分段以 ``-word`` / ``word-`` 形式出现才算
    （``/filemail-alternative`` 算，``/s/feature123`` 不算）。
    """
    for segment in (path or "").lower().strip("/").split("/"):
        if not segment:
            continue
        for word in _MARKETING_PATH_WORDS:
            if (
                segment == word
                or segment.endswith("-" + word)
                or segment.startswith(word + "-")
                or segment.endswith("_" + word)
                or segment.startswith(word + "_")
            ):
                return True
    return False


def _has_share_evidence(url: str, *, token: str = "", filename: str = "") -> bool:
    """地址里是否带「这条链接就是这个文件」的证据：测试文件 token 或文件名。"""
    blob = (url or "").lower()
    return bool(
        (token and token.lower() in blob)
        or (filename and filename.lower() in blob)
    )


def _exclusion_reason(url: str, entry_url: str, *, token: str = "", filename: str = "") -> str:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        return "非 HTTP(S) 协议"
    host = parts.netloc.lower()
    # T21（F-R7-05）：社交平台的「分享按钮」不是分享页本身
    if any(host == h or host.endswith("." + h) for h in _SOCIAL_HOSTS):
        return "社交/分享按钮域名，不是分享页"
    if any(host == h or host.endswith("." + h) for h in _AD_HOSTS):
        return "广告或统计域名"
    if _same_url(url, entry_url):
        return "与入口页相同"
    path = (parts.path or "/").lower()
    if path == "/":
        return "首页地址"
    if any(word in path for word in _EXCLUDE_PATH_WORDS):
        return "帮助/条款/账号类页面"
    # F-07-01：/en/compare/filemail、/filemail-alternative 这类营销页会被当成分享页，
    # 进而把站点误判成「需要付费」。除非地址里真的带 token/文件名，否则直接排除。
    # T21：营销判据放在通用页之前，保留原有归因（/app/download 仍报营销页）。
    if _is_marketing_path(path) and not _has_share_evidence(url, token=token, filename=filename):
        return "营销/对比类页面，不是分享页"
    if _is_generic_path(path):
        return "站点通用页面（dashboard/home/account 等），不是分享页"
    # T23（F-R7-11）：文章 slug 与站点安装包都不能冒充分享链接
    reason = installer_reason(url)
    if reason:
        return reason
    reason = slug_reason(url)
    if reason:
        return reason
    if any(key in (parts.query or "").lower() for key in _TRACKER_PARAMS):
        return "带跟踪参数"
    return ""


def _is_generic_path(path: str) -> bool:
    """T21：最后一段是不是站点通用页名（dashboard/home/account/login…）。

    只认**最后一段**：``/s/dashboard-notes`` 这种仍可能是分享页，不能误伤。
    """
    last = (path or "").rstrip("/").split("/")[-1].lower()
    return last in _GENERIC_SEGMENTS or last.split(".")[0] in _GENERIC_SEGMENTS


def _strong_signal(url: str, *, token: str, filename: str, source: str) -> bool:
    """是否存在「这确实是文件链接」的强证据，而不是随便一个站内链接。

    T21：社交域名 / 通用页 / 营销页先排除。
    T23（F-R7-11）：最后一段「长得像随机串」不再算证据——``how-to``、
    ``send-files-quickly-between-devices`` 这类文章 slug 正好符合旧规则。
    现在只认 ``link_policy.share_token_evidence`` 的四种硬证据：测试文件 token、
    文件名、显式 token/id 参数、≥8 位且含数字的高熵路径段。
    """
    parts = urlsplit(url)
    host = parts.netloc.lower()
    if any(host == h or host.endswith("." + h) for h in _SOCIAL_HOSTS):
        return False
    path = parts.path or ""
    if _is_generic_path(path):
        return False
    if _is_marketing_path(path) and not _has_share_evidence(url, token=token, filename=filename):
        return False
    if installer_reason(url) or slug_reason(url):
        return False
    return share_token_evidence(url, token=token, filename=filename)["ok"]


def _score_candidate(url: str, *, page_url: str, token: str, filename: str, source: str) -> tuple[int, list[str]]:
    parts = urlsplit(url)
    page = urlsplit(page_url)
    path = (parts.path or "").lower()
    score = 0
    reasons: list[str] = []
    blob = f"{url} {parts.path}".lower()

    if token and token.lower() in blob:
        score += 8
        reasons.append("含测试文件标识")
    if filename and filename.lower() in blob:
        score += 6
        reasons.append("含测试文件名")
    if parts.netloc.lower() == page.netloc.lower():
        score += 4
        reasons.append("与当前页同站点")
    if _SHARE_PATH_RE.search(path):
        score += 3
        reasons.append("路径像分享/文件地址")
    if any(word in path for word in ("share", "download", "file")):
        score += 2
        reasons.append("路径含 share/download/file")
    if source == "readonly_input":
        score += 2
        reasons.append("来自只读链接框")
    if source == "page_url":
        score += 2
        reasons.append("当前页面地址已变为候选")
    if len(path.strip("/")) >= 4:
        score += 1
    if "upload" in path:
        score -= 3
        reasons.append("路径像上传页本身")
    if _is_marketing_path(path):
        score -= 4
        reasons.append("路径像营销/对比页")
    if installer_reason(url) or slug_reason(url):
        score -= 5
        reasons.append("文章 slug/安装包，不是分享链接")
    if score <= 0:
        score = 1
        reasons.append("仅作为弱候选")
    return score, reasons


def _collect_items(session) -> list[dict]:
    """从主文档与可读 iframe 里采集链接候选（不抛异常，读不到的 frame 跳过）。"""
    items: list[dict] = []
    for frame in session.page.frames:
        try:
            data = frame.evaluate(_JS_EXTRACT)
        except Exception:
            continue
        page_url = data.get("url") or session.page.url
        for item in data.get("items") or []:
            item["page_url"] = page_url
            items.append(item)
    return items


def extract_share_links(
    session,
    *,
    entry_url: str,
    token: str = "",
    filename: str = "",
) -> tuple[list[LinkCandidate], list[dict]]:
    """采集并过滤候选分享链接，返回（可信候选，被排除项）。

    排除：入口页本身、首页、广告/统计域名、帮助/条款/账号页、跟踪参数、
    以及 ``javascript:`` / ``blob:`` / ``data:`` 等非 HTTP 地址。
    另外要求「分数 + 强证据」双达标：导航链接（/partners、/features）不会被当成分享链接。
    """
    candidates: dict[str, LinkCandidate] = {}
    rejected: list[dict] = []

    def consider(url: str, *, raw: str, source: str, origin: str) -> None:
        reason = _exclusion_reason(url, entry_url, token=token, filename=filename)
        if reason:
            rejected.append({"raw": raw, "resolved": url, "source": source, "reason": reason})
            return
        score, reasons = _score_candidate(
            url, page_url=origin, token=token, filename=filename, source=source
        )
        if score < MIN_SHARE_SCORE or not _strong_signal(
            url, token=token, filename=filename, source=source
        ):
            rejected.append({
                "raw": raw, "resolved": url, "source": source,
                "reason": f"证据不足（分数 {score}）：{', '.join(reasons) or '无强特征'}",
            })
            return
        key = _normalize_url(url)
        previous = candidates.get(key)
        if previous is None or score > previous.score:
            candidates[key] = LinkCandidate(
                url=url, source=source, raw=raw, score=score, reasons=reasons, origin=origin
            )

    # 当前页面地址本身也可能是分享页：很多站点上传完直接跳到 /s/xxx
    page_url = session.page.url
    if page_url and not _same_url(page_url, entry_url):
        consider(page_url, raw=page_url, source="page_url", origin=page_url)

    for item in _collect_items(session):
        source = item.get("source", "")
        raw = item.get("raw", "")
        origin = item.get("page_url") or page_url
        resolved = resolve_candidate(raw, origin, source=source)
        if not resolved:
            if raw:
                rejected.append({"raw": raw, "source": source, "reason": "无法解析为 HTTP(S) 地址"})
            continue
        consider(resolved, raw=raw, source=source, origin=origin)

    ordered = sorted(candidates.values(), key=lambda c: (-c.score, c.url))
    return ordered, rejected


def pick_share_link(candidates: list[LinkCandidate]) -> LinkCandidate | None:
    return candidates[0] if candidates else None


def extract_share_link(
    session,
    *,
    entry_url: str,
    token: str = "",
    filename: str = "",
    selector: str = "",
    frame: str = "",
    timeout_ms: int = DEFAULT_LINK_WAIT_MS,
) -> tuple[LinkCandidate | None, list[dict]]:
    """等待并提取分享链接。

    有 ``selector`` 时优先读该控件；否则做整页采集（含当前页地址）。
    **只在拿到可信候选时返回**；页面异步渲染/上传未完成时持续轮询到超时，
    宁可不返回，也不把导航链接当成分享链接。
    """
    deadline = time.time() + max(1000, timeout_ms) / 1000
    last_rejected: list[dict] = []
    while True:
        if selector:
            try:
                value = session.read_link(selector, frame)
            except TrainingError:
                value = ""
            if value:
                resolved = resolve_candidate(value, session.page.url, source="readonly_input")
                if resolved and not _exclusion_reason(
                    resolved, entry_url, token=token, filename=filename
                ):
                    score, reasons = _score_candidate(
                        resolved,
                        page_url=session.page.url,
                        token=token,
                        filename=filename,
                        source="readonly_input",
                    )
                    if score >= MIN_SHARE_SCORE and _strong_signal(
                        resolved, token=token, filename=filename, source="readonly_input"
                    ):
                        return LinkCandidate(
                            url=resolved,
                            source="selector",
                            raw=value,
                            score=score + 2,
                            reasons=reasons + ["来自次序表指定控件"],
                            origin=session.page.url,
                        ), last_rejected

        candidates, rejected = extract_share_links(
            session, entry_url=entry_url, token=token, filename=filename
        )
        last_rejected = rejected
        best = pick_share_link(candidates)
        if best:
            return best, rejected
        if time.time() >= deadline:
            return None, rejected
        time.sleep(0.4)


# --------------------------------------------------------------------------- #
# 页面信号：阻断条件与存储形态
# --------------------------------------------------------------------------- #
_AUTH_WORDS = (
    "sign in to",
    "sign in required",
    "log in to",
    "login required",
    "create an account",
    "requires an account",
    "登录后",
    "请先登录",
    "需要登录",
    "注册后",
)
_CAPTCHA_WORDS = ("captcha", "验证码", "verify you are human", "are you a robot", "不是机器人")
_PAID_WORDS = (
    "subscription required",
    "paid plan required",
    "premium required",
    "upgrade to pro to upload",
    "only available on paid",
    "付费",
    "升级会员",
    "开通会员",
)

#: 付费信号需要和「上传/下载/必须」出现在同一句里，避免把导航里的 Pricing 当成阻断
_PAID_RE = re.compile(
    r"(upgrade|subscribe|premium|paid|pro plan|pricing)[^.]{0,60}"
    r"(upload|download|required|only|会员)",
    re.I,
)
_P2P_WORDS = (
    "sender must stay online",
    "sender stays online",
    "keep this tab open",
    "keep this page open",
    "keep the page open",
    "peer-to-peer",
    "peer to peer",
    "webrtc",
    "发送方必须在线",
    "发送方在线",
    "保持此页面打开",
    "保持页面打开",
)


def page_signals(session, snapshot=None) -> dict:
    """读取判断阻断/存储形态所需的页面信号（失败时退回观察文本）。"""
    signals = {
        "url": getattr(snapshot, "url", "") or "",
        "title": getattr(snapshot, "title", "") or "",
        "text": (getattr(snapshot, "text_sample", "") or "").lower(),
        "password": False,
        "captcha": False,
        "download_links": [],
    }
    try:
        data = session.page.evaluate(_JS_PAGE_SIGNALS)
    except Exception:
        return signals
    signals.update(
        url=data.get("url") or signals["url"],
        title=data.get("title") or signals["title"],
        text=(data.get("text") or signals["text"]).lower(),
        password=bool(data.get("password")),
        captcha=bool(data.get("captcha")),
        download_links=data.get("download_links") or [],
    )
    # T23（F-R7-12）：密码框分「认证型 / 可选 / cookie 横幅」三类。
    # password 保留「有可见密码框」供 probe_link_policy 记「链接需要密码」；
    # auth_password 才是登录门槛，只有它进 classify_storage_policy。
    raw_auth = collect_auth_signals(session)
    auth = classify_auth_signals(raw_auth)
    signals.update(
        password=bool(auth.get("has_visible_password")),
        auth_password=bool(auth.get("auth_password")),
        login_modal=bool(auth.get("auth_required")),
        auth_signals=raw_auth,
        explicit={
            "auth_text": auth.get("explicit_auth_text") or "",
            "paid_text": auth.get("explicit_paid_text") or "",
            "p2p_text": auth.get("explicit_p2p_text") or "",
            "body_signals_allowed": bool(auth.get("body_signals_allowed")),
            "auth_password": bool(auth.get("auth_password")),
        },
    )
    return signals


def classify_storage_policy(
    signals: dict, *, has_content_evidence: bool = False
) -> tuple[str, str, list[str]]:
    """按页面信号判断存储形态，返回（policy, error_code, 证据片段）。

    判定顺序：P2P > 页面确实给出了文件（匿名托管）> 账号 > 验证码 > 付费 > 未知。

    ``has_content_evidence`` 只表示**分享页上看到了本次测试文件的文件名/标识**。
    不能因为页面上有一个（可能是 logo 或「下载 App」的）链接就跳过账号/验证码判断，
    否则需要登录的页面会被记成匿名托管。
    """
    text = signals.get("text") or ""
    evidence: list[str] = []

    # T23（F-R7-11）：policy 只认**显式信号**。正文里的营销/功能说明词
    # （「login required」「upgrade to pro」出现在博客文章里）不再改判——
    # R7 补跑的 snapshare / transfernode 就是被文章正文带偏的。
    # 没有 explicit 字段时退回 text，保持旧批次/旧测试的判据不变。
    explicit = signals.get("explicit") or {}
    # 显式文本来自 DOM，大小写不统一；词表全是小写，先归一
    auth_text = str(explicit.get("auth_text") or "").lower() if explicit else text
    paid_text = str(explicit.get("paid_text") or "").lower() if explicit else text
    password_auth = bool(explicit.get("auth_password")) if explicit else bool(signals.get("password"))

    def hit(words: tuple[str, ...], src: str | None = None) -> str:
        hay = text if src is None else src
        for word in words:
            if word in hay:
                evidence.append(word)
                return word
        return ""

    # 显式判据存在时 p2p 也只看显式按钮/对话框文本——文章正文里的
    #「sender must stay online」不该把站点判成 P2P（同 auth/paid 的理由）。
    # 产品页（标题即门槛词）允许正文信号；文章页只看显式控件文本。
    body_allowed = bool(explicit.get("body_signals_allowed")) if explicit else True
    p2p_text = str(explicit.get("p2p_text") or "").lower() if explicit else None
    if explicit and body_allowed:
        p2p_text = f"{p2p_text} {text}"
    p2p_word = hit(_P2P_WORDS, p2p_text)
    if p2p_word:
        return "p2p_sender_online", "", evidence

    if has_content_evidence:
        return "anonymous_hosted", "", evidence

    if explicit and body_allowed:
        auth_text = f"{auth_text} {text}"
    auth_word = hit(_AUTH_WORDS, auth_text if explicit else None)
    if password_auth and (auth_word or "log in" in auth_text or "sign in" in auth_text):
        return "requires_auth", "AUTH_REQUIRED", evidence + ["password input"]
    if auth_word:
        return "requires_auth", "AUTH_REQUIRED", evidence
    # 同上：captcha 只认控件信号（iframe/class/data-sitekey），正文里的
    #「Verify you are human」只是一句功能说明，不能改判。
    cap_word = hit(_CAPTCHA_WORDS, text if (explicit and body_allowed) else ("" if explicit else None))
    if signals.get("captcha") or cap_word:
        return "captcha_required", "CAPTCHA_REQUIRED", evidence
    if explicit and body_allowed:
        paid_text = f"{paid_text} {text}"
    paid_word = hit(_PAID_WORDS, paid_text if explicit else None)
    if paid_word:
        return "payment_required", "PAYMENT_REQUIRED", evidence
    paid_match = _PAID_RE.search(paid_text)
    if paid_match:
        return "payment_required", "PAYMENT_REQUIRED", [paid_match.group(0)[:60]]
    return "unknown", "", evidence


# --------------------------------------------------------------------------- #
# 分享链接复核（新上下文）
# --------------------------------------------------------------------------- #
def _find_download_entry(signals: dict, share_url: str) -> str:
    """在分享页上找真实文件下载入口。

    只认两种证据：链接带 ``download`` 属性，或路径是**非资源类**文件扩展名。
    图片/字体/样式/脚本扩展名一律不算——否则页脚的 logo.png 会让一个需要登录的
    页面看起来「有下载入口」。
    """
    for item in signals.get("download_links") or []:
        href = item.get("href") or ""
        if not href or _same_url(href, share_url):
            continue
        if urlsplit(href).scheme not in ("http", "https"):
            continue
        path = urlsplit(href).path or ""
        if item.get("download"):
            return href
        if _FILE_EXT_RE.search(path) and not _ASSET_EXT_RE.search(path):
            return href
    return ""


def _probe_share_once(
    manager,
    share_url: str,
    *,
    test_file: TestFile,
    entry_url: str,
    evidence_dir: str | Path | None = None,
    timeout_ms: int = DEFAULT_SHARE_VERIFY_MS,
) -> dict:
    """单次探测分享页（一次全新隔离上下文）。重试与预算在 ``verify_share_link``。

    这里关掉导航层自带的 3× 重试（``allow_nav_retry=False``）：外层已经按
    「2 次尝试」重试，两处叠加会让单站耗时失控，120s 预算就没法兜。
    """
    result = {
        "url": share_url,
        "reachable": False,
        "status": 0,
        "final_url": "",
        "title": "",
        "token_found": False,
        "filename_found": False,
        "download_entry": "",
        "download_control": {},
        "password_field": False,
        "anonymous": False,
        "policy": "unknown",
        "policy_evidence": [],
        "error": "",
        "screenshot": "",
    }
    session = manager.open(share_url, timeout_ms=timeout_ms, allow_nav_retry=False)
    try:
        result["status"] = session.last_status
        if session.error:
            result["error"] = session.error
            return result

        snapshot = session.observe(settle=True)
        signals = page_signals(session, snapshot)
        text = signals.get("text") or ""
        result.update(
            final_url=signals.get("url") or snapshot.url,
            title=signals.get("title") or snapshot.title,
            password_field=bool(signals.get("password")),
        )
        haystack = f"{text} {result['final_url']}".lower()
        result["token_found"] = bool(test_file.token and test_file.token.lower() in haystack)
        result["filename_found"] = bool(test_file.filename and test_file.filename.lower() in haystack)
        result["download_entry"] = _find_download_entry(signals, share_url)
        control = next(
            (
                c
                for c in snapshot.controls
                if c.control_type in ("button", "link")
                and ("download" in f"{c.text}{c.aria_label}{c.name}".lower()
                     or "下载" in f"{c.text}{c.aria_label}{c.name}")
            ),
            None,
        )
        if control is not None:
            result["download_control"] = {
                "selector": control.selector,
                "frame": control.frame,
                "control_name": (control.text or control.aria_label or control.name)[:60],
                "visible": control.visible,
            }
        result["reachable"] = 0 < int(result["status"]) < 400
        result["anonymous"] = result["reachable"] and not result["password_field"]

        has_content = bool(result["token_found"] or result["filename_found"])
        policy, error_code, evidence = classify_storage_policy(
            signals, has_content_evidence=has_content
        )
        if policy == "unknown" and result["download_entry"]:
            # 页面上确实有文件下载入口，且没有账号/验证码/付费信号 → 视为匿名托管
            policy = "anonymous_hosted"
        result["policy"] = policy
        result["policy_evidence"] = evidence
        result["policy_error_code"] = error_code

        if evidence_dir:
            path = Path(evidence_dir) / "03-share-page.png"
            if _screenshot(session, path):
                result["screenshot"] = str(path)
    except Exception as exc:  # noqa: BLE001
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        session.close()
    return result


#: T13（R4 复盘）：单站分享页探测的**总预算**（含重试）。超了只记环境异常，不判站点死。
PROBE_BUDGET_S = 120.0


#: 这些状态码说明「链接本身没了 / 请求本身不对」——重试没有意义
_PROBE_DEAD_STATUS = (400, 404, 405, 406, 410, 451)
#: 这些状态码说明「临时不可用 / 被限流」——先重试一次，仍不行按环境异常
_PROBE_ENV_STATUS = (408, 425, 429)
#: 这些状态码说明「不肯给」（鉴权 / 付费 / 被挡），要看页面证据，不直接判死
_PROBE_UNVERIFIED_STATUS = (401, 402, 403)


def share_probe_summary(url: str, verification: dict) -> dict:
    """把一次分享页探测压成 `run_summary.results[].share_probe` 段（T13）。

    只描述「探测到了什么」，不掺站点判断；冲突时以 ``link_state`` 为准。
    单独成函数是为了让测试能直接断字段（以前这些值只在嵌套 dict 里，导出时要猜）。
    """
    return {
        "url": url,
        "http_status": int(verification.get("status") or 0),
        "reachable": bool(verification.get("reachable")),
        "attempts": int(verification.get("attempts") or 1),
        "env_flaky": bool(verification.get("env_flaky")),
        "link_state": str(verification.get("link_state") or ""),
        "filename_found": bool(verification.get("filename_found")),
        "token_found": bool(verification.get("token_found")),
        "download_entry_found": bool(verification.get("download_entry")),
        # T13：单站探测耗时与预算（含重试），批量排障时直接看这三个数
        "probe_elapsed": float(verification.get("probe_elapsed") or 0.0),
        "probe_budget_s": float(verification.get("probe_budget_s") or 0.0),
        "budget_exhausted": bool(verification.get("budget_exhausted")),
        "error": str(verification.get("error") or "")[:200],
        "checked_at": datetime.now().isoformat(timespec="seconds"),
    }


def _probe_retryable(status: int, error: str = "") -> bool:
    """要不要再试一次：只有临时性失败值得重试（T13）。"""
    if error or status == 0:
        return True
    if status in _PROBE_ENV_STATUS:
        return True
    return 500 <= status < 600


def _probe_state(status: int, result: dict) -> str:
    """把 HTTP 状态 + 页面证据归到 ``link_state``（T13 的三分法）。

    - ``dead``：400/404/405/406/410/451 等——链接确实不可用；
    - ``env_anomaly``：0 / 408 / 425 / 429 / 5xx——**我们这边或对端临时问题**，
      重试过一次仍如此才落这个状态，不判站点死；
    - ``unverified``：401/402/403，以及 200 但看不到文件名/token/下载入口。
      403 常见于 CDN 按 UA/地区挡，页面证据可能仍指向真实文件，所以不直接判死。
    """
    if status == 0:
        return "env_anomaly"
    if status in _PROBE_ENV_STATUS or 500 <= status < 600:
        return "env_anomaly"
    if status in _PROBE_UNVERIFIED_STATUS:
        return "unverified"
    if 400 <= status < 500:
        return "dead"
    if result.get("reachable") and (
        result.get("token_found") or result.get("filename_found") or result.get("download_entry")
    ):
        return "ok"
    return "unverified"


def verify_share_link(
    manager,
    share_url: str,
    *,
    test_file: TestFile,
    entry_url: str,
    evidence_dir: str | Path | None = None,
    timeout_ms: int = DEFAULT_SHARE_VERIFY_MS,
    budget_s: float = PROBE_BUDGET_S,
) -> dict:
    """在**全新隔离上下文**（无 Cookie）里检查分享链接，并把失败分门别类。

    可达只是中间结果：还要能看到测试文件标识/文件名，或页面上存在真实下载入口。
    是否真的可下载，最终由 Step6 的哈希校验决定。

    F-08-11（R4 实测：uploadf 被误判成「链接不可用」）——失败不能混为一谈；
    T13 按 R4/R5 复盘把判据再收紧一档：

    - ``link_state="dead"``：HTTP 400/404/410 等，链接本身确实不可用；
    - ``link_state="env_anomaly"``：HTTP 0 / 超时 / 连接错误 / **408 / 425 / 429 / 5xx**。
      先重试一次（超时翻倍），仍失败才置 ``env_flaky=True``；这种情况**不判站点死**；
    - ``link_state="unverified"``：401 / 402 / **403**，以及 200 但看不到文件名/token/
      下载入口（``SHARE_LINK_NOT_VERIFIED``）。403 不直接判死——CDN 按 UA/地区挡很常见，
      页面证据可能仍指向真实文件。

    总预算 ``budget_s``（默认 120s）**含重试**：剩余时间不足就停止重试，
    记 ``budget_exhausted=True``，结论仍落 ``env_anomaly``（ENV），不写站点失败。
    """
    started = time.monotonic()
    result: dict = {}
    budget_exhausted = False
    for attempt in (1, 2):
        remaining_ms = int((budget_s - (time.monotonic() - started)) * 1000)
        if remaining_ms <= 500:
            # 预算见底：宁可少试一次，也不让单站无限拖（全量跑时这是硬闸门）
            budget_exhausted = True
            break
        result = _probe_share_once(
            manager, share_url, test_file=test_file, entry_url=entry_url,
            evidence_dir=evidence_dir if attempt == 1 else None,
            timeout_ms=max(1000, min(timeout_ms * attempt, remaining_ms)),
        )
        result["attempts"] = attempt
        status = int(result.get("status") or 0)
        if not _probe_retryable(status, str(result.get("error") or "")):
            break
        if time.monotonic() - started >= budget_s:
            budget_exhausted = True
            break

    status = int(result.get("status") or 0)
    state = _probe_state(status, result)
    result["link_state"] = state
    result["env_flaky"] = state == "env_anomaly"
    result["probe_elapsed"] = round(time.monotonic() - started, 2)
    result["probe_budget_s"] = float(budget_s)
    result["budget_exhausted"] = budget_exhausted
    return result


# --------------------------------------------------------------------------- #
# 文件校验（下载结果）
# --------------------------------------------------------------------------- #
@dataclass
class FileExpectation:
    """下载结果应当满足的条件：字节数 + SHA-256（文件名只作说明）。"""

    sha256: str = ""
    size_bytes: int = 0
    filename: str = ""
    artifact_id: str = ""
    share_url: str = ""

    @classmethod
    def coerce(cls, value) -> "FileExpectation":
        if isinstance(value, FileExpectation):
            return value
        if isinstance(value, dict):
            return cls(
                sha256=str(value.get("sha256") or value.get("sha256_original") or ""),
                size_bytes=int(value.get("size_bytes") or 0),
                filename=str(value.get("filename") or ""),
                artifact_id=str(value.get("artifact_id") or ""),
                share_url=str(value.get("share_url") or ""),
            )
        raise ActionValidationError(
            f"无法识别的期望值类型: {type(value).__name__}",
            "请传 FileExpectation 或包含 sha256_original/size_bytes 的 dict",
        )


def _looks_like_html(path: Path) -> bool:
    """HTML 错误页不能当下载成功：只读头部 512 字节，绝不整文件载入（F13）。"""
    try:
        with path.open("rb") as fh:
            head = fh.read(HTML_PROBE_BYTES).lstrip().lower()
    except Exception:
        return False
    return (
        head.startswith(b"<!doctype html")
        or head.startswith(b"<html")
        or b"<head>" in head[:300]
    )


def verify_file(expected, downloaded_path: str | Path) -> dict:
    """校验下载文件：存在、非空、字节数与 SHA-256 一致。

    **先比哈希，再谈类型**：HTTP 200、按钮点击成功、文件名相同都不算证据；
    但内容是不是 HTML 也不能先验地否定——原文件本身可能就是合法 HTML。
    只要字节数与 SHA-256 与受信原文件一致，任意格式（含 HTML）都算通过；
    哈希不符的 HTML 错误页仍会因哈希/字节不一致被拒。
    缺少期望 SHA-256 时一律失败：字节数不足以下结论。
    """
    exp = FileExpectation.coerce(expected)
    result = {
        "ok": False,
        "path": "",
        "exists": False,
        "size_bytes": 0,
        "sha256": "",
        "expected_size": exp.size_bytes,
        "expected_sha256": exp.sha256,
        "is_html": False,
        "reasons": [],
    }
    if not downloaded_path:
        result["reasons"].append("没有下载文件路径")
        return result

    path = Path(downloaded_path)
    result["path"] = str(path)
    if not path.is_file():
        result["reasons"].append("文件不存在")
        return result

    result["exists"] = True
    size = path.stat().st_size
    result["size_bytes"] = size
    if size == 0:
        result["reasons"].append("文件为空")
        return result

    # F09：先算哈希。内容类型只作诊断信息，不作为独立的否决条件。
    actual = _sha256_file(path)
    result["sha256"] = actual
    is_html = _looks_like_html(path)
    result["is_html"] = is_html

    if exp.size_bytes and size != exp.size_bytes:
        result["reasons"].append(f"字节数不一致: 期望 {exp.size_bytes} 实际 {size}")
    if not exp.sha256:
        # 只有字节数不足以下结论：同尺寸的错文件也会通过。契约要求必须给 SHA-256。
        result["reasons"].append("缺少期望的 SHA-256，无法确认文件正确性（字节数不足以下结论）")
    elif actual.lower() != exp.sha256.lower():
        html_note = "（内容是 HTML 页面，与期望文件不一致）" if is_html else ""
        result["reasons"].append(
            f"SHA-256 不一致: 期望 {exp.sha256[:16]}… 实际 {actual[:16]}…{html_note}"
        )
    result["ok"] = not result["reasons"]
    return result


def verify_error_from(result: dict) -> TrainingError:
    """把 verify_file 的失败原因映射成带错误码的异常。"""
    reasons = "；".join(result.get("reasons") or ["未知原因"])
    if result.get("is_html"):
        return InvalidDownloadError(f"下载结果是 HTML 页面: {reasons}")
    if any("字节数不一致" in r for r in result.get("reasons") or []):
        return SizeMismatchError(f"文件字节数不一致: {reasons}")
    if any("SHA-256 不一致" in r for r in result.get("reasons") or []):
        return HashMismatchError(f"文件哈希不一致: {reasons}")
    return InvalidDownloadError(f"下载文件未通过校验: {reasons}")


def _download_filename(headers: dict, url: str) -> str:
    disposition = headers.get("content-disposition") or headers.get("Content-Disposition") or ""
    match = re.search(r"filename\*?=(?:UTF-8''|\")?([^\";]+)", disposition, re.I)
    if match:
        from urllib.parse import unquote

        return unquote(match.group(1).strip().strip('"'))
    name = Path(urlsplit(url).path).name
    return name or "download.bin"


def _declared_length(headers: dict) -> int:
    raw = headers.get("content-length") or headers.get("Content-Length") or ""
    try:
        return max(0, int(str(raw).strip()))
    except (TypeError, ValueError):
        return 0


def _ensure_download_room(directory: Path, declared: int) -> int:
    """大小上限与磁盘余量预检（F13）；返回可用字节数（取不到时 0）。"""
    if MAX_DIRECT_DOWNLOAD_BYTES and declared > MAX_DIRECT_DOWNLOAD_BYTES:
        raise InvalidDownloadError(
            f"文件过大：服务器声明 {declared} 字节，超过上限 {MAX_DIRECT_DOWNLOAD_BYTES} 字节",
            "提高 TRAIN_MAX_DOWNLOAD_BYTES 或改用小探针；当前只按小文件实测",
        )
    try:
        free = shutil.disk_usage(directory).free
    except OSError:
        return 0
    need = declared + DISK_SPACE_MARGIN_BYTES
    if free < need:
        raise DownloadError(
            f"磁盘空间不足：需要约 {need} 字节（含 {DISK_SPACE_MARGIN_BYTES} 预留），"
            f"可用 {free} 字节",
            "清理下载目录所在磁盘，或换一个 --output-dir",
        )
    return free


def _write_chunks(chunks, target: Path, free: int) -> dict:
    """分块写临时文件：边写边算哈希、边校验上限与磁盘余量（F13）。

    不把整包内容再落一次内存，也不使用 ``write_bytes``；写入中途失败会删掉
    临时文件，调用方拿到的是 ``DownloadError``/``InvalidDownloadError``。
    """
    digest = hashlib.sha256()
    head = b""
    written = 0
    tmp = target.with_name(target.name + ".part")
    try:
        with tmp.open("wb") as fh:
            for chunk in chunks:
                if not chunk:
                    continue
                written += len(chunk)
                if MAX_DIRECT_DOWNLOAD_BYTES and written > MAX_DIRECT_DOWNLOAD_BYTES:
                    raise InvalidDownloadError(
                        f"文件超过大小上限：已写 {written} 字节，上限 {MAX_DIRECT_DOWNLOAD_BYTES} 字节",
                        "提高 TRAIN_MAX_DOWNLOAD_BYTES；当前只按小文件实测",
                    )
                if free and written > max(0, free - DISK_SPACE_MARGIN_BYTES):
                    raise DownloadError(
                        f"磁盘空间不足：写入 {written} 字节后触及预留空间",
                        "清理下载目录所在磁盘，或换一个 --output-dir",
                    )
                if len(head) < HTML_PROBE_BYTES:
                    head += chunk[: HTML_PROBE_BYTES - len(head)]
                digest.update(chunk)
                fh.write(chunk)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return {"tmp": tmp, "size": written, "sha256": digest.hexdigest(), "head": head}


def _chunks_from_bytes(body: bytes, size: int = DOWNLOAD_CHUNK_BYTES):
    for offset in range(0, len(body), max(1, size)):
        yield body[offset : offset + size]


def _stream_chunks(session, url: str, timeout_ms: int):
    """带会话 Cookie 的受限流式 GET；返回 ``(chunks, headers, closer)``。

    只有真实浏览器会话（``context`` 提供 ``cookies``）才会走这里；测试里的
    假 response 没有该能力，退回 ``response.body()`` 的分块版本，断言不受影响。
    """
    import urllib.error
    import urllib.request

    headers: dict[str, str] = {"Accept": "*/*"}
    context = getattr(session, "context", None)
    try:
        cookies = context.cookies([url]) if context is not None else []
    except Exception:  # noqa: BLE001 - 取 Cookie 失败不阻断直链下载
        cookies = []
    if cookies:
        headers["Cookie"] = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
    try:
        page = getattr(session, "page", None)
        if page is not None and not page.is_closed():
            headers["User-Agent"] = page.evaluate("navigator.userAgent")
            if page.url:
                headers["Referer"] = page.url
    except Exception:  # noqa: BLE001 - UA/Referer 只是加分项
        pass

    handlers = []
    proxy = str(CONFIG.get("proxy") or "")
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    request = urllib.request.Request(url, headers=headers)
    try:
        response = opener.open(request, timeout=max(1.0, timeout_ms / 1000.0))
    except urllib.error.HTTPError as exc:
        status = int(exc.code or 0)
        if status in (404, 410):
            raise LinkConsumedError(
                f"链接不可用（HTTP {status}），可能已被消耗或过期"
            ) from exc
        raise DownloadError(f"直接请求文件返回 HTTP {status}") from exc
    except Exception as exc:  # noqa: BLE001
        raise DownloadError(
            f"直接请求文件失败: {type(exc).__name__}: {exc}",
            "检查链接是否需要浏览器会话或已过期",
        ) from exc

    response_headers = {k.lower(): v for k, v in (response.headers or {}).items()}
    return (
        iter(lambda: response.read(DOWNLOAD_CHUNK_BYTES), b""),
        response_headers,
        response.close,
    )


def download_direct(
    session,
    url: str,
    save_dir: str | Path,
    timeout_ms: int = 60000,
    expected_sha256: str = "",
) -> str:
    """直接 GET 文件地址并落盘（用于「链接本身就是文件响应」的站点）。

    4xx/5xx、空响应一律报错，不写最终文件；大小上限与磁盘余量在**读之前**
    按 Content-Length 预检，写入时再按实际字节复检（F13）。

    ``text/html`` 默认视为落地页并拒绝；调用方给出受信原文件哈希且响应体
    哈希**精确匹配**时，说明原始产物本身就是 HTML，允许落盘（F09）。

    真实浏览器会话会走带 Cookie 的分块流式读取；测试用的假 response 退回
    按块切分 ``body()`` 的同一套落盘逻辑。
    """
    directory = Path(save_dir)
    directory.mkdir(parents=True, exist_ok=True)

    streamed = False
    closer = None
    context = getattr(session, "context", None)
    if context is not None and hasattr(context, "cookies"):
        chunks, headers, closer = _stream_chunks(session, url, timeout_ms)
        streamed = True
        try:
            declared = _declared_length(headers)
            free = _ensure_download_room(directory, declared)
        except BaseException:
            closer()
            raise
    else:
        try:
            response = session.context.request.get(url, timeout=timeout_ms)
        except Exception as exc:  # noqa: BLE001
            raise DownloadError(
                f"直接请求文件失败: {type(exc).__name__}: {exc}",
                "检查链接是否需要浏览器会话或已过期",
            ) from exc
        status = int(getattr(response, "status", 0) or 0)
        if status in (404, 410):
            raise LinkConsumedError(f"链接不可用（HTTP {status}），可能已被消耗或过期")
        if status >= 400:
            raise DownloadError(f"直接请求文件返回 HTTP {status}")
        if status == 0:
            raise DownloadError("直接请求没有拿到 HTTP 状态")
        headers = {
            str(k).lower(): v for k, v in dict(getattr(response, "headers", {}) or {}).items()
        }
        body = response.body()
        if not body:
            raise InvalidDownloadError("响应体为空，不是文件")
        free = _ensure_download_room(directory, len(body))
        chunks = _chunks_from_bytes(body)

    from training.browser import _unique_download_path

    ctype = str(headers.get("content-type") or "").lower()
    disposition = str(headers.get("content-disposition") or "")
    target = _unique_download_path(directory, _download_filename(headers, url))
    try:
        written = _write_chunks(chunks, target, free)
    finally:
        if closer is not None:
            closer()

    if written["size"] == 0:
        Path(written["tmp"]).unlink(missing_ok=True)
        raise InvalidDownloadError("响应体为空，不是文件")
    if "text/html" in ctype and "attachment" not in disposition.lower():
        trusted = bool(expected_sha256) and (
            written["sha256"].lower() == expected_sha256.lower()
        )
        if not trusted:
            Path(written["tmp"]).unlink(missing_ok=True)
            raise InvalidDownloadError(
                "服务器返回 HTML 页面而不是文件",
                "该链接可能是需要点击的落地页，应使用 download 动作点击而不是直接请求"
                + ("（流式下载已拒绝，未落盘）" if streamed else ""),
            )

    Path(written["tmp"]).replace(target)
    return str(target)


#: download.save_to 只允许这个变量；其它变量名、绝对路径、..、子目录一律拒绝（F03）
ALLOWED_SAVE_TO = frozenset({"DOWNLOAD_DIR"})


def _save_dir_for(step: OperationStep, variables: dict) -> Path:
    """download 动作的落盘目录：只允许本次运行的 DOWNLOAD_DIR（F03）。

    手写 JSON 可以把 ``save_to`` 写成绝对路径、``..``、其他变量（如 ``TEST_FILE``）
    或符号链接，把下载写到运行目录之外。这里只接受省略或 ``DOWNLOAD_DIR``，
    规划层 ``plan_validator`` 用同一规则先拦一次；两层都拒绝越界。
    """
    raw = str((step.params or {}).get("save_to") or "").strip()
    if raw and raw not in ALLOWED_SAVE_TO:
        raise ActionValidationError(
            f"download.save_to 不允许 {raw!r}：只允许省略或 DOWNLOAD_DIR",
            "落盘目录必须是本次运行的 <DOWNLOAD_DIR>；不接受绝对路径、..、其他变量或子目录",
        )
    base = str(variables.get("DOWNLOAD_DIR") or "").strip()
    if not base:
        raise ActionValidationError(
            "download 动作没有可用的落盘目录",
            "执行前必须提供 <DOWNLOAD_DIR>（本次运行独立目录）",
        )
    return Path(base)


# --------------------------------------------------------------------------- #
# 执行器
# --------------------------------------------------------------------------- #
@dataclass
class StepLog:
    """一步的实际执行记录（模板值与解析值都留，便于追溯）。"""

    step: int
    action: str
    control_name: str = ""
    selector: str = ""
    frame: str = ""
    value_template: str = ""
    value_resolved: str = ""
    expected_type: str = ""
    expected_ok: bool = True
    ok: bool = False
    elapsed_ms: int = 0
    error_code: str = ""
    error: str = ""
    note: str = ""

    def to_dict(self) -> dict:
        return {
            "step": self.step,
            "action": self.action,
            "control_name": self.control_name,
            "selector": self.selector,
            "frame": self.frame,
            "value_template": self.value_template,
            "value_resolved": self.value_resolved,
            "expected_type": self.expected_type,
            "expected_ok": self.expected_ok,
            "ok": self.ok,
            "elapsed_ms": self.elapsed_ms,
            "error_code": self.error_code,
            "error": self.error,
            "note": self.note,
        }


@dataclass
class ExecutionResult:
    """一次次序表执行的完整结果。"""

    ok: bool
    status: str = "failed"          # completed / failed
    error_code: str = ""
    error: str = ""
    steps: list[StepLog] = field(default_factory=list)
    variables: dict = field(default_factory=dict)
    started_at: str = ""
    finished_at: str = ""
    elapsed_ms: int = 0
    login_modal: dict = field(default_factory=dict)   # F-08-09：命中的登录模态证据
    #: T21（F-R7-02）：full 模式在选完文件后的一次重观察记录
    reobserve: dict = field(default_factory=dict)

    def failed_step(self) -> StepLog | None:
        return next((s for s in self.steps if not s.ok), None)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "status": self.status,
            "error_code": self.error_code,
            "error": self.error,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed_ms": self.elapsed_ms,
            "login_modal": self.login_modal,
            **({"reobserve": self.reobserve} if self.reobserve else {}),
            "variables": {k: v for k, v in self.variables.items()},
            "steps": [s.to_dict() for s in self.steps],
        }

    def to_markdown(self) -> str:
        head = (
            "| 步骤 | 目标控件 | 操作 | 结果 | 耗时(ms) | 说明 |\n"
            "| --- | --- | --- | --- | --- | --- |\n"
        )
        rows = []
        for s in self.steps:
            outcome = "成功" if s.ok else f"失败（{s.error_code or 'ERROR'}）"
            detail = s.note or s.error or (s.value_resolved or "")
            rows.append(
                f"| {s.step} | {_cell(s.control_name or s.selector)} | {s.action} | "
                f"{outcome} | {s.elapsed_ms} | {_cell(detail)[:120]} |"
            )
        return head + "\n".join(rows) + "\n"


def _cell(text: str) -> str:
    return str(text or "").replace("|", "\\|").replace("\n", " ")


def _code_of(exc: Exception) -> str:
    if isinstance(exc, MissingVariableError):
        return "MISSING_VARIABLE"
    code = getattr(exc, "code", "")
    if code:
        return str(code)
    if isinstance(exc, ConditionTimeout):
        return "TIMEOUT"
    if isinstance(exc, LocatorNotFoundError):
        return "LOCATOR_NOT_FOUND"
    if isinstance(exc, AmbiguousLocatorError):
        return "LOCATOR_AMBIGUOUS"
    return "EXECUTION_ERROR"


def _resolve_step_value(step: OperationStep, variables: dict) -> str:
    try:
        return render(step.value, variables) if step.value else ""
    except MissingVariableError as exc:
        raise ActionValidationError(
            f"第 {step.step} 步缺少运行变量 <{exc.args[0]}>",
            "执行前必须提供 TEST_FILE / SHARE_URL / ENTRY_URL 等变量",
        ) from exc


def _precheck_step(step: OperationStep, resolved: str, session) -> str:
    """动作执行前的参数与定位检查，返回一句预检说明。"""
    action = step.action
    if action == "navigate":
        if not re.match(r"^https?://", resolved, re.I):
            raise ActionValidationError(
                f"第 {step.step} 步 navigate 目标不是 HTTP(S) 地址: {resolved or '(空)'}",
                "不允许 javascript:/data:/blob:/file: 等协议",
            )
        return "URL 协议通过"
    if action in SELECTOR_ACTIONS or (action == "extract_link" and step.selector):
        if not step.selector:
            raise ActionValidationError(f"第 {step.step} 步 {action} 缺少 selector")
        count = session.locator_count(step.selector, step.frame)
        if count == -1:
            raise LocatorNotFoundError(
                f"第 {step.step} 步定位表达式无效: {step.selector}",
                "检查选择器语法或 frame 上下文",
            )
        if count > 1:
            raise AmbiguousLocatorError(
                f"第 {step.step} 步定位命中 {count} 个元素: {step.selector}",
                selector=step.selector,
                match_count=count,
                hint="执行器拒绝默认取第一个，请重新规划更具体的定位器",
            )
        if count == 0:
            return "预检未命中（可能稍后渲染，交给动作等待）"
    if action == "upload_file":
        if not Path(resolved).is_file():
            raise ActionValidationError(
                f"第 {step.step} 步测试文件不存在: {resolved}",
                "只使用本次生成的测试文件或明确指定的文件",
            )
        return "测试文件存在"
    if action == "extract_link":
        if step.value not in KNOWN_VARIABLES:
            raise ActionValidationError(
                f"第 {step.step} 步提取目标变量未知: {step.value}"
            )
    if action == "download":
        if step.selector:
            count = session.locator_count(step.selector, step.frame)
            if count == -1:
                raise LocatorNotFoundError(
                    f"第 {step.step} 步下载控件定位表达式无效: {step.selector}"
                )
            if count > 1:
                raise AmbiguousLocatorError(
                    f"第 {step.step} 步下载控件命中 {count} 个元素: {step.selector}",
                    selector=step.selector,
                    match_count=count,
                    hint="拒绝默认点第一个，请重新规划更具体的定位器",
                )
            if count == 0:
                return "下载控件预检未命中（可能稍后渲染）"
            return "下载控件就绪"
        if not resolved:
            raise ActionValidationError(
                f"第 {step.step} 步 download 既没有 selector 也没有文件 URL"
            )
        if not re.match(r"^https?://", resolved, re.I):
            raise ActionValidationError(
                f"第 {step.step} 步 download URL 协议不允许: {resolved}"
            )
        return "文件 URL 协议通过"
    return ""


def _act(session, action: str, **kwargs):
    result = session.act(action, **kwargs)
    if not result.ok:
        error = BrowserError(result.error or f"{action} 执行失败")
        error.code = result.error_code or "BROWSER_ERROR"
        raise error
    return result


def _verify_expected(
    condition: Condition,
    variables: dict,
    session,
    *,
    frame: str = "",
    step_timeout_ms: int = 0,
) -> None:
    """执行后校验条件。文件类条件由执行器算，页面类条件交给会话层。"""
    timeout = condition.timeout_ms or step_timeout_ms or CONFIG.get("page_timeout_ms", 8000)
    ctype = condition.type

    if ctype == "file_exists":
        path = Path(render(condition.value, variables))
        if not path.is_file():
            raise InvalidDownloadError(f"文件不存在: {path}")
        if path.stat().st_size == 0:
            raise InvalidDownloadError(f"文件为空: {path}")
        if _looks_like_html(path):
            raise InvalidDownloadError(f"落盘内容是 HTML 页面，不是文件: {path}")
        return
    if ctype == "hash_matches":
        expected = render(condition.value, variables).lower()
        # 只校验本次下载落盘的文件。回退到 TEST_FILE 等于拿原文件和原哈希自比，
        # 在没有下载的情况下也会恒为真——这正是要堵掉的假成功路径。
        target = variables.get("DOWNLOADED_FILE") or ""
        if not expected:
            raise InvalidDownloadError("hash_matches 缺少期望的 SHA-256")
        if not target or not Path(target).is_file():
            raise InvalidDownloadError(
                f"没有可校验的下载文件（DOWNLOADED_FILE={target or '(空)'}）；"
                "哈希校验只接受本次下载落盘的文件"
            )
        check = verify_file(FileExpectation(sha256=expected), target)
        if not check["ok"]:
            raise verify_error_from(check)
        return
    if ctype == "link_found":
        name = condition.target
        if not variables.get(name):
            raise ConditionTimeout(f"变量 {name} 仍为空", condition=ctype)
        return

    session.wait_for(condition, timeout_ms=timeout, frame=frame)


#: T17：执行期复核「这个提交按钮确实属于含文件框的表单」。
#: 规划期的 form_has_file 是快照时刻的；执行期页面可能已变（表单重渲染、
#: 按钮被换、SPA 路由切换），R7 要求点击前再确认一次，不满足就不点。
_JS_SUBMIT_FORM = r"""(el) => {
  const form = el.closest && el.closest('form');
  const files = Array.from(document.querySelectorAll('input[type="file"]'));
  if (form) {
    return {
      has_form: true,
      form_has_file: form.querySelectorAll('input[type="file"]').length,
      form_id: form.id || '',
      form_action: form.getAttribute('action') || ''
    };
  }
  // T22（F-R7-07）：无 form 时判「邻近文件框」有两种口径，全部交给
  // submit_policy.can_submit 取或——容器邻近（父/祖父里有文件框，同 sbNearFile）
  // 与几何邻近（300/600px）。此前执行期只算几何，规划期只算容器，两边口径不同，
  // 才会出现「规划放行、执行拒点」。
  const style = (window.getComputedStyle) ? window.getComputedStyle(el) : null;
  const fixed = !!(style && style.position === 'fixed');
  let near_container = false;
  let near_geom = false;
  try {
    if (!fixed && el.parentElement) {
      let anc = el.parentElement;
      for (let depth = 0; anc && depth < 2; depth++) {
        if (anc.querySelector && anc.querySelector('input[type="file"]')) {
          if (anc !== document.body && anc !== document.documentElement) { near_container = true; }
          else if (anc.querySelector(':scope > input[type="file"]')) { near_container = true; }
          break;
        }
        anc = anc.parentElement;
      }
    }
  } catch (e) { near_container = false; }
  try {
    if (!fixed) {
      const r = el.getBoundingClientRect();
      for (const f of files) {
        const fr = f.getBoundingClientRect();
        if (Math.abs(r.top - fr.top) < 300 && Math.abs(r.left - fr.left) < 600) { near_geom = true; break; }
      }
    }
  } catch (e) { /* 布局取不到就当不邻近，走拒点 */ }
  return {has_form: false, form_has_file: 0, near_file: near_container, near_geom: near_geom};
}"""


def check_submit_form(session, selector: str, frame: str = "") -> dict:
    """返回 ``{found, has_form, form_has_file, form_id, form_action, near_file?}``。

    ``found=False`` 且没有 ``error`` 表示控件当前不在页面上——交给正常点击去报
    LOCATOR_NOT_FOUND，不在这里抢答。
    """
    try:
        target = session._frame_by_path(frame) if frame else session.page
        locator = target.locator(selector).first
        if locator.count() == 0:
            return {"found": False}
        data = dict(locator.evaluate(_JS_SUBMIT_FORM) or {})
        data["found"] = True
        return data
    except Exception as exc:  # noqa: BLE001 - 无法复核也要给出明确结论
        return {"found": False, "error": f"{type(exc).__name__}: {exc}"}


def _submit_form_ok(result: dict) -> bool:
    """T22（F-R7-07）：与规划期、重观察共用 ``submit_policy.can_submit``。"""
    ok, _reason = can_submit(
        has_form=bool(result.get("has_form")),
        form_has_file=int(result.get("form_has_file") or 0),
        near_file=bool(result.get("near_file")),
        near_geom=bool(result.get("near_geom")),
    )
    return ok


def _submit_form_error(result: dict, selector: str) -> Exception:
    if result.get("error"):
        detail = f"无法复核表单归属：{result['error']}"
    elif result.get("has_form"):
        detail = f"所属表单（id={result.get('form_id') or '-'}）里有 0 个文件输入框"
    else:
        detail = ("控件不在任何表单内，也不紧邻文件输入框"
                  "（容器邻近=false、几何邻近=false）")
    err = TrainingError(
        f"提交控件 {selector} 与文件上传表单不匹配（{detail}），已停止执行，未点击",
        "计划里的提交按钮不属于含文件框的表单（可能是联系/反馈表单）；R7 护栏拒绝点击",
    )
    err.code = "SUBMIT_FORM_MISMATCH"   # type: ignore[attr-defined]
    return err


def _is_submit_click(step) -> bool:
    """提交/启动按钮的 click 步骤：新计划带 ``submit_guard``，老计划看 note 前缀。"""
    if step.action != "click":
        return False
    if (step.params or {}).get("submit_guard"):
        return True
    note = step.note or ""
    return note.startswith("提交上传") or note.startswith("启动传输")


def _guard_submit_form(session, step) -> None:
    """R7：点击前复核表单归属；不满足直接抛 SUBMIT_FORM_MISMATCH（不点）。"""
    result = check_submit_form(session, step.selector, step.frame)
    if not result.get("found"):
        if result.get("error"):
            raise _submit_form_error(result, step.selector)
        return  # 控件不在 → 让正常点击报 LOCATOR_NOT_FOUND
    if not _submit_form_ok(result):
        raise _submit_form_error(result, step.selector)


#: T18：提交按钮常见「选文件前 disabled」，这是正常的就绪门，不是错误。
#: 规划期会记 ``submit_disabled_at_plan=true``，执行期点前等它启用，等不到才停站。
_JS_SUBMIT_ENABLED = r"""(el) => ({
  enabled: !(el.disabled || el.getAttribute('aria-disabled') === 'true'),
  has_disabled_attr: el.hasAttribute('disabled')
})"""

#: 点前等待提交按钮启用的上限。超过就判 SUBMIT_CONTROL_DISABLED，不点、不重试。
SUBMIT_ENABLED_WAIT_MS = 3000


def check_submit_enabled(session, selector: str, frame: str = "") -> dict:
    """返回 ``{found, enabled, has_disabled_attr}``；``found=False`` 表示控件当前不在。"""
    try:
        target = session._frame_by_path(frame) if frame else session.page
        locator = target.locator(selector).first
        if locator.count() == 0:
            return {"found": False}
        data = dict(locator.evaluate(_JS_SUBMIT_ENABLED) or {})
        data["found"] = True
        return data
    except Exception as exc:  # noqa: BLE001 - 查不到就交给正常点击去报错
        return {"found": False, "error": f"{type(exc).__name__}: {exc}"}


def _submit_disabled_error(selector: str, waited_ms: int) -> Exception:
    err = TrainingError(
        f"提交控件 {selector} 在等待 {waited_ms}ms 后仍是 disabled，已停止执行，未点击",
        "提交按钮要选完文件才启用；若一直不可用，说明前一步的文件没有被页面接受（或表单结构已变）",
    )
    err.code = "SUBMIT_CONTROL_DISABLED"   # type: ignore[attr-defined]
    return err


def _guard_submit_enabled(session, step) -> None:
    """T18：点前等提交按钮启用（≤3s）；仍禁用 → SUBMIT_CONTROL_DISABLED（停站、不重试）。"""
    deadline = time.time() + SUBMIT_ENABLED_WAIT_MS / 1000.0
    while True:
        state = check_submit_enabled(session, step.selector, step.frame)
        if not state.get("found"):
            return  # 控件不在 → 让正常点击报 LOCATOR_NOT_FOUND
        if state.get("enabled"):
            return
        if time.time() >= deadline:
            raise _submit_disabled_error(step.selector, SUBMIT_ENABLED_WAIT_MS)
        session.page.wait_for_timeout(150)


def _dispatch_step(
    step: OperationStep,
    resolved: str,
    session,
    variables: dict,
    *,
    entry_url: str,
    test_file: TestFile | None,
    link_timeout_ms: int,
) -> None:
    action = step.action
    timeout = step.timeout_ms or CONFIG.get("page_timeout_ms", 8000)

    if action == "navigate":
        _act(session, "navigate", value=resolved, timeout_ms=timeout)
        return
    if action == "upload_file":
        _act(session, "upload_file", selector=step.selector, value=resolved,
             frame=step.frame, timeout_ms=timeout)
        return
    if action in ("fill", "click", "select"):
        # T17：提交/启动点击前，先确认它确实属于含文件框的表单（R7 护栏）
        if action == "click" and _is_submit_click(step):
            # T18：先等它从 disabled 变可用（选完文件才启用是常态），再核表单归属
            _guard_submit_enabled(session, step)
            _guard_submit_form(session, step)
        kwargs = {"selector": step.selector, "value": resolved, "frame": step.frame,
                  "timeout_ms": timeout}
        _act(session, action, **kwargs)
        return
    if action == "check":
        _act(session, "check", selector=step.selector,
             value=str(step.params.get("desired", "true")), frame=step.frame,
             timeout_ms=timeout)
        return
    if action == "wait":
        if step.selector:
            session.wait_for(Condition("element_visible", target=step.selector), timeout_ms=timeout)
        else:
            session.page.wait_for_timeout(timeout)
        return
    if action == "extract_link":
        link, rejected = extract_share_link(
            session,
            entry_url=entry_url,
            token=test_file.token if test_file else "",
            filename=test_file.filename if test_file else "",
            selector=step.selector,
            frame=step.frame,
            timeout_ms=link_timeout_ms,
        )
        if link is None:
            raise LinkNotFoundError(
                f"未在 {link_timeout_ms}ms 内找到分享链接（排除了 {len(rejected)} 条候选）",
                "页面可能尚未生成链接，或链接出现在广告/帮助类地址里",
            )
        variables[step.value] = link.url
        return
    if action == "download":
        save_dir = _save_dir_for(step, variables)
        if step.selector:
            path = session.click_and_download(
                step.selector,
                frame=step.frame,
                timeout_ms=timeout,
                save_dir=str(save_dir),
            )
        else:
            path = download_direct(
                session,
                resolved,
                save_dir,
                timeout_ms=timeout,
                expected_sha256=str(variables.get("ORIGINAL_SHA256") or ""),
            )
        variables["DOWNLOADED_FILE"] = path
        return
    if action == "verify":
        return  # 由 _verify_expected 处理
    raise UnsupportedScenario(f"执行器不支持动作 {action}", reason="UNKNOWN_ACTION")


#: F-08-09 / T23（F-R7-12）：登录模态检测统一由 ``training.auth_policy`` 负责。
#: 旧规则「只要看见可见密码框就算登录」会把「Set a password (optional)」与
#: cookie 横幅误判成 AUTH_REQUIRED，丢掉已上传成功的链接。


def detect_login_modal(session) -> dict:
    """检测页面上是否真的出现登录/注册模态（F-08-09，T23 收紧）。

    R4 实测：comfyfile 选完文件弹 "Sign In to Upload"，仍按原计划点击，
    最后报成 ``TIMEOUT``——blocked 被写成 failed，报表因此失真。
    T23：必须同时满足「可见密码框 + 登录文案」或「可见 dialog 含登录文案」；
    可选密码、cookie 横幅不算。
    """
    try:
        auth = classify_auth_signals(collect_auth_signals(session))
    except Exception as exc:  # noqa: BLE001 - 检测失败不能阻断执行
        return {"found": False, "hits": [], "summary": "", "error": f"{type(exc).__name__}: {exc}"}
    summary = "、".join(
        f"{h.get('kind')}{(':' + str(h.get('text'))[:40]) if h.get('text') else ''}"
        for h in auth.get("hits") or []
    )
    return {**auth, "summary": summary}


def _auth_required_error(modal: dict) -> Exception:
    err = TrainingError(
        f"页面出现登录/注册模态（{modal.get('summary') or '未识别文案'}），已停止执行，未继续点击",
        "站点要求登录或注册；按 M09 停在该步，不重试、不伪装成功",
    )
    err.code = "AUTH_REQUIRED"      # type: ignore[attr-defined]
    err.modal = modal               # type: ignore[attr-defined]
    return err


def _guard_login_modal(step, log: StepLog, session, evidence_path) -> None:
    """步前/步后检查登录模态；命中即抛 AUTH_REQUIRED（带模态证据）。"""
    modal = detect_login_modal(session)
    if not modal.get("found"):
        return
    log.note = (log.note + f"；检测到登录模态({modal.get('summary')})").strip("；")
    if evidence_path:
        _screenshot(session, Path(evidence_path) / f"login-modal-step{step.step}.png")
    raise _auth_required_error(modal)


def _submit_control_usable(session, selector: str, frame: str = "") -> tuple[bool, str]:
    """T21：判断当前提交控件是否「存在 + 启用 + 属于上传表单」。

    只看不点——真正的点击仍交给 ``_dispatch_step`` 里的护栏再核一遍。
    """
    enabled = check_submit_enabled(session, selector, frame)
    if not enabled.get("found"):
        return False, "missing"
    if not enabled.get("enabled"):
        return False, "disabled"
    form = check_submit_form(session, selector, frame)
    if not form.get("found"):
        return False, "missing"
    if not _submit_form_ok(form):
        return False, "mismatch"
    return True, ""


def _reobserve_submit(session, step):
    """T21（F-R7-02）：选完文件后重观察一次，重新挑提交/启动控件。

    约束与 T10 explore 一致：
    - **只观察**，绝不二次 ``upload_file``（不再选一次文件）；
    - 一次执行只允许调用一次（调用方用 ``reobserve_used`` 控制）。
    """
    from training.analyzer import CandidateSet, _pick_start_button, _pick_submit

    try:
        snapshot = session.observe(settle=True)
    except Exception:  # noqa: BLE001 - 重观察失败就沿用原计划，交给护栏报错
        return None, {}
    if snapshot is None or getattr(snapshot, "error", ""):
        return None, {}
    candidates = CandidateSet.from_snapshot(snapshot, "upload")
    file_input = next(iter(candidates.file_inputs()), None)
    for pick in (_pick_submit(candidates), _pick_start_button(candidates, file_input)):
        if pick is None or pick.selector == step.selector:
            continue
        usable, _why = _submit_control_usable(session, pick.selector, pick.frame)
        if usable:
            info = {
                "from": step.selector,
                "to": pick.selector,
                "label": (pick.label or "")[:40],
                "file_inputs": int(getattr(snapshot, "file_inputs_total", 0) or 0),
            }
            return pick, info
    return None, {"from": step.selector, "to": "", "file_inputs": int(getattr(snapshot, "file_inputs_total", 0) or 0)}


def execute_sequence(
    sequence: OperationSequence,
    variables: dict,
    session,
    *,
    entry_url: str = "",
    test_file: TestFile | None = None,
    evidence_dir: str | Path | None = None,
    run_id: str = "",
    link_timeout_ms: int = DEFAULT_LINK_WAIT_MS,
    allow_reobserve: bool = False,
) -> ExecutionResult:
    """按次序表逐步执行，记录每步耗时与结果。

    支持 ``upload`` 与 ``download`` 两种次序表；任何一步失败都会停止并返回失败，
    不会因为「页面看起来正常」而把整次执行判成功。
    """
    problems = sequence.problems()
    if problems:
        raise PlanValidationError(
            f"{sequence.domain} 次序表未通过校验: {' / '.join(problems[:5])}",
            "先用 validate_plan 校验规划结果，再交给执行器",
        )
    if sequence.seq_type not in ("upload", "download"):
        raise NotImplementedStepError(
            f"执行器只支持 upload/download 次序表，收到 {sequence.seq_type}"
        )

    entry_url = entry_url or variables.get("ENTRY_URL") or sequence.site_url
    evidence_path = Path(evidence_dir) if evidence_dir else None
    if evidence_path:
        evidence_path.mkdir(parents=True, exist_ok=True)

    started_at = datetime.now().isoformat(timespec="seconds")
    started = time.time()
    logs: list[StepLog] = []
    ok = True
    error_code = ""
    error = ""
    login_modal_seen: dict = {}
    # T21（F-R7-02）：full 模式选完文件后允许一次重观察（只观察，不二次选文件）
    file_selected = False
    reobserve_used = False
    reobserve_info: dict = {}

    for step in sequence.steps:
        log = StepLog(
            step=step.step,
            action=step.action,
            control_name=step.control_name,
            selector=step.selector,
            frame=step.frame,
            value_template=step.value,
            expected_type=step.expected.type if step.expected else "",
        )
        step_started = time.time()
        try:
            resolved = _resolve_step_value(step, variables)
            log.value_resolved = resolved
            log.note = _precheck_step(step, resolved, session)
            # F-08-09：动作之前先看有没有登录模态——有就停在这一步，不点任何东西
            _guard_login_modal(step, log, session, evidence_path)
            # T21（F-R7-02）：计划里的提交控件不可用（不存在/仍 disabled/不属于上传表单）时，
            # 在「已经选过文件」之后重观察一次页面，重新挑提交/启动控件。
            # 只观察，绝不再次 upload_file；一次执行最多重观察一次。
            if (allow_reobserve and file_selected and not reobserve_used
                    and _is_submit_click(step)):
                usable, why = _submit_control_usable(session, step.selector, step.frame)
                if not usable:
                    reobserve_used = True
                    pick, info = _reobserve_submit(session, step)
                    info.update(reason=why, ok=bool(pick))
                    reobserve_info = info
                    if pick is not None:
                        old = step.selector
                        step.selector = pick.selector
                        step.frame = pick.frame or ""
                        step.control_name = (pick.label or step.control_name)[:40]
                        log.selector = pick.selector
                        log.control_name = step.control_name
                        log.note = (log.note + f"；T21 重观察换控件 {old} → {pick.selector}").strip("；")
            _dispatch_step(
                step, resolved, session, variables,
                entry_url=entry_url, test_file=test_file, link_timeout_ms=link_timeout_ms,
            )
            if step.action == "upload_file":
                file_selected = True
            if step.expected:
                try:
                    _verify_expected(
                        step.expected, variables, session,
                        frame=step.frame, step_timeout_ms=step.timeout_ms,
                    )
                except TrainingError as exc:
                    if step.expected.optional:
                        log.expected_ok = False
                        log.note = (log.note + f"；可选条件未通过: {exc}").strip("；")
                    else:
                        raise
            # F-08-09：动作之后再查一次——模态往往是点击之后才弹出来的
            _guard_login_modal(step, log, session, evidence_path)
            log.ok = True
        except Exception as exc:  # noqa: BLE001 - 执行失败要记录，不能中断整批
            log.ok = False
            log.error_code = _code_of(exc)
            log.error = str(exc)
            modal_hit = getattr(exc, "modal", None)
            if modal_hit:
                login_modal_seen = dict(modal_hit)
                if evidence_path:
                    _screenshot(session, evidence_path / f"login-modal-step{step.step}.png")
        finally:
            log.elapsed_ms = int((time.time() - step_started) * 1000)
            logs.append(log)
            if evidence_path:
                _flush_execution(evidence_path, sequence, logs, run_id, started_at)

        if not log.ok:
            ok = False
            error_code = log.error_code
            error = f"第 {step.step} 步({step.action})失败: {log.error}"
            break

    result = ExecutionResult(
        ok=ok,
        status="completed" if ok else "failed",
        error_code=error_code,
        error=error,
        steps=logs,
        variables=dict(variables),
        started_at=started_at,
        finished_at=datetime.now().isoformat(timespec="seconds"),
        elapsed_ms=int((time.time() - started) * 1000),
        login_modal=login_modal_seen,
        reobserve=reobserve_info,
    )
    if evidence_path:
        _flush_execution(evidence_path, sequence, logs, run_id, started_at, result=result)
        (evidence_path / "execution.md").write_text(
            f"### {sequence.domain} {'下载' if sequence.seq_type == 'download' else '上传'}执行记录\n\n"
            f"{result.to_markdown()}",
            encoding="utf-8",
        )
    return result


def _flush_execution(
    directory: Path,
    sequence: OperationSequence,
    logs: list[StepLog],
    run_id: str,
    started_at: str,
    result: ExecutionResult | None = None,
) -> None:
    """把执行日志写盘（先写临时文件再替换），中途崩溃也留得下已完成的步骤。"""
    payload = {
        "run_id": run_id,
        "domain": sequence.domain,
        "seq_type": sequence.seq_type,
        "sequence_id": sequence.sequence_id,
        "version": sequence.version,
        "started_at": started_at,
        "steps": [log.to_dict() for log in logs],
    }
    if result is not None:
        payload["ok"] = result.ok
        payload["status"] = result.status
        payload["error_code"] = result.error_code
        payload["error"] = result.error
        payload["finished_at"] = result.finished_at
        # T22（F-R7-08）：重观察是执行期真实发生过的动作，必须留痕。
        # 旧实现只把它放在内存里的 ExecutionResult 上，证据文件/批次明细都看不到，
        # R7 重测时只能靠手工复跑猜「到底有没有重观察」。
        payload["reobserve"] = dict(result.reobserve or {})
    path = directory / "execution.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


# --------------------------------------------------------------------------- #
# 证据
# --------------------------------------------------------------------------- #
def _screenshot(session, path: str | Path) -> bool:
    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        session.page.screenshot(path=str(path), full_page=False)
        return True
    except Exception:
        return False


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _safe_name(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text or "site")[:60]


# --------------------------------------------------------------------------- #
# 上传训练
# --------------------------------------------------------------------------- #
def _nav_evidence(session) -> dict:
    """F-08-06：把导航重试情况整理成可落盘的字段。"""
    return {
        "nav_retry": bool(getattr(session, "nav_retry", False)),
        "nav_attempts": int(getattr(session, "nav_attempts", 1) or 1),
    }


def train_upload(
    service: dict,
    test_file: str = "",
    *,
    manager,
    store,
    sequence: OperationSequence | None = None,
    planner=None,
    run_dir: str | Path,
    output_dir: str | Path | None = None,
    entry_url: str = "",
    link_timeout_ms: int = DEFAULT_LINK_WAIT_MS,
    share_verify_ms: int = DEFAULT_SHARE_VERIFY_MS,
    run_mode: str = "upload",
    allow_reobserve: bool = False,
) -> dict:
    """对单个站点做一次真实上传训练。

    ``sequence`` 为空时用统一规划器生成计划（``planner`` 为 None 时按配置构建，
    无 key 则只用规则）；否则直接执行给定次序表（用于执行导出的计划）。
    ``run_mode`` 只影响运行记录的分类（训练 / 重训），不改变执行逻辑。
    返回可直接写入 ``run_summary.json`` 的结果字典。
    """
    started = time.time()
    service = dict(service or {})
    entry = entry_url or service.get("url") or (sequence.site_url if sequence else "")
    domain = service.get("domain") or urlsplit(entry).netloc
    service.setdefault("url", entry)
    service.setdefault("domain", domain)
    run_dir = Path(run_dir)
    evidence_dir = run_dir / "evidence" / _safe_name(domain)
    evidence_dir.mkdir(parents=True, exist_ok=True)

    result: dict = {
        "url": entry,
        "domain": domain,
        "service_id": "",
        "run_id": "",
        "status": "unknown",
        "error_code": "",
        "error": "",
        "storage_policy": "unknown",
        "share_url": "",
        "file_url": "",
        "share_link_found": False,
        "share_verified": False,
        "share_probe": {},
        "login_modal": {},
        "anonymous": False,
        "artifact_id": "",
        "test_file": {},
        "sequence": {},
        "planning": {},
        "observation": {},
        "execution": {},
        "evidence_dir": str(evidence_dir),
        "elapsed": 0.0,
    }

    try:
        service_id = store.upsert_service(service) if service else ""
    except Exception as exc:  # noqa: BLE001
        result.update(status="failed", error_code="DB_ERROR", error=f"服务入库失败: {exc}")
        return result

    result["service_id"] = service_id
    run_id = store.create_run(
        service_id=service_id,
        mode=run_mode,
        seq_type="upload",
        evidence_dir=str(evidence_dir),
        phase="prepare",
    )
    result["run_id"] = run_id

    # ---- 测试文件：只用本次生成的，或调用方明确指定的 ----
    try:
        tf = load_test_file(test_file) if test_file else make_test_file(
            Path(output_dir or run_dir) / "test_files"
        )
    except TrainingError as exc:
        store.finish_run(run_id, "failed", error_code=getattr(exc, "code", "TEST_FILE_ERROR"),
                         error_message=exc.message)
        result.update(status="failed", error_code=getattr(exc, "code", "TEST_FILE_ERROR"),
                      error=exc.message)
        return result
    result["test_file"] = tf.to_dict()

    session = manager.open(entry)
    seq = sequence
    plan_outcome = None
    try:
        if session.error:
            store.finish_run(run_id, "failed", error_code="NETWORK_ERROR",
                             error_message=session.error, phase="navigate")
            result.update(status="page_error", error_code="NETWORK_ERROR", error=session.error)
            result["planning"] = _nav_evidence(session)
            return result

        snapshot = session.observe(settle=True)
        if snapshot.error:
            store.finish_run(run_id, "failed", error_code="NETWORK_ERROR",
                             error_message=snapshot.error, phase="navigate")
            result.update(status="page_error", error_code="NETWORK_ERROR", error=snapshot.error)
            result["planning"] = _nav_evidence(session)
            return result

        _screenshot(session, evidence_dir / "01-upload-page.png")
        signals = page_signals(session, snapshot)
        policy, blocker_code, evidence = classify_storage_policy(signals)
        result["storage_policy"] = policy

        # 只有页面上没有上传入口、且出现账号/验证码/付费信号时才判阻断，
        # 避免把导航栏里的 “Sign in” 误当成整个站点必须登录。
        if blocker_code and not snapshot.file_inputs:
            store.finish_run(run_id, "blocked", error_code=blocker_code,
                             error_message=f"页面阻断: {blocker_code}", phase="precheck")
            result.update(
                status="blocked",
                error_code=blocker_code,
                error=f"上传入口不可用，页面显示 {policy}（证据: {', '.join(evidence[:3]) or '无'}）",
                storage_policy=policy,
            )
            store.add_observation(
                "upload_evidence",
                {"stage": "precheck", "policy": policy, "evidence": evidence,
                 "file_inputs": len(snapshot.file_inputs)},
                service_id=service_id,
                evidence_path=str(evidence_dir / "01-upload-page.png"),
                method="page_signals",
                note="上传前判定阻断，未提交文件",
            )
            return result

        # ---- 规划（未给定次序表时）----
        if seq is None:
            from training.analyzer import (
                Planner,
                llm_task_counts,
                planning_evidence,
            )

            active = planner if planner is not None else Planner.from_config()
            with llm_task_counts() as counts:
                plan_outcome = active.plan_upload(
                    site_url=entry, domain=domain, snapshot=snapshot, session=session,
                )
            result["planning"] = {
                "source": plan_outcome.source,
                "model_enabled": bool(active.model_enabled),
                "llm_rounds": plan_outcome.llm_rounds,
                "llm_error": plan_outcome.llm_error,
                "rule_error": plan_outcome.rule_error,
                "llm_calls": counts.calls,
                "budget_rejected": counts.budget_rejected,
                "candidates": plan_outcome.candidates,
            }
            # F-08-04：submit_missing / submit_strategy / selector_stability 落摘要，
            # 批量结果不用再从步骤表反推；F-08-06 顺带记导航是否重试过。
            result["planning"].update(planning_evidence(plan_outcome))
            result["planning"].update(_nav_evidence(session))
            seq = plan_outcome.seq
            if seq is None:
                code = "NO_UPLOAD_ENTRY" if plan_outcome.skip_reason == "NO_UPLOAD_ENTRY" else "INVALID_PLAN"
                store.finish_run(run_id, "skipped", error_code=code,
                                 error_message=plan_outcome.skip_reason, phase="plan")
                result.update(
                    status="no_upload_entry" if code == "NO_UPLOAD_ENTRY" else "invalid_plan",
                    error_code=code,
                    error=plan_outcome.skip_reason or plan_outcome.rule_error,
                )
                return result
        else:
            result["planning"] = {"source": "external", "model_enabled": False, "llm_rounds": 0}
            result["planning"].update(_nav_evidence(session))

        # 页面语言：规划时直接用规划器的判断（它在导航后的最终快照上算过），
        # 外部次序表没有判断，就在当前页面上再测一次。批次统计按语言拆分依赖这里：
        # full 批次不经过 plan 模式，缺了这段整批都会落进 unknown。
        language = plan_outcome.language if plan_outcome is not None else ""
        language_evidence = plan_outcome.language_evidence if plan_outcome is not None else ""
        if not language:
            from training.analyzer import detect_language

            language, language_evidence = detect_language(snapshot)
        result["observation"] = {
            "url": snapshot.url,
            "title": snapshot.title,
            "lang": snapshot.lang,
            "detected_language": language,
            "language_evidence": language_evidence,
            "file_inputs": len(snapshot.file_inputs),
            "frames": snapshot.frames,
        }
        if language:
            # 写进 services：复用旧 artifact 的批次项没有上传结果，统计会回落到这里
            store.upsert_service(
                {**service, "language": language, "language_evidence": language_evidence}
            )

        seq.note = (
            f"上传实测 run={run_id}；仅验证到分享页可达，未做下载校验"
            + ("；来自外部次序表" if sequence is not None else "")
        )
        try:
            # 重训时新版本先作为候选保存（is_current=0）；只有随后下载哈希通过、
            # train_download 调 mark_sequence_verified 时才更新当前版本指针。
            saved = store.save_sequence(service_id, seq, promote=(run_mode != "retrain_upload"))
        except PlanValidationError as exc:
            store.finish_run(run_id, "failed", error_code="INVALID_PLAN",
                             error_message=exc.message, phase="plan")
            result.update(status="invalid_plan", error_code="INVALID_PLAN", error=exc.message)
            return result
        result["sequence"] = {
            "sequence_id": saved.sequence_id,
            "version": saved.version,
            "save_action": saved.action,
            "is_current": saved.is_current,
            "source": seq.source,
            "steps": len(seq.steps),
        }
        store.bind_run_sequence(run_id, saved.sequence_id, saved.version)

        variables = {
            "ENTRY_URL": entry,
            "TEST_FILE": tf.path,
            "ORIGINAL_SHA256": tf.sha256,
            "DOWNLOAD_DIR": str(Path(run_dir) / "downloads" / _safe_name(domain)),
            "RUN_ID": run_id,
            "SERVICE_ID": service_id,
            "ARTIFACT_ID": "",
        }
        Path(variables["DOWNLOAD_DIR"]).mkdir(parents=True, exist_ok=True)

        execution = execute_sequence(
            seq, variables, session,
            entry_url=entry, test_file=tf,
            evidence_dir=evidence_dir, run_id=run_id,
            link_timeout_ms=link_timeout_ms,
            allow_reobserve=allow_reobserve,
        )
        result["execution"] = execution.to_dict()
        _screenshot(session, evidence_dir / "02-after-upload.png")

        # ---- 执行失败：不提取链接，直接记失败 ----
        if not execution.ok:
            code = execution.error_code or "EXECUTION_FAILED"
            if code == "AUTH_REQUIRED":
                # F-08-09：登录/注册模态是**阻断**，不是失败。停在弹窗那一步，
                # 不点登录、不点注册，截图留证，分类写 AUTH_REQUIRED。
                store.finish_run(run_id, "blocked", error_code="AUTH_REQUIRED",
                                 error_message=execution.error, phase="execute")
                result.update(
                    status="blocked",
                    error_code="AUTH_REQUIRED",
                    error=execution.error,
                    storage_policy="requires_auth",
                    login_modal=execution.login_modal or {},
                )
                _save_artifact(
                    store, run_id, service_id, tf, share_url="", file_url="",
                    policy="requires_auth",
                    note=f"登录/注册模态阻断（未继续点击）: {execution.error[:180]}",
                )
                return result
            store.finish_run(run_id, "failed", error_code=code,
                             error_message=execution.error, phase="execute")
            result.update(status="failed", error_code=code, error=execution.error)
            _save_artifact(
                store, run_id, service_id, tf, share_url="", file_url="",
                policy=policy, note=f"执行失败: {execution.error[:200]}",
            )
            return result

        # ---- 提取分享链接（计划里没有 extract_link 步骤时也要提取）----
        link = None
        rejected: list[dict] = []
        if variables.get("SHARE_URL"):
            link = LinkCandidate(url=variables["SHARE_URL"], source="sequence", raw="", score=100)
        else:
            link, rejected = extract_share_link(
                session,
                entry_url=entry,
                token=tf.token,
                filename=tf.filename,
                timeout_ms=link_timeout_ms,
            )
            if link:
                variables["SHARE_URL"] = link.url

        if link is None:
            store.finish_run(run_id, "failed", error_code="LINK_NOT_FOUND",
                             error_message="上传动作完成但未找到分享链接", phase="extract_link")
            result.update(
                status="failed",
                error_code="LINK_NOT_FOUND",
                error=f"上传后未找到分享链接（排除 {len(rejected)} 条广告/帮助/首页类候选）",
            )
            _save_artifact(store, run_id, service_id, tf, share_url="", file_url="",
                           policy=policy, note="上传完成但未提取到分享链接")
            return result

        result["share_url"] = link.url
        result["share_link_found"] = True
        _write_json(
            evidence_dir / "link-candidates.json",
            {"picked": link.to_dict(), "rejected": rejected[:40]},
        )

        # ---- 新上下文验证分享链接 ----
        verification = verify_share_link(
            manager, link.url, test_file=tf, entry_url=entry,
            evidence_dir=evidence_dir, timeout_ms=share_verify_ms,
        )
        _write_json(evidence_dir / "share-verification.json", verification)
        result["share_verification"] = verification
        result["file_url"] = verification.get("download_entry", "")

        # F-08-11：分享页探测的结论单独成段，供 run_summary.results[].share_probe 直接读。
        # 这里只描述「探测到了什么」，不掺站点判断；冲突时以 link_state 为准。
        result["share_probe"] = share_probe_summary(link.url, verification)
        result["probe_elapsed"] = float(verification.get("probe_elapsed") or 0.0)

        share_policy = verification.get("policy", "unknown")
        # 分享页给出文件时按匿名托管；上传页若明确是 P2P，则保留 P2P 标签（不混入匿名统计）
        if share_policy == "anonymous_hosted":
            final_policy = (
                "p2p_sender_online" if policy == "p2p_sender_online" else "anonymous_hosted"
            )
        else:
            final_policy = share_policy
        result["storage_policy"] = final_policy
        result["anonymous"] = bool(verification.get("anonymous")) and final_policy == "anonymous_hosted"

        verified = (
            bool(verification.get("reachable"))
            and bool(verification.get("anonymous"))
            and (bool(verification.get("token_found"))
                 or bool(verification.get("filename_found"))
                 or bool(verification.get("download_entry")))
        )
        result["share_verified"] = verified

        blocked_code = ""
        if final_policy in ("requires_auth", "captcha_required", "payment_required"):
            blocked_code = {
                "requires_auth": "AUTH_REQUIRED",
                "captcha_required": "CAPTCHA_REQUIRED",
                "payment_required": "PAYMENT_REQUIRED",
            }[final_policy]

        # F-07-01：未通过分享页校验的候选链接只作失败留证，不写进 artifacts.share_url。
        # 否则 latest_* / 回放挑选会把营销页（/en/compare/xxx）当成可用分享链接。
        probe_state = str(verification.get("link_state") or "")
        artifact_note = (
            "分享页探测无响应（环境异常，未判定链接失效）" if probe_state == "env_anomaly"
            else "分享页返回 4xx/5xx（链接已失效）" if probe_state == "dead"
            else "分享页可达但需账号" if blocked_code == "AUTH_REQUIRED"
            else "P2P 流程，发送方需在线" if final_policy == "p2p_sender_online"
            else "匿名托管，待 Step6 下载校验" if verified
            else "分享链接已提取但未在页面上确认文件"
        )
        if not verified and link.url:
            artifact_note = f"{artifact_note}；候选链接未通过校验，未写入 share_url：{link.url}"
        artifact_id = _save_artifact(
            store, run_id, service_id, tf,
            share_url=link.url if verified else "",
            file_url=verification.get("download_entry", "") if verified else "",
            policy=final_policy,
            note=artifact_note,
        )
        result["artifact_id"] = artifact_id
        variables["ARTIFACT_ID"] = artifact_id

        store.add_observation(
            "upload_evidence",
            {
                "stage": "post_upload",
                "share_url": link.url,
                "share_link_source": link.source,
                "share_link_score": link.score,
                "share_link_reasons": link.reasons,
                "verification": verification,
                "storage_policy": final_policy,
                "policy_evidence": verification.get("policy_evidence", []),
                "test_file": tf.to_dict(),
            },
            service_id=service_id,
            artifact_id=artifact_id,
            evidence_path=str(evidence_dir / "share-verification.json"),
            method="new_context_probe",
            note="上传完成后的分享页检查（新上下文，无 Cookie）",
        )

        if blocked_code:
            store.finish_run(run_id, "blocked", error_code=blocked_code,
                             error_message=f"分享页需要 {final_policy}", phase="verify")
            result.update(
                status="blocked",
                error_code=blocked_code,
                error=f"分享页不可匿名访问（{final_policy}），链接已记录但不可直接使用",
            )
            return result

        if not verified:
            state = str(verification.get("link_state") or "")
            reason = (
                f"分享页 HTTP {verification.get('status')}，可达={verification.get('reachable')}，"
                f"含文件名={verification.get('filename_found')}，有下载入口={bool(verification.get('download_entry'))}"
            )
            if state == "env_anomaly":
                # F-08-11：HTTP 0 / 超时 / 连接错误是**我们这边**的问题，不是站点死。
                # 记录 env_flaky、保留候选链接证据，但**不写进 artifacts.share_url**
                # （未校验的链接不进 latest_*，避免污染回放挑选）。
                status_code = int(verification.get("status") or 0)
                exhausted = bool(verification.get("budget_exhausted"))
                reason = (
                    f"分享页探测失败（{verification.get('attempts')} 次，最后一次 HTTP {status_code}，"
                    f"耗时 {verification.get('probe_elapsed')}s / 预算 {verification.get('probe_budget_s')}s"
                    f"{'，预算已耗尽' if exhausted else ''}）：{(verification.get('error') or '')[:120]}"
                    "；判为环境异常（ENV），未判定链接失效"
                )
                store.finish_run(run_id, "failed", error_code="ENV_FLAKY",
                                 error_message=reason, phase="verify")
                result.update(status="failed", error_code="ENV_FLAKY", error=reason)
                return result
            if state == "dead":
                reason = f"分享页 HTTP {verification.get('status')}（链接失效）"
                store.finish_run(run_id, "failed", error_code="SHARE_LINK_DEAD",
                                 error_message=reason, phase="verify")
                result.update(status="failed", error_code="SHARE_LINK_DEAD", error=reason)
                return result
            store.finish_run(run_id, "failed", error_code="SHARE_LINK_NOT_VERIFIED",
                             error_message=reason, phase="verify")
            result.update(status="failed", error_code="SHARE_LINK_NOT_VERIFIED", error=reason)
            return result

        store.finish_run(run_id, "succeeded", phase="verify")
        result["status"] = "succeeded"
        return result
    except TrainingError as exc:
        store.finish_run(run_id, "failed", error_code=getattr(exc, "code", "EXECUTION_ERROR"),
                         error_message=exc.message, phase="execute")
        result.update(status="failed", error_code=getattr(exc, "code", "EXECUTION_ERROR"),
                      error=exc.message)
        return result
    except Exception as exc:  # noqa: BLE001
        store.finish_run(run_id, "failed", error_code="UNEXPECTED_ERROR",
                         error_message=f"{type(exc).__name__}: {exc}", phase="execute")
        result.update(status="failed", error_code="UNEXPECTED_ERROR",
                      error=f"{type(exc).__name__}: {exc}")
        return result
    finally:
        session.close()
        result["elapsed"] = round(time.time() - started, 2)
        try:
            _write_json(evidence_dir / "upload-result.json", _result_for_evidence(result))
        except Exception:
            pass


def _result_for_evidence(result: dict) -> dict:
    """证据文件里不写绝对路径以外的敏感内容；只保留本次运行的事实。"""
    payload = dict(result)
    payload.pop("execution", None)  # 已单独写在 execution.json
    return payload


def _save_artifact(
    store,
    run_id: str,
    service_id: str,
    tf: TestFile,
    *,
    share_url: str,
    file_url: str,
    policy: str,
    note: str,
) -> str:
    return store.save_artifact(
        run_id=run_id,
        service_id=service_id,
        filename=tf.filename,
        size_bytes=tf.size_bytes,
        sha256_original=tf.sha256,
        share_url=share_url,
        file_url=file_url,
        storage_policy=policy,
        note=note,
    )


# --------------------------------------------------------------------------- #
# 下载训练（Step6）
# --------------------------------------------------------------------------- #
_ONE_TIME_WORDS = (
    "one-time",
    "one time",
    "delete after download",
    "deleted after download",
    "only once",
    "仅可下载一次",
    "一次性链接",
    "下载后删除",
)
_EXPIRY_WORDS = (
    "expires in",
    "expires at",
    "link expires",
    "valid for",
    "有效期",
    "剩余时间",
    "倒计时",
)
_PASSWORD_WORDS = ("password required", "enter password", "password protected", "密码访问", "输入密码")
_SESSION_WORDS = (
    "session expired",
    "same browser",
    "original browser",
    "original session",
    "原会话",
    "同一浏览器",
)


def probe_link_policy(signals: dict, *, after_status: int = 0) -> dict:
    """识别一次性、有效期、密码、需原会话等链接条件（只记录，不绕过）。"""
    text = signals.get("text") or ""

    def hits(words: tuple[str, ...]) -> list[str]:
        return [word for word in words if word in text]

    one_time = hits(_ONE_TIME_WORDS)
    expiring = hits(_EXPIRY_WORDS)
    session = hits(_SESSION_WORDS)
    password = bool(signals.get("password")) or bool(hits(_PASSWORD_WORDS))

    evidence = (one_time + expiring + session)[:6]
    result = {
        "one_time": bool(one_time),
        "expiring": bool(expiring),
        "password_required": password,
        "session_bound": bool(session),
        "evidence": evidence,
        "after_recheck_status": int(after_status or 0),
    }
    if after_status in (404, 410):
        result["one_time"] = True
        result["evidence"].append(f"下载后再次打开返回 HTTP {after_status}")
    return result


def _export_download_plan(seq: OperationSequence, plans_dir: Path) -> Path:
    plans_dir.mkdir(parents=True, exist_ok=True)
    path = plans_dir / f"{_safe_name(seq.domain)}_download_v{seq.version or 0}.json"
    _write_json(path, seq.to_dict())
    path.with_suffix(".md").write_text(seq.to_markdown(), encoding="utf-8")
    return path


def _verify_failure_code(check: dict) -> str:
    if check.get("is_html"):
        return "INVALID_FILE"
    if any("字节数不一致" in r for r in check.get("reasons") or []):
        return "SIZE_MISMATCH"
    if any("SHA-256 不一致" in r for r in check.get("reasons") or []):
        return "HASH_MISMATCH"
    return "INVALID_FILE"


def service_from_artifact(store, artifact: dict) -> dict:
    """优先用库里的服务信息；没有就按分享页 host 造一个最小服务。"""
    service_id = str(artifact.get("service_id") or "")
    row = store.get_service(service_id) if service_id else None
    if row:
        return {
            "url": row["entry_url"],
            "domain": row["domain"],
            "country": row.get("country", ""),
            "ip": row.get("ip", ""),
            "keyword": row.get("search_keyword", ""),
        }
    share = str(artifact.get("share_url") or "")
    return {"url": share, "domain": urlsplit(share).netloc}


def _train_download(
    service: dict,
    artifact: dict | None = None,
    *,
    manager,
    store,
    planner=None,
    run_dir: str | Path,
    output_dir: str | Path | None = None,
    artifact_id: str = "",
    share_url: str = "",
    expect_sha256: str = "",
    expect_size: int = 0,
    timeout_ms: int = 60_000,
    recheck_link: bool = True,
    run_mode: str = "download",
) -> dict:
    """从真实分享链接下载并校验文件。

    - 新上下文进入分享页（上传方页面已关闭），重新观察、重新规划下载步骤；
    - 下载落到本次 run 的独立目录，绝不复用历史文件；
    - 只有字节数与 SHA-256 都与原文件一致，才写 `record_download` 并标 `verified`；
    - 一次性链接会在下载后复核，结果写入 `observations(kind=download_policy)`。
    """
    service = dict(service or {})
    art = dict(artifact or {})
    artifact_id = artifact_id or str(art.get("artifact_id") or "")
    share = share_url or str(art.get("share_url") or "")
    sha = expect_sha256 or str(art.get("sha256_original") or "")
    size = int(expect_size or art.get("size_bytes") or 0)
    entry = str(service.get("url") or share)
    domain = service.get("domain") or urlsplit(share).netloc
    run_dir = Path(run_dir)
    evidence_dir = run_dir / "evidence" / _safe_name(domain) / "download"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    plans_dir = run_dir / "plans"

    result: dict = {
        "url": entry,
        "domain": domain,
        "service_id": "",
        "run_id": "",
        "artifact_id": artifact_id,
        "status": "unknown",
        "error_code": "",
        "error": "",
        "share_url": share,
        "downloaded_path": "",
        "download_sha256": "",
        "download_size": 0,
        "verification": {},
        "link_policy": {},
        "storage_policy": "",
        "sequence": {},
        "planning": {},
        "execution": {},
        "evidence_dir": str(evidence_dir),
        "elapsed": 0.0,
    }

    if not share:
        result.update(status="failed", error_code="MISSING_ARTIFACT",
                      error="没有分享链接，无法下载（请先完成 Step5 上传）")
        return result
    if not sha:
        result.update(status="failed", error_code="MISSING_ARTIFACT",
                      error="缺少原始 SHA-256，无法判断下载是否正确")
        return result

    service_id = str(art.get("service_id") or service.get("service_id") or "")
    if service_id and not store.get_service(service_id):
        # artifact 可能来自别的库/旧记录；服务不存在就重建，不让外键直接炸
        service_id = ""
    if not service_id:
        service.setdefault("url", entry)
        service.setdefault("domain", domain)
        service_id = store.upsert_service(service)
    result["service_id"] = service_id

    run_id = store.create_run(
        service_id=service_id,
        mode=run_mode,
        seq_type="download",
        evidence_dir=str(evidence_dir),
        phase="prepare",
    )
    result["run_id"] = run_id

    expectation = FileExpectation(
        sha256=sha, size_bytes=size, filename=str(art.get("filename") or ""),
        artifact_id=artifact_id, share_url=share,
    )

    session = manager.open(share, timeout_ms=timeout_ms)
    variables: dict = {}
    execution = None
    signals: dict = {}
    saved = None
    try:
        status = int(session.last_status or 0)
        result["share_page_status"] = status
        if session.error and not status:
            store.finish_run(run_id, "failed", error_code="NETWORK_ERROR",
                             error_message=session.error, phase="navigate")
            result.update(status="page_error", error_code="NETWORK_ERROR", error=session.error)
            return result
        if status in (404, 410):
            store.finish_run(run_id, "failed", error_code="LINK_CONSUMED",
                             error_message=f"分享页返回 HTTP {status}", phase="navigate")
            store.add_observation(
                "download_policy",
                {"one_time": True, "after_status": status, "share_url": share,
                 "note": "链接已不可访问，可能是一次性链接被消耗或已过期"},
                service_id=service_id, artifact_id=artifact_id,
                evidence_path=str(evidence_dir / "download-policy.json"),
                method="http_status",
                note="再次访问分享页失败，未重复下载",
            )
            result.update(
                status="link_consumed",
                error_code="LINK_CONSUMED",
                error=f"分享页返回 HTTP {status}：链接可能已被消耗或过期，需重新上传生成新链接",
            )
            return result
        if status >= 400:
            store.finish_run(run_id, "failed", error_code="SHARE_LINK_UNREACHABLE",
                             error_message=f"分享页返回 HTTP {status}", phase="navigate")
            result.update(status="failed", error_code="SHARE_LINK_UNREACHABLE",
                          error=f"分享页返回 HTTP {status}")
            return result

        snapshot = session.observe(settle=True)
        signals = page_signals(session, snapshot)
        policy, blocker_code, evidence = classify_storage_policy(signals)
        result["storage_policy"] = policy
        link_policy = probe_link_policy(signals)
        result["link_policy"] = link_policy
        _screenshot(session, evidence_dir / "01-share-page.png")
        _write_json(evidence_dir / "download-policy.json", link_policy)

        from training.analyzer import Planner, llm_task_counts

        active = planner if planner is not None else Planner.from_config()
        with llm_task_counts() as counts:
            outcome = active.plan_download(
                site_url=entry, domain=domain, snapshot=snapshot, share_url=share,
            )
        result["planning"] = {
            "source": outcome.source,
            "model_enabled": bool(active.model_enabled),
            "llm_rounds": outcome.llm_rounds,
            "llm_error": outcome.llm_error,
            "rule_error": outcome.rule_error,
            "llm_calls": counts.calls,
            "budget_rejected": counts.budget_rejected,
            "candidates": outcome.candidates,
        }
        seq = outcome.seq
        if seq is None:
            code = "NO_DOWNLOAD_ENTRY"
            if signals.get("password") or link_policy.get("password_required"):
                code = "AUTH_REQUIRED"
            elif blocker_code:
                code = blocker_code
            store.finish_run(run_id, "blocked" if code != "NO_DOWNLOAD_ENTRY" else "skipped",
                             error_code=code, error_message=outcome.skip_reason or code,
                             phase="plan")
            result.update(
                status="blocked" if code != "NO_DOWNLOAD_ENTRY" else "no_download_entry",
                error_code=code,
                error=f"分享页没有可用的下载入口（{outcome.skip_reason or code}）",
            )
            store.add_observation(
                "download_policy",
                {"stage": "plan", "policy": policy, "link_policy": link_policy,
                 "skip_reason": outcome.skip_reason, "evidence": evidence},
                service_id=service_id, artifact_id=artifact_id,
                evidence_path=str(evidence_dir / "download-policy.json"),
                method="page_signals",
                note="下载前发现阻断或没有下载入口",
            )
            return result

        seq.note = f"下载实测 run={run_id}；从真实分享页重新规划，未使用上传首页快照"
        try:
            saved = store.save_sequence(service_id, seq)
        except PlanValidationError as exc:
            store.finish_run(run_id, "failed", error_code="INVALID_PLAN",
                             error_message=exc.message, phase="plan")
            result.update(status="invalid_plan", error_code="INVALID_PLAN", error=exc.message)
            return result
        result["sequence"] = {
            "sequence_id": saved.sequence_id,
            "version": saved.version,
            "save_action": saved.action,
            "steps": len(seq.steps),
        }
        store.bind_run_sequence(run_id, saved.sequence_id, saved.version)
        _export_download_plan(seq, plans_dir)

        download_dir = run_dir / "downloads" / _safe_name(domain)
        download_dir.mkdir(parents=True, exist_ok=True)
        variables = {
            "SHARE_URL": share,
            "DOWNLOAD_DIR": str(download_dir),
            "ORIGINAL_SHA256": sha,
            "ENTRY_URL": entry,
            "RUN_ID": run_id,
            "SERVICE_ID": service_id,
            "ARTIFACT_ID": artifact_id,
        }
        execution = execute_sequence(
            seq, variables, session,
            entry_url=share, evidence_dir=evidence_dir, run_id=run_id,
        )
        result["execution"] = execution.to_dict()
        result["final_url"] = session.page.url if not session.page.is_closed() else ""
        _screenshot(session, evidence_dir / "02-after-download.png")
    except TrainingError as exc:
        store.finish_run(run_id, "failed", error_code=getattr(exc, "code", "EXECUTION_ERROR"),
                         error_message=exc.message, phase="execute")
        result.update(status="failed", error_code=getattr(exc, "code", "EXECUTION_ERROR"),
                      error=exc.message)
        return result
    except Exception as exc:  # noqa: BLE001
        store.finish_run(run_id, "failed", error_code="UNEXPECTED_ERROR",
                         error_message=f"{type(exc).__name__}: {exc}", phase="execute")
        result.update(status="failed", error_code="UNEXPECTED_ERROR",
                      error=f"{type(exc).__name__}: {exc}")
        return result
    finally:
        session.close()

    downloaded = str(variables.get("DOWNLOADED_FILE") or "")
    result["downloaded_path"] = downloaded
    check = verify_file(expectation, downloaded) if downloaded else {
        "ok": False, "reasons": ["下载动作没有产生落盘文件"], "is_html": False, "sha256": "",
        "size_bytes": 0, "path": "", "exists": False,
    }
    result["verification"] = check
    result["download_sha256"] = check.get("sha256", "")
    result["download_size"] = check.get("size_bytes", 0)
    _write_json(evidence_dir / "file-verification.json", check)

    if not check["ok"]:
        code = _verify_failure_code(check)
        if execution is not None and not execution.ok:
            code = execution.error_code or code
        message = "；".join(check.get("reasons") or []) or (
            execution.error if execution is not None else "下载失败"
        )
        store.finish_run(run_id, "failed", error_code=code,
                         error_message=message, phase="verify")
        result.update(status="failed", error_code=code, error=message)
        return result

    # ---- 校验通过：记录下载结果并把两端次序表标为 verified ----
    if artifact_id:
        store.record_download(artifact_id, downloaded, check["sha256"])
    if saved is not None:
        store.mark_sequence_verified(saved.sequence_id, run_id=run_id)
    upload_sequence_id = ""
    if art.get("run_id"):
        upload_run = store.get_run(str(art["run_id"]))
        if upload_run and upload_run.get("sequence_id"):
            upload_sequence_id = str(upload_run["sequence_id"])
            store.mark_sequence_verified(upload_sequence_id, run_id=run_id)
    result["upload_sequence_id"] = upload_sequence_id

    # ---- 下载后复核链接条件（一次性 / 过期 / 需原会话）----
    if recheck_link:
        after_status = 0
        after_signals = signals
        probe = manager.open(share, timeout_ms=min(timeout_ms, 15_000))
        try:
            after_status = int(probe.last_status or 0)
            after_signals = page_signals(probe, probe.observe(settle=False))
            _screenshot(probe, evidence_dir / "03-recheck.png")
        finally:
            probe.close()
        link_policy = probe_link_policy(after_signals, after_status=after_status)
        result["link_policy"] = link_policy
        _write_json(evidence_dir / "download-policy.json", link_policy)

    store.add_observation(
        "download_policy",
        {
            "policy": result.get("storage_policy"),
            "link_policy": result.get("link_policy"),
            "share_url": share,
            "downloaded_path": downloaded,
            "download_sha256": check["sha256"],
            "download_size": check["size_bytes"],
        },
        service_id=service_id,
        artifact_id=artifact_id,
        evidence_path=str(evidence_dir / "download-policy.json"),
        method="hash_compare",
        note="下载完成并哈希一致；记录链接条件（一次性/有效期/密码/原会话）",
    )

    store.finish_run(run_id, "succeeded", phase="verify")
    result["status"] = "succeeded"
    _write_json(evidence_dir / "download-result.json", _result_for_evidence(result))
    return result


def train_download(
    service: dict,
    artifact: dict | None = None,
    **kwargs,
) -> dict:
    """``train_download`` 的公开入口：统一补上耗时，异常路径也带 elapsed。"""
    started = time.time()
    result = _train_download(service, artifact, **kwargs)
    result["elapsed"] = round(time.time() - started, 2)
    return result
