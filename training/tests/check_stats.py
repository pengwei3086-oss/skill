"""Step8 第二阶段自测：日志脱敏、模型预算、有限并发、统计口径。

覆盖：

1. 日志行格式（时间：模块：run_id：service_id：阶段：状态：信息）与脱敏；
2. 模型预算的上限、拒绝计数与异常；
3. ``execute_batch`` 并发执行、逐任务独立 worker、异常隔离、检查点；
4. 统计口径：分子分母、成功率、按语言/错误/来源拆分、成本标注；
5. ``--mode stats`` 能从数据库重算同一份统计。

运行（项目根目录）::

    python -m training.tests.check_stats

全部使用临时目录与假 worker，不联网、不启动浏览器。
"""

from __future__ import annotations

import json
import sys
import tempfile
import traceback
from pathlib import Path

if __package__ in (None, ""):  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from training import runlog, store
from training.batch import checkpoint_payload, execute_batch
from training.budget import ModelBudget, configure
from training.config import set_output_dir
from training.errors import ModelBudgetExceeded
from training.stats import render_markdown, summarize_batch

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


# --------------------------------------------------------------------------- #
# 1. 日志与脱敏
# --------------------------------------------------------------------------- #
def test_mask_text() -> str:
    raw = (
        "key sk-abcdef1234567890 cookie=sessionid123 "
        "authorization: Bearer eyJhbGciOiJIUzI1NiJ9 token=abc123 "
        "normal text stays"
    )
    masked = runlog.mask_text(raw)
    assert "sk-abcdef" not in masked, masked
    assert "sessionid123" not in masked, masked
    assert "eyJhbGci" not in masked, masked
    assert "abc123" not in masked, masked
    assert "normal text stays" in masked
    return "4 类凭据均被替换，普通文本保留"


def test_mask_edge_cases() -> str:
    """真实日志里出现过的边界形态：只抹敏感段，别把普通文字吃掉。"""
    probes = [
        ("JSON 引号值", '{"api_key": "abcdEFGH12345678"}', ["abcdEFGH12345678"]),
        ("Authorization Basic", "Authorization: Basic dXNlcjpwYXNzd29yZA==",
         ["dXNlcjpwYXNzd29yZA"]),
        ("全角冒号", "token：abc123456", ["abc123456"]),
        ("无协议头分享链接", "link www.hostize.com/s/HwAiEypiG4", ["HwAiEypiG4", "/s/"]),
        ("大写 scheme", "HTTPS://files.example.test/s/UPPERTOKEN", ["UPPERTOKEN"]),
        ("代理账号", "proxy user:pass@10.0.0.1:8080", ["pass"]),
        ("Bearer", "authorization: Bearer eyJhbGciOiJIUzI1NiJ9", ["eyJhbGciOiJIUzI1NiJ9"]),
        ("cookie=", "cookie=sessionid123", ["sessionid123"]),
    ]
    for name, raw, secrets in probes:
        masked = runlog.mask_text(raw)
        for secret in secrets:
            assert secret not in masked, f"{name} 泄漏 {secret}: {masked}"
    # 链接只留主机，普通文本/文件名/模块路径不动
    masked = runlog.mask_text("token=abc normal text stays run.txt training.data_interface.md")
    assert masked == "token=*** normal text stays run.txt training.data_interface.md", masked
    # 带账号的 URL 也要去掉 user:pass
    url = runlog.mask_url("https://user:pass@files.example.test/s/T?token=x")
    assert "user" not in url and "pass" not in url, url
    assert "files.example.test" in url, url
    return f"{len(probes)} 种形态无泄漏；普通文本/文件名保留"


def test_mask_url() -> str:
    url = "https://files.example.test/s/SYNTHETIC-SHARE-TOKEN?token=secret123"
    masked = runlog.mask_url(url)
    assert "files.example.test" in masked
    assert "SYNTHETIC-SHARE-TOKEN" not in masked and "secret123" not in masked, masked
    assert runlog.mask_url("not-a-url") == "***"
    return masked


def test_runlog_format(tmp: Path) -> str:
    path = tmp / "logs" / "batch.log"
    logger = runlog.RunLog(path, echo=False, jsonl=True)
    line = logger.emit(
        "batch", "succeeded", "上传完成 share=https://x.com/s/abc123 token=zzz",
        run_id="batch_1", service_id="srv_1", stage="upload",
    )
    parts = line.split("：")
    assert len(parts) == 7, parts
    assert parts[1] == "batch" and parts[2] == "batch_1" and parts[3] == "srv_1"
    assert parts[4] == "upload" and parts[5] == "succeeded"
    assert "abc123" not in line and "zzz" not in line, line
    assert path.is_file()
    assert path.with_suffix(".jsonl").is_file()
    record = json.loads(path.with_suffix(".jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert record["run_id"] == "batch_1" and "abc123" not in record["message"]
    return line


# --------------------------------------------------------------------------- #
# 2. 模型预算
# --------------------------------------------------------------------------- #
def test_budget() -> str:
    budget = ModelBudget(2)
    assert budget.try_acquire() and budget.try_acquire()
    assert not budget.try_acquire()
    snap = budget.snapshot()
    assert snap["used"] == 2 and snap["rejected"] == 1 and snap["remaining"] == 0
    try:
        budget.acquire_or_raise()
    except ModelBudgetExceeded as exc:
        assert "预算" in exc.message
    else:  # pragma: no cover
        raise AssertionError("超限时应抛 ModelBudgetExceeded")
    unlimited = ModelBudget(0)
    assert all(unlimited.try_acquire() for _ in range(5))
    assert unlimited.snapshot()["unlimited"] is True
    return "上限/拒绝/不限三种情况符合预期"


def test_llm_wrapper_budget() -> str:
    """make_llm_call 必须先扣预算再调用；超限抛错供 _try_llm 降级。"""
    from training import analyzer
    from training.config import CONFIG

    old_enabled = CONFIG.get("llm_enabled")
    old_call = analyzer._default_llm_call
    try:
        analyzer._default_llm_call = lambda messages: "{}"
        CONFIG["llm_enabled"] = True
        configure(1)
        analyzer.reset_llm_stats()
        call = analyzer.make_llm_call()
        assert call([{"role": "user", "content": "x"}]) == "{}"
        try:
            call([{"role": "user", "content": "y"}])
        except ModelBudgetExceeded:
            pass
        else:  # pragma: no cover
            raise AssertionError("第二次调用应被预算拒绝")
        stats = analyzer.llm_stats()
        assert stats["calls"] == 1 and stats["budget_rejected"] == 1, stats
        return "调用计数 1，超限拒绝 1"
    finally:
        analyzer._default_llm_call = old_call
        CONFIG["llm_enabled"] = old_enabled
        configure(0)


# --------------------------------------------------------------------------- #
# 3. 并发执行
# --------------------------------------------------------------------------- #
def test_concurrent_batch(tmp: Path) -> str:
    out = _fresh(tmp / "conc")
    batch_id = store.create_batch("plan", options={"valid_input": 4}, run_dir=str(out / "runs" / "b1"))
    urls = [f"https://s{i}.example.com" for i in range(1, 5)]
    store.add_batch_items(batch_id, [{"url": u, "domain": u.split("//")[1], "source_row": i}
                                     for i, u in enumerate(urls, start=1)])
    items = store.batch_items(batch_id)

    created: list[str] = []
    closed: list[str] = []

    def factory():
        worker_id = f"w{len(created) + 1}"
        created.append(worker_id)

        def worker(item: dict, attempt: int) -> dict:
            if item["entry_url"].endswith("s3.example.com"):
                raise RuntimeError("模拟单站崩溃")
            return {"status": "planned", "stage": "plan", "service_id": "srv_x"}

        def closer() -> None:
            closed.append(worker_id)

        return worker, closer

    log_path = out / "logs" / "batch.log"
    logger = runlog.RunLog(log_path, echo=False, jsonl=True)
    result = execute_batch(
        store=store, batch_id=batch_id, items=items, worker_factory=factory,
        checkpoint_path=out / "runs" / "b1" / "batch_checkpoint.json",
        max_attempts=1, interval=0.0, concurrency=2, logger=logger,
    )
    by_url = {i["entry_url"]: i for i in store.batch_items(batch_id)}
    assert result["concurrency"] == 2
    assert by_url["https://s3.example.com"]["status"] == "failed"
    assert by_url["https://s3.example.com"]["error_code"] == "UNEXPECTED_ERROR"
    assert by_url["https://s1.example.com"]["status"] == "planned"
    assert sorted(closed) == sorted(created) and len(created) == 4, (created, closed)
    assert store.get_batch(batch_id)["status"] == "partial"
    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert any("模拟单站崩溃" in line for line in lines)
    assert any("：start：" in line for line in lines)
    return f"4 项并发执行，1 项异常隔离，写入 {len(lines)} 行日志"


# --------------------------------------------------------------------------- #
# 4. 统计口径
# --------------------------------------------------------------------------- #
def _seed_batch(out: Path) -> str:
    batch_id = store.create_batch(
        "full",
        options={"valid_input": 156, "in_scope": 3, "selected": 3},
        run_dir=str(out / "runs" / "stat"),
    )
    urls = ["https://ok.test", "https://half.test", "https://bad.test"]
    store.add_batch_items(batch_id, [
        {"url": urls[0], "domain": "ok.test", "source_row": 1},
        {"url": urls[1], "domain": "half.test", "source_row": 2},
        {"url": urls[2], "domain": "bad.test", "source_row": 3},
    ])
    service_ids = {u: store.upsert_service({"url": u, "domain": u.split("//")[1],
                                            "language": "en"}) for u in urls}

    # 成功项：run + artifact + 下载哈希一致
    up_run = store.create_run(service_id=service_ids[urls[0]], mode="upload")
    store.finish_run(up_run, "succeeded")
    art = store.save_artifact(
        up_run, service_id=service_ids[urls[0]], filename="a.txt", size_bytes=2048,
        sha256_original="a" * 64, share_url="https://ok.test/s/1",
    )
    store.record_download(art, "a.txt", "a" * 64)
    store.update_batch_item(
        batch_id, urls[0], status="downloaded", stage="download", attempts=1,
        service_id=service_ids[urls[0]], upload_run_id=up_run, artifact_id=art,
        share_url="https://ok.test/s/1",
        detail_json=json.dumps({"observation": {"language": "en"},
                                "upload": {"source": "rule", "steps": 5},
                                "llm_calls": 0}, ensure_ascii=False),
    )

    # 只上传未下载：artifact 已写入但 download_sha256 为空
    up2 = store.create_run(service_id=service_ids[urls[1]], mode="upload")
    store.finish_run(up2, "succeeded")
    art2 = store.save_artifact(
        up2, service_id=service_ids[urls[1]], filename="b.txt", size_bytes=2048,
        sha256_original="b" * 64, share_url="https://half.test/s/2",
    )
    store.update_batch_item(
        batch_id, urls[1], status="uploaded", stage="upload", attempts=1,
        service_id=service_ids[urls[1]], upload_run_id=up2, artifact_id=art2,
        share_url="https://half.test/s/2",
        detail_json=json.dumps({"observation": {"language": "zh"},
                                "upload": {"source": "llm", "steps": 6},
                                "llm_calls": 2}, ensure_ascii=False),
    )

    # 失败项：哈希不符
    store.update_batch_item(
        batch_id, urls[2], status="failed", stage="download", attempts=2,
        service_id=service_ids[urls[2]], error_code="HASH_MISMATCH",
        error="下载文件 SHA-256 不一致",
        detail_json=json.dumps({"observation": {"language": "zh"},
                                "upload": {"source": "rule", "steps": 4},
                                "llm_calls": 0}, ensure_ascii=False),
        started_at="2026-12-04T10:00:00",
        finished_at="2026-12-04T10:00:30",
    )
    store.finish_batch(batch_id, "partial")
    return batch_id


def test_stats(tmp: Path) -> str:
    out = _fresh(tmp / "stats")
    batch_id = _seed_batch(out)
    stats = summarize_batch(store, batch_id)
    m = stats["metrics"]
    assert m["valid_input"]["value"] == 156 and m["valid_input"]["unit"].startswith("URL")
    assert m["attempted"]["value"] == 3
    assert m["planned"]["value"] == 3, m["planned"]
    assert m["upload_completed"]["value"] == 2, m["upload_completed"]
    assert m["download_hash_passed"]["value"] == 1, m["download_hash_passed"]
    assert m["failed"]["value"] == 1 and m["blocked"]["value"] == 0
    assert m["download_hash_passed"]["denominator"] == 2
    assert stats["rates"]["end_to_end_rate"] == round(1 / 3, 4)
    assert stats["by_language"]["zh"]["attempted"] == 2
    assert stats["by_error_code"] == {"HASH_MISMATCH": 1}
    assert stats["by_generation_source"]["llm"]["attempted"] == 1
    assert stats["model"]["calls"] == 2
    assert stats["model"]["cost"] == "unknown"
    md = render_markdown(stats)
    assert "下载哈希通过" in md and "156" in md
    return "分子分母、成功率、语言/错误/来源拆分与成本标注均符合口径"


def test_stats_mode_cli(tmp: Path) -> str:
    from training.train import main

    out = _fresh(tmp / "cli")
    batch_id = _seed_batch(out)
    rc = main(["--mode", "stats", "--resume", batch_id, "--output-dir", str(out)])
    assert rc == 0, rc
    run_dir = out / "runs" / "stat"
    files = list(run_dir.glob("batch_stats_*.json"))
    assert files, "未写出统计 JSON"
    payload = json.loads(files[0].read_text(encoding="utf-8"))
    assert payload["batch_id"] == batch_id
    assert payload["metrics"]["download_hash_passed"]["value"] == 1
    return f"CLI 重算并写出 {files[0].name}"


def test_checkpoint_counts(tmp: Path) -> str:
    out = _fresh(tmp / "chk")
    batch_id = store.create_batch("plan", run_dir=str(out / "runs" / "c"))
    store.add_batch_items(batch_id, [{"url": "https://a.test", "domain": "a.test", "source_row": 1}])
    payload = checkpoint_payload(store, batch_id)
    assert payload["counts"]["pending"] == 1
    assert payload["items"][0]["entry_url"] == "https://a.test"
    # 摘要里的 run 字段与 DB 同名：恢复/追溯不用再从 artifact 多查一跳
    store.update_batch_item(batch_id, "https://a.test", status="uploaded",
                            upload_run_id="run_up_1", download_run_id="run_down_1")
    item = checkpoint_payload(store, batch_id)["items"][0]
    assert item["upload_run_id"] == "run_up_1", item
    assert item["download_run_id"] == "run_down_1", item
    return "检查点计数、明细与 upload/download run 字段可读"


# --------------------------------------------------------------------------- #
def main() -> int:
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        check("日志脱敏：文本", test_mask_text)
        check("日志脱敏：边界形态", test_mask_edge_cases)
        check("日志脱敏：URL", test_mask_url)
        check("日志格式与落盘", lambda: test_runlog_format(tmp))
        check("模型调用预算", test_budget)
        check("模型调用包装：先扣预算", test_llm_wrapper_budget)
        check("有限并发与异常隔离", lambda: test_concurrent_batch(tmp))
        check("批次统计口径", lambda: test_stats(tmp))
        check("--mode stats 重算", lambda: test_stats_mode_cli(tmp))
        check("检查点计数", lambda: test_checkpoint_counts(tmp))
        runlog.close()
        configure(0)

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n[结果] {passed}/{len(RESULTS)} 通过")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
