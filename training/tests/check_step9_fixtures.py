"""Step9 前置：分享链接有效期/暂态失败/状态查询三类 fixture 的自测。

只验证**样例站点本身**的行为，不涉及 Step9 的到期判定逻辑（那部分还没实现）：

1. ``?ttl=N``：分享页 N 秒后 410，下载动作同样 410；TTL 从首次访问起算；
2. ``?fail=once``：首次 503、随后 200，字节不变（用于区分「暂态失败」与「已过期」）；
3. ``/status/<id>``：公开只读查询，不消耗一次性链接、不增加下载次数；
4. 未设 TTL 的链接不会自己过期（避免把「没有到期信息」误判成过期）。

运行（项目根目录）::

    python -m training.tests.check_step9_fixtures

只用标准库 HTTP，不联网、不启动浏览器。
"""

from __future__ import annotations

import json
import sys
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

if __package__ in (None, ""):  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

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


def upload(base: str, data: bytes, name: str = "probe.txt") -> str:
    request = urllib.request.Request(
        base + "/api/upload", data=data, method="POST",
        headers={"X-Filename": quote(name), "Content-Type": "application/octet-stream"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        payload = json.loads(response.read())
    return payload["share_url"].rsplit("/", 1)[-1]


def get(url: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def status(base: str, file_id: str) -> tuple[int, dict]:
    code, body = get(f"{base}/status/{file_id}")
    return code, json.loads(body or b"{}")


def case_ttl_expiry(base: str) -> str:
    data = b"step9 ttl payload"
    file_id = upload(base, data)

    code, _ = get(f"{base}/s/{file_id}?ttl=1")
    assert code == 200, code
    _, info = status(base, file_id)
    assert info["ttl_seconds"] == 1.0 and info["expired"] is False, info
    assert 0 < info["remaining_seconds"] <= 1.0, info

    # TTL 从首次访问起算：过 1.2 秒后分享页与下载动作都应 410
    time.sleep(1.2)
    assert get(f"{base}/s/{file_id}")[0] == 410
    assert get(f"{base}/d/{file_id}?one=1")[0] == 410
    _, after = status(base, file_id)
    assert after["expired"] is True and after["remaining_seconds"] == 0.0, after
    assert after["downloads"] == 0, "过期链接不应产生下载计数"
    return "ttl=1 → 1.2s 后分享页/下载均 410，状态显示 expired"


def case_expiry_does_not_hit_before_deadline(base: str) -> str:
    file_id = upload(base, b"not yet expired")
    code, _ = get(f"{base}/s/{file_id}?ttl=30")
    assert code == 200, code
    assert get(f"{base}/d/{file_id}")[0] == 200, "未到期前下载必须正常"
    _, info = status(base, file_id)
    assert info["expired"] is False and info["downloads"] == 1, info
    return "ttl=30 内下载正常，状态 expired=false"


def case_transient_failure_once(base: str) -> str:
    data = b"retry me"
    file_id = upload(base, data)
    assert get(f"{base}/d/{file_id}?fail=once")[0] == 503, "第一次应 503"
    second, body = get(f"{base}/d/{file_id}?fail=once")
    assert second == 200 and body == data, (second, len(body))
    _, info = status(base, file_id)
    assert info["failed_once"] is True and info["downloads"] == 1, info
    assert info["expired"] is False, "暂态失败不能算过期"
    return "首次 503 → 第二次 200 且字节一致；状态 expired=false"


def case_status_is_read_only(base: str) -> str:
    data = b"one shot"
    file_id = upload(base, data)
    for _ in range(3):
        code, info = status(base, file_id)
        assert code == 200 and info["consumed"] is False, info
        assert info["downloads"] == 0, info
    assert get(f"{base}/d/{file_id}?one=1")[0] == 200
    _, after = status(base, file_id)
    assert after["consumed"] is True and after["one_time"] is True, after
    assert after["downloads"] == 1, after
    assert get(f"{base}/d/{file_id}?one=1")[0] == 410, "一次性链接第二次应 410"
    return "3 次状态查询后 consumed 仍 false、下载次数 0；下载后才置位"


def case_no_ttl_never_expires(base: str) -> str:
    file_id = upload(base, b"stable")
    for _ in range(2):
        _, info = status(base, file_id)
        assert info["ttl_seconds"] is None and info["remaining_seconds"] is None, info
        assert info["expired"] is False, info
    return "未设 TTL → remaining=None、expired=false（不会自造过期）"


def case_unknown_id(base: str) -> str:
    code, info = status(base, "nosuchid12")
    assert code == 404 and info["exists"] is False, (code, info)
    assert get(f"{base}/s/nosuchid12")[0] == 410
    assert get(f"{base}/d/nosuchid12")[0] == 404
    return "未知 id：status 404 / 分享页 410 / 下载 404"


def main() -> int:
    with FixtureServer() as server:
        base = server.base_url
        check("ttl 到期：分享页与下载均 410", lambda: case_ttl_expiry(base))
        check("ttl 未到期：下载正常", lambda: case_expiry_does_not_hit_before_deadline(base))
        check("fail=once：首次 503 后恢复", lambda: case_transient_failure_once(base))
        check("status 只读：不消耗一次性链接", lambda: case_status_is_read_only(base))
        check("未设 TTL 不会过期", lambda: case_no_ttl_never_expires(base))
        check("未知 id 的三种响应", lambda: case_unknown_id(base))

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n结果: {passed}/{len(RESULTS)} 通过")
    if passed != len(RESULTS):
        for name, ok, detail in RESULTS:
            if not ok:
                print(f"  失败: {name} — {detail}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
