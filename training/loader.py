"""输入清单加载：把筛查成果 xlsx 转成结构化的服务列表。

Step1 约定：
- 默认读取 ``网址筛查_可用清单结果.xlsx``，按真实表头识别 ``域名 / URL / IP / 国家``；
  工作表可指定，未指定时用首张含 URL 列的工作表，不硬编码旧的 ``URL列表``。
- 跳过空行、说明行和无效 URL，并保留来源文件、工作表、原始行号（Excel 行号从 1 开始）。
- URL 只做规范化（补协议、小写主机、去默认端口、去片段），保留路径与查询参数；
  去重键是完整规范化 URL，不按域名合并，因此同域名的不同服务入口都会保留。
- 本模块不导入 playwright，也不联网：仅加载名单不会启动浏览器、不会上传文件。
"""

from __future__ import annotations

import ipaddress
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from training.errors import DependencyError, InputError

# 表头别名，按「精确匹配 → 前缀匹配」查找；顺序决定同义列冲突时的优先级
_HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "url": ("url", "网址", "链接", "link", "地址"),
    "domain": ("域名", "domain", "host", "主机"),
    "ip": ("ip", "ip地址", "ipaddress"),
    "country": ("国家", "country", "国家地区", "地区"),
    "serial": ("序号", "编号", "no", "id"),
    "keyword": ("搜索关键词", "关键词", "keyword"),
    "merge_source": ("合并来源", "来源", "source"),
}

#: 在这些行数内寻找表头
_HEADER_SCAN_ROWS = 5

_DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$"
)
_IPV4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")


@dataclass
class SkippedRow:
    """一条被跳过的数据行及原因。"""

    row: int
    raw: str
    reason: str


@dataclass
class DuplicateRow:
    """与前面某行规范化后重复的数据行。"""

    row: int
    raw: str
    duplicate_of_row: int


@dataclass
class LoadResult:
    """一次加载的完整结果，供入口打印摘要或导出。"""

    source_file: str
    sheet: str
    header_row: int
    total_rows: int
    services: list[dict] = field(default_factory=list)
    skipped: list[SkippedRow] = field(default_factory=list)
    duplicates: list[DuplicateRow] = field(default_factory=list)

    @property
    def counts(self) -> dict:
        return {
            "total_rows": self.total_rows,
            "loaded": len(self.services),
            "skipped": len(self.skipped),
            "duplicates": len(self.duplicates),
        }

    def skipped_by_reason(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for item in self.skipped:
            out[item.reason] = out.get(item.reason, 0) + 1
        return out


def _norm_header(value: object) -> str:
    """表头规范化：全角转半角、去空白、转小写。"""
    if value is None:
        return ""
    text = unicodedata.normalize("NFKC", str(value)).strip().lower()
    return re.sub(r"\s+", "", text)


def _resolve_columns(header: list[object]) -> dict[str, int]:
    """把表头行映射成 {字段: 列下标}。只认精确匹配，避免误把说明列当 URL。"""
    normalized = [_norm_header(x) for x in header]
    mapping: dict[str, int] = {}
    for field_name, aliases in _HEADER_ALIASES.items():
        for alias in aliases:
            if alias in normalized:
                mapping.setdefault(field_name, normalized.index(alias))
                break
    return mapping


def _cell(row: tuple, idx: int | None) -> object:
    if idx is None or idx >= len(row):
        return None
    return row[idx]


def _text(row: tuple, idx: int | None) -> str:
    value = _cell(row, idx)
    if value is None:
        return ""
    return str(value).strip()


def _valid_host(host: str) -> bool:
    """主机名合法：域名带点且顶级域为字母，或者是 IPv4。"""
    if _IPV4_RE.match(host):
        try:
            ipaddress.IPv4Address(host)
        except ValueError:
            return False
        return True
    return bool(_DOMAIN_RE.match(host))


def normalize_url(raw: object) -> tuple[str | None, str]:
    """规范化单条 URL。

    返回 ``(normalized, reason)``：成功时 reason 为空串；失败时 normalized 为 None，
    reason 是机器可读的跳过原因。

    保留：路径、查询参数、用户名密码（如有）。
    丢弃：片段（#...，不参与服务端请求）；根路径的单个 ``/`` 统一为空。
    """
    if raw is None:
        return None, "EMPTY_URL"
    if not isinstance(raw, str):
        return None, "NOT_TEXT"

    text = unicodedata.normalize("NFKC", str(raw)).strip().strip("\"'").strip()
    if not text:
        return None, "EMPTY_URL"
    # 说明行通常带空格或中文标点，先拦掉，避免被当成域名
    if re.search(r"\s", text):
        return None, "WHITESPACE_IN_URL"

    candidate = text if _SCHEME_RE.match(text) else "https://" + text.lstrip("/")
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return None, "UNPARSABLE_URL"

    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return None, f"UNSUPPORTED_SCHEME:{scheme or 'none'}"

    host = (parts.hostname or "").strip().rstrip(".")
    if not host:
        return None, "NO_HOST"
    if not host.isascii():
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            return None, "INVALID_HOST"
    host = host.lower()
    if not _valid_host(host):
        return None, "INVALID_HOST"

    try:
        port = parts.port
    except ValueError:
        return None, "INVALID_PORT"

    userinfo = ""
    if parts.username:
        userinfo = parts.username
        if parts.password:
            userinfo += ":" + parts.password
        userinfo += "@"

    netloc = host
    if ":" in host:  # IPv6 字面量需要方括号
        netloc = f"[{host}]"
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc += f":{port}"

    path = parts.path
    if path == "/":
        path = ""
    # 片段丢弃；查询参数原样保留
    return urlunsplit((scheme, userinfo + netloc, path, parts.query, "")), ""


def _match_target(service: dict, target: str) -> tuple[bool, bool]:
    """判断某个服务是否匹配 --url 目标。

    返回 (is_exact_match, is_prefix_match)。精确匹配包括规范化 URL、
    原始 URL、域名三者相等。
    """
    needle = target.strip().rstrip("/").lower()
    if not needle:
        return True, False

    # 目标的几种等价写法（原样 + 规范化后），用来和站点自身的写法比对
    target_forms = {needle}
    normalized_target, _ = normalize_url(needle)
    if normalized_target:
        target_forms.add(normalized_target.rstrip("/").lower())

    service_forms = {
        service["url"].rstrip("/").lower(),
        service["original_url"].rstrip("/").lower(),
        service["domain"].lower(),
        service["host"].lower(),
    }
    if service_forms & target_forms:
        return True, False

    prefix_pool = {service["url"].lower(), service["domain"].lower(), service["host"].lower()}
    return False, any(
        item.startswith(form) for item in prefix_pool if item for form in target_forms
    )


def _open_workbook(path: Path):
    try:
        import openpyxl
    except ImportError as exc:  # pragma: no cover - 环境问题
        raise DependencyError(
            "缺少依赖 openpyxl，无法读取输入清单",
            "执行: python -m pip install -r training/requirements.txt",
        ) from exc

    try:
        return openpyxl.load_workbook(path, read_only=True, data_only=True)
    except Exception as exc:
        raise InputError(
            f"无法读取输入文件: {path} ({type(exc).__name__}: {exc})",
            "确认文件未被占用、未加密，且为 .xlsx/.xlsm 格式（旧版 .xls 不支持）",
        ) from exc


def _pick_sheet(workbook, sheet: str | None) -> str:
    """确定使用哪张工作表：指定优先，否则首张含 URL 列的表。"""
    if sheet:
        if sheet not in workbook.sheetnames:
            raise InputError(
                f"工作表不存在: {sheet}",
                "可用工作表: " + ", ".join(workbook.sheetnames),
            )
        return sheet

    for name in workbook.sheetnames:
        worksheet = workbook[name]
        for row in worksheet.iter_rows(max_row=_HEADER_SCAN_ROWS, values_only=True):
            if "url" in _resolve_columns(list(row)):
                return name
    raise InputError(
        "没有找到包含 URL 列的工作表",
        f"已检查工作表: {', '.join(workbook.sheetnames)}；"
        "可用 --sheet 指定，或用 --input 换成正确文件",
    )


def load_services(
    path: str | Path | None = None,
    sheet: str | None = None,
    limit: int | None = None,
    only_url: str | None = None,
) -> LoadResult:
    """加载输入清单。

    :param path: xlsx 路径；相对路径按当前工作目录解析
    :param sheet: 工作表名；None 表示自动选择
    :param limit: 处理上限（去重、筛选之后截取）
    :param only_url: 只保留匹配该值的站点（URL 或域名）
    """
    if path is None:
        from training.config import CONFIG

        path = CONFIG["input_xlsx"]

    source = Path(path).expanduser()
    if not source.is_absolute():
        source = (Path.cwd() / source).resolve()
    if not source.exists():
        raise InputError(
            f"输入文件不存在: {source}",
            "用 --input 指定清单路径；默认值是项目根目录的 网址筛查_可用清单结果.xlsx",
        )
    if source.suffix.lower() not in (".xlsx", ".xlsm"):
        raise InputError(
            f"不支持的输入格式: {source.suffix or '(无扩展名)'}",
            "openpyxl 只能读 .xlsx/.xlsm，请先另存为 .xlsx",
        )

    workbook = _open_workbook(source)
    try:
        sheet_name = _pick_sheet(workbook, sheet)
        worksheet = workbook[sheet_name]

        columns: dict[str, int] = {}
        header_row = 0
        data_rows: list[tuple] = []

        for row_number, row in enumerate(worksheet.iter_rows(values_only=True), start=1):
            if not header_row:
                resolved = _resolve_columns(list(row))
                if "url" in resolved:
                    columns = resolved
                    header_row = row_number
                elif row_number >= _HEADER_SCAN_ROWS:
                    break
                continue
            data_rows.append((row_number, row))

        if not header_row:
            raise InputError(
                f"工作表 '{sheet_name}' 的前 {_HEADER_SCAN_ROWS} 行未找到 URL 列",
                "需要的表头至少包含 URL（或 网址/链接/地址），可选 域名/IP/国家",
            )
    finally:
        workbook.close()

    services: list[dict] = []
    skipped: list[SkippedRow] = []
    duplicates: list[DuplicateRow] = []
    seen: dict[str, int] = {}

    for row_number, row in data_rows:
        raw_url = _text(row, columns.get("url"))
        # 整行全空：空行，记录行号但不当作错误
        if not any(_text(row, i) for i in range(len(row))):
            skipped.append(SkippedRow(row_number, "", "EMPTY_ROW"))
            continue

        normalized, reason = normalize_url(raw_url)
        if not normalized:
            skipped.append(SkippedRow(row_number, raw_url, reason))
            continue

        if normalized in seen:
            duplicates.append(DuplicateRow(row_number, raw_url, seen[normalized]))
            continue

        host = urlsplit(normalized).hostname or ""
        services.append(
            {
                # 规范化后的入口地址，后续训练与数据库都以它为准
                "url": normalized,
                # 原始写法保留，便于回溯清单
                "original_url": raw_url,
                "domain": _text(row, columns.get("domain")) or host,
                "host": host,
                "ip": _text(row, columns.get("ip")),
                "country": _text(row, columns.get("country")),
                "serial": _text(row, columns.get("serial")),
                "keyword": _text(row, columns.get("keyword")),
                "merge_source": _text(row, columns.get("merge_source")),
                # 来源追溯：文件、工作表、Excel 行号
                "source_file": str(source),
                "source_sheet": sheet_name,
                "source_row": row_number,
            }
        )
        seen[normalized] = row_number

    result = LoadResult(
        source_file=str(source),
        sheet=sheet_name,
        header_row=header_row,
        total_rows=len(data_rows),
        services=services,
        skipped=skipped,
        duplicates=duplicates,
    )

    if only_url:
        result = _filter_single(result, only_url)

    if limit is not None:
        if limit < 1:
            raise InputError("--limit 必须是正整数", "例如 --limit 5")
        result.services = result.services[:limit]

    return result


def _filter_single(result: LoadResult, target: str) -> LoadResult:
    """按 URL/域名筛选，要求唯一命中。"""
    exact = [s for s in result.services if _match_target(s, target)[0]]
    matches = exact or [s for s in result.services if _match_target(s, target)[1]]

    if not matches:
        sample = ", ".join(s["url"] for s in result.services[:5]) or "(清单为空)"
        raise InputError(
            f"清单中没有匹配 '{target}' 的站点",
            f"可先运行 --mode list 查看清单；前几条示例: {sample}",
        )
    if len(matches) > 1:
        listing = "\n  ".join(
            f"行 {s['source_row']}: {s['url']}" for s in matches[:5]
        )
        raise InputError(
            f"'{target}' 匹配到 {len(matches)} 个站点，无法确定单个目标",
            f"请给出更完整的 URL：\n  {listing}",
        )
    result.services = matches
    return result
