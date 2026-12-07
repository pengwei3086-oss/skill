"""SQLite 持久化层（schema_version = 2）：服务、版本化次序表、运行、测试文件、观测。

与 Step1 的差别：

- 服务用**稳定 ID**（入口 URL 的哈希），重复导入不会产生新服务。
- 次序表按版本保存，``is_current`` 只有一条；新生成的未验证版本不会顶掉已验证版本。
- 新增 ``runs`` / ``artifacts`` / ``observations``，真实链接、哈希、证据都写在运行记录里，
  不写进可复用的次序表。
- Step8 第一阶段增量新增 ``batches`` / ``batch_items``，只做批量检查点；
  不改既有表，旧库由 ``init_db()`` 自动补建。
- 旧库（Step1 的 ``services.id`` / ``success`` 结构）由 ``init_db()`` 原地迁移：
  先备份到 ``output/backups/``，旧表改名保留为 ``*_legacy_step1`` 供审计，
  旧 ``success`` 原样存进 ``legacy_success``，**绝不当成真实成功**。
- 所有多语句写入走显式事务；JSON 导出先写临时文件再替换。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator, Optional

from training.config import CONFIG
from training.errors import PlanValidationError
from training.models import (
    Condition,
    OperationSequence,
    OperationStep,
    SCHEMA_VERSION,
    UnsupportedSchemaVersion,
)

#: 迁移时旧表改名后的名字，仅供审计
LEGACY_SERVICES = "services_legacy_step1"
LEGACY_SEQUENCES = "sequences_legacy_step1"

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS services (
    service_id TEXT PRIMARY KEY,
    entry_url TEXT NOT NULL UNIQUE,
    domain TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    search_keyword TEXT NOT NULL DEFAULT '',
    language TEXT NOT NULL DEFAULT '',
    language_evidence TEXT NOT NULL DEFAULT '',
    ip TEXT NOT NULL DEFAULT '',
    country TEXT NOT NULL DEFAULT '',
    geo_source TEXT NOT NULL DEFAULT '',
    geo_collected_at TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    last_verified_at TEXT
);

CREATE TABLE IF NOT EXISTS sequences (
    sequence_id TEXT PRIMARY KEY,
    service_id TEXT NOT NULL REFERENCES services(service_id),
    seq_type TEXT NOT NULL CHECK (seq_type IN ('upload', 'download')),
    version INTEGER NOT NULL,
    schema_version INTEGER NOT NULL,
    steps_json TEXT NOT NULL,
    source TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('generated', 'verified', 'stale')),
    is_current INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    verified_at TEXT,
    last_passed_at TEXT,
    legacy_success INTEGER,
    note TEXT NOT NULL DEFAULT '',
    UNIQUE (service_id, seq_type, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_sequences_current
    ON sequences (service_id, seq_type) WHERE is_current = 1;
CREATE INDEX IF NOT EXISTS ix_sequences_service ON sequences (service_id, seq_type);

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    service_id TEXT,
    mode TEXT NOT NULL,
    seq_type TEXT,
    sequence_id TEXT,
    sequence_version INTEGER,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    phase TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK (status IN ('pending', 'running', 'succeeded', 'failed', 'blocked', 'skipped')),
    error_code TEXT,
    error_message TEXT NOT NULL DEFAULT '',
    evidence_dir TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_runs_service ON runs (service_id, started_at);

CREATE TABLE IF NOT EXISTS artifacts (
    artifact_id TEXT PRIMARY KEY,
    run_id TEXT REFERENCES runs(run_id),
    service_id TEXT,
    filename TEXT NOT NULL,
    size_bytes INTEGER,
    sha256_original TEXT,
    share_url TEXT,
    file_url TEXT,
    uploaded_at TEXT,
    download_path TEXT,
    download_sha256 TEXT,
    downloaded_at TEXT,
    storage_policy TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_artifacts_run ON artifacts (run_id);

CREATE TABLE IF NOT EXISTS observations (
    observation_id INTEGER PRIMARY KEY AUTOINCREMENT,
    service_id TEXT,
    artifact_id TEXT,
    kind TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    result TEXT NOT NULL,
    evidence_path TEXT NOT NULL DEFAULT '',
    method TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_observations_service ON observations (service_id, kind);

CREATE TABLE IF NOT EXISTS batches (
    batch_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('running', 'completed', 'partial', 'interrupted', 'failed')),
    input_file TEXT NOT NULL DEFAULT '',
    sheet TEXT NOT NULL DEFAULT '',
    options_json TEXT NOT NULL DEFAULT '{}',
    run_dir TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT,
    note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_batches_mode ON batches (mode, created_at);

CREATE TABLE IF NOT EXISTS batch_items (
    batch_id TEXT NOT NULL REFERENCES batches(batch_id),
    entry_url TEXT NOT NULL,
    service_id TEXT,
    source_row INTEGER,
    domain TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK (status IN (
        'pending', 'running', 'planned', 'uploaded', 'downloaded',
        'failed', 'blocked', 'skipped'
    )),
    stage TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    upload_run_id TEXT,
    download_run_id TEXT,
    artifact_id TEXT,
    share_url TEXT,
    error_code TEXT,
    error TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}',
    started_at TEXT,
    updated_at TEXT NOT NULL,
    finished_at TEXT,
    PRIMARY KEY (batch_id, entry_url)
);
CREATE INDEX IF NOT EXISTS ix_batch_items_status ON batch_items (batch_id, status);

CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _stable_id(prefix: str, text: str, length: int = 12) -> str:
    digest = hashlib.sha1(text.strip().lower().encode("utf-8")).hexdigest()
    return f"{prefix}{digest[:length]}"


def connect() -> sqlite3.Connection:
    """打开数据库连接。关掉隐式事务，多语句写入由 ``transaction()`` 显式控制。"""
    db_path = Path(CONFIG["db_path"])
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.isolation_level = None
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """显式事务：异常回滚，成功提交。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {row["name"] for row in rows}


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def backup_database(reason: str = "manual") -> Optional[Path]:
    """把当前库整体复制到 output/backups/，返回备份路径。

    用文件复制而不是 ``sqlite3.backup()``：复制结果与原件逐字节一致，
    迁移前后可以直接用 SHA-256 核对（sqlite backup 会重排页面，虽然内容等价但哈希不同）。
    调用点都在没有写事务的空闲时刻，单进程 CLI 下不存在撕裂风险。
    """
    src_path = Path(CONFIG["db_path"])
    if not src_path.exists() or src_path.stat().st_size == 0:
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = src_path.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    dst_path = backup_dir / f"{src_path.stem}-{reason}-{stamp}.db"
    shutil.copy2(src_path, dst_path)
    return dst_path


# --------------------------------------------------------------------------- #
# 建库与迁移
# --------------------------------------------------------------------------- #
def _exec_schema(conn: sqlite3.Connection) -> None:
    """逐条执行建表语句。

    不用 ``executescript``：它会在执行前隐式提交，破坏迁移事务的原子性。
    """
    for statement in _SCHEMA_SQL.split(";"):
        stmt = statement.strip()
        if stmt:
            conn.execute(stmt)


def _is_legacy(conn: sqlite3.Connection) -> bool:
    """Step1 结构：services 有自增 id，没有 service_id。"""
    return _table_exists(conn, "services") and "service_id" not in _columns(conn, "services")


def init_db(backup_history: bool = True) -> dict:
    """建库/迁移，可重复执行。

    返回报告：``{"legacy_found": bool, "migrated": bool, "backup": path, ...}``。
    第二次执行时 ``legacy_found=False``、``migrated=False``，不会重复插入数据。
    """
    db_path = Path(CONFIG["db_path"])
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect()
    report: dict[str, Any] = {
        "db_path": str(db_path),
        "legacy_found": False,
        "migrated": False,
        "backup": "",
        "schema_version": SCHEMA_VERSION,
    }
    try:
        # 上次迁移若在事务外被中断（正常流程不会），旧表已改名而新表未建：
        # 先把旧表改回原名，再走一次正常迁移，保证可重复执行。
        if _table_exists(conn, LEGACY_SERVICES) and not _table_exists(conn, "services"):
            conn.execute(f"ALTER TABLE {LEGACY_SERVICES} RENAME TO services")
            if _table_exists(conn, LEGACY_SEQUENCES):
                conn.execute(f"ALTER TABLE {LEGACY_SEQUENCES} RENAME TO sequences")

        legacy = _is_legacy(conn)
        report["legacy_found"] = legacy
        if legacy and backup_history:
            path = backup_database("pre-step2-migration")
            report["backup"] = str(path) if path else ""

        if legacy:
            report.update(_migrate_legacy(conn))
        else:
            _exec_schema(conn)

        _set_meta(conn, "schema_version", str(SCHEMA_VERSION))
        report["stats"] = _stats(conn)
        return report
    finally:
        conn.close()


def _migrate_legacy(conn: sqlite3.Connection) -> dict:
    """把 Step1 的两张表迁到 v2，旧表改名保留。"""
    legacy_services = conn.execute(
        "SELECT id, url, domain, ip, country, keyword FROM services"
    ).fetchall()
    legacy_sequences = conn.execute(
        "SELECT id, service_id, site_url, domain, seq_type, steps_json, source,"
        " success, error, created_at FROM sequences"
    ).fetchall()

    result = {
        "migrated": True,
        "services_migrated": 0,
        "sequences_migrated": 0,
        "sequences_empty": 0,
        "sequences_invalid": 0,
        "orphan_sequences": 0,
    }

    with transaction(conn):
        conn.execute(f"ALTER TABLE services RENAME TO {LEGACY_SERVICES}")
        conn.execute(f"ALTER TABLE sequences RENAME TO {LEGACY_SEQUENCES}")
        _exec_schema(conn)

        id_map: dict[int, str] = {}
        for row in legacy_services:
            entry_url = (row["url"] or "").strip()
            if not entry_url:
                continue
            service_id = _stable_id("srv_", entry_url)
            conn.execute(
                """INSERT INTO services(service_id, entry_url, domain, source,
                       search_keyword, ip, country, notes, created_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    service_id,
                    entry_url,
                    (row["domain"] or "").strip(),
                    f"legacy:{LEGACY_SERVICES}#id={row['id']}",
                    row["keyword"] or "",
                    row["ip"] or "",
                    row["country"] or "",
                    "Step1 旧库迁移：来源为早期训练库，未经真实传输验证",
                    _now(),
                ),
            )
            id_map[int(row["id"])] = service_id
            result["services_migrated"] += 1

        for row in legacy_sequences:
            service_id = id_map.get(int(row["service_id"] or 0)) or _stable_id(
                "srv_", row["site_url"] or ""
            )
            if service_id not in id_map.values():
                result["orphan_sequences"] += 1
                continue

            seq = _convert_legacy_sequence(row)
            if not seq.steps:
                # 空步骤不是可执行计划，不进入 v2 表；旧表仍保留原文可供审计
                result["sequences_empty"] += 1
                continue

            problems = seq.problems()
            note = seq.note
            if problems:
                result["sequences_invalid"] += 1
                note = f"{note}；迁移后校验问题：{' / '.join(problems[:3])}"

            conn.execute(
                """INSERT INTO sequences(sequence_id, service_id, seq_type, version,
                       schema_version, steps_json, source, status, is_current,
                       created_at, legacy_success, note)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    seq.sequence_id,
                    service_id,
                    seq.seq_type,
                    1,
                    SCHEMA_VERSION,
                    seq.to_json(),
                    "legacy_migration",
                    "generated",
                    1,
                    row["created_at"] or _now(),
                    int(row["success"] or 0),
                    note,
                ),
            )
            result["sequences_migrated"] += 1

        _set_meta(conn, "migrated_from_step1_at", _now())
    return result


def _convert_legacy_sequence(row: sqlite3.Row) -> OperationSequence:
    """把 Step1 的次序表 JSON 转成 v2 结构。

    转换规则（写在 data_interface.md「迁移」一节）：
    - 带 ``<TEST_FILE>`` 的 ``fill`` 视为文件上传，改为 ``upload_file``；
    - ``navigate`` 没有目标地址时补 ``<ENTRY_URL>``；
    - 无条件的 ``verify`` 补 ``hash_matches: <ORIGINAL_SHA256>``（不改变意图，只是可判定）；
    - ``wait_ms`` 迁移为 ``timeout_ms``。
    """
    seq_type = row["seq_type"]
    payload: dict = {}
    try:
        payload = json.loads(row["steps_json"] or "{}")
    except json.JSONDecodeError:
        payload = {}

    steps: list[OperationStep] = []
    for index, raw in enumerate(payload.get("steps") or [], start=1):
        action = str(raw.get("action") or "")
        value = str(raw.get("value") or "")
        if action == "fill" and "<TEST_FILE>" in value:
            action = "upload_file"
        timeout = int(raw.get("wait_ms") or 0)
        step = OperationStep(
            step=index,
            action=action,
            control_name=str(raw.get("control_name") or ""),
            selector=str(raw.get("selector") or ""),
            selector_kind=str(raw.get("selector_kind") or "css"),
            value=value,
            timeout_ms=timeout,
            note=str(raw.get("note") or ""),
        )
        if action == "navigate" and not step.value:
            step.value = "<ENTRY_URL>"
        if action == "verify" and not step.expected:
            step.expected = Condition("hash_matches", value="<ORIGINAL_SHA256>")
        steps.append(step)

    seq = OperationSequence(
        site_url=row["site_url"] or "",
        domain=row["domain"] or "",
        seq_type=seq_type,
        steps=steps,
        source="legacy_migration",
        status="generated",
        created_at=row["created_at"] or _now(),
        note="Step1 旧库迁移：动作与条件已转换，未执行真实传输，按未验证处理",
    )
    seq.variables = seq.declared_variables()
    seq.service_id = ""
    seq.sequence_id = f"seq_{_stable_id('', seq.site_url)[:10]}_{seq_type}_v1"
    seq.version = 1
    if row["error"]:
        seq.note += f"；原错误信息: {row['error']}"
    return seq


def _set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO schema_meta(key, value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def get_meta(key: str) -> Optional[str]:
    conn = connect()
    try:
        row = conn.execute("SELECT value FROM schema_meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 服务
# --------------------------------------------------------------------------- #
def upsert_service(service: dict) -> str:
    """按入口 URL 写入/更新服务，返回稳定 service_id。

    ``service`` 直接接受 ``training.loader.load_services()`` 的输出。
    已存在的服务只更新非空字段，不会把已有国家/IP 覆盖成空。
    """
    entry_url = str(service.get("url") or "").strip()
    if not entry_url:
        raise ValueError("upsert_service 需要非空 url")
    service_id = _stable_id("srv_", entry_url)
    domain = str(service.get("domain") or "") or entry_url
    source = _format_source(service)
    notes = str(service.get("merge_source") or "")

    conn = connect()
    try:
        conn.execute(
            """INSERT INTO services(service_id, entry_url, domain, source, search_keyword,
                   language, language_evidence, ip, country, notes, created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(entry_url) DO UPDATE SET
                 domain=excluded.domain,
                 source=CASE WHEN excluded.source<>'' THEN excluded.source ELSE services.source END,
                 search_keyword=CASE WHEN excluded.search_keyword<>'' THEN excluded.search_keyword ELSE services.search_keyword END,
                 language=CASE WHEN excluded.language<>'' THEN excluded.language ELSE services.language END,
                 language_evidence=CASE WHEN excluded.language_evidence<>'' THEN excluded.language_evidence ELSE services.language_evidence END,
                 ip=CASE WHEN excluded.ip<>'' THEN excluded.ip ELSE services.ip END,
                 country=CASE WHEN excluded.country<>'' THEN excluded.country ELSE services.country END,
                 notes=CASE WHEN excluded.notes<>'' THEN excluded.notes ELSE services.notes END""",
            (
                service_id,
                entry_url,
                domain,
                source,
                str(service.get("keyword") or ""),
                str(service.get("language") or ""),
                str(service.get("language_evidence") or ""),
                str(service.get("ip") or ""),
                str(service.get("country") or ""),
                notes,
                _now(),
            ),
        )
        return service_id
    finally:
        conn.close()


def _format_source(service: dict) -> str:
    path = service.get("source_file") or ""
    sheet = service.get("source_sheet") or ""
    row = service.get("source_row")
    if not path:
        return ""
    name = Path(path).name
    parts = [f"screening:{name}"]
    if sheet:
        parts.append(sheet)
    if row:
        parts.append(f"row{row}")
    return "#".join(parts)


def get_service(service_id: str) -> Optional[dict]:
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM services WHERE service_id=?", (service_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def list_services() -> list[dict]:
    """列出全部服务；供回归测试、统计与导出做 URL ↔ service_id 对照。"""
    conn = connect()
    try:
        rows = conn.execute("SELECT * FROM services ORDER BY entry_url").fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def find_service_id(entry_url: str) -> Optional[str]:
    conn = connect()
    try:
        row = conn.execute(
            "SELECT service_id FROM services WHERE entry_url=?", (entry_url,)
        ).fetchone()
        return row["service_id"] if row else None
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 次序表
# --------------------------------------------------------------------------- #
@dataclass
class SaveResult:
    """一次写入的结果，说明是新建版本、原样复用还是因保护规则跳过。"""

    sequence_id: str
    version: int
    is_current: bool
    action: str  # created / unchanged / kept_verified / skipped_empty


def save_sequence(
    service_id: str,
    seq: OperationSequence,
    promote: bool = True,
) -> SaveResult:
    """保存一张次序表的新版本。

    - 校验不通过直接抛 ``PlanValidationError``，脏计划不入库；
    - 步骤为空时不写入（保护已有版本）；
    - 与当前版本步骤相同则原样复用，不制造新版本；但 **stale 版本例外**：
      重训一个已失效的版本必须产生新版本，否则重训成功会把带 ``stale:`` 备注的旧行
      直接改回 verified，等于抹掉了「它曾经失效」这件事（Step7 验收要求保留旧版本证据）。
    - 当前版本是 ``verified`` 时，新生成的 ``generated`` 版本只作为候选保存
      （``is_current=0``），已验证版本继续指向 ``is_current=1``。
    """
    problems = seq.problems()
    if problems:
        raise PlanValidationError(
            f"{seq.domain} {seq.seq_type} 次序表未通过校验: {' / '.join(problems[:5])}",
            "规划模块需生成合法动作与条件；详细规则见 training/data_interface.md",
        )

    seq.service_id = service_id
    payload = seq.to_json()

    conn = connect()
    try:
        current = conn.execute(
            "SELECT * FROM sequences WHERE service_id=? AND seq_type=? AND is_current=1",
            (service_id, seq.seq_type),
        ).fetchone()
        max_row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) AS v FROM sequences WHERE service_id=? AND seq_type=?",
            (service_id, seq.seq_type),
        ).fetchone()

        if not seq.steps:
            if current:
                return SaveResult(current["sequence_id"], current["version"], True, "skipped_empty")
            return SaveResult("", 0, False, "skipped_empty")

        if current and current["status"] != "stale" and _same_steps(current["steps_json"], seq.steps):
            seq.sequence_id = current["sequence_id"]
            seq.version = current["version"]
            seq.status = current["status"]
            return SaveResult(current["sequence_id"], current["version"], True, "unchanged")

        # 当前版本是已验证版本时，重复生成的相同候选也不要每次加一个新版本
        latest = conn.execute(
            "SELECT * FROM sequences WHERE service_id=? AND seq_type=? ORDER BY version DESC LIMIT 1",
            (service_id, seq.seq_type),
        ).fetchone()
        if latest and latest["status"] != "stale" and _same_steps(latest["steps_json"], seq.steps):
            seq.sequence_id = latest["sequence_id"]
            seq.version = latest["version"]
            seq.status = latest["status"]
            return SaveResult(
                latest["sequence_id"], latest["version"], bool(latest["is_current"]), "unchanged"
            )

        version = int(max_row["v"]) + 1
        sequence_id = f"seq_{service_id[4:14]}_{seq.seq_type}_v{version}"
        keep_verified = bool(
            current and current["status"] == "verified"
        )  # 已验证版本不能被未验证的新版本挤掉
        is_current = promote and not keep_verified

        with transaction(conn):
            if is_current and current:
                conn.execute(
                    "UPDATE sequences SET is_current=0 WHERE sequence_id=?",
                    (current["sequence_id"],),
                )
            conn.execute(
                """INSERT INTO sequences(sequence_id, service_id, seq_type, version,
                       schema_version, steps_json, source, status, is_current,
                       created_at, note)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    sequence_id,
                    service_id,
                    seq.seq_type,
                    version,
                    SCHEMA_VERSION,
                    payload,
                    seq.source,
                    "generated",
                    int(is_current),
                    seq.created_at or _now(),
                    seq.note,
                ),
            )

        seq.sequence_id = sequence_id
        seq.version = version
        seq.status = "generated"
        return SaveResult(
            sequence_id, version, is_current, "kept_verified" if keep_verified else "created"
        )
    finally:
        conn.close()


def _same_steps(steps_json: str, steps: list[OperationStep]) -> bool:
    try:
        old = json.loads(steps_json or "{}").get("steps") or []
    except json.JSONDecodeError:
        return False
    new = [s.to_dict() for s in steps]

    def canon(items: list[dict]) -> str:
        return json.dumps(items, ensure_ascii=False, sort_keys=True)

    return canon(old) == canon(new)


def _row_to_sequence(row: sqlite3.Row) -> OperationSequence:
    try:
        seq = OperationSequence.from_json(row["steps_json"])
    except UnsupportedSchemaVersion as exc:
        # 旧加载器路径（库内 JSON）同样拒绝未知版本，并给出可操作的提示，
        # 不让 ValueError 直接冒泡成 traceback。
        raise PlanValidationError(
            f"次序表 {row['sequence_id']} 的 steps_json 使用了不支持的 schema_version"
            f"（{exc.version!r}，当前仅支持 {SCHEMA_VERSION}）",
            "重新导出/迁移该次序表；未知版本不能按当前语义执行",
        ) from exc
    seq.sequence_id = row["sequence_id"]
    seq.service_id = row["service_id"]
    seq.seq_type = row["seq_type"]
    seq.version = int(row["version"])
    # 列上的版本是库内权威值：JSON 体与列不一致时同样拒绝，避免绕过检查。
    column_version = int(row["schema_version"])
    if column_version != SCHEMA_VERSION or seq.schema_version != SCHEMA_VERSION:
        raise PlanValidationError(
            f"次序表 {row['sequence_id']} 的 schema_version 不受支持"
            f"（列 {column_version} / JSON 体 {seq.schema_version}，当前仅支持 {SCHEMA_VERSION}）",
            "未知版本不能按当前语义执行；先迁移或重新生成",
        )
    seq.schema_version = column_version
    seq.source = row["source"]
    seq.status = row["status"]
    seq.created_at = row["created_at"] or ""
    seq.verified_at = row["verified_at"] or ""
    seq.last_passed_at = row["last_passed_at"] or ""
    seq.note = row["note"] or ""
    return seq


def get_sequence(sequence_id: str) -> Optional[OperationSequence]:
    conn = connect()
    try:
        row = conn.execute(
            "SELECT * FROM sequences WHERE sequence_id=?", (sequence_id,)
        ).fetchone()
        return _row_to_sequence(row) if row else None
    finally:
        conn.close()


def current_sequence(service_id: str, seq_type: str) -> Optional[OperationSequence]:
    conn = connect()
    try:
        row = conn.execute(
            "SELECT * FROM sequences WHERE service_id=? AND seq_type=? AND is_current=1",
            (service_id, seq_type),
        ).fetchone()
        return _row_to_sequence(row) if row else None
    finally:
        conn.close()


def get_sequence_by_version(
    service_id: str, seq_type: str, version: int
) -> Optional[OperationSequence]:
    """按明确版本号取次序表（回放时用于复现某次通过的版本）。"""
    conn = connect()
    try:
        row = conn.execute(
            "SELECT * FROM sequences WHERE service_id=? AND seq_type=? AND version=?",
            (service_id, seq_type, int(version)),
        ).fetchone()
        return _row_to_sequence(row) if row else None
    finally:
        conn.close()


def list_sequences(service_id: Optional[str] = None) -> list[dict]:
    conn = connect()
    try:
        sql = (
            "SELECT s.sequence_id, s.service_id, s.seq_type, s.version, s.schema_version,"
            " s.source, s.status, s.is_current, s.created_at, s.verified_at, s.last_passed_at,"
            " s.legacy_success, s.note, sv.entry_url, sv.domain"
            " FROM sequences s LEFT JOIN services sv ON sv.service_id = s.service_id"
        )
        params: tuple = ()
        if service_id:
            sql += " WHERE s.service_id=?"
            params = (service_id,)
        sql += " ORDER BY sv.domain, s.seq_type, s.version"
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def mark_sequence_verified(sequence_id: str, run_id: str = "") -> None:
    """只有真实完成上传/下载并用哈希核对过的流程才允许调用。"""
    now = _now()
    note_suffix = f"；verified by run {run_id}" if run_id else ""
    conn = connect()
    try:
        with transaction(conn):
            row = conn.execute(
                "SELECT service_id, seq_type FROM sequences WHERE sequence_id=?",
                (sequence_id,),
            ).fetchone()
            if row:
                # 先撤销同服务同类型的其他 current，避免唯一索引冲突
                conn.execute(
                    "UPDATE sequences SET is_current=0 WHERE service_id=? AND seq_type=? AND sequence_id<>?",
                    (row["service_id"], row["seq_type"], sequence_id),
                )
            conn.execute(
                """UPDATE sequences
                   SET status='verified', verified_at=COALESCE(verified_at, ?),
                       last_passed_at=?, is_current=1,
                       note=note || ?
                   WHERE sequence_id=?""",
                (now, now, note_suffix, sequence_id),
            )
            if row:
                conn.execute(
                    "UPDATE services SET last_verified_at=? WHERE service_id=?",
                    (now, row["service_id"]),
                )
    finally:
        conn.close()


def mark_sequence_stale(sequence_id: str, reason: str = "") -> None:
    """回放/重训失败时标记失效，保留原版本与证据，不删除。

    ``is_current`` 同时置 0：失效版本不再被当作「当前可用」，随机挑选与回放
    都不会再取到它。旧版本行、步骤与历史运行证据全部保留，便于对比与恢复。
    """
    note = f"；stale: {reason[:300]}" if reason else "；stale"
    conn = connect()
    try:
        conn.execute(
            """UPDATE sequences
               SET status='stale', is_current=0, note=note || ?
               WHERE sequence_id=?""",
            (note, sequence_id),
        )
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 运行 / 测试文件 / 观测
# --------------------------------------------------------------------------- #
def create_run(
    service_id: str = "",
    mode: str = "plan",
    seq_type: str = "",
    sequence_id: str = "",
    sequence_version: int = 0,
    phase: str = "",
    evidence_dir: str = "",
    run_id: str = "",
) -> str:
    run_id = run_id or f"run_{datetime.now().strftime('%Y%m%d-%H%M%S')}_{uuid.uuid4().hex[:6]}"
    conn = connect()
    try:
        conn.execute(
            """INSERT INTO runs(run_id, service_id, mode, seq_type, sequence_id,
                   sequence_version, started_at, phase, status, evidence_dir)
               VALUES(?,?,?,?,?,?,?,?,'running',?)""",
            (
                run_id,
                service_id,
                mode,
                seq_type,
                sequence_id,
                sequence_version or None,
                _now(),
                phase,
                evidence_dir,
            ),
        )
        return run_id
    finally:
        conn.close()


def bind_run_sequence(run_id: str, sequence_id: str, version: int = 0) -> None:
    """把实际执行的次序表版本写回 run，供后续 Step6/7 追溯。"""
    if not run_id or not sequence_id:
        return
    conn = connect()
    try:
        conn.execute(
            "UPDATE runs SET sequence_id=?, sequence_version=? WHERE run_id=?",
            (sequence_id, version or None, run_id),
        )
    finally:
        conn.close()


def finish_run(
    run_id: str,
    status: str,
    error_code: str = "",
    error_message: str = "",
    phase: str = "",
) -> None:
    conn = connect()
    try:
        conn.execute(
            """UPDATE runs SET status=?, finished_at=?, error_code=?, error_message=?,
                   phase=CASE WHEN ?<>'' THEN ? ELSE phase END
               WHERE run_id=?""",
            (
                status,
                _now(),
                error_code or None,
                (error_message or "")[:500],
                phase,
                phase,
                run_id,
            ),
        )
    finally:
        conn.close()


def save_artifact(
    run_id: str,
    service_id: str = "",
    filename: str = "",
    size_bytes: int = 0,
    sha256_original: str = "",
    share_url: str = "",
    file_url: str = "",
    uploaded_at: str = "",
    storage_policy: str = "",
    artifact_id: str = "",
    note: str = "",
) -> str:
    artifact_id = artifact_id or f"art_{datetime.now().strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}"
    conn = connect()
    try:
        conn.execute(
            """INSERT INTO artifacts(artifact_id, run_id, service_id, filename, size_bytes,
                   sha256_original, share_url, file_url, uploaded_at, storage_policy, note)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                artifact_id,
                run_id,
                service_id,
                filename,
                size_bytes or None,
                sha256_original,
                share_url,
                # 分享落地页与最终文件请求 URL 分开保存，后者可能短期有效
                file_url,
                uploaded_at or _now(),
                storage_policy,
                note,
            ),
        )
        return artifact_id
    finally:
        conn.close()


def record_download(
    artifact_id: str,
    download_path: str,
    download_sha256: str,
    downloaded_at: str = "",
) -> None:
    conn = connect()
    try:
        conn.execute(
            """UPDATE artifacts SET download_path=?, download_sha256=?, downloaded_at=?
               WHERE artifact_id=?""",
            (download_path, download_sha256, downloaded_at or _now(), artifact_id),
        )
    finally:
        conn.close()


def append_artifact_note(artifact_id: str, note: str) -> None:
    """给测试文件记录追加说明（如「恢复时旧链接不可用，重新上传」）。"""
    if not artifact_id or not note:
        return
    conn = connect()
    try:
        conn.execute(
            "UPDATE artifacts SET note = note || ? WHERE artifact_id=?",
            (f"；{note}" if note else "", artifact_id),
        )
    finally:
        conn.close()


def artifact_downloaded(artifact_id: str) -> bool:
    """该测试文件是否已有成功下载记录（哈希与原始一致）。"""
    if not artifact_id:
        return False
    conn = connect()
    try:
        row = conn.execute(
            "SELECT sha256_original, download_sha256, downloaded_at FROM artifacts"
            " WHERE artifact_id=?",
            (artifact_id,),
        ).fetchone()
        return bool(
            row
            and row["downloaded_at"]
            and row["download_sha256"]
            and row["download_sha256"] == row["sha256_original"]
        )
    finally:
        conn.close()


def add_observation(
    kind: str,
    result: Any,
    service_id: str = "",
    artifact_id: str = "",
    evidence_path: str = "",
    method: str = "",
    note: str = "",
    observed_at: str = "",
) -> int:
    payload = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
    conn = connect()
    try:
        cur = conn.execute(
            """INSERT INTO observations(service_id, artifact_id, kind, observed_at,
                   result, evidence_path, method, note)
               VALUES(?,?,?,?,?,?,?,?)""",
            (
                service_id,
                artifact_id,
                kind,
                observed_at or _now(),
                payload,
                evidence_path,
                method,
                note,
            ),
        )
        return int(cur.lastrowid)
    finally:
        conn.close()


def get_artifact(artifact_id: str) -> Optional[dict]:
    conn = connect()
    try:
        row = conn.execute(
            "SELECT * FROM artifacts WHERE artifact_id=?", (artifact_id,)
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def latest_artifact(service_id: str, modes: Optional[tuple[str, ...]] = None) -> Optional[dict]:
    """取该服务最近一次**可用**的测试文件记录。

    ``modes`` 可按运行模式过滤（如只看 ``("upload",)`` 得到训练基线，
    或只看 ``("replay_upload",)`` 得到最近一次回放产物）。

    F-07-01：不可用记录一律不返回——
    ① 没有分享链接（未校验通过的候选链接不会写入 share_url）；
    ② 分享页判定为需账号/验证码/付费（这类链接不能用于回放或对比）。
    """
    conn = connect()
    try:
        sql = (
            "SELECT a.* FROM artifacts a"
            " LEFT JOIN runs r ON r.run_id = a.run_id"
            " WHERE a.service_id=? AND COALESCE(a.share_url, '')<>''"
            " AND COALESCE(a.storage_policy, '') NOT IN"
            " ('requires_auth', 'captcha_required', 'payment_required')"
        )
        params: list[Any] = [service_id]
        if modes:
            placeholders = ",".join("?" for _ in modes)
            sql += f" AND r.mode IN ({placeholders})"
            params.extend(modes)
        sql += " ORDER BY a.uploaded_at DESC LIMIT 1"
        row = conn.execute(sql, tuple(params)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def latest_training_artifact(service_id: str) -> Optional[dict]:
    """最近一次**训练**（不是回放）产生的测试文件记录，用作回放对比基线。"""
    return latest_artifact(service_id, modes=("upload", "retrain_upload", "legacy_migration"))


def latest_replay_artifact(service_id: str) -> Optional[dict]:
    return latest_artifact(service_id, modes=("replay_upload",))


def replay_candidates(
    *,
    since_days: float = 7.0,
    min_size: int = 0,
    max_size: int = 0,
    storage_policy: str = "anonymous_hosted",
    limit: int = 30,
) -> list[dict]:
    """随机实际传输的候选池：近期回放真正通过、且有当前已验证双次序表的服务。

    条件（缺一不可）：

    1. 上传、下载两条**当前**次序表都是 ``verified``；
    2. **最近一次** ``replay_upload`` 运行成功，且在 ``since_days`` 天内；
    3. **最近一次** ``replay_download`` 运行成功，且在 ``since_days`` 天内；
    4. 最近回放上传的测试文件大小落在 ``[min_size, max_size]``（0 表示不限）；
    5. 存储形态匹配 ``storage_policy``（空串表示不限）。

    这里刻意**不**从输入清单里挑站：没经过真实回放的服务不会进入候选池。
    条件 2/3 看的是该服务**最后一次**回放的结果，因此一次失败的近况会把服务
    从候选池里移除，而不是被更早的成功记录掩盖。
    """
    cutoff = (datetime.now() - timedelta(days=max(0.0, since_days))).isoformat(timespec="seconds")
    sql = """
        SELECT sv.service_id, sv.domain, sv.entry_url,
               a.artifact_id, a.filename, a.size_bytes, a.sha256_original,
               a.share_url, a.storage_policy, a.uploaded_at,
               lu.run_id AS replay_upload_run, lu.finished_at AS last_replay_at,
               ld.finished_at AS last_replay_download_at
          FROM services sv
          JOIN runs lu ON lu.run_id = (
                SELECT r1.run_id FROM runs r1
                 WHERE r1.service_id=sv.service_id AND r1.mode='replay_upload'
                 ORDER BY r1.finished_at DESC, r1.run_id DESC LIMIT 1)
          JOIN runs ld ON ld.run_id = (
                SELECT r2.run_id FROM runs r2
                 WHERE r2.service_id=sv.service_id AND r2.mode='replay_download'
                 ORDER BY r2.finished_at DESC, r2.run_id DESC LIMIT 1)
          JOIN artifacts a ON a.artifact_id = (
                SELECT a2.artifact_id FROM artifacts a2
                 WHERE a2.run_id=lu.run_id
                 ORDER BY a2.uploaded_at DESC, a2.artifact_id DESC LIMIT 1)
         WHERE lu.status='succeeded' AND lu.finished_at>=?
           AND ld.status='succeeded' AND ld.finished_at>=?
           AND EXISTS (SELECT 1 FROM sequences s1
                        WHERE s1.service_id=sv.service_id AND s1.seq_type='upload'
                          AND s1.status='verified' AND s1.is_current=1)
           AND EXISTS (SELECT 1 FROM sequences s2
                        WHERE s2.service_id=sv.service_id AND s2.seq_type='download'
                          AND s2.status='verified' AND s2.is_current=1)
    """
    params: list[Any] = [cutoff, cutoff]
    if min_size > 0:
        sql += " AND COALESCE(a.size_bytes, 0)>=?"
        params.append(int(min_size))
    if max_size > 0:
        sql += " AND COALESCE(a.size_bytes, 0)<=?"
        params.append(int(max_size))
    if storage_policy:
        sql += " AND a.storage_policy=?"
        params.append(storage_policy)
    sql += " ORDER BY lu.finished_at DESC, sv.service_id LIMIT ?"
    params.append(max(1, int(limit)))

    conn = connect()
    try:
        return [dict(row) for row in conn.execute(sql, tuple(params)).fetchall()]
    finally:
        conn.close()


def get_run(run_id: str) -> Optional[dict]:
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_artifacts_by_ids(artifact_ids: list[str]) -> dict[str, dict]:
    """按 ID 批量取 artifact，供批次统计判定「下载哈希通过」。"""
    ids = [a for a in dict.fromkeys(artifact_ids) if a]
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    conn = connect()
    try:
        rows = conn.execute(
            f"SELECT * FROM artifacts WHERE artifact_id IN ({placeholders})", tuple(ids)
        ).fetchall()
        return {row["artifact_id"]: dict(row) for row in rows}
    finally:
        conn.close()


def runs_for_services(
    service_ids: list[str],
    *,
    since: str = "",
    modes: Optional[tuple[str, ...]] = None,
) -> list[dict]:
    """取指定服务在 ``since`` 之后的运行记录，用于统计独立回放与耗时。"""
    ids = [s for s in dict.fromkeys(service_ids) if s]
    if not ids:
        return []
    placeholders = ",".join("?" for _ in ids)
    sql = f"SELECT * FROM runs WHERE service_id IN ({placeholders})"
    params: list[Any] = list(ids)
    if since:
        sql += " AND started_at>=?"
        params.append(since)
    if modes:
        sql += " AND mode IN (" + ",".join("?" for _ in modes) + ")"
        params.extend(modes)
    sql += " ORDER BY started_at"
    conn = connect()
    try:
        return [dict(row) for row in conn.execute(sql, tuple(params)).fetchall()]
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 批次与检查点（Step8 第一阶段）
# --------------------------------------------------------------------------- #
_BATCH_ITEM_FIELDS = {
    "service_id",
    "source_row",
    "domain",
    "status",
    "stage",
    "attempts",
    "upload_run_id",
    "download_run_id",
    "artifact_id",
    "share_url",
    "error_code",
    "error",
    "detail_json",
    "started_at",
    "finished_at",
}


def create_batch(
    mode: str,
    *,
    input_file: str = "",
    sheet: str = "",
    options: Optional[dict] = None,
    run_dir: str = "",
    note: str = "",
    batch_id: str = "",
) -> str:
    """创建一条批次记录；批次项由 ``add_batch_items`` 写入。"""
    batch_id = batch_id or f"batch_{datetime.now().strftime('%Y%m%d-%H%M%S')}_{uuid.uuid4().hex[:4]}"
    now = _now()
    conn = connect()
    try:
        conn.execute(
            """INSERT INTO batches(batch_id, mode, status, input_file, sheet,
                   options_json, run_dir, created_at, updated_at, note)
               VALUES(?,?,'running',?,?,?,?,?,?,?)""",
            (
                batch_id,
                mode,
                input_file,
                sheet,
                json.dumps(options or {}, ensure_ascii=False),
                run_dir,
                now,
                now,
                note,
            ),
        )
        return batch_id
    finally:
        conn.close()


def _batch_row(row: sqlite3.Row) -> dict:
    data = dict(row)
    try:
        data["options"] = json.loads(data.get("options_json") or "{}")
    except json.JSONDecodeError:
        data["options"] = {}
    return data


def get_batch(batch_id: str) -> Optional[dict]:
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM batches WHERE batch_id=?", (batch_id,)).fetchone()
        return _batch_row(row) if row else None
    finally:
        conn.close()


def latest_batch(mode: Optional[str] = None) -> Optional[dict]:
    conn = connect()
    try:
        if mode:
            row = conn.execute(
                "SELECT * FROM batches WHERE mode=? ORDER BY created_at DESC LIMIT 1",
                (mode,),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM batches ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        return _batch_row(row) if row else None
    finally:
        conn.close()


def add_batch_items(batch_id: str, items: list[dict]) -> int:
    """写入批次项；已存在的 ``(batch_id, entry_url)`` 保持原检查点不动。"""
    now = _now()
    inserted = 0
    conn = connect()
    try:
        with transaction(conn):
            for item in items:
                cur = conn.execute(
                    """INSERT INTO batch_items(batch_id, entry_url, service_id, source_row,
                           domain, status, stage, attempts, artifact_id, share_url,
                           error_code, error, detail_json, updated_at)
                       VALUES(?,?,?,?,?,'pending','',0,?,?,?,'','{}',?)
                       ON CONFLICT(batch_id, entry_url) DO NOTHING""",
                    (
                        batch_id,
                        item["url"],
                        item.get("service_id") or None,
                        item.get("source_row"),
                        item.get("domain", ""),
                        item.get("artifact_id") or None,
                        item.get("share_url") or None,
                        item.get("error_code") or None,
                        now,
                    ),
                )
                inserted += cur.rowcount
        return inserted
    finally:
        conn.close()


def batch_items(batch_id: str) -> list[dict]:
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT * FROM batch_items WHERE batch_id=? ORDER BY COALESCE(source_row, 999999), entry_url",
            (batch_id,),
        ).fetchall()
        out = []
        for row in rows:
            data = dict(row)
            try:
                data["detail"] = json.loads(data.get("detail_json") or "{}")
            except json.JSONDecodeError:
                data["detail"] = {}
            out.append(data)
        return out
    finally:
        conn.close()


def get_batch_item(batch_id: str, entry_url: str) -> Optional[dict]:
    for item in batch_items(batch_id):
        if item["entry_url"] == entry_url:
            return item
    return None


def update_batch_item(batch_id: str, entry_url: str, **fields: Any) -> None:
    """更新一个批次项的检查点。只接受白名单字段，避免拼出任意 SQL。"""
    unknown = set(fields) - _BATCH_ITEM_FIELDS
    if unknown:
        raise ValueError(f"batch_items 不支持的字段: {', '.join(sorted(unknown))}")
    if not fields:
        return
    values: list[Any] = []
    assignments: list[str] = []
    for key, value in fields.items():
        assignments.append(f"{key}=?")
        values.append(value)
    assignments.append("updated_at=?")
    values.append(_now())
    values.extend([batch_id, entry_url])
    conn = connect()
    try:
        conn.execute(
            f"UPDATE batch_items SET {', '.join(assignments)} WHERE batch_id=? AND entry_url=?",
            tuple(values),
        )
    finally:
        conn.close()


def finish_batch(batch_id: str, status: str, note: str = "") -> None:
    now = _now()
    conn = connect()
    try:
        conn.execute(
            """UPDATE batches SET status=?, updated_at=?, finished_at=?,
                   note = CASE WHEN ?<>'' THEN note || ? ELSE note END
               WHERE batch_id=?""",
            (status, now, now, note, f"；{note}" if note else "", batch_id),
        )
    finally:
        conn.close()


def touch_batch(batch_id: str) -> None:
    conn = connect()
    try:
        conn.execute("UPDATE batches SET updated_at=? WHERE batch_id=?", (_now(), batch_id))
    finally:
        conn.close()


def update_batch_options(batch_id: str, **updates: Any) -> None:
    """把运行期事实（模型预算用量、并发数等）合并进 batches.options。"""
    batch = get_batch(batch_id)
    if not batch:
        return
    merged = dict(batch.get("options") or {})
    merged.update({k: v for k, v in updates.items() if v is not None})
    conn = connect()
    try:
        conn.execute(
            "UPDATE batches SET options_json=?, updated_at=? WHERE batch_id=?",
            (json.dumps(merged, ensure_ascii=False), _now(), batch_id),
        )
    finally:
        conn.close()


def recently_verified_service_ids(days: float) -> set[str]:
    """近期已通过（上传+下载哈希）的服务 ID，用于 ``--skip-recent``。"""
    if days <= 0:
        return set()
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT service_id FROM services WHERE last_verified_at IS NOT NULL"
            " AND last_verified_at>=?",
            (cutoff,),
        ).fetchall()
        return {row["service_id"] for row in rows}
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 统计与导出
# --------------------------------------------------------------------------- #
def _stats(conn: sqlite3.Connection) -> dict:
    def count(table: str) -> int:
        if not _table_exists(conn, table):
            return 0
        return int(conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"])

    stats: dict[str, Any] = {
        "services": count("services"),
        "sequences": count("sequences"),
        "runs": count("runs"),
        "artifacts": count("artifacts"),
        "observations": count("observations"),
    }
    stats["sequences_by_status"] = {
        row["status"]: row["n"]
        for row in conn.execute(
            "SELECT status, COUNT(*) AS n FROM sequences GROUP BY status"
        ).fetchall()
    }
    stats["sequences_by_type"] = {
        row["seq_type"]: row["n"]
        for row in conn.execute(
            "SELECT seq_type, COUNT(*) AS n FROM sequences GROUP BY seq_type"
        ).fetchall()
    }
    stats["runs_by_status"] = {
        row["status"]: row["n"]
        for row in conn.execute("SELECT status, COUNT(*) AS n FROM runs GROUP BY status").fetchall()
    }
    stats["legacy"] = {
        "services": count(LEGACY_SERVICES),
        "sequences": count(LEGACY_SEQUENCES),
    }
    return stats


def stats() -> dict:
    conn = connect()
    try:
        return _stats(conn)
    finally:
        conn.close()


def export_sequences(output_dir: str | Path, service_id: Optional[str] = None) -> dict:
    """从数据库重新导出 JSON（含四列表 markdown），不需要重新规划。"""
    out = Path(output_dir)
    conn = connect()
    try:
        sql = (
            "SELECT s.*, sv.entry_url, sv.domain AS service_domain"
            " FROM sequences s LEFT JOIN services sv ON sv.service_id = s.service_id"
        )
        params: tuple = ()
        if service_id:
            sql += " WHERE s.service_id=?"
            params = (service_id,)
        sql += " ORDER BY sv.domain, s.seq_type, s.version"
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()

    files: list[dict] = []
    prepared: list[tuple[OperationSequence, Any, str]] = []
    for row in rows:
        seq = _row_to_sequence(row)
        seq.site_url = row["entry_url"] or seq.site_url
        seq.domain = row["service_domain"] or seq.domain
        base = f"{_safe_name(seq.domain)}_{seq.seq_type}_v{seq.version}"
        prepared.append((seq, row, base))

    # 同一域名可能有多个服务入口（Step1 明确保留同域不同入口），
    # 只用「域名_类型_版本」命名会互相覆盖、manifest 计数与实际文件对不上。
    # 仅在真的重名时才追加 service_id 后缀，保持既有文件名不变。
    counts: dict[str, int] = {}
    for _, _, base in prepared:
        counts[base] = counts.get(base, 0) + 1

    for seq, row, base in prepared:
        stem = base if counts[base] == 1 else f"{base}_{(seq.service_id or '')[-6:] or 'x'}"
        path = out / f"{stem}.json"
        _write_json(path, seq.to_dict())
        md_path = out / f"{stem}.md"
        md_path.write_text(seq.to_markdown(), encoding="utf-8")
        files.append(
            {
                "file": str(path),
                "markdown": str(md_path),
                "sequence_id": seq.sequence_id,
                "service_id": seq.service_id,
                "seq_type": seq.seq_type,
                "version": seq.version,
                "status": seq.status,
                "is_current": bool(row["is_current"]),
            }
        )

    manifest = {
        "exported_at": _now(),
        "schema_version": SCHEMA_VERSION,
        "db_path": CONFIG["db_path"],
        "count": len(files),
        "files": files,
    }
    _write_json(out / "manifest.json", manifest)
    return manifest


def _safe_name(text: str) -> str:
    return "".join(c if c.isalnum() or c in ".-_" else "_" for c in text)
