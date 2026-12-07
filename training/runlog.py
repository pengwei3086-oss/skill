"""结构化运行日志与脱敏（Step8 第二阶段）。

统一行格式（全角冒号分隔，便于 grep 和肉眼扫）::

    时间：模块：run_id：service_id：阶段：状态：关键信息
    2026-12-04 18:20:01：batch：batch_20261204-1820_a1b2：srv_eb70f7cd5048：download：succeeded：哈希一致

两条硬规则：

1. **先脱敏再落盘**。API key、Bearer、Cookie、访问 token、密码、分享链接的
   路径/查询串都在写入前替换；完整链接只留在 ``runs``/``artifacts``/证据目录里。
2. **日志失败不影响主流程**。磁盘满、文件被占用时只打印一次告警，不抛异常。

命令行 ``--log-dir`` 未给时，日志写在 ``<output_dir>/logs/`` 下；批量运行时
写到该批次的 ``run_dir/batch.log``，保证摘要、检查点、日志同目录可追溯。
"""

from __future__ import annotations

import json
import re
import threading
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

# --------------------------------------------------------------------------- #
# 脱敏
# --------------------------------------------------------------------------- #
#: 明显的密钥/凭据形态；顺序有意义（先整段 Authorization，再通用 key=value）
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"sk-[A-Za-z0-9_\-]{8,}"), "sk-***"),
    # Authorization/Proxy-Authorization 整段：Basic/Digest/NTLM 后面的凭据一起抹掉，
    # 否则只换掉方案名、把 base64 留在日志里（实测泄漏）。
    (
        re.compile(
            r"(?i)\b(authorization|proxy-authorization)"
            r"(\s*[\"']?\s*[=:：]\s*)"
            r"(?:(?:basic|bearer|digest|ntlm|negotiate)\s+)?"
            r"[A-Za-z0-9._~+/=\-]{4,}"
        ),
        r"\1\2***",
    ),
    (re.compile(r"(?i)\b(bearer|basic|digest|ntlm|negotiate)\s+[A-Za-z0-9._~+/=\-]{6,}"),
     r"\1 ***"),
    # 通用 key: value。允许 JSON 引号（"api_key": "..."）与全角冒号（token：xxx）。
    (
        re.compile(
            r"(?i)\b(api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|token|"
            r"cookie|set-cookie|password|passwd|secret)"
            r"(\s*[\"']?\s*[=:：]\s*)"
            r"[\"'“”]?([^\s&;,\"'“”<>）)]{3,})[\"'“”]?"
        ),
        r"\1\2***",
    ),
    (re.compile(r"(?i)(llm_api_key|openai_api_key)\s*[=:：]\s*\S+"), r"\1=***"),
)

#: URL 里的账号信息 ``user:pass@host``（无 scheme 时也要处理；密码段抹掉）
_USERINFO = re.compile(
    r"(?i)\b([a-z0-9._%+\-]{1,64}):([^\s@/]{3,})@"
    r"(?=[a-z0-9.\-]+\.[a-z0-9\-]+|\d{1,3}(?:\.\d{1,3}){3})"
)

#: 自由文本里的完整 URL；分享链接的路径/token 不应进日志。
#: 大小写不敏感：``HTTPS://user:pass@host/...`` 同样是凭据泄漏。
_URL_IN_TEXT = re.compile(r"(?i)\bhttps?://[^\s\"'<>）)]+")

#: 无协议头的链接（``www.hostize.com/s/token``）；只有带路径/查询串时才处理，
#: 裸域名与文件名（``run.txt``）不动。
_BARE_URL = re.compile(
    r"(?i)(?<![\w@./-])"
    r"((?:www\.)?(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63})"
    r"(/[^\s\"'<>）)]*)?"
)

#: 分享链接常见路径前缀；只用于说明，不参与判断
_SHARE_HINTS = ("/s/", "/d/", "/f/", "/file/", "/download/", "/share/")


def mask_text(text: str) -> str:
    """把一段自由文本里的凭据和链接敏感部分替换掉；普通文字原样返回。"""
    if not text:
        return ""
    out = str(text)
    for pattern, replacement in _SECRET_PATTERNS:
        out = pattern.sub(replacement, out)
    out = _USERINFO.sub(r"\1:***@", out)
    # 链接只留 scheme + host：分享 token 常常就在路径里
    out = _URL_IN_TEXT.sub(lambda m: mask_url(m.group(0)), out)
    out = _BARE_URL.sub(_mask_bare_url, out)
    return out


def _mask_bare_url(match: re.Match[str]) -> str:
    """无协议头链接：有路径/参数就只留主机，裸域名原样返回。"""
    host = match.group(1)
    tail = match.group(2) or ""
    if not tail or tail == "/":
        return match.group(0)
    return f"{host}…（路径/参数已脱敏）"


def mask_url(url: str) -> str:
    """保留 scheme + host，抹掉路径、查询串**和 URL 里的凭据**（F02）。

    ``https://user:password@host/path`` 的 netloc 含 userinfo；直接回填 netloc
    会把代理账号/密码写进日志。这里用 hostname + 经验证的 port 重建主机部分。
    """
    if not url:
        return ""
    text = str(url).strip()
    if "://" not in text:
        # 相对路径/裸 token：不猜结构，整体抹掉
        return "***"
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        return "***"
    host = parts.hostname or ""
    if not parts.scheme or not host:
        return "***"
    default_port = (parts.scheme.lower() == "http" and port == 80) or (
        parts.scheme.lower() == "https" and port == 443
    )
    netloc = host if (port is None or default_port) else f"{host}:{port}"
    tail = "…（路径/参数已脱敏）" if (parts.path.strip("/") or parts.query) else ""
    return f"{parts.scheme}://{netloc}{tail}"


def is_share_url(url: str) -> bool:
    """粗判是否为分享链接（只用于日志措辞，不作为业务判定）。"""
    lowered = str(url or "").lower()
    return any(hint in lowered for hint in _SHARE_HINTS)


# --------------------------------------------------------------------------- #
# 日志器
# --------------------------------------------------------------------------- #
class RunLog:
    """一个日志文件 + 可选 JSONL 副本；线程安全，失败降级为 stderr。"""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        echo: bool = True,
        jsonl: bool = False,
        module_default: str = "",
    ) -> None:
        self.path = Path(path) if path else None
        self.echo = echo
        self.module_default = module_default
        self._lock = threading.Lock()
        self._warned = False
        self._jsonl_path = (
            self.path.with_suffix(".jsonl") if (jsonl and self.path) else None
        )
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        if self._jsonl_path:
            self._jsonl_path.parent.mkdir(parents=True, exist_ok=True)

    # -- 内部 ------------------------------------------------------------- #
    def _append(self, path: Path | None, line: str) -> None:
        if not path:
            return
        try:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError as exc:  # 磁盘/权限问题不能让训练中断
            if not self._warned:
                self._warned = True
                print(f"[日志告警] 无法写入 {path}: {exc}", flush=True)

    # -- 对外 ------------------------------------------------------------- #
    def emit(
        self,
        module: str,
        status: str,
        message: str = "",
        *,
        run_id: str = "",
        service_id: str = "",
        stage: str = "",
    ) -> str:
        """写一行日志，返回写入的文本（便于测试断言）。"""
        module = module or self.module_default or "-"
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        safe = mask_text(message or "")
        line = "：".join(
            [
                stamp,
                module,
                run_id or "-",
                service_id or "-",
                stage or "-",
                status or "-",
                safe,
            ]
        )
        with self._lock:
            self._append(self.path, line)
            if self._jsonl_path:
                record = {
                    "ts": datetime.now().isoformat(timespec="seconds"),
                    "module": module,
                    "run_id": run_id,
                    "service_id": service_id,
                    "stage": stage,
                    "status": status,
                    "message": safe,
                }
                self._append(
                    self._jsonl_path, json.dumps(record, ensure_ascii=False)
                )
            if self.echo:
                print(line, flush=True)
        return line


class _NullLog(RunLog):
    """未配置日志时的空实现：保持调用点干净，不产生文件。"""

    def __init__(self) -> None:
        super().__init__(None, echo=False)

    def emit(self, *args, **kwargs) -> str:  # noqa: D401 - 有意覆盖
        return ""


_ACTIVE: RunLog = _NullLog()
_ACTIVE_LOCK = threading.Lock()


def configure(
    path: str | Path | None,
    *,
    echo: bool = True,
    jsonl: bool = False,
    module_default: str = "",
) -> RunLog:
    """设置全局日志目标（同一个进程内后配置覆盖先配置）。"""
    global _ACTIVE
    with _ACTIVE_LOCK:
        _ACTIVE = RunLog(path, echo=echo, jsonl=jsonl, module_default=module_default)
        return _ACTIVE


def active() -> RunLog:
    return _ACTIVE


def emit(
    module: str,
    status: str,
    message: str = "",
    *,
    run_id: str = "",
    service_id: str = "",
    stage: str = "",
) -> str:
    """模块级快捷方式；未配置时静默丢弃。"""
    return _ACTIVE.emit(
        module,
        status,
        message,
        run_id=run_id,
        service_id=service_id,
        stage=stage,
    )


def close() -> None:
    global _ACTIVE
    with _ACTIVE_LOCK:
        _ACTIVE = _NullLog()
