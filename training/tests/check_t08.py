"""T08 回归：分享链接误提取与 artifact 可用性（F-07-01）。

背景：R2-2 实测发现 `https://www.sharequik.com/filemail-alternative`、
`https://swiftsend.io/en/compare/filemail` 被当成分享页，其中后者还让站点被判成
`PAYMENT_REQUIRED`；同时未通过校验的候选链接被写进 `artifacts.share_url`，
污染 `latest_*` 与回放挑选。

覆盖：

1. 营销/对比路径（`/compare/`、`/alternative`）直接排除；
2. 同一地址若带测试文件 token → 不算营销排除（避免把真分享页误杀）；
3. 同页同时出现营销链接与真分享链接 → 只选真链接（营销链接进 rejected）；
4. 无 token/文件名的营销页即使最后一段像随机串，也不是强候选；
5. `latest_artifact` 不返回未校验（`share_url` 为空）的记录；
6. `latest_artifact` 不返回需账号/验证码/付费的记录，但正常匿名记录照常返回。

运行：python -m training.tests.check_t08
全部本地执行：不启浏览器、不联网。
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

if __package__ in (None, ""):  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from training import store
from training.config import CONFIG, set_output_dir
from training.executor import (
    _exclusion_reason,
    _strong_signal,
    extract_share_links,
)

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
    """临时输出目录 + CONFIG 还原。"""

    def __init__(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="t08-")
        self.root = Path(self.tmp.name)
        self.old = dict(CONFIG)

    def __enter__(self):
        set_output_dir(self.root)
        return self

    def __exit__(self, *exc):
        CONFIG.clear()
        CONFIG.update(self.old)
        self.tmp.cleanup()


class _FakeFrame:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def evaluate(self, _script: str):
        return self._payload


class _FakePage:
    def __init__(self, url: str, items: list[dict]) -> None:
        self.url = url
        self.frames = [_FakeFrame({"url": url, "items": items})]


class _FakeSession:
    """只提供 extract_share_links 需要的 page.url / page.frames。"""

    def __init__(self, url: str, items: list[dict]) -> None:
        self.page = _FakePage(url, items)


TOKEN = "48121330f1ba32c3"
FILENAME = "probe_train_A_20261207.txt"


# --------------------------------------------------------------------------- #
# 1–4：链接过滤


def case_marketing_paths_excluded() -> str:
    entry = "https://swiftsend.io/"
    cases = [
        "https://swiftsend.io/en/compare/filemail",
        "https://www.sharequik.com/filemail-alternative",
        "https://x.test/features/secure-transfer",
        "https://x.test/app/download",
    ]
    for url in cases:
        reason = _exclusion_reason(url, entry)
        assert reason, f"营销页未被排除: {url}"
        assert "营销" in reason, f"排除理由不对: {url} -> {reason}"
    return f"{len(cases)} 个营销/对比地址全部按营销页排除"


def case_marketing_path_with_token_allowed() -> str:
    url = "https://x.test/compare/48121330f1ba32c3/file"
    reason = _exclusion_reason(url, "https://x.test/", token=TOKEN, filename=FILENAME)
    assert "营销" not in reason, f"带 token 的地址被误杀: {reason}"
    assert _strong_signal(url, token=TOKEN, filename=FILENAME, source="anchor"), "带 token 应为强候选"
    return "带测试文件 token 的地址不被营销规则排除"


def case_mixed_page_picks_real_link() -> str:
    page = "https://sharequik.com/s/AbC123xyz"
    items = [
        {"raw": "https://sharequik.com/filemail-alternative", "source": "anchor"},
        {"raw": "https://sharequik.com/en/compare/filemail", "source": "anchor"},
        {"raw": "https://sharequik.com/s/AbC123xyz", "source": "readonly_input"},
    ]
    session = _FakeSession(page, items)
    picked, rejected = extract_share_links(
        session, entry_url="https://sharequik.com/", token=TOKEN, filename=FILENAME
    )
    assert picked, "应选出真分享链接"
    assert len(picked) == 1, [c.url for c in picked]
    assert picked[0].url.endswith("/s/AbC123xyz"), picked[0].url
    rejected_urls = {r.get("resolved") or r.get("raw") for r in rejected}
    assert any("alternative" in (u or "") for u in rejected_urls), rejected_urls
    assert any("compare" in (u or "") for u in rejected_urls), rejected_urls
    return "营销链接进 rejected，只选 /s/AbC123xyz"


def case_marketing_not_strong_without_token() -> str:
    url = "https://x.test/compare/filemail"
    assert not _strong_signal(url, token="", filename="", source="anchor"), "营销页不应是强候选"
    # 同样的「随机串结尾」但不在营销路径上，仍可作强候选（避免一刀切）
    ok = "https://x.test/s/AbC123xyz"
    assert _strong_signal(ok, token="", filename="", source="anchor"), "正常分享路径应通过"
    return "营销页非强候选；/s/<token> 不受影响"


# --------------------------------------------------------------------------- #
# 5–6：latest_* 只返回可用记录


def _setup() -> str:
    """建库 + 建服务，返回 service_id（artifacts 对 runs/services 有外键）。"""
    store.init_db(backup_history=False)
    return store.upsert_service({"url": "https://t08.test", "domain": "t08.test"})


def _save(sid: str, policy: str, share_url: str, run_id: str) -> str:
    store.create_run(service_id=sid, mode="upload", run_id=run_id)
    return store.save_artifact(
        run_id,
        service_id=sid,
        filename=FILENAME,
        size_bytes=2048,
        sha256_original=TOKEN,
        share_url=share_url,
        storage_policy=policy,
        note="t08",
    )


def case_latest_skips_unverified() -> str:
    with _Env():
        sid = _setup()
        _save(sid, "unknown", "", "run_t08_a")                      # 未校验：share_url 已置空
        _save(sid, "anonymous_hosted", "https://x.test/s/first1", "run_t08_b")
        latest = store.latest_artifact(sid)
        assert latest, "应返回可用记录"
        assert latest["share_url"] == "https://x.test/s/first1", latest
        assert latest["artifact_id"], latest
    return "share_url 为空的未校验记录不参与 latest"


def case_latest_skips_blocked_policies() -> str:
    with _Env():
        sid = _setup()
        _save(sid, "anonymous_hosted", "https://x.test/s/ok1", "run_t08_c")
        _save(sid, "payment_required", "https://x.test/compare/filemail", "run_t08_d")
        _save(sid, "captcha_required", "https://x.test/s/blocked2", "run_t08_e")
        latest = store.latest_artifact(sid)
        assert latest and latest["share_url"] == "https://x.test/s/ok1", latest
        training_like = store.latest_training_artifact(sid)
        assert training_like and training_like["share_url"] == "https://x.test/s/ok1", training_like
    return "付费/验证码记录被跳过，匿名记录仍是 latest"


def main() -> int:
    check("F-07-01 营销路径直接排除", case_marketing_paths_excluded)
    check("F-07-01 带 token 不被误杀", case_marketing_path_with_token_allowed)
    check("F-07-01 同页只选真链接", case_mixed_page_picks_real_link)
    check("F-07-01 营销页无强证据", case_marketing_not_strong_without_token)
    check("F-07-01 未校验记录不进 latest", case_latest_skips_unverified)
    check("F-07-01 阻断记录不进 latest", case_latest_skips_blocked_policies)
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n[结果] {passed}/{total} 通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
