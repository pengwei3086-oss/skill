"""Step7 验收自测：次序表回放、失效定位、重训晋级与随机候选池。

覆盖 todo_training.md Step7 的验收点：

1. 停用模型接口后，仅凭已验证的上传/下载次序表完成新文件的上传、下载与哈希校验；
2. 回放使用新测试文件、新浏览器上下文，得到与训练不同的分享链接；
3. 页面改版导致定位失败时，能指出具体失败步骤、把版本标 stale，并保留旧版本与证据；
4. 回放失败不自动改表；显式重训生成独立记录与新版本，通过后才更新当前版本指针；
5. 统一实际传输入口支持指定服务与随机候选池，候选池与最终 service_id 均被记录。

运行（项目根目录）：

    python -m training.tests.check_replay

不联网：样例站点由本地 HTTP 服务提供，真实接收上传并返回可下载的字节。
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import traceback
from pathlib import Path

if __package__ in (None, ""):  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from training import store
from training.browser import SessionManager
from training.config import CONFIG, set_output_dir
from training.errors import (
    InputError,
    NoReplayCandidateError,
    SequenceNotVerifiedError,
)
from training.executor import train_download, train_upload
from training.models import Condition, OperationSequence, OperationStep
from training.replay import (
    _refresh_verified,
    load_sequence_for_replay,
    replay_download,
    replay_upload,
    retrain_service,
    run_transfer,
    select_transfer_service,
)
from training.tests.upload_server import MUTATIONS, UPLOADS, FixtureServer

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


_STORE_SEQ = {"n": 0}


def _new_store(tmp: Path) -> None:
    """每个用例用独立数据库，避免版本号与 stale 状态跨用例累积。"""
    _STORE_SEQ["n"] += 1
    set_output_dir(Path(f"{tmp}_{_STORE_SEQ['n']}"))
    store.init_db()


def _sha(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    digest.update(Path(path).read_bytes())
    return digest.hexdigest()


def _prepare_auto(manager: SessionManager, base: str, tmp: Path) -> dict:
    """真实走一遍训练：规划 → 上传 → 下载校验，得到 verified 双次序表。"""
    _new_store(tmp / "db")
    service = {"url": base + "/auto.html", "domain": "auto.test"}
    up = train_upload(service, manager=manager, store=store,
                      run_dir=tmp / "prep", output_dir=tmp / "db", link_timeout_ms=8000)
    assert up["status"] == "succeeded", up
    art = store.get_artifact(up["artifact_id"])
    down = train_download(service, art, manager=manager, store=store,
                          run_dir=tmp / "prep", output_dir=tmp / "db", timeout_ms=20000)
    assert down["status"] == "succeeded", down
    return {
        "service": service,
        "service_id": up["service_id"],
        "artifact": store.get_artifact(up["artifact_id"]),
        "upload": up,
        "download": down,
    }


def _manual_click_upload(base: str) -> OperationSequence:
    steps = [
        OperationStep(1, "navigate", value="<ENTRY_URL>", timeout_ms=15000),
        OperationStep(2, "upload_file", control_name="文件输入框", selector="#file",
                      value="<TEST_FILE>", timeout_ms=15000),
        OperationStep(3, "click", control_name="Upload file", selector="#upload-btn",
                      timeout_ms=15000),
        OperationStep(4, "wait", timeout_ms=1500,
                      expected=Condition("element_visible", target="#share-link",
                                         timeout_ms=15000, optional=True)),
    ]
    seq = OperationSequence(site_url=base + "/click.html", domain="click.test",
                            seq_type="upload", steps=steps)
    seq.variables = seq.declared_variables()
    return seq


def _prepare_click(manager: SessionManager, base: str, tmp: Path) -> dict:
    _new_store(tmp / "db")
    service = {"url": base + "/click.html", "domain": "click.test"}
    seq = _manual_click_upload(base)
    up = train_upload(service, manager=manager, store=store, sequence=seq,
                      run_dir=tmp / "prep", output_dir=tmp / "db", link_timeout_ms=8000)
    assert up["status"] == "succeeded", up
    art = store.get_artifact(up["artifact_id"])
    down = train_download(service, art, manager=manager, store=store,
                          run_dir=tmp / "prep", output_dir=tmp / "db", timeout_ms=20000)
    assert down["status"] == "succeeded", down
    up_seq = store.current_sequence(up["service_id"], "upload")
    down_seq = store.current_sequence(up["service_id"], "download")
    assert up_seq and up_seq.status == "verified"
    assert down_seq and down_seq.status == "verified"
    return {
        "service": service,
        "service_id": up["service_id"],
        "artifact": store.get_artifact(up["artifact_id"]),
        "upload_seq": up_seq,
    }


# --------------------------------------------------------------------------- #
# 用例
# --------------------------------------------------------------------------- #
def case_replay_without_llm(manager: SessionManager, base: str, tmp: Path) -> str:
    prep = _prepare_auto(manager, base, tmp)
    sid = prep["service_id"]
    baseline = prep["artifact"]

    # 打开「模型开关」并把模型调用改成炸弹：回放一旦走模型就会立刻失败
    import training.analyzer as analyzer

    calls = {"n": 0}
    original = (analyzer.make_llm_call, analyzer._default_llm_call)
    old_enabled = CONFIG.get("llm_enabled")

    def bomb(*args, **kwargs):
        calls["n"] += 1
        raise AssertionError("回放不允许调用模型")

    analyzer.make_llm_call = bomb
    analyzer._default_llm_call = bomb
    CONFIG["llm_enabled"] = True
    try:
        up = replay_upload(sid, "", store=store, manager=manager,
                           run_dir=tmp / "replay", output_dir=tmp / "db")
        assert up["status"] == "succeeded", up
        assert up["share_url"] and up["share_url"] != baseline["share_url"]
        tf_up = up["test_file"]
        assert tf_up["sha256"] != baseline["sha256_original"]

        down = replay_download(
            sid, up["share_url"], tmp / "db",
            store=store, manager=manager, run_dir=tmp / "replay",
            artifact_id=up["artifact_id"],
            expected_sha256=tf_up["sha256"],
            expected_size=tf_up["size_bytes"],
            timeout_ms=25000,
        )
        assert down["status"] == "succeeded", down
        assert calls["n"] == 0, calls
    finally:
        analyzer.make_llm_call, analyzer._default_llm_call = original
        CONFIG["llm_enabled"] = old_enabled

    downloaded = Path(down["downloaded_path"])
    assert downloaded.is_file()
    assert _sha(downloaded) == tf_up["sha256"]
    assert down["download_sha256"] == tf_up["sha256"]
    assert str(downloaded).startswith(str(tmp / "replay"))

    # 训练结果与回放结果分开记录
    conn = store.connect()
    try:
        runs = [dict(r) for r in conn.execute(
            "SELECT mode, status, sequence_id FROM runs ORDER BY started_at"
        )]
        obs = [dict(r) for r in conn.execute(
            "SELECT result FROM observations WHERE kind='replay_result'"
        )]
    finally:
        conn.close()
    modes = [r["mode"] for r in runs]
    assert modes[-2:] == ["replay_upload", "replay_download"], modes
    assert all(r["status"] == "succeeded" for r in runs if r["mode"].startswith("replay"))
    assert len(obs) >= 2, obs

    payloads = [json.loads(o["result"]) for o in obs]
    upload_obs = next(p for p in payloads if p["stage"] == "upload")
    assert upload_obs["training"]["sha256"] == baseline["sha256_original"]
    assert upload_obs["replay"]["sha256"] == tf_up["sha256"]
    assert upload_obs["comparison"]["same_file"] is False
    assert upload_obs["comparison"]["same_share_url"] is False

    # 最后通过的版本仍是 verified 且为当前版本
    up_seq = store.current_sequence(sid, "upload")
    down_seq = store.current_sequence(sid, "download")
    assert up_seq and up_seq.status == "verified"
    assert down_seq and down_seq.status == "verified"
    return (
        f"模型调用 0 次；新文件 {tf_up['size_bytes']}B sha={tf_up['sha256'][:12]}…；"
        f"新链接 {up['share_url'].rsplit('/', 1)[-1]}"
    )


def case_same_file_rejected(manager: SessionManager, base: str, tmp: Path) -> str:
    prep = _prepare_auto(manager, base, tmp)
    sid = prep["service_id"]
    old_file = prep["upload"]["test_file"]["path"]
    res = replay_upload(sid, old_file, store=store, manager=manager,
                        run_dir=tmp / "replay_same", output_dir=tmp / "db")
    assert res["status"] == "failed"
    assert res["error_code"] == "REPLAY_SAME_FILE"
    return "与训练文件字节相同被拒绝（REPLAY_SAME_FILE）"


def case_random_candidate_pool(manager: SessionManager, base: str, tmp: Path) -> str:
    prep = _prepare_auto(manager, base, tmp)
    sid = prep["service_id"]
    up = replay_upload(sid, "", store=store, manager=manager,
                       run_dir=tmp / "replay_pool", output_dir=tmp / "db")
    assert up["status"] == "succeeded", up
    down = replay_download(sid, up["share_url"], tmp / "db", store=store, manager=manager,
                           run_dir=tmp / "replay_pool", artifact_id=up["artifact_id"],
                           expected_sha256=up["test_file"]["sha256"],
                           expected_size=up["test_file"]["size_bytes"], timeout_ms=25000)
    assert down["status"] == "succeeded", down

    rows = store.replay_candidates(since_days=7, min_size=1, storage_policy="anonymous_hosted")
    assert rows and any(r["service_id"] == sid for r in rows), rows

    selection = select_transfer_service(store, random_mode=True, since_days=7,
                                        min_size=1, storage_policy="anonymous_hosted", seed=7)
    assert selection["mode"] == "random"
    assert selection["service_id"] == sid
    assert selection["candidate_count"] >= 1
    assert selection["candidate_pool"][0]["service_id"] == sid
    assert selection["candidate_pool"][0]["size_bytes"] > 0

    # 文件大小条件不满足时不能退回整张清单，必须明确报没有候选
    try:
        select_transfer_service(store, random_mode=True, since_days=7, min_size=10_000_000)
        raise AssertionError("超限大小不应有候选")
    except NoReplayCandidateError:
        pass

    # 未验证的服务不会进入候选池
    other = store.upsert_service({"url": base + "/nolink.html", "domain": "unverified.test"})
    draft = OperationSequence(site_url=base + "/nolink.html", domain="unverified.test",
                              seq_type="upload",
                              steps=[OperationStep(1, "navigate", value="<ENTRY_URL>")])
    draft.variables = draft.declared_variables()
    store.save_sequence(other, draft)
    rows2 = store.replay_candidates(since_days=7, min_size=1)
    assert all(r["service_id"] != other for r in rows2), rows2

    # 最近一次 replay_download 失败 → 必须立即移出候选池（不能被更早的成功掩盖）
    conn = store.connect()
    try:
        with store.transaction(conn):
            conn.execute("UPDATE runs SET status='failed' WHERE run_id=?", (down["run_id"],))
    finally:
        conn.close()
    rows3 = store.replay_candidates(since_days=7, min_size=1)
    assert all(r["service_id"] != sid for r in rows3), rows3
    return f"候选池 {len(rows)} 个；选中 {sid}；未验证/最近回放失败的服务被排除"


def case_refresh_verified_no_promote(tmp: Path) -> str:
    """上传回放只刷新已验证版本，绝不把 generated 改成 verified。"""
    _new_store(tmp / "db_promote")
    sid = store.upsert_service({"url": "http://127.0.0.1:1/gen.html", "domain": "gen.test"})
    draft = OperationSequence(site_url="http://127.0.0.1:1/gen.html", domain="gen.test",
                              seq_type="upload",
                              steps=[OperationStep(1, "navigate", value="<ENTRY_URL>")])
    draft.variables = draft.declared_variables()
    saved = store.save_sequence(sid, draft)
    assert saved.action == "created", saved.action

    seq = store.current_sequence(sid, "upload")
    assert seq is not None and seq.status == "generated", getattr(seq, "status", None)
    after = _refresh_verified(store, seq, sid, "run_fake_upload_only")
    assert after == "generated", after

    row = store.get_sequence(saved.sequence_id)
    assert row is not None and row.status == "generated", getattr(row, "status", None)
    current = store.current_sequence(sid, "upload")
    assert current is not None and current.status == "generated", getattr(current, "status", None)
    return "上传回放不晋级：generated 仍为 generated（无下载/哈希证据）"


def case_explicit_version_and_json(manager: SessionManager, base: str, tmp: Path) -> str:
    prep = _prepare_auto(manager, base, tmp)
    sid = prep["service_id"]
    seq = store.current_sequence(sid, "download")
    assert seq and seq.status == "verified"

    by_version, origin = load_sequence_for_replay(store, sid, "download", version=seq.version)
    assert by_version.version == seq.version and origin["source"] == "database"

    json_path = tmp / "download_seq.json"
    json_path.write_text(seq.to_json(), encoding="utf-8")
    loaded, origin_json = load_sequence_for_replay(
        store, sid, "download", json_path=str(json_path)
    )
    assert origin_json["source"] == "json"
    assert [s.to_dict() for s in loaded.steps] == [s.to_dict() for s in seq.steps]

    # JSON 里声明的状态也必须是 verified：generated 的导出表不能拿来回放
    generated = json.loads(seq.to_json())
    generated["status"] = "generated"
    bad_path = tmp / "download_seq_generated.json"
    bad_path.write_text(json.dumps(generated, ensure_ascii=False), encoding="utf-8")
    try:
        load_sequence_for_replay(store, sid, "download", json_path=str(bad_path))
        raise AssertionError("generated 的 JSON 不应被允许回放")
    except SequenceNotVerifiedError:
        pass

    try:
        load_sequence_for_replay(store, sid, "upload", json_path=str(json_path))
        raise AssertionError("下载 JSON 不应被当作上传次序表")
    except InputError:
        pass

    # 未验证版本不能回放
    draft = OperationSequence(site_url=prep["service"]["url"], domain="auto.test",
                              seq_type="upload",
                              steps=[OperationStep(1, "navigate", value="<ENTRY_URL>")])
    draft.variables = draft.declared_variables()
    saved = store.save_sequence(sid, draft)
    try:
        load_sequence_for_replay(store, sid, "upload", version=saved.version)
        raise AssertionError("generated 版本不应可回放")
    except SequenceNotVerifiedError:
        pass
    return f"按版本 v{seq.version} 与 JSON 加载一致；generated 版本被拒绝"


def case_locator_failure_marks_stale(manager: SessionManager, base: str, tmp: Path) -> str:
    prep = _prepare_click(manager, base, tmp)
    sid = prep["service_id"]
    old_seq = prep["upload_seq"]

    MUTATIONS["click"] = True
    try:
        res = replay_upload(sid, "", store=store, manager=manager,
                            run_dir=tmp / "replay_stale", output_dir=tmp / "db",
                            link_timeout_ms=6000)
    finally:
        MUTATIONS["click"] = False

    assert res["status"] == "stale", res
    step = res["failed_step"]
    assert step.get("step") == 3 and step.get("action") == "click", step
    assert step.get("error_code") == "LOCATOR_NOT_FOUND", step

    row = None
    conn = store.connect()
    try:
        row = dict(conn.execute(
            "SELECT * FROM sequences WHERE sequence_id=?", (old_seq.sequence_id,)
        ).fetchone())
    finally:
        conn.close()
    assert row is not None, "旧版本行不应被删除"
    assert row["status"] == "stale" and row["is_current"] == 0, row
    assert len(json.loads(row["steps_json"])["steps"]) == len(old_seq.steps)
    assert store.current_sequence(sid, "upload") is None

    evidence = Path(res["evidence_dir"]) / "replay-result.json"
    assert evidence.is_file()
    payload = json.loads(evidence.read_text(encoding="utf-8"))
    assert payload["failed_step"]["step"] == 3
    assert payload["sequence"]["status_after"] == "stale"
    return "失败步骤=第3步 click/LOCATOR_NOT_FOUND；旧版本保留并标 stale"


def case_retrain_promotes_only_after_pass(manager: SessionManager, base: str, tmp: Path) -> str:
    prep = _prepare_click(manager, base, tmp)
    sid = prep["service_id"]
    old = prep["upload_seq"]

    MUTATIONS["click"] = True
    try:
        failed = replay_upload(sid, "", store=store, manager=manager,
                               run_dir=tmp / "replay_retrain", output_dir=tmp / "db",
                               link_timeout_ms=6000)
        assert failed["status"] == "stale", failed

        # 失败后没有自动改表，也没有新版本
        versions_before = [r["version"] for r in store.list_sequences(sid) if r["seq_type"] == "upload"]
        assert versions_before == [old.version], versions_before

        retrain = retrain_service(prep["service"], store=store, manager=manager,
                                  run_dir=tmp / "replay_retrain", output_dir=tmp / "db",
                                  link_timeout_ms=8000, download_timeout_ms=25000)
    finally:
        MUTATIONS["click"] = False

    assert retrain["status"] == "succeeded", retrain
    assert retrain["promoted"] is True

    conn = store.connect()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM sequences WHERE service_id=? AND seq_type='upload' ORDER BY version",
            (sid,),
        )]
    finally:
        conn.close()
    assert [r["version"] for r in rows] == [1, 2], rows
    assert rows[0]["status"] == "stale" and rows[0]["is_current"] == 0
    assert rows[1]["status"] == "verified" and rows[1]["is_current"] == 1
    new_steps = json.loads(rows[1]["steps_json"])["steps"]
    assert any(s.get("selector") == "#upload-go" for s in new_steps), new_steps
    assert any(s.get("selector") == "#upload-btn" for s in json.loads(rows[0]["steps_json"])["steps"])

    conn = store.connect()
    try:
        run_modes = [r["mode"] for r in conn.execute(
            "SELECT mode FROM runs WHERE service_id=? ORDER BY started_at", (sid,)
        )]
    finally:
        conn.close()
    assert "retrain_upload" in run_modes and "retrain_download" in run_modes, run_modes
    return f"v1 stale 保留，v2 verified/current；重训运行记录独立（{run_modes[-2:]}）"


def case_unified_transfer(manager: SessionManager, base: str, tmp: Path) -> str:
    prep = _prepare_auto(manager, base, tmp)
    sid = prep["service_id"]
    result = run_transfer(
        store=store, manager=manager, run_dir=tmp / "transfer", output_dir=tmp / "db",
        service_id=sid, link_timeout_ms=8000, download_timeout_ms=25000,
    )
    assert result["status"] == "succeeded", result
    assert result["selection"]["mode"] == "explicit"
    assert result["selection"]["candidate_pool"][0]["service_id"] == sid
    assert result["upload"]["status"] == "succeeded"
    assert result["download"]["status"] == "succeeded"
    assert result["download"]["download_sha256"] == result["upload"]["test_file"]["sha256"]
    assert result["selection"]["sequences"]["upload"]["version"] == \
        store.current_sequence(sid, "upload").version

    # 没有指定服务也没有 --random：不能从整张清单里随便挑
    try:
        select_transfer_service(store)
        raise AssertionError("应要求明确服务或随机模式")
    except InputError:
        pass
    return "指定服务成功；双次序表版本已记录；缺少范围时拒绝"



def case_replay_from_json_files(manager: SessionManager, base: str, tmp: Path) -> str:
    """按明确指定的 JSON 回放（不依赖库里的 is_current 状态）。"""
    prep = _prepare_auto(manager, base, tmp)
    sid = prep["service_id"]
    up_seq = store.current_sequence(sid, "upload")
    down_seq = store.current_sequence(sid, "download")
    up_json = tmp / "upload_plan.json"
    down_json = tmp / "download_plan.json"
    up_json.write_text(up_seq.to_json(), encoding="utf-8")
    down_json.write_text(down_seq.to_json(), encoding="utf-8")

    up = replay_upload(sid, "", store=store, manager=manager,
                       run_dir=tmp / "replay_json", output_dir=tmp / "db",
                       json_path=str(up_json), link_timeout_ms=8000)
    assert up["status"] == "succeeded", up
    assert up["sequence"]["origin"] == "json"

    down = replay_download(
        sid, up["share_url"], tmp / "db",
        store=store, manager=manager, run_dir=tmp / "replay_json",
        json_path=str(down_json),
        artifact_id=up["artifact_id"],
        expected_sha256=up["test_file"]["sha256"],
        expected_size=up["test_file"]["size_bytes"],
        timeout_ms=25000,
    )
    assert down["status"] == "succeeded", down
    assert down["sequence"]["origin"] == "json"
    assert down["download_sha256"] == up["test_file"]["sha256"]
    return f"JSON 上传/下载回放均成功（v{up_seq.version}/{down_seq.version}）"



def case_retrain_failure_keeps_pointer(manager: SessionManager, base: str, tmp: Path) -> str:
    """重训上传成功、下载失败时，新版本只能是候选，不能成为当前版本。"""
    prep = _prepare_click(manager, base, tmp)
    sid = prep["service_id"]
    old = prep["upload_seq"]

    MUTATIONS["click"] = True
    try:
        failed = replay_upload(sid, "", store=store, manager=manager,
                               run_dir=tmp / "replay_retrain_fail", output_dir=tmp / "db",
                               link_timeout_ms=6000)
        assert failed["status"] == "stale", failed
    finally:
        MUTATIONS["click"] = False

    import training.executor as executor_module

    original = executor_module.train_download
    executor_module.train_download = lambda *a, **k: {
        "status": "failed", "error_code": "HASH_MISMATCH", "error": "simulated",
        "elapsed": 0.0,
    }
    try:
        retrain = retrain_service(prep["service"], store=store, manager=manager,
                                  run_dir=tmp / "replay_retrain_fail", output_dir=tmp / "db",
                                  link_timeout_ms=8000, download_timeout_ms=25000)
    finally:
        executor_module.train_download = original

    assert retrain["status"] == "failed", retrain
    assert retrain["promoted"] is False

    conn = store.connect()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM sequences WHERE service_id=? AND seq_type='upload' ORDER BY version",
            (sid,),
        )]
    finally:
        conn.close()
    assert rows[0]["status"] == "stale" and rows[0]["is_current"] == 0
    assert rows[1]["status"] == "generated" and rows[1]["is_current"] == 0, rows
    assert store.current_sequence(sid, "upload") is None
    assert old.version == 1 and rows[0]["version"] == 1
    return "重训下载失败：v2 仅 generated/is_current=0，指针未更新"


def case_retrain_same_steps_new_version(tmp: Path) -> str:
    """重训即便生成完全相同的步骤，也必须新建版本，不能把 stale 旧行改回 verified。"""
    _new_store(tmp / "db_same_steps")
    sid = store.upsert_service({"url": "http://127.0.0.1:1/same.html", "domain": "same.test"})

    def build() -> OperationSequence:
        seq = OperationSequence(
            site_url="http://127.0.0.1:1/same.html", domain="same.test", seq_type="upload",
            status="verified",
            steps=[OperationStep(1, "navigate", value="<ENTRY_URL>")],
        )
        seq.variables = seq.declared_variables()
        return seq

    first = store.save_sequence(sid, build())
    assert first.action == "created", first.action
    store.mark_sequence_verified(first.sequence_id, run_id="run_seed")
    store.mark_sequence_stale(first.sequence_id, "页面改版：第 2 步定位失败")
    assert store.get_sequence(first.sequence_id).status == "stale"

    again = store.save_sequence(sid, build())
    assert again.action == "created", again.action
    assert again.version == first.version + 1, (first.version, again.version)

    old = store.get_sequence(first.sequence_id)
    assert old.status == "stale", old.status
    assert "stale" in (old.note or "") or "页面改版" in (old.note or ""), old.note
    new = store.get_sequence(again.sequence_id)
    assert new.status == "generated", new.status
    return f"stale v{first.version} 保留，新版本 v{again.version} 待验证"


def case_export_same_domain_no_overwrite(tmp: Path) -> str:
    """同域不同入口导出不能互相覆盖（文件名重名时追加 service 后缀）。"""
    _new_store(tmp / "db_export")
    a = store.upsert_service({"url": "https://example.com/a", "domain": "example.com"})
    b = store.upsert_service({"url": "https://example.com/b", "domain": "example.com"})
    for sid, path in ((a, "https://example.com/a"), (b, "https://example.com/b")):
        seq = OperationSequence(site_url=path, domain="example.com", seq_type="upload",
                                steps=[OperationStep(1, "navigate", value="<ENTRY_URL>")])
        seq.variables = seq.declared_variables()
        store.save_sequence(sid, seq)

    out = tmp / "export_same_domain"
    manifest = store.export_sequences(out)
    assert manifest["count"] == 2, manifest["count"]
    jsons = list(out.glob("*.json"))
    jsons = [p for p in jsons if p.name != "manifest.json"]
    assert len(jsons) == 2, [p.name for p in out.glob("*")]
    ids = {json.loads(p.read_text(encoding="utf-8"))["service_id"] for p in jsons}
    assert ids == {a, b}, ids
    return f"同域 2 份计划各自落盘：{[p.stem for p in jsons]}"


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
def main() -> int:
    tmp_root = Path(tempfile.mkdtemp(prefix="step7_replay_"))
    print(f"[临时目录] {tmp_root}")
    with FixtureServer() as server:
        base = server.base_url
        manager = SessionManager()
        try:
            check("停用模型：新文件上传+下载+哈希一致",
                  lambda: case_replay_without_llm(manager, base, tmp_root))
            check("回放拒绝复用训练文件", lambda: case_same_file_rejected(manager, base, tmp_root))
            check("随机候选池只含回放通过的服务",
                  lambda: case_random_candidate_pool(manager, base, tmp_root))
            check("按版本/JSON 加载已验证次序表",
                  lambda: case_explicit_version_and_json(manager, base, tmp_root))
            check("上传回放不把 generated 升为 verified",
                  lambda: case_refresh_verified_no_promote(tmp_root))
            check("重训相同步骤也生成新版本",
                  lambda: case_retrain_same_steps_new_version(tmp_root))
            check("同域不同入口导出不互相覆盖",
                  lambda: case_export_same_domain_no_overwrite(tmp_root))
            check("页面改版：定位失败步骤与 stale 标记",
                  lambda: case_locator_failure_marks_stale(manager, base, tmp_root))
            check("显式重训：通过后才更新当前版本",
                  lambda: case_retrain_promotes_only_after_pass(manager, base, tmp_root))
            check("重训失败不更新当前版本指针",
                  lambda: case_retrain_failure_keeps_pointer(manager, base, tmp_root))
            check("按指定 JSON 回放上传与下载",
                  lambda: case_replay_from_json_files(manager, base, tmp_root))
            check("统一实际传输入口", lambda: case_unified_transfer(manager, base, tmp_root))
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
