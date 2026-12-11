"""Q02：序列包冻结、版本绑定与独立回放校验的**最小**实现。

复用现有 ``training.models`` 契约与 ``training.replay`` 执行器，不新建上传/下载引擎：

- 冻结摘要只覆盖“可执行内容”（次序表 ID/版本/步骤/变量/站点），
  不覆盖 ``created_at`` / ``verified_at`` / ``last_passed_at`` / ``status`` / ``note``，
  因此刷新时间或把 ``generated`` 改成 ``verified`` 不会把步骤误判为改动；
- 任何步骤、变量、sequence_id 或 version 变化都会使摘要变化，冻结后的包拒绝执行；
- 必需变量在启动前检查，缺变量抛 ``MISSING_VARIABLE``；
- V2 记录必须同时满足：B 文件哈希匹配、分享链接不是历史链接、下载哈希匹配、
  未被人工修正/改表/重新规划、下载目录独立。任何一条不满足都不能晋升 V2。

本模块只做契约与记录，不直接驱动浏览器；实际回放由 ``training.replay`` 完成。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from training.models import OperationSequence, SUPPORTED_SCHEMA_VERSIONS

PACKAGE_SCHEMA = "sequence_package/1"

#: 上传启动前必须具备的运行变量；SHARE_URL 是上传执行结果，不是启动输入。
UPLOAD_VARIABLES = ("ENTRY_URL", "TEST_FILE")
#: 下载启动前必须具备的变量（SHARE_URL 必须来自本次上传）。
DOWNLOAD_VARIABLES = ("SHARE_URL", "DOWNLOAD_DIR", "DOWNLOADED_FILE", "ORIGINAL_SHA256")

#: 冻结摘要覆盖的字段。运行元数据（时间、状态、备注）明确排除。
DIGEST_SEQUENCE_FIELDS = (
    "schema_version",
    "sequence_id",
    "service_id",
    "site_url",
    "domain",
    "seq_type",
    "version",
    "variables",
    "steps",
)


class PackageError(Exception):
    """序列包契约错误；``code`` 与数据契约的错误码口径一致。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# --------------------------------------------------------------------------- #
# 摘要
# --------------------------------------------------------------------------- #
def canonical_executable(seq: OperationSequence) -> dict:
    """返回摘要覆盖的规范化内容（只含执行语义字段）。"""
    data = seq.to_dict()
    missing = [name for name in DIGEST_SEQUENCE_FIELDS if name not in data]
    if missing:  # pragma: no cover - to_dict 固定字段，防御式检查
        raise PackageError("PACKAGE_INVALID", f"次序表缺少摘要字段: {missing}")
    return {name: data[name] for name in DIGEST_SEQUENCE_FIELDS}


def _canonical_bytes(payload: dict) -> bytes:
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def share_url_fingerprint(url: str) -> str:
    """链接指纹：包清单不保存完整历史 token，只保存可比较的哈希。"""
    normalized = str(url or "").strip().rstrip("/")
    return "sha256:" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def sequence_digest(seq: OperationSequence) -> str:
    """单张表的稳定摘要（``sha256:<hex>``）。"""
    return "sha256:" + hashlib.sha256(_canonical_bytes(canonical_executable(seq))).hexdigest()


def combined_digest(upload: OperationSequence, download: OperationSequence) -> str:
    """整对表的稳定摘要；上传/下载任一变化都会改变它。"""
    payload = {
        "upload": canonical_executable(upload),
        "download": canonical_executable(download),
    }
    return "sha256:" + hashlib.sha256(_canonical_bytes(payload)).hexdigest()


# --------------------------------------------------------------------------- #
# 读取与冻结
# --------------------------------------------------------------------------- #
def load_sequence_file(path: str | Path, seq_type: str) -> OperationSequence:
    """读取并校验一张次序表；非法结构在启动前拒绝。"""
    file_path = Path(path)
    if not file_path.is_file():
        raise PackageError("PACKAGE_INVALID", f"次序表文件不存在: {file_path}")
    try:
        seq = OperationSequence.from_json(file_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise PackageError(
            "PACKAGE_INVALID", f"{file_path.name} 无法解析: {type(exc).__name__}: {exc}"
        ) from None
    if seq.seq_type != seq_type:
        raise PackageError(
            "PACKAGE_INVALID",
            f"{file_path.name} 的 seq_type={seq.seq_type!r}，期望 {seq_type!r}",
        )
    problems = seq.problems()
    if problems:
        raise PackageError(
            "PACKAGE_INVALID", f"{file_path.name} 未通过契约校验: {' / '.join(problems[:5])}"
        )
    return seq


def write_sequence_files(
    package_dir: str | Path,
    upload: OperationSequence,
    download: OperationSequence,
) -> tuple[Path, Path]:
    """把两张表写入包目录（上传/下载各一份 JSON）。"""
    root = Path(package_dir)
    root.mkdir(parents=True, exist_ok=True)
    up_path = root / "upload.json"
    down_path = root / "download.json"
    up_path.write_text(upload.to_json(), encoding="utf-8")
    down_path.write_text(download.to_json(), encoding="utf-8")
    return up_path, down_path


def freeze_package(
    package_dir: str | Path,
    *,
    seq_no: int,
    entry_url: str,
    contents: dict[str, dict],
    old_share_urls: Iterable[str] = (),
    force: bool = False,
) -> dict:
    """冻结包：校验双表、计算摘要并写 ``manifest.json``。

    ``contents`` 必须同时给出 A/B 两个文件描述（name / size_bytes / sha256），
    且 A、B 哈希不同；否则拒绝冻结。
    """
    root = Path(package_dir)
    manifest_path = root / "manifest.json"
    if manifest_path.exists() and not force:
        raise PackageError(
            "PACKAGE_ALREADY_FROZEN",
            f"{manifest_path} 已存在；改表必须显式新建版本，不能覆盖已冻结包",
        )
    upload = load_sequence_file(root / "upload.json", "upload")
    download = load_sequence_file(root / "download.json", "download")
    if upload.service_id != download.service_id:
        raise PackageError(
            "PACKAGE_INVALID",
            f"上传/下载 service_id 不一致: {upload.service_id} != {download.service_id}",
        )
    if upload.domain != download.domain:
        raise PackageError(
            "PACKAGE_INVALID",
            f"上传/下载 domain 不一致: {upload.domain} != {download.domain}",
        )

    a = contents.get("A") or {}
    b = contents.get("B") or {}
    for label, item in (("A", a), ("B", b)):
        if not item.get("sha256") or not item.get("size_bytes"):
            raise PackageError("PACKAGE_INVALID", f"contents.{label} 缺少 sha256/size_bytes")
    if str(a["sha256"]).lower() == str(b["sha256"]).lower():
        raise PackageError("SAME_AS_A", "B 与 A 内容哈希相同，不能证明是不同内容的独立回放")

    frozen_at = datetime.now().isoformat(timespec="seconds")
    manifest = {
        "schema": PACKAGE_SCHEMA,
        "seq": int(seq_no),
        "service_id": upload.service_id,
        "domain": upload.domain,
        "entry_url": entry_url or upload.site_url,
        "package_version": "v1",
        "frozen_at": frozen_at,
        "freeze": {
            "combined_digest": combined_digest(upload, download),
            "upload": {
                "file": "upload.json",
                "sequence_id": upload.sequence_id,
                "version": upload.version,
                "digest": sequence_digest(upload),
            },
            "download": {
                "file": "download.json",
                "sequence_id": download.sequence_id,
                "version": download.version,
                "digest": sequence_digest(download),
            },
        },
        "contents": {"A": a, "B": b},
        "old_share_url_hashes": sorted({share_url_fingerprint(u) for u in old_share_urls if u}),
        "level": "V0",
        "validations": [],
        "assisted": False,
    }
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return manifest


def load_manifest(package_dir: str | Path) -> dict:
    path = Path(package_dir) / "manifest.json"
    if not path.is_file():
        raise PackageError("PACKAGE_NOT_FROZEN", f"缺少冻结清单: {path}")
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise PackageError("PACKAGE_INVALID", f"清单无法解析: {exc}") from None
    if manifest.get("schema") != PACKAGE_SCHEMA:
        raise PackageError(
            "PACKAGE_INVALID",
            f"清单 schema={manifest.get('schema')!r}，期望 {PACKAGE_SCHEMA!r}",
        )
    return manifest


def verify_frozen(package_dir: str | Path) -> dict:
    """校验包没有被改表；返回重算后的摘要信息。

    - 步骤/变量变化 → ``PACKAGE_TAMPERED``；
    - sequence_id/version 变化 → ``PACKAGE_VERSION_CHANGED``。
    """
    root = Path(package_dir)
    manifest = load_manifest(root)
    upload = load_sequence_file(root / "upload.json", "upload")
    download = load_sequence_file(root / "download.json", "download")

    freeze = manifest.get("freeze") or {}
    expected_up = freeze.get("upload") or {}
    expected_down = freeze.get("download") or {}
    for label, seq, expected in (
        ("upload", upload, expected_up),
        ("download", download, expected_down),
    ):
        recorded_id = str(expected.get("sequence_id") or "")
        recorded_version = int(expected.get("version") or 0)
        if (recorded_id and seq.sequence_id != recorded_id) or seq.version != recorded_version:
            raise PackageError(
                "PACKAGE_VERSION_CHANGED",
                f"{label} 版本已变化: 清单 {recorded_id or '?'} v{recorded_version}，"
                f"文件 {seq.sequence_id or '?'} v{seq.version}",
            )
        actual = sequence_digest(seq)
        if actual != expected.get("digest"):
            raise PackageError(
                "PACKAGE_TAMPERED",
                f"{label} 可执行内容与冻结摘要不一致（{actual[:19]}… != "
                f"{str(expected.get('digest'))[:19]}…）",
            )

    actual_combined = combined_digest(upload, download)
    if actual_combined != freeze.get("combined_digest"):
        raise PackageError(
            "PACKAGE_TAMPERED",
            f"整对摘要与冻结值不一致（{actual_combined[:19]}… != "
            f"{str(freeze.get('combined_digest'))[:19]}…）",
        )
    return {
        "ok": True,
        "combined_digest": actual_combined,
        "upload": {
            "sequence_id": upload.sequence_id,
            "version": upload.version,
            "digest": sequence_digest(upload),
        },
        "download": {
            "sequence_id": download.sequence_id,
            "version": download.version,
            "digest": sequence_digest(download),
        },
    }


# --------------------------------------------------------------------------- #
# 启动前检查
# --------------------------------------------------------------------------- #
def require_variables(seq_type: str, values: dict[str, Any]) -> list[str]:
    """返回缺失的必需变量；缺失即拒绝启动。"""
    required = UPLOAD_VARIABLES if seq_type == "upload" else DOWNLOAD_VARIABLES
    missing = [name for name in required if not str(values.get(name) or "").strip()]
    if missing:
        raise PackageError("MISSING_VARIABLE", f"{seq_type} 缺少必需变量: {', '.join(missing)}")
    return missing


def check_test_file(manifest: dict, sha256: str, size_bytes: int, *, mode: str) -> dict:
    """A/V1 与 B/V2 的文件内容检查。"""
    contents = manifest.get("contents") or {}
    a = contents.get("A") or {}
    b = contents.get("B") or {}
    sha = str(sha256 or "").lower()
    if mode == "B":
        if sha == str(a.get("sha256", "")).lower():
            raise PackageError("SAME_AS_A", "V2 使用了 A 的内容，不能证明是新文件")
        if sha != str(b.get("sha256", "")).lower():
            raise PackageError(
                "FILE_MISMATCH", f"V2 文件哈希不在清单内: {sha[:16]}… != B {str(b.get('sha256'))[:16]}…"
            )
        if int(size_bytes) != int(b.get("size_bytes") or 0):
            raise PackageError("FILE_MISMATCH", "V2 文件字节数与清单 B 不一致")
    elif mode == "A":
        if sha != str(a.get("sha256", "")).lower():
            raise PackageError(
                "FILE_MISMATCH", f"V1 文件哈希与清单 A 不一致: {sha[:16]}…"
            )
        if int(size_bytes) != int(a.get("size_bytes") or 0):
            raise PackageError("FILE_MISMATCH", "V1 文件字节数与清单 A 不一致")
    else:  # pragma: no cover - 调用方只传 A/B
        raise PackageError("PACKAGE_INVALID", f"未知 mode: {mode}")
    return {"mode": mode, "sha256": sha, "size_bytes": int(size_bytes)}


def check_new_share_url(manifest: dict, share_url: str, *, mode: str) -> str:
    """V2 的分享链接必须来自本次上传，不能复用历史链接。"""
    share = str(share_url or "").strip()
    if not share:
        raise PackageError("LINK_NOT_FOUND", "没有本次上传得到的分享链接")
    old = {str(h) for h in manifest.get("old_share_url_hashes") or [] if h}
    old.update(share_url_fingerprint(u) for u in manifest.get("old_share_urls") or [] if u)
    for item in manifest.get("validations") or []:
        if item.get("share_url"):
            old.add(share_url_fingerprint(item["share_url"]))
    if share_url_fingerprint(share) in old:
        raise PackageError("REPLAY_REUSED_LINK", "分享链接与历史链接相同，不能证明是新传输")
    return share


def check_download_dir_independent(
    path: str | Path, *, previous_dirs: Iterable[str] = ()
) -> Path:
    """下载目录必须是绝对路径，且不能与历史运行目录相同（下载后仍可调用）。"""
    directory = Path(path)
    if not directory.is_absolute():
        raise PackageError("DOWNLOAD_DIR_INVALID", f"下载目录必须是绝对路径: {path}")
    prev = {str(Path(p)).lower() for p in previous_dirs if p}
    if str(directory).lower() in prev:
        raise PackageError("DOWNLOAD_DIR_INVALID", "下载目录与历史运行目录相同，不是独立目录")
    return directory


def ensure_fresh_download_dir(path: str | Path, *, previous_dirs: Iterable[str] = ()) -> Path:
    """下载目录必须独立且为空，防止复用旧下载文件造成假成功。"""
    directory = check_download_dir_independent(path, previous_dirs=previous_dirs)
    if directory.exists() and any(directory.iterdir()):
        raise PackageError("DOWNLOAD_DIR_INVALID", f"下载目录不是空的: {directory}")
    directory.mkdir(parents=True, exist_ok=True)
    return directory


# --------------------------------------------------------------------------- #
# 验证记录与等级
# --------------------------------------------------------------------------- #
def evaluate_record(
    manifest: dict,
    *,
    mode: str,
    run_upload: str,
    run_download: str,
    artifact_id: str,
    share_url: str,
    test_sha256: str,
    test_size: int,
    download_sha256: str,
    download_size: int,
    download_dir: str,
    assisted: bool,
    interventions: Iterable[str] = (),
    replanned: bool = False,
    table_modified: bool = False,
    sequence_check: dict | None = None,
) -> dict:
    """把一次实际回放结果变成可审计的验证记录；不满足条件时拒绝晋升。

    等级判定：上传/下载都成功且下载哈希与本次文件一致 → V1；
    在 V1 基础上 mode=B、无人工介入、无重新规划/改表、链接为新链接 → V2。
    """
    interventions = [str(x) for x in interventions if x]
    if (assisted or interventions) and mode == "B":
        raise PackageError(
            "ASSISTED_NOT_V2",
            "存在人工介入，只能记为 assisted，不能晋升 V2",
        )
    if replanned:
        raise PackageError("REPLANNED_NOT_V2", "运行时重新规划过，不能晋升 V2")
    if table_modified:
        raise PackageError("TABLE_MODIFIED_NOT_V2", "运行时修改过次序表，不能晋升 V2")
    if sequence_check and not sequence_check.get("ok"):
        raise PackageError("PACKAGE_TAMPERED", "冻结摘要校验未通过")

    check = check_test_file(manifest, test_sha256, test_size, mode=mode)
    check_new_share_url(manifest, share_url, mode=mode)
    expected_sha = str(
        (manifest.get("contents", {}).get("B" if mode == "B" else "A") or {}).get("sha256") or ""
    ).lower()
    if str(download_sha256 or "").lower() != expected_sha:
        raise PackageError(
            "HASH_MISMATCH",
            f"下载哈希与本次文件不一致: {str(download_sha256)[:16]}… != {expected_sha[:16]}…",
        )
    if int(download_size) != int(test_size):
        raise PackageError("SIZE_MISMATCH", "下载字节数与本次文件不一致")
    previous_dirs = [
        str(v.get("download_dir"))
        for v in manifest.get("validations") or []
        if v.get("download_dir")
    ]
    check_download_dir_independent(download_dir, previous_dirs=previous_dirs)

    record = {
        "level": "V2" if mode == "B" else "V1",
        "mode": mode,
        "run_upload": run_upload,
        "run_download": run_download,
        "artifact_id": artifact_id,
        "share_url": share_url,
        "test_file": check,
        "download": {"sha256": str(download_sha256).lower(), "size_bytes": int(download_size)},
        "download_dir": str(Path(download_dir)),
        "assisted": bool(assisted or interventions),
        "interventions": interventions,
        "replanned": False,
        "table_modified": False,
        "sequence_check": sequence_check or {},
        "at": datetime.now().isoformat(timespec="seconds"),
    }
    return record


def record_validation(package_dir: str | Path, record: dict) -> dict:
    """追加验证记录并更新清单等级/摘要索引（不覆盖旧记录）。"""
    root = Path(package_dir)
    manifest = load_manifest(root)
    validations = list(manifest.get("validations") or [])
    # 同一 mode 重跑时保留历史，不静默删除失败记录。
    validations.append(record)
    levels = {str(v.get("level")) for v in validations if v.get("level") in ("V1", "V2")}
    level = "V2" if "V2" in levels else ("V1" if "V1" in levels else "V0")
    manifest["validations"] = validations
    manifest["level"] = level
    manifest["assisted"] = any(bool(v.get("assisted")) for v in validations)
    (root / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return manifest


def write_validation_file(package_dir: str | Path, extra: dict | None = None) -> Path:
    """写 ``validation.json``：清单 + 验证记录 + 证据索引。"""
    root = Path(package_dir)
    manifest = load_manifest(root)
    payload = {
        "schema": "sequence_validation/1",
        "seq": manifest.get("seq"),
        "service_id": manifest.get("service_id"),
        "package_version": manifest.get("package_version"),
        "level": manifest.get("level"),
        "assisted": manifest.get("assisted"),
        "freeze": manifest.get("freeze"),
        "contents": manifest.get("contents"),
        "validations": manifest.get("validations") or [],
    }
    if extra:
        payload.update(extra)
    path = root / "validation.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def supported_schema_versions() -> tuple[int, ...]:
    """便于测试确认没有放宽 schema 版本。"""
    return tuple(sorted(SUPPORTED_SCHEMA_VERSIONS))