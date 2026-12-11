"""Q02 自测：序列包冻结/摘要/变量/链接/版本/哈希/人工介入的正反例。

运行（项目根目录，不联网用本地 fixture 完成一次完整 V1→V2）：

    python -m training.tests.check_sequence_package
    python -m training.tests.check_sequence_package --demo-out <私有证据目录>

覆盖：
1. 摘要只随执行内容变化，不把时间/状态/备注当作步骤变化；
2. 冻结后改步骤 → PACKAGE_TAMPERED；改 sequence_id/version → PACKAGE_VERSION_CHANGED；
3. 缺必需变量 → MISSING_VARIABLE（启动前拒绝）；
4. 复用历史链接 → REPLAY_REUSED_LINK；
5. 下载哈希/字节不符 → HASH_MISMATCH / SIZE_MISMATCH；
6. B 与 A 相同 → SAME_AS_A（冻结与回放两层）；旧下载文件/历史目录 → DOWNLOAD_DIR_INVALID；
7. 人工介入 → 只能记 assisted V1，不能晋升 V2；
8. 本地 fixture 真实跑通 冻结→V1(A)→V2(B)，下载哈希一致，记录写入 validation.json。
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
import tempfile
import traceback
from pathlib import Path

if __package__ in (None, ""):  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from training import sequence_package as pkg
from training import store
from training.browser import SessionManager
from training.config import set_output_dir
from training.executor import train_download, train_upload
from training.models import Condition, OperationSequence, OperationStep
from training.replay import replay_download, replay_upload
from training.tests.upload_server import FixtureServer

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, fn) -> None:
    try:
        detail = fn()
        RESULTS.append((name, True, detail or ""))
        print(f"[PASS] {name}" + (f" — {detail}" if detail else ""))
    except Exception as exc:  # noqa: BLE001
        RESULTS.append((name, False, f"{type(exc).__name__}: {exc}"))
        print(f"[FAIL] {name} — {type(exc).__name__}: {exc}")
        traceback.print_exc(limit=3)


def _sha(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _expect_error(code: str, fn) -> str:
    try:
        fn()
    except pkg.PackageError as exc:
        assert exc.code == code, f"错误码 {exc.code} != {code}: {exc.message}"
        return exc.message
    raise AssertionError(f"期望抛 {code}，实际没有报错")


def _seq(seq_type: str, *, sequence_id: str = "", version: int = 0) -> OperationSequence:
    if seq_type == "upload":
        steps = [
            OperationStep(1, "navigate", value="<ENTRY_URL>", timeout_ms=15000),
            OperationStep(2, "upload_file", selector="#file", value="<TEST_FILE>", timeout_ms=15000),
            OperationStep(3, "click", selector="#send", timeout_ms=15000),
            OperationStep(4, "extract_link", value="SHARE_URL", timeout_ms=15000),
        ]
        seq = OperationSequence(
            site_url="https://pkg.test", domain="pkg.test", seq_type="upload",
            steps=steps, sequence_id=sequence_id or "seq_pkgtest_upload_v1", version=version or 1,
        )
    else:
        steps = [
            OperationStep(1, "navigate", value="<SHARE_URL>", timeout_ms=15000),
            OperationStep(2, "download", selector="#dl", params={"save_to": "DOWNLOAD_DIR"},
                          timeout_ms=30000),
            OperationStep(3, "verify", expected=Condition(
                "hash_matches", value="<ORIGINAL_SHA256>", timeout_ms=10000)),
        ]
        seq = OperationSequence(
            site_url="https://pkg.test", domain="pkg.test", seq_type="download",
            steps=steps, sequence_id=sequence_id or "seq_pkgtest_download_v1", version=version or 1,
        )
    seq.variables = seq.declared_variables()
    seq.status = "verified"
    return seq


def _contents(a_sha: str, b_sha: str, size: int = 2048) -> dict:
    return {
        "A": {"name": "A_2048.txt", "size_bytes": size, "sha256": a_sha},
        "B": {"name": "B_2048.txt", "size_bytes": size, "sha256": b_sha},
    }


def _freeze(tmp: Path) -> tuple[Path, dict, str, str]:
    package = tmp / "package"
    pkg.write_sequence_files(package, _seq("upload"), _seq("download"))
    a_sha = "a" * 64
    b_sha = "b" * 64
    manifest = pkg.freeze_package(
        package, seq_no=999, entry_url="https://pkg.test",
        contents=_contents(a_sha, b_sha), old_share_urls=["https://pkg.test/f/OLDTOKEN"],
    )
    return package, manifest, a_sha, b_sha


# --------------------------------------------------------------------------- #
# 纯契约用例
# --------------------------------------------------------------------------- #
def case_digest_ignores_runtime_metadata(tmp: Path) -> str:
    seq = _seq("upload")
    first = pkg.sequence_digest(seq)
    seq.created_at = "2030-01-01T00:00:00"
    seq.verified_at = "2030-01-01T00:00:00"
    seq.last_passed_at = "2030-01-01T00:00:00"
    seq.status = "generated"
    seq.note = "运行时间变化不应改变可执行摘要"
    assert pkg.sequence_digest(seq) == first
    seq.steps[2].selector = "#send-v2"
    assert pkg.sequence_digest(seq) != first
    return "时间/状态/备注不变；步骤改动改变摘要"


def case_freeze_and_verify_positive(tmp: Path) -> str:
    package, manifest, _, _ = _freeze(tmp)
    report = pkg.verify_frozen(package)
    assert report["ok"] and report["combined_digest"] == manifest["freeze"]["combined_digest"]
    assert manifest["level"] == "V0"
    assert (package / "manifest.json").is_file()
    return "双表摘要一致，初始等级 V0"


def case_tampered_steps_rejected(tmp: Path) -> str:
    package, _, _, _ = _freeze(tmp)
    data = json.loads((package / "upload.json").read_text(encoding="utf-8"))
    data["steps"][2]["selector"] = "#send-modified"
    (package / "upload.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return _expect_error("PACKAGE_TAMPERED", lambda: pkg.verify_frozen(package))


def case_version_change_rejected(tmp: Path) -> str:
    package, _, _, _ = _freeze(tmp)
    data = json.loads((package / "download.json").read_text(encoding="utf-8"))
    data["sequence_id"] = data["sequence_id"].replace("_v1", "_v2")
    data["version"] = 2
    (package / "download.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return _expect_error("PACKAGE_VERSION_CHANGED", lambda: pkg.verify_frozen(package))


def case_missing_variable_rejected() -> str:
    msg = _expect_error(
        "MISSING_VARIABLE",
        lambda: pkg.require_variables("download", {"SHARE_URL": "https://pkg.test/f/x"}),
    )
    assert "DOWNLOAD_DIR" in msg
    pkg.require_variables(
        "upload", {"ENTRY_URL": "https://pkg.test", "TEST_FILE": "a.txt", "SHARE_URL": "x"}
    )
    return msg


def case_old_link_rejected(tmp: Path) -> str:
    package, manifest, a_sha, _ = _freeze(tmp)
    return _expect_error(
        "REPLAY_REUSED_LINK",
        lambda: pkg.evaluate_record(
            manifest, mode="A", run_upload="run_up", run_download="run_down",
            artifact_id="art_1", share_url="https://pkg.test/f/OLDTOKEN",
            test_sha256=a_sha, test_size=2048, download_sha256=a_sha,
            download_size=2048, download_dir=str(tmp / "dl-a"), assisted=False,
            sequence_check=pkg.verify_frozen(package),
        ),
    )


def case_hash_mismatch_rejected(tmp: Path) -> str:
    package, manifest, a_sha, b_sha = _freeze(tmp)
    return _expect_error(
        "HASH_MISMATCH",
        lambda: pkg.evaluate_record(
            manifest, mode="B", run_upload="run_up", run_download="run_down",
            artifact_id="art_1", share_url="https://pkg.test/f/NEWTOKEN",
            test_sha256=b_sha, test_size=2048, download_sha256="c" * 64,
            download_size=2048, download_dir=str(tmp / "dl-b"), assisted=False,
            sequence_check=pkg.verify_frozen(package),
        ),
    )


def case_b_same_as_a_rejected(tmp: Path) -> str:
    package = tmp / "package-same"
    pkg.write_sequence_files(package, _seq("upload"), _seq("download"))
    return _expect_error(
        "SAME_AS_A",
        lambda: pkg.freeze_package(
            package, seq_no=999, entry_url="https://pkg.test",
            contents=_contents("d" * 64, "d" * 64),
        ),
    )


def case_assisted_only_v1(tmp: Path) -> str:
    package, manifest, a_sha, b_sha = _freeze(tmp)
    record = pkg.evaluate_record(
        manifest, mode="A", run_upload="run_up", run_download="run_down",
        artifact_id="art_1", share_url="https://pkg.test/f/NEWA",
        test_sha256=a_sha, test_size=2048, download_sha256=a_sha,
        download_size=2048, download_dir=str(tmp / "dl-assisted"), assisted=True,
        interventions=["手动点击了下载按钮"], sequence_check=pkg.verify_frozen(package),
    )
    assert record["level"] == "V1" and record["assisted"] is True
    _expect_error(
        "ASSISTED_NOT_V2",
        lambda: pkg.evaluate_record(
            manifest, mode="B", run_upload="run_up", run_download="run_down",
            artifact_id="art_2", share_url="https://pkg.test/f/NEWB",
            test_sha256=b_sha, test_size=2048, download_sha256=b_sha,
            download_size=2048, download_dir=str(tmp / "dl-assisted-b"), assisted=True,
            sequence_check=pkg.verify_frozen(package),
        ),
    )
    return "assisted 记 V1；B 回放有人工介入时拒绝 V2"


def case_old_download_file_rejected(tmp: Path) -> str:
    old_dir = tmp / "old-download"
    old_dir.mkdir(parents=True, exist_ok=True)
    (old_dir / "A_2048.txt").write_bytes(b"old file")
    _expect_error("DOWNLOAD_DIR_INVALID", lambda: pkg.ensure_fresh_download_dir(old_dir))
    _expect_error(
        "DOWNLOAD_DIR_INVALID",
        lambda: pkg.check_download_dir_independent(old_dir, previous_dirs=[str(old_dir)]),
    )
    return "非空目录/历史目录均拒绝，防止旧下载文件冒充本次"


def case_replanned_or_table_modified_rejected(tmp: Path) -> str:
    package, manifest, a_sha, _ = _freeze(tmp)
    base = dict(
        mode="A", run_upload="run_up", run_download="run_down", artifact_id="art_1",
        share_url="https://pkg.test/f/NEWA", test_sha256=a_sha, test_size=2048,
        download_sha256=a_sha, download_size=2048, download_dir=str(tmp / "dl-x"),
        assisted=False, sequence_check=pkg.verify_frozen(package),
    )
    _expect_error("REPLANNED_NOT_V2", lambda: pkg.evaluate_record(manifest, replanned=True, **base))
    _expect_error(
        "TABLE_MODIFIED_NOT_V2", lambda: pkg.evaluate_record(manifest, table_modified=True, **base)
    )
    return "重新规划/改表均拒绝"


# --------------------------------------------------------------------------- #
# 本地完整示例：fixture 上真实 V1(A) → 冻结 → V2(B)
# --------------------------------------------------------------------------- #
def case_local_end_to_end(manager: SessionManager, base: str, tmp: Path, demo_out: Path | None) -> str:
    """冻结双表 → V1(A) → V2(B)，复用真实 replay，不走模型。"""
    db_dir = tmp / "db"
    set_output_dir(db_dir)
    store.init_db()
    service = {"url": base + "/auto.html", "domain": "auto.test"}
    up = train_upload(service, manager=manager, store=store, run_dir=tmp / "prep",
                      output_dir=db_dir, link_timeout_ms=8000)
    assert up["status"] == "succeeded", up
    art = store.get_artifact(up["artifact_id"])
    down = train_download(service, art, manager=manager, store=store,
                          run_dir=tmp / "prep", output_dir=db_dir, timeout_ms=20000)
    assert down["status"] == "succeeded", down
    service_id = up["service_id"]
    up_seq = store.current_sequence(service_id, "upload")
    down_seq = store.current_sequence(service_id, "download")
    assert up_seq and down_seq and up_seq.status == "verified" and down_seq.status == "verified"

    package = tmp / "package-e2e"
    up_seq.status = "generated"
    down_seq.status = "generated"
    pkg.write_sequence_files(package, up_seq, down_seq)
    a_path = Path(up["test_file"]["path"])
    a_sha = str(up["test_file"]["sha256"])
    b_path = tmp / "B_2048.txt"
    b_bytes = (b"B-round independent replay fixture data. " * 100)[:2048]
    b_path.write_bytes(b_bytes)
    b_sha = _sha(b_path)
    assert b_sha != a_sha
    manifest = pkg.freeze_package(
        package, seq_no=999, entry_url=service["url"],
        contents={
            "A": {"name": a_path.name, "size_bytes": a_path.stat().st_size, "sha256": a_sha},
            "B": {"name": b_path.name, "size_bytes": b_path.stat().st_size, "sha256": b_sha},
        },
        old_share_urls=[art["share_url"]],
    )
    # V1：A 上传 → 本次新链接 → 下载 → A 哈希（V1 明确允许同训练文件）
    up1 = replay_upload(service_id, str(a_path), store=store, manager=manager,
                        run_dir=tmp / "v1", sequence=pkg.load_sequence_file(package / "upload.json", "upload"),
                        allow_same_file=True, link_timeout_ms=8000)
    assert up1["status"] == "succeeded", up1
    down1 = replay_download(
        service_id, up1["share_url"], artifact_id=up1["artifact_id"],
        expected_sha256=a_sha, expected_size=a_path.stat().st_size,
        store=store, manager=manager, run_dir=tmp / "v1",
        sequence=pkg.load_sequence_file(package / "download.json", "download"), timeout_ms=25000,
    )
    assert down1["status"] == "succeeded", down1
    assert Path(down1["downloaded_path"]).read_bytes() == a_path.read_bytes()
    rec1 = pkg.evaluate_record(
        manifest, mode="A", run_upload=up1["run_id"], run_download=down1["run_id"],
        artifact_id=up1["artifact_id"], share_url=up1["share_url"],
        test_sha256=a_sha, test_size=a_path.stat().st_size,
        download_sha256=down1["download_sha256"], download_size=down1["download_size"],
        download_dir=str(Path(down1["downloaded_path"]).parent),
        assisted=False, sequence_check=pkg.verify_frozen(package),
    )
    # V1 通过后才把包内 status 改为 verified；摘要不覆盖 status，冻结值不变。
    for name, seq_type in (("upload.json", "upload"), ("download.json", "download")):
        data = json.loads((package / name).read_text(encoding="utf-8"))
        data["status"] = "verified"
        (package / name).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    pkg.verify_frozen(package)
    pkg.record_validation(package, rec1)
    assert pkg.load_manifest(package)["level"] == "V1"

    # V2：冻结双表 + 新 B + 新上下文 + 新链接
    up2 = replay_upload(service_id, str(b_path), store=store, manager=manager,
                        run_dir=tmp / "v2", sequence=pkg.load_sequence_file(package / "upload.json", "upload"),
                        link_timeout_ms=8000)
    assert up2["status"] == "succeeded", up2
    assert up2["share_url"] != up1["share_url"]
    down2 = replay_download(
        service_id, up2["share_url"], artifact_id=up2["artifact_id"],
        expected_sha256=b_sha, expected_size=b_path.stat().st_size,
        store=store, manager=manager, run_dir=tmp / "v2",
        sequence=pkg.load_sequence_file(package / "download.json", "download"), timeout_ms=25000,
    )
    assert down2["status"] == "succeeded", down2
    assert Path(down2["downloaded_path"]).read_bytes() == b_path.read_bytes()
    manifest = pkg.load_manifest(package)
    rec2 = pkg.evaluate_record(
        manifest, mode="B", run_upload=up2["run_id"], run_download=down2["run_id"],
        artifact_id=up2["artifact_id"], share_url=up2["share_url"],
        test_sha256=b_sha, test_size=b_path.stat().st_size,
        download_sha256=down2["download_sha256"], download_size=down2["download_size"],
        download_dir=str(Path(down2["downloaded_path"]).parent),
        assisted=False, sequence_check=pkg.verify_frozen(package),
    )
    pkg.record_validation(package, rec2)
    validation = pkg.write_validation_file(package)
    final = pkg.load_manifest(package)
    assert final["level"] == "V2", final["level"]
    assert final["assisted"] is False

    if demo_out:
        demo_out.mkdir(parents=True, exist_ok=True)
        for name in ("manifest.json", "upload.json", "download.json", "validation.json"):
            shutil.copy2(package / name, demo_out / name)
        (demo_out / "README.txt").write_text(
            "本地 fixture 完整示例：A→V1→冻结→B→V2，下载文件字节/SHA-256 与本次文件一致。\n"
            "生成命令：python -m training.tests.check_sequence_package --demo-out <本目录>\n",
            encoding="utf-8",
        )
    return (
        f"V1 sha={a_sha[:12]}…；V2 sha={b_sha[:12]}…；"
        f"validation={validation.name} level={final['level']}"
    )


# --------------------------------------------------------------------------- #
def main() -> int:
    demo_out = None
    if "--demo-out" in sys.argv:
        idx = sys.argv.index("--demo-out")
        demo_out = Path(sys.argv[idx + 1])
    tmp_root = Path(tempfile.mkdtemp(prefix="q02_package_"))
    print(f"[临时目录] {tmp_root}")

    pure = [
        ("摘要不把时间/状态算成步骤变化", case_digest_ignores_runtime_metadata),
        ("冻结+校验正常包", case_freeze_and_verify_positive),
        ("冻结后改步骤被拒", case_tampered_steps_rejected),
        ("冻结后改版本被拒", case_version_change_rejected),
        ("缺必需变量启动前拒绝", lambda _: case_missing_variable_rejected()),
        ("复用历史链接被拒", case_old_link_rejected),
        ("下载哈希不符被拒", case_hash_mismatch_rejected),
        ("B 与 A 相同被拒", case_b_same_as_a_rejected),
        ("旧下载文件/历史目录被拒", case_old_download_file_rejected),
        ("人工介入只能记 assisted V1", case_assisted_only_v1),
        ("重新规划/改表被拒", case_replanned_or_table_modified_rejected),
    ]
    for i, (name, fn) in enumerate(pure):
        check(name, lambda fn=fn, i=i: fn(tmp_root / f"pure{i}"))

    with FixtureServer() as server:
        manager = SessionManager()
        try:
            check("本地 fixture 冻结→V1(A)→V2(B)",
                  lambda: case_local_end_to_end(manager, server.base_url, tmp_root, demo_out))
        finally:
            manager.close()

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n结果: {passed}/{total} 通过")
    if passed != total:
        for name, ok, detail in RESULTS:
            if not ok:
                print(f"  失败: {name} — {detail}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())