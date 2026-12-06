"""T06 回归：并发/调用计数（F12）与文件读取边界（F13）。

覆盖：

1. 模型调用计数改成任务局部：并发线程互不串账，全局 = 各任务之和；
2. 嵌套计数（站点 → 上传/下载）不重复计入；
3. 真实多浏览器并发 + SQLite 同写的本地批量（FixtureServer）：两站同时跑完
   上传+下载，会话全部关闭，单站调用数为 0 且与全局对账一致；
4. 单任务抛普通异常只污染该项，其余项完成；
5. `KeyboardInterrupt` 硬中断保留已完成项，批次标 `interrupted`，恢复可跳过完成项；
6. SQLite 被外部独占锁住时写入会等待并恢复，不丢项；
7. `_looks_like_html` 只读头部 512 字节，不整文件载入；
8. 直链下载按 Content-Length 早拒超大文件；无长度声明时按实际字节拦截；
9. 磁盘余量不足时拒绝落盘；
10. 分块写盘（不使用 `Path.write_bytes`），拒绝时不留 `.part` 残留文件；
11. 流式路径仍遵守 F09：受信 HTML 原文件按哈希通过，不受信 HTML 被拒；
12. 门禁口径：裁剪自测 / 分母不符映射为 `incomplete`（exit 8）；
12. `test_counts` 没有结果行时用 PASS+FAIL 作分母。

运行：python -m training.tests.check_t06
全部本地执行：真实浏览器只连 127.0.0.1，不联网、不调用模型供应商。
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

if __package__ in (None, ""):  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import openpyxl

from training import budget, store
from training import analyzer, browser
from training import executor
from training.analyzer import (
    llm_stats,
    llm_task_counts,
    make_llm_call,
    reset_llm_stats,
)
from training.batch import execute_batch, should_skip_item, write_checkpoint
from training.config import CONFIG, set_output_dir
from training.tests.upload_server import UPLOADS, FixtureServer
from training.train import main as train_main
from training.workflow import main as workflow_main, test_counts

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, fn) -> None:
    try:
        detail = fn()
        RESULTS.append((name, True, detail or ""))
        print(f"[PASS] {name}" + (f" — {detail}" if detail else ""))
    except Exception as exc:  # noqa: BLE001
        RESULTS.append((name, False, f"{type(exc).__name__}: {exc}"))
        print(f"[FAIL] {name} — {type(exc).__name__}: {exc}")


class _Env:
    def __init__(self, prefix: str = "t06-") -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix=prefix)
        self.root = Path(self.tmp.name)
        self.old = dict(CONFIG)

    def __enter__(self):
        set_output_dir(self.root / "out")
        store.init_db()
        return self

    def __exit__(self, *exc):
        CONFIG.clear()
        CONFIG.update(self.old)
        budget.configure(0)
        reset_llm_stats()
        self.tmp.cleanup()


def _xlsx(path: Path, urls: list[str]) -> Path:
    book = openpyxl.Workbook()
    book.active.append(["域名", "URL", "IP", "国家"])
    for index, url in enumerate(urls, start=1):
        book.active.append([f"site{index}.test", url, "127.0.0.1", "本地"])
    book.save(path)
    return path


def _batch(env: _Env, urls: list[str], mode: str = "plan") -> tuple[str, list[dict], Path]:
    run_dir = env.root / "runs" / f"batch-{uuid.uuid4().hex[:6]}"
    run_dir.mkdir(parents=True, exist_ok=True)
    batch_id = store.create_batch(mode, run_dir=str(run_dir))
    store.add_batch_items(
        batch_id,
        [
            {"url": url, "domain": f"site{index}.test", "source_row": index}
            for index, url in enumerate(urls, start=1)
        ],
    )
    return batch_id, store.batch_items(batch_id), run_dir / "batch_checkpoint.json"


def _seed(data: bytes, filename: str = "probe.bin", **flags) -> str:
    fid = uuid.uuid4().hex[:10]
    record = {
        "filename": filename,
        "data": data,
        "size": len(data),
        "uploaded_at": "2026-12-06T00:00:00",
    }
    record.update(flags)
    UPLOADS[fid] = record
    return fid


class _FakeResponse:
    def __init__(self, body: bytes, headers: dict | None = None, status: int = 200) -> None:
        self._body = body
        self.headers = headers or {}
        self.status = status

    def body(self) -> bytes:
        return self._body


class _FakeRequest:
    def __init__(self, response: _FakeResponse) -> None:
        self.response = response

    def get(self, url: str, timeout: int | None = None) -> _FakeResponse:
        return self.response


class _FakeContext:
    def __init__(self, response: _FakeResponse) -> None:
        self.request = _FakeRequest(response)


class _FakeSession:
    """没有 ``context.cookies``：走 response.body() 的分块落盘分支。"""

    def __init__(self, response: _FakeResponse) -> None:
        self.context = _FakeContext(response)


# --------------------------------------------------------------------------- #
# F12：任务局部调用计数
# --------------------------------------------------------------------------- #
def case_task_counts_are_concurrency_safe() -> str:
    old_enabled = CONFIG.get("llm_enabled")
    CONFIG["llm_enabled"] = True
    budget.configure(0)
    reset_llm_stats()
    try:
        with patch.object(analyzer, "_default_llm_call", lambda messages: "{}"):
            call = make_llm_call()
            assert call is not None
            seen: dict[str, dict] = {}
            errors: list[BaseException] = []

            def run(name: str, times: int) -> None:
                try:
                    with llm_task_counts() as counter:
                        for _ in range(times):
                            call([{"role": "user", "content": "x"}])
                        seen[name] = counter.snapshot()
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [
                threading.Thread(target=run, args=(f"task{i}", i + 1)) for i in range(4)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)
        assert not errors, errors
        expected = {f"task{i}": i + 1 for i in range(4)}
        actual = {name: snap["calls"] for name, snap in seen.items()}
        assert actual == expected, f"各任务计数错误: {actual} != {expected}"
        total = llm_stats()["calls"]
        assert total == sum(expected.values()) == 10, f"全局计数 {total} != 10"
        return f"4 线程各 {expected} 次；全局 {total} = 各任务之和"
    finally:
        CONFIG["llm_enabled"] = old_enabled
        reset_llm_stats()


def case_nested_counts_do_not_double_count() -> str:
    old_enabled = CONFIG.get("llm_enabled")
    CONFIG["llm_enabled"] = True
    budget.configure(0)
    reset_llm_stats()
    try:
        with patch.object(analyzer, "_default_llm_call", lambda messages: "{}"):
            call = make_llm_call()
            with llm_task_counts() as site:
                with llm_task_counts() as upload:
                    call([{"role": "user", "content": "u"}])
                with llm_task_counts() as download:
                    call([{"role": "user", "content": "d"}])
                    call([{"role": "user", "content": "d"}])
        assert upload.snapshot()["calls"] == 1, upload.snapshot()
        assert download.snapshot()["calls"] == 2, download.snapshot()
        assert site.snapshot()["calls"] == 3, site.snapshot()
        assert llm_stats()["calls"] == 3, llm_stats()
        return "上传 1 + 下载 2 = 站点 3；全局 3（未重复计入）"
    finally:
        CONFIG["llm_enabled"] = old_enabled
        reset_llm_stats()


def case_real_concurrent_batch_full() -> str:
    with _Env("t06-conc-") as env, FixtureServer() as server:
        urls = [f"{server.base_url}/auto.html", f"{server.base_url}/auto.html?site=2"]
        input_path = _xlsx(env.root / "input.xlsx", urls)
        created, closed, spans = [], [], []
        original = browser.SessionManager

        class TrackingManager(original):  # type: ignore[misc, valid-type]
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self._span = [time.monotonic(), None]
                created.append(self)
                spans.append(self._span)

            def close(self):
                if self._span[1] is None:
                    self._span[1] = time.monotonic()
                    closed.append(self)
                super().close()

        with patch.object(browser, "SessionManager", TrackingManager), \
                contextlib.redirect_stdout(io.StringIO()):
            code = train_main([
                "--mode", "full", "--batch", "--input", str(input_path),
                "--limit", "2", "--concurrency", "2", "--retry", "0", "--delay", "0",
                "--nav-timeout", "30", "--link-timeout", "10", "--download-timeout", "30",
                "--output-dir", str(env.root / "out"),
            ])
        assert code == 0, f"CLI 退出码 {code}"

        batch = store.latest_batch("full") or {}
        batch_id = batch.get("batch_id", "")
        items = store.batch_items(batch_id)
        statuses = {i["entry_url"]: i["status"] for i in items}
        assert set(statuses) == set(urls), statuses
        assert all(status == "downloaded" for status in statuses.values()), statuses
        assert batch.get("status") == "completed", batch.get("status")

        assert len(created) == 2, f"应创建 2 个并发 SessionManager，实际 {len(created)}"
        assert len(closed) == 2, f"关闭 {len(closed)}/2"
        assert all(m.stats()["sessions_alive"] == 0 for m in created), "仍有会话存活"
        assert all(m.stats()["started"] in (True, False) for m in created)
        ended = [s[1] for s in spans]
        assert all(end is not None for end in ended), "有 manager 未记录结束时间"
        overlap = sum(
            1 for i, a in enumerate(spans) for b in spans[i + 1:]
            if a[0] < b[1] and b[0] < a[1]
        )
        assert overlap >= 1, f"两个浏览器的生命周期没有重叠，未证明并发: {spans}"

        summary = json.loads((Path(batch["run_dir"]) / "batch_summary.json")
                             .read_text(encoding="utf-8"))
        accounting = summary.get("llm_accounting") or {}
        assert accounting.get("calls_match") is True, accounting
        assert accounting.get("global_calls_delta") == accounting.get("task_calls_sum") == 0
        assert all((i.get("detail") or {}).get("llm_calls") == 0 for i in items)
        stats = json.loads((Path(batch["run_dir"]) / "batch_stats.json")
                           .read_text(encoding="utf-8"))
        assert (stats["model"].get("accounting") or {}).get("calls_match") is True
        return (
            f"2 站并发完成上传+下载；浏览器重叠 {overlap} 对；"
            f"会话全部关闭；调用对账 0=0"
        )


def case_single_exception_is_isolated() -> str:
    with _Env("t06-exc-") as env:
        urls = ["https://a.test/upload", "https://b.test/upload", "https://c.test/upload"]
        batch_id, items, checkpoint = _batch(env, urls)

        def worker(item: dict, attempt: int) -> dict:
            if item["entry_url"].startswith("https://b."):
                raise RuntimeError("boom")
            return {"status": "planned", "stage": "plan", "detail": {"llm_calls": 0}}

        result = execute_batch(
            store=store, batch_id=batch_id, items=items, worker=worker,
            checkpoint_path=checkpoint, max_attempts=1, retry_delay=0,
        )
        statuses = {i["entry_url"]: i for i in store.batch_items(batch_id)}
        assert statuses["https://a.test/upload"]["status"] == "planned"
        assert statuses["https://c.test/upload"]["status"] == "planned"
        failed = statuses["https://b.test/upload"]
        assert failed["status"] == "failed", failed["status"]
        assert failed["error_code"] == "UNEXPECTED_ERROR", failed["error_code"]
        assert "boom" in (failed["error"] or "")
        assert result["counts"].get("planned") == 2, result["counts"]
        assert result["status"] == "partial", result["status"]
        return "中间项抛异常 → failed/UNEXPECTED_ERROR；其余两项 planned，批次 partial"


def case_keyboard_interrupt_preserves_completed() -> str:
    with _Env("t06-int-") as env:
        urls = ["https://a.test/upload", "https://b.test/upload", "https://c.test/upload"]
        batch_id, items, checkpoint = _batch(env, urls)
        calls: list[str] = []

        def worker(item: dict, attempt: int) -> dict:
            calls.append(item["entry_url"])
            if item["entry_url"].startswith("https://b."):
                raise KeyboardInterrupt
            return {"status": "planned", "stage": "plan", "detail": {}}

        try:
            execute_batch(
                store=store, batch_id=batch_id, items=items, worker=worker,
                checkpoint_path=checkpoint, max_attempts=1, retry_delay=0,
            )
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError("KeyboardInterrupt 应向上抛出，由调用方决定退出")

        assert calls[:2] == urls[:2], calls
        after = {i["entry_url"]: i for i in store.batch_items(batch_id)}
        assert after[urls[0]]["status"] == "planned", after[urls[0]]["status"]
        assert after[urls[1]]["status"] == "running", after[urls[1]]["status"]
        assert after[urls[2]]["status"] == "pending", after[urls[2]]["status"]
        assert (store.get_batch(batch_id) or {}).get("status") == "interrupted"
        assert should_skip_item(after[urls[0]], "plan"), "恢复时应跳过已完成项"
        assert not should_skip_item(after[urls[1]], "plan"), "结果不明的项不能跳过"
        return "硬中断后：已完成项保留 planned、当前项 running、未跑项 pending；批次 interrupted"


def case_sqlite_lock_recovers() -> str:
    with _Env("t06-lock-") as env:
        urls = [f"https://site{i}.test/upload" for i in range(4)]
        batch_id, items, _checkpoint = _batch(env, urls)
        db_path = Path(CONFIG["db_path"])

        errors: list[BaseException] = []

        def writer(index: int) -> None:
            try:
                for _ in range(5):
                    store.update_batch_item(
                        batch_id, urls[index], status="planned", stage="plan", attempts=1,
                    )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(len(urls))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert not errors, errors
        assert all(i["status"] == "planned" for i in store.batch_items(batch_id))

        import sqlite3

        ready = threading.Event()
        release = threading.Event()
        lock_error: list[BaseException] = []

        def hold_lock() -> None:
            # sqlite3 连接只能在本线程使用，所以连接必须在锁线程内创建
            conn = sqlite3.connect(db_path, timeout=15.0)
            conn.isolation_level = None
            try:
                conn.execute("BEGIN EXCLUSIVE")
                ready.set()
                release.wait(5)
                conn.commit()
            except BaseException as exc:  # noqa: BLE001
                lock_error.append(exc)
                ready.set()
            finally:
                conn.close()

        locker = threading.Thread(target=hold_lock, daemon=True)
        locker.start()
        assert ready.wait(5), "没能拿到独占锁"
        assert not lock_error, lock_error
        threading.Timer(0.6, release.set).start()  # 0.6s 后释放，写入应等待而不是失败
        started = time.monotonic()
        try:
            store.update_batch_item(
                batch_id, urls[0], status="failed", stage="lock", attempts=2,
            )
            waited = time.monotonic() - started
        finally:
            release.set()
            locker.join(timeout=10)
        assert not locker.is_alive(), "锁线程没有退出"
        assert 0.2 <= waited < 15, (
            f"写入等待 {waited:.2f}s，超出预期（应等待约 0.6s，或直接失败）"
        )
        assert store.get_batch_item(batch_id, urls[0])["status"] == "failed"
        return f"4 线程并发写无异常；独占锁期间写入等待 {waited:.2f}s 后成功"


# --------------------------------------------------------------------------- #
# F13：文件读取边界
# --------------------------------------------------------------------------- #
def case_html_probe_reads_head_only() -> str:
    with _Env("t06-html-") as env:
        big = env.root / "big-html.bin"
        big.write_bytes(b"<!DOCTYPE html><html><body>error</body></html>" + b"x" * (8 * 1024 * 1024))
        plain = env.root / "plain.bin"
        plain.write_bytes(b"\x00\x01\x02" * (4 * 1024 * 1024))
        with patch.object(Path, "read_bytes", side_effect=AssertionError("禁止整文件载入")):
            assert executor._looks_like_html(big) is True
            assert executor._looks_like_html(plain) is False
        return "8MB HTML 文件判定正确，且全程未调用 read_bytes()"


def case_direct_download_size_cap() -> str:
    with _Env("t06-cap-") as env, FixtureServer() as server:
        from training.browser import SessionManager

        big = b"\x00" * (2 * 1024 * 1024)
        fid = _seed(big, "big.bin")
        target_dir = env.root / "dl"
        with SessionManager() as manager:
            session = manager.open(f"{server.base_url}/auto.html")
            try:
                with patch.object(executor, "MAX_DIRECT_DOWNLOAD_BYTES", 512 * 1024):
                    try:
                        executor.download_direct(
                            session, f"{server.base_url}/dl/{fid}", target_dir,
                        )
                    except executor.InvalidDownloadError as exc:
                        message = exc.message
                    else:
                        raise AssertionError("超过上限的文件必须拒绝")
            finally:
                session.close()
        assert "上限" in message, message
        leftovers = list(target_dir.glob("*")) if target_dir.exists() else []
        assert not leftovers, f"拒绝后不应留下文件: {leftovers}"
        return f"2MB 文件在 512KB 上限下被 Content-Length 早拒（{message[:28]}…），目录无残留"


def case_buffered_path_enforces_actual_size() -> str:
    with _Env("t06-cap2-") as env:
        body = b"z" * (600 * 1024)
        session = _FakeSession(_FakeResponse(body, {"Content-Type": "application/octet-stream"}))
        with patch.object(executor, "MAX_DIRECT_DOWNLOAD_BYTES", 512 * 1024):
            try:
                executor.download_direct(
                    session, "https://example.test/dl/big", env.root / "dl2",
                )
            except executor.InvalidDownloadError as exc:
                message = exc.message
            else:
                raise AssertionError("没有 Content-Length 时也必须按实际字节拦截")
        assert "上限" in message, message
        assert not list((env.root / "dl2").glob("*")), "拒绝后不应留下文件"
        return "无 Content-Length 的 600KB 响应按实际字节拦截（512KB 上限）"


def case_disk_space_precheck() -> str:
    with _Env("t06-disk-") as env:
        session = _FakeSession(
            _FakeResponse(b"a" * (300 * 1024), {"Content-Type": "application/octet-stream"})
        )
        with patch("training.executor.shutil.disk_usage",
                   return_value=SimpleNamespace(free=1024 * 1024)):
            try:
                executor.download_direct(session, "https://example.test/dl/x", env.root / "dl3")
            except executor.DownloadError as exc:
                message = exc.message
            else:
                raise AssertionError("磁盘余量不足时必须拒绝")
        assert "磁盘空间不足" in message, message
        assert not list((env.root / "dl3").glob("*")), "拒绝后不应留下文件"
        return f"可用 1MB / 需要 300KB+预留 → 拒绝（{message[:24]}…）"


def case_direct_download_writes_in_chunks() -> str:
    with _Env("t06-chunk-") as env, FixtureServer() as server:
        from training.browser import SessionManager

        payload = b"chunked-payload-" * 5000
        fid = _seed(payload, "chunked.bin")
        target_dir = env.root / "dl4"
        with SessionManager() as manager:
            session = manager.open(f"{server.base_url}/auto.html")
            try:
                with patch.object(Path, "write_bytes", side_effect=AssertionError("不应整包 write_bytes")):
                    path = executor.download_direct(
                        session, f"{server.base_url}/dl/{fid}", target_dir,
                    )
            finally:
                session.close()
        assert Path(path).read_bytes() == payload
        leftovers = [p.name for p in target_dir.glob("*.part")]
        assert not leftovers, f"不应留下临时文件: {leftovers}"
        return f"分块落盘 {len(payload)} 字节，内容一致，无 .part 残留"


def case_stream_trusted_html_still_works() -> str:
    """F09 × F13：流式路径也要按受信哈希放行原始 HTML，不受信的仍拒绝。"""
    with _Env("t06-html-dl-") as env, FixtureServer() as server:
        from training.browser import SessionManager

        html = b"<!DOCTYPE html><html><body>trusted artifact</body></html>"
        fid = _seed(html, "artifact.html")
        expected = hashlib.sha256(html).hexdigest()
        with SessionManager() as manager:
            session = manager.open(f"{server.base_url}/auto.html")
            try:
                path = executor.download_direct(
                    session, f"{server.base_url}/dl/{fid}?as=html", env.root / "dl5",
                    expected_sha256=expected,
                )
                assert Path(path).read_bytes() == html, "受信 HTML 应原样落盘"
                try:
                    executor.download_direct(
                        session, f"{server.base_url}/dl/{fid}?as=html", env.root / "dl6",
                    )
                except executor.InvalidDownloadError:
                    pass
                else:
                    raise AssertionError("没有受信哈希时 HTML 必须按落地页拒绝")
            finally:
                session.close()
        assert not list((env.root / "dl6").glob("*")), "拒绝后不应留下文件"
        return "受信 HTML 按哈希通过（流式路径）；不受信 HTML 被拒且无残留"




def _limit_with(raw: str | None) -> tuple[int, str]:
    """在隔离的 os.environ 下调用 _read_byte_limit，返回 (值, stderr 文本)。"""
    env = {k: v for k, v in os.environ.items() if k != executor.DOWNLOAD_LIMIT_ENV}
    if raw is not None:
        env[executor.DOWNLOAD_LIMIT_ENV] = raw
    stream = io.StringIO()
    with patch.dict(os.environ, env, clear=True), contextlib.redirect_stderr(stream):
        value = executor._read_byte_limit(
            executor.DOWNLOAD_LIMIT_ENV, executor.DEFAULT_MAX_DIRECT_DOWNLOAD_BYTES
        )
    return value, stream.getvalue()


def case_limit_unset_uses_default() -> str:
    default = executor.DEFAULT_MAX_DIRECT_DOWNLOAD_BYTES
    assert default == 64 * 1024 * 1024, default
    value, err = _limit_with(None)
    assert value == default and err == "", (value, err)
    return f"未设置 → 默认 {default}"


def case_limit_empty_uses_default() -> str:
    default = executor.DEFAULT_MAX_DIRECT_DOWNLOAD_BYTES
    for raw in ("", "   "):
        value, err = _limit_with(raw)
        assert value == default and err == "", (raw, value, err)
    return "空串与纯空白 → 默认（不再被当成 0 关闭上限）"


def case_limit_invalid_uses_default_with_warning() -> str:
    default = executor.DEFAULT_MAX_DIRECT_DOWNLOAD_BYTES
    value, err = _limit_with("abc")
    assert value == default, value
    assert "不是整数" in err and "回落到默认上限" in err, err
    return "abc → 默认 + stderr 告警"


def case_limit_negative_uses_default_with_warning() -> str:
    default = executor.DEFAULT_MAX_DIRECT_DOWNLOAD_BYTES
    value, err = _limit_with("-5")
    assert value == default, value
    assert "为负数" in err, err
    return "-5 → 默认 + stderr 告警"


def case_limit_zero_means_unlimited() -> str:
    value, err = _limit_with("0")
    assert value == 0 and err == "", (value, err)
    return "\"0\" → 0（显式不限）"


def case_limit_positive_kept() -> str:
    value, err = _limit_with("1048576")
    assert value == 1048576 and err == "", (value, err)
    return "1048576 → 原值"


def case_byte_limit_import_survives_bad_env() -> str:
    root = Path(__file__).resolve().parents[2]
    env = dict(os.environ)
    env[executor.DOWNLOAD_LIMIT_ENV] = "abc"
    env["PYTHONUTF8"] = "1"
    proc = subprocess.run(
        [sys.executable, "-c",
         "import training.executor as e; print(e.MAX_DIRECT_DOWNLOAD_BYTES)"],
        cwd=str(root), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"import 崩溃: {proc.returncode}\n{proc.stderr[-800:]}"
        )
    assert proc.stdout.strip() == str(64 * 1024 * 1024), proc.stdout
    assert "不是整数" in proc.stderr, proc.stderr[-400:]
    return "TRAIN_MAX_DOWNLOAD_BYTES=abc 时子进程 import 成功，常量回落 67108864 并告警"

# --------------------------------------------------------------------------- #
# 门禁口径（T07 验收时发现的两个顺手项）
# --------------------------------------------------------------------------- #
def case_partial_suites_are_incomplete() -> str:
    with _Env("t06-gate-") as env:
        out = env.root / "wf"
        with contextlib.redirect_stdout(io.StringIO()):
            code = workflow_main([
                "--mode", "acceptance", "--suites", "none", "--output-dir", str(out),
            ])
        assert code == 8, f"裁剪验收应返回 8（incomplete），实际 {code}"
        summary_path = next(out.glob("*/workflow.json"))
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        assert summary["status"] == "incomplete", summary["status"]
        assert summary["product_release_approved"] is False
        assert any("Partial selftest selection" in x for x in summary["limitations"])
        return "裁剪套件 → status=incomplete / exit 8 / release=false"


def case_test_counts_use_fail_as_denominator() -> str:
    text = "[PASS] a — ok\n[PASS] b — ok\n[FAIL] c — boom\n"
    counts = test_counts(text)
    assert counts == {"passed": 2, "total": 3}, counts
    result_line = "结果: 7/7 通过\n[PASS] x\n"
    assert test_counts(result_line) == {"passed": 7, "total": 7}, test_counts(result_line)
    return "无结果行时 2 PASS + 1 FAIL = 2/3；有结果行时以结果行为准"


def main() -> int:  # noqa: A001 - 与其它 check_*.py 保持一致
    check("F12 并发任务局部计数", case_task_counts_are_concurrency_safe)
    check("F12 嵌套计数不重复", case_nested_counts_do_not_double_count)
    check("F12 真实多浏览器并发批量", case_real_concurrent_batch_full)
    check("F12 单任务异常隔离", case_single_exception_is_isolated)
    check("F12 硬中断保留已完成项", case_keyboard_interrupt_preserves_completed)
    check("F12 SQLite 并发写与锁恢复", case_sqlite_lock_recovers)
    check("F13 HTML 探测只读头部", case_html_probe_reads_head_only)
    check("F13 直链超限早拒", case_direct_download_size_cap)
    check("F13 无长度声明按实际拦截", case_buffered_path_enforces_actual_size)
    check("F13 磁盘余量预检", case_disk_space_precheck)
    check("F13 分块落盘", case_direct_download_writes_in_chunks)
    check("F09 流式路径受信 HTML", case_stream_trusted_html_still_works)
    check("F13 上限：未设置用默认", case_limit_unset_uses_default)
    check("F13 上限：空串用默认", case_limit_empty_uses_default)
    check("F13 上限：非法值告警回落", case_limit_invalid_uses_default_with_warning)
    check("F13 上限：负数告警回落", case_limit_negative_uses_default_with_warning)
    check("F13 上限：0 表示不限", case_limit_zero_means_unlimited)
    check("F13 上限：正整数保留", case_limit_positive_kept)
    check("F13 非法环境变量 import 不崩", case_byte_limit_import_survives_bad_env)
    check("门禁：裁剪套件映射 incomplete", case_partial_suites_are_incomplete)
    check("门禁：FAIL 计入分母", case_test_counts_use_fail_as_denominator)
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n[结果] {passed}/{len(RESULTS)} 通过")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
