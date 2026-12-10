"""Step8 第一阶段自测：批量选择、失败隔离、检查点、恢复与历史保护。

覆盖：

1. 单站/指定列表/上限/仅失败项/跳过近期已验证；
2. 单站异常不中断整批，暂态错误有限重试；
3. 中断后保留检查点，恢复只处理未完成项；
4. 恢复时优先核验并复用旧上传记录，链接失效才重新上传并注明原因；
5. 同站点历史次序表/artifact 不被覆盖；未通过哈希的下载不计为成功。

运行（项目根目录）：

    python -m training.tests.check_batch

本地样例站点真实接收上传，不联网。
"""

from __future__ import annotations

import json
import sys
import tempfile
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import openpyxl

if __package__ in (None, ""):  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from training import store
from training.batch import (
    checkpoint_payload,
    execute_batch,
    parse_targets,
    select_for_batch,
)
from training.browser import SessionManager
from training.config import set_output_dir
from training.errors import InputError
from training.executor import train_upload
from training.tests.upload_server import FixtureServer
from training.train import main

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


def _fresh(tmp: Path) -> Path:
    out = tmp / "out"
    out.mkdir(parents=True, exist_ok=True)
    set_output_dir(out)
    store.init_db()
    return out


def _xlsx(path: Path, urls: list[tuple[str, str]]) -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "清单"
    ws.append(["序号", "域名", "URL", "IP", "国家"])
    for index, (domain, url) in enumerate(urls, start=1):
        ws.append([index, domain, url, "127.0.0.1", "本地"])
    wb.save(path)
    return path


def _latest_run(out: Path) -> Path:
    return sorted((out / "runs").iterdir())[-1]


def _batch_dir(batch: dict) -> Path:
    return Path(batch["run_dir"])


# --------------------------------------------------------------------------- #
# 选择
# --------------------------------------------------------------------------- #
def case_selection_filters(tmp: Path) -> str:
    _fresh(tmp)
    services = [
        {"url": "https://a.example.com", "domain": "a.example.com", "source_row": 2,
         "host": "a.example.com", "original_url": "https://a.example.com"},
        {"url": "https://b.example.com", "domain": "b.example.com", "source_row": 3,
         "host": "b.example.com", "original_url": "https://b.example.com"},
        {"url": "https://c.example.com", "domain": "c.example.com", "source_row": 4,
         "host": "c.example.com", "original_url": "https://c.example.com"},
    ]
    loaded = SimpleNamespace(services=services, source_file="x", sheet="清单")

    selected, skipped, meta = select_for_batch(loaded, store, mode="plan", limit=2)
    assert [s["url"] for s in selected] == ["https://a.example.com", "https://b.example.com"]
    assert meta["unprocessed_by_limit"] == 1

    only = parse_targets("b.example.com, https://c.example.com")
    selected, _, _ = select_for_batch(loaded, store, mode="plan", targets=only)
    assert {s["url"] for s in selected} == {"https://b.example.com", "https://c.example.com"}

    # 精确匹配优先：a.example.com 不能误吃 a.example.com.evil
    extended = services + [{
        "url": "https://a.example.com.evil", "domain": "a.example.com.evil",
        "source_row": 5, "host": "a.example.com.evil",
        "original_url": "https://a.example.com.evil",
    }]
    selected, _, _ = select_for_batch(
        SimpleNamespace(services=extended, source_file="x", sheet="清单"),
        store, mode="plan", targets=["a.example.com"],
    )
    assert [s["url"] for s in selected] == ["https://a.example.com"]
    try:
        select_for_batch(loaded, store, mode="plan", targets=["no-such.example"])
        raise AssertionError("未命中的指定列表应报错")
    except InputError:
        pass

    # 近期已验证：写入 last_verified_at 后应被跳过
    sid = store.upsert_service({"url": "https://a.example.com", "domain": "a.example.com"})
    conn = store.connect()
    try:
        # T21b：不能写死日期——2026-12-03 一旦超过 skip_recent_days=7 的窗口，
        # 这条用例就会从「应跳过」变成「不跳过」，门禁随日历变红。改成相对时间。
        recent = (datetime.now() - timedelta(days=3)).isoformat(timespec="seconds")
        conn.execute("UPDATE services SET last_verified_at=? WHERE service_id=?",
                     (recent, sid))
    finally:
        conn.close()
    selected, skipped, meta = select_for_batch(
        loaded, store, mode="plan", skip_recent_days=7
    )
    assert "https://a.example.com" not in {s["url"] for s in selected}
    assert skipped[0]["skip_reason"] == "RECENTLY_VERIFIED"
    assert meta["skipped_recent"] == 1

    # 仅失败项：从上一批次筛 failed/blocked
    bid = store.create_batch("plan", run_dir=str(tmp / "b"))
    store.add_batch_items(bid, [{"url": s["url"], "domain": s["domain"], "source_row": s["source_row"]}
                                for s in services])
    store.update_batch_item(bid, "https://b.example.com", status="failed", error_code="NETWORK_ERROR")
    store.update_batch_item(bid, "https://c.example.com", status="blocked", error_code="NO_UPLOAD_ENTRY")
    store.finish_batch(bid, "partial")
    selected, _, meta = select_for_batch(loaded, store, mode="plan", only_failed=True)
    assert {s["url"] for s in selected} == {"https://b.example.com", "https://c.example.com"}
    assert meta["source_batch"] == bid
    return "列表/上限/跳过近期/仅失败项均按预期"


# --------------------------------------------------------------------------- #
# 中断与恢复（假 worker，不启浏览器）
# --------------------------------------------------------------------------- #
def case_interrupt_and_resume(tmp: Path) -> str:
    out = _fresh(tmp)
    bid = store.create_batch("plan", run_dir=str(out / "b"))
    store.add_batch_items(bid, [
        {"url": f"https://s{i}.example.com", "domain": f"s{i}.example.com", "source_row": i}
        for i in range(1, 4)
    ])
    checkpoint = out / "b" / "checkpoint.json"

    def first(item, attempt):
        if item["entry_url"].endswith("s2.example.com"):
            raise KeyboardInterrupt
        return {"status": "planned", "stage": "plan"}

    try:
        execute_batch(store=store, batch_id=bid, items=store.batch_items(bid), worker=first,
                      checkpoint_path=checkpoint, max_attempts=2, retry_delay=0, interval=0)
        raise AssertionError("应触发中断")
    except KeyboardInterrupt:
        pass

    assert store.get_batch(bid)["status"] == "interrupted"
    items = {i["entry_url"]: i for i in store.batch_items(bid)}
    assert items["https://s1.example.com"]["status"] == "planned"
    assert items["https://s2.example.com"]["status"] == "running"
    assert items["https://s3.example.com"]["status"] == "pending"
    assert checkpoint.is_file()

    def second(item, attempt):
        return {"status": "planned", "stage": "plan"}

    result = execute_batch(store=store, batch_id=bid, items=store.batch_items(bid),
                           worker=second, checkpoint_path=checkpoint,
                           max_attempts=2, retry_delay=0, interval=0)
    assert result["status"] == "completed"
    assert all(i["status"] == "planned" for i in store.batch_items(bid))
    assert store.get_batch(bid)["status"] == "completed"
    return "中断保留 running/pending；恢复后全部完成"


# --------------------------------------------------------------------------- #
# 真实本地站点：批量规划 + 失败隔离 + 重试 + 恢复
# --------------------------------------------------------------------------- #
def case_plan_batch(tmp: Path, base: str) -> str:
    out = _fresh(tmp)
    xlsx = _xlsx(tmp / "input.xlsx", [
        ("auto.test", base + "/auto.html"),
        ("click.test", base + "/click.html"),
        ("dead.test", "http://127.0.0.1:9/"),
    ])
    rc = main(["--mode", "plan", "--batch", "--input", str(xlsx), "--output-dir", str(out),
               "--limit", "3", "--delay", "0", "--retry", "1", "--retry-delay", "0", "--show", "0"])
    assert rc == 0
    batch = store.latest_batch("plan")
    assert batch["status"] == "partial"
    items = {i["entry_url"].rsplit("/", 1)[-1]: i for i in store.batch_items(batch["batch_id"])}
    by_domain = {i["domain"]: i for i in store.batch_items(batch["batch_id"])}
    assert by_domain["auto.test"]["status"] == "planned"
    assert by_domain["click.test"]["status"] == "planned"
    assert by_domain["dead.test"]["status"] == "failed"
    assert by_domain["dead.test"]["attempts"] == 2
    checkpoint = _batch_dir(batch) / "batch_checkpoint.json"
    assert checkpoint.is_file()
    summary = json.loads((_batch_dir(batch) / "batch_summary.json").read_text(encoding="utf-8"))
    assert summary["batch_id"] == batch["batch_id"] and summary["counts"]["failed"] == 1

    # 记录规划版本，用于验证再次规划不制造重复版本
    conn = store.connect()
    try:
        before = conn.execute("SELECT sequence_id, version, status FROM sequences ORDER BY sequence_id").fetchall()
    finally:
        conn.close()

    # 仅失败项：新建批次只包含 dead.test
    rc = main(["--mode", "plan", "--batch", "--only-failed", "--input", str(xlsx),
               "--output-dir", str(out), "--delay", "0", "--retry", "0", "--show", "0"])
    assert rc == 0
    latest = store.latest_batch("plan")
    assert latest["batch_id"] != batch["batch_id"]
    only_items = store.batch_items(latest["batch_id"])
    assert len(only_items) == 1 and only_items[0]["domain"] == "dead.test"

    # 历史结果不被覆盖：前一批的项仍在，序列数量不因重复规划而增加
    conn = store.connect()
    try:
        after = conn.execute("SELECT sequence_id, version, status FROM sequences ORDER BY sequence_id").fetchall()
    finally:
        conn.close()
    assert [tuple(r) for r in before] == [tuple(r) for r in after]
    assert len(store.batch_items(batch["batch_id"])) == 3
    return "2 成功/1 失败（2 次尝试）；仅失败项新建批次；历史序列未变"


# --------------------------------------------------------------------------- #
# 真实本地站点：恢复时复用旧上传 / 失效后重传
# --------------------------------------------------------------------------- #
def case_resume_reuse_and_reupload(tmp: Path, base: str) -> str:
    out = _fresh(tmp)
    xlsx = _xlsx(tmp / "input.xlsx", [("auto.test", base + "/auto.html")])
    service = {"url": base + "/auto.html", "domain": "auto.test"}

    manager = SessionManager()
    try:
        up = train_upload(service, manager=manager, store=store,
                          run_dir=out / "prep", output_dir=out, link_timeout_ms=8000)
        assert up["status"] == "succeeded", up
        artifact = store.get_artifact(up["artifact_id"])
    finally:
        manager.close()

    # 上次上传完成、下载未做 -> 恢复时应复用
    bid = store.create_batch("full", run_dir=str(out / "runs" / "batch_reuse"))
    store.add_batch_items(bid, [{"url": service["url"], "domain": "auto.test",
                                 "source_row": 2, "service_id": up["service_id"]}])
    store.update_batch_item(bid, service["url"], status="running", stage="uploaded",
                            artifact_id=artifact["artifact_id"], share_url=artifact["share_url"],
                            upload_run_id=up["run_id"], attempts=1)
    before_count = len(store.connect().execute("SELECT 1 FROM artifacts").fetchall())
    rc = main(["--mode", "full", "--batch", "--resume", bid, "--input", str(xlsx),
               "--output-dir", str(out), "--delay", "0", "--retry", "0",
               "--link-timeout", "8", "--download-timeout", "25", "--show", "0"])
    assert rc == 0
    item = store.get_batch_item(bid, service["url"])
    assert item["status"] == "downloaded", item
    assert item["detail"]["reused_artifact"] is True
    assert item["artifact_id"] == artifact["artifact_id"]
    after_count = len(store.connect().execute("SELECT 1 FROM artifacts").fetchall())
    assert after_count == before_count
    assert store.artifact_downloaded(artifact["artifact_id"])

    # 旧链接失效 -> 恢复时重新上传新 artifact，旧记录保留
    bad_run = store.create_run(up["service_id"], mode="upload", seq_type="upload")
    bad_id = store.save_artifact(bad_run, up["service_id"], filename="old.txt", size_bytes=1,
                                 sha256_original="0" * 64, share_url=base + "/s/missing",
                                 storage_policy="anonymous_hosted", note="模拟上次结果不明")
    store.finish_run(bad_run, "succeeded")
    bid2 = store.create_batch("full", run_dir=str(out / "runs" / "batch_reupload"))
    store.add_batch_items(bid2, [{"url": service["url"], "domain": "auto.test",
                                  "source_row": 2, "service_id": up["service_id"]}])
    store.update_batch_item(bid2, service["url"], status="running", stage="uploaded",
                            artifact_id=bad_id, share_url=base + "/s/missing", attempts=1)
    rc = main(["--mode", "full", "--batch", "--resume", bid2, "--input", str(xlsx),
               "--output-dir", str(out), "--delay", "0", "--retry", "0",
               "--link-timeout", "8", "--download-timeout", "25", "--show", "0"])
    assert rc == 0
    item2 = store.get_batch_item(bid2, service["url"])
    assert item2["status"] == "downloaded", item2
    assert item2["artifact_id"] != bad_id
    assert item2["detail"]["reused_artifact"] is False
    assert "旧链接不可用" in item2["detail"]["reupload_reason"]
    assert store.get_artifact(bad_id) is not None
    assert "批次恢复重新上传" in store.get_artifact(item2["artifact_id"])["note"]

    # 近期已验证 -> 新批次直接跳过，不产生新的上传
    rc = main(["--mode", "full", "--batch", "--skip-recent", "7", "--input", str(xlsx),
               "--output-dir", str(out), "--delay", "0", "--show", "0"])
    assert rc == 0
    latest = store.latest_batch("full")
    only = store.batch_items(latest["batch_id"])
    assert len(only) == 1 and only[0]["status"] == "skipped"
    assert only[0]["error_code"] == "RECENTLY_VERIFIED"
    return "复用旧 artifact 不新增文件；失效后新 artifact 且旧记录保留；近期验证跳过"


def case_invalid_download_not_counted(tmp: Path) -> str:
    out = _fresh(tmp)
    bid = store.create_batch("full", run_dir=str(out / "b"))
    store.add_batch_items(bid, [{"url": "https://x.example.com", "domain": "x.example.com",
                                 "source_row": 2}])

    def worker(item, attempt):
        return {"status": "failed", "stage": "download", "error_code": "HASH_MISMATCH",
                "error": "SHA-256 不一致"}

    execute_batch(store=store, batch_id=bid, items=store.batch_items(bid), worker=worker,
                  checkpoint_path=out / "b" / "c.json", max_attempts=2, retry_delay=0)
    item = store.get_batch_item(bid, "https://x.example.com")
    assert item["status"] == "failed"
    assert item["status"] != "downloaded"
    counts = checkpoint_payload(store, bid)["counts"]
    assert counts.get("downloaded", 0) == 0 and counts["failed"] == 1

    # 阻塞状态不重试：max_attempts=3 也只尝试 1 次
    bid2 = store.create_batch("full", run_dir=str(out / "b2"))
    store.add_batch_items(bid2, [{"url": "https://blocked.example.com",
                                  "domain": "blocked.example.com", "source_row": 3}])

    def blocked(item, attempt):
        return {"status": "blocked", "stage": "upload", "error_code": "AUTH_REQUIRED",
                "error": "需要账号"}

    execute_batch(store=store, batch_id=bid2, items=store.batch_items(bid2), worker=blocked,
                  checkpoint_path=out / "b2" / "c.json", max_attempts=3, retry_delay=0)
    item2 = store.get_batch_item(bid2, "https://blocked.example.com")
    assert item2["status"] == "blocked" and item2["attempts"] == 1, item2
    return "哈希失败只记 failed；blocked 不重试"



def case_interrupt_after_upload(tmp: Path, base: str) -> str:
    """上传成功、下载前中断：恢复应复用已上传的 artifact，而不是再传一次。"""
    out = _fresh(tmp)
    xlsx = _xlsx(tmp / "input.xlsx", [("auto.test", base + "/auto.html")])

    import training.executor as executor_module

    original = executor_module.train_download

    def boom(*args, **kwargs):
        raise KeyboardInterrupt

    executor_module.train_download = boom
    try:
        rc = main(["--mode", "full", "--batch", "--input", str(xlsx), "--output-dir", str(out),
                   "--limit", "1", "--delay", "0", "--retry", "0",
                   "--link-timeout", "8", "--download-timeout", "25", "--show", "0"])
    finally:
        executor_module.train_download = original
    assert rc == 130, rc
    batch = store.latest_batch("full")
    assert batch["status"] == "interrupted"
    item = store.batch_items(batch["batch_id"])[0]
    assert item["status"] == "uploaded", item
    assert item["artifact_id"] and item["share_url"]
    before = len(store.connect().execute("SELECT 1 FROM artifacts").fetchall())

    rc = main(["--mode", "full", "--batch", "--resume", batch["batch_id"],
               "--input", str(xlsx), "--output-dir", str(out), "--delay", "0", "--retry", "0",
               "--link-timeout", "8", "--download-timeout", "25", "--show", "0"])
    assert rc == 0
    item = store.get_batch_item(batch["batch_id"], item["entry_url"])
    assert item["status"] == "downloaded", item
    assert item["detail"]["reused_artifact"] is True
    after = len(store.connect().execute("SELECT 1 FROM artifacts").fetchall())
    assert after == before
    return "中断时已留存 uploaded+artifact；恢复复用，未新增文件"


def case_full_batch_stats_dimensions(tmp: Path, base: str) -> str:
    """full 批次也要能按语言/生成来源拆分（此前只有 plan 批次写这两项）。"""
    from training.stats import summarize_batch

    out = _fresh(tmp)
    xlsx = _xlsx(tmp / "input.xlsx", [
        ("auto.test", base + "/auto.html"),
        ("click.test", base + "/click.html"),
    ])
    rc = main(["--mode", "full", "--batch", "--input", str(xlsx), "--output-dir", str(out),
               "--limit", "2", "--delay", "0", "--retry", "0", "--concurrency", "2",
               "--link-timeout", "8", "--download-timeout", "25", "--show", "0"])
    assert rc == 0, rc
    batch = store.latest_batch("full")
    items = store.batch_items(batch["batch_id"])
    assert len(items) == 2 and all(i["status"] == "downloaded" for i in items), items
    for item in items:
        detail = item["detail"]
        assert detail.get("language"), detail
        assert (detail.get("upload") or {}).get("source") in ("rule", "llm"), detail

    stats = summarize_batch(store, batch["batch_id"])
    assert "unknown" not in stats["by_language"], stats["by_language"]
    assert "unknown" not in stats["by_generation_source"], stats["by_generation_source"]

    summary = json.loads((_batch_dir(batch) / "batch_summary.json").read_text(encoding="utf-8"))
    for row in summary["items"]:
        assert row.get("upload_run_id"), row
        assert row.get("download_run_id"), row
    return (f"by_language={list(stats['by_language'])}，"
            f"by_generation_source={list(stats['by_generation_source'])}；摘要含两个 run id")


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
def main_test() -> int:
    tmp_root = Path(tempfile.mkdtemp(prefix="step8_batch_"))
    print(f"[临时目录] {tmp_root}")
    with FixtureServer() as server:
        base = server.base_url
        check("选择：列表/上限/跳过近期/仅失败项", lambda: case_selection_filters(tmp_root))
        check("中断后恢复：检查点与未完成项", lambda: case_interrupt_and_resume(tmp_root))
        check("批量规划：失败隔离、有限重试、历史不覆盖",
              lambda: case_plan_batch(tmp_root, base))
        check("恢复：复用旧上传 / 失效后重传",
              lambda: case_resume_reuse_and_reupload(tmp_root, base))
        check("上传后中断：恢复复用已上传 artifact",
              lambda: case_interrupt_after_upload(tmp_root, base))
        check("full 批次统计：语言/来源非 unknown",
              lambda: case_full_batch_stats_dimensions(tmp_root, base))
        check("未通过哈希的下载不计成功", lambda: case_invalid_download_not_counted(tmp_root))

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
    sys.exit(main_test())
