"""Step5 自测用的本地「文件托管」服务。

不是一个 mock：它真的接收上传的字节、保存到内存，并在分享页上提供文件名、
只读链接框和下载入口，用来验证执行器「提交 → 提取链接 → 新上下文复核」全链路。

只在 127.0.0.1 上监听，测试结束即关闭。
"""

from __future__ import annotations

import http.server
import json
import re
import socketserver
import threading
import time
import uuid
from datetime import datetime
from urllib.parse import quote, unquote, urlparse

UPLOADS: dict[str, dict] = {}

#: 测试用「页面改版」开关：打开后对应页面的控件 id 变化，用于验证回放失效检测
MUTATIONS: dict[str, bool] = {}


def _expired(record: dict) -> bool:
    """``?ttl=N`` 设的截止时间是否已过；没设 TTL 的链接永不过期（Step9 前置）。"""
    deadline = record.get("ttl_deadline")
    return deadline is not None and time.monotonic() >= deadline


def _remaining(record: dict) -> float | None:
    deadline = record.get("ttl_deadline")
    if deadline is None:
        return None
    return max(0.0, deadline - time.monotonic())


def _page(title: str, body: str, script: str = "") -> bytes:
    html = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>{title}</title>
<style>body{{font-family:system-ui;margin:24px;max-width:720px}} .ad{{color:#bbb;font-size:12px}}</style>
</head><body>
<nav><a href="/help">Help</a> · <a href="/terms">Terms</a> · <a href="/login">Log in</a> ·
<a href="https://doubleclick.net/ad?utm_source=x">Sponsored</a></nav>
<h1>{title}</h1>
{body}
<script>{script}</script>
</body></html>"""
    return html.encode("utf-8")


UPLOAD_JS = r"""
async function sbUpload(file) {
  const status = document.getElementById('status');
  status.textContent = 'Uploading...';
  const res = await fetch('/api/upload', {
    method: 'POST',
    headers: {'X-Filename': encodeURIComponent(file.name), 'Content-Type': 'application/octet-stream'},
    body: file
  });
  if (!res.ok) { status.textContent = 'Upload failed'; return; }
  const data = await res.json();
  SHOW_LINK(data);
}
function SHOW_LINK(data) {
  const box = document.getElementById('result');
  box.style.display = 'block';
  const abs = new URL(data.share_url, location.href).href;
  document.getElementById('share-link').value = abs;
  document.getElementById('share-anchor').href = data.share_url;
  document.getElementById('share-anchor').textContent = 'Share link';
  document.getElementById('meta').textContent = data.filename + ' · ' + data.size + ' bytes';
}
"""


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "Step5Fixture/1.0"

    def log_message(self, *args) -> None:  # noqa: D401 - 静默
        pass

    # ---- 工具 ----
    def _send(self, body: bytes, status: int = 200, ctype: str = "text/html; charset=utf-8",
              extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload: dict, status: int = 200) -> None:
        self._send(json.dumps(payload).encode("utf-8"), status, "application/json")

    def _base(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    # ---- GET ----
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        query = dict(
            item.split("=", 1) for item in parsed.query.split("&") if "=" in item
        )

        if path in ("/", "/index.html", "/auto.html"):
            file_id_attr = "file2" if MUTATIONS.get("auto") else "file"
            body = f"""
<input type="file" id="{file_id_attr}" name="file">
<p id="status"></p>
<div id="result" style="display:none">
  <label>Share link <input type="text" id="share-link" readonly></label>
  <p><a id="share-anchor" href="#">Share link</a></p>
  <p id="meta"></p>
</div>
<a class="ad" href="/ads/promo">Advertisement</a>
<a href="javascript:void(0)">Do nothing</a>
"""
            script = UPLOAD_JS + f"""
document.getElementById('{file_id_attr}').addEventListener('change', function () {{
  if (this.files.length) sbUpload(this.files[0]);
}});
"""
            return self._send(_page("Anonymous file drop", body, script))

        if path == "/click.html":
            button_id = "upload-go" if MUTATIONS.get("click") else "upload-btn"
            body = f"""
<input type="file" id="file" name="file">
<button type="button" id="{button_id}">Upload file</button>
<p id="status"></p>
<div id="result" style="display:none">
  <input type="text" id="share-link" readonly>
  <a id="share-anchor" href="#">Share link</a>
  <p id="meta"></p>
</div>
"""
            script = UPLOAD_JS + f"""
document.getElementById('{button_id}').addEventListener('click', function () {{
  const f = document.getElementById('file').files[0];
  if (f) sbUpload(f); else document.getElementById('status').textContent = 'Choose a file first';
}});
"""
            return self._send(_page("Upload with button", body, script))

        if path == "/form.html":
            body = """
<form id="upload-form" method="post" action="/api/upload-form" enctype="multipart/form-data">
  <input type="file" id="file" name="file">
  <button type="submit" id="submit-btn">Upload</button>
</form>
"""
            return self._send(_page("Classic form upload", body))

        if path == "/nolink.html":
            body = """
<input type="file" id="file" name="file">
<button type="button" id="upload-btn">Upload file</button>
<p id="status">Ready</p>
"""
            script = UPLOAD_JS + """
document.getElementById('upload-btn').addEventListener('click', async function () {
  const f = document.getElementById('file').files[0];
  if (!f) return;
  const res = await fetch('/api/upload', {method: 'POST',
    headers: {'X-Filename': encodeURIComponent(f.name)}, body: f});
  document.getElementById('status').textContent = res.ok ? 'Upload complete' : 'Failed';
});
"""
            return self._send(_page("Upload without link", body, script))

        if path == "/ambiguous.html":
            body = """
<input type="file" name="file">
<input type="file" name="file">
<button type="button" id="upload-btn">Upload</button>
"""
            return self._send(_page("Ambiguous file inputs", body))

        if path == "/login.html":
            body = """
<p>Sign in to continue. An account is required to upload files.</p>
<form><input type="text" name="user"><input type="password" name="pass">
<button type="submit">Sign in</button></form>
"""
            return self._send(_page("Sign in required", body))

        if path == "/captcha.html":
            body = """
<p>Please verify you are human before uploading.</p>
<div class="g-recaptcha" data-sitekey="fixture-key"></div>
"""
            return self._send(_page("Verify you are human", body))

        if path == "/paid.html":
            body = """
<p>Upgrade to Pro plan to upload files. The free plan cannot upload.</p>
<a href="/pricing">Pricing</a>
"""
            return self._send(_page("Upgrade to Pro", body))

        if path == "/p2p.html":
            body = """
<p>Keep this tab open — the sender must stay online while the receiver downloads.</p>
<input type="file" id="file" name="file">
<p id="status"></p>
<div id="result" style="display:none">
  <input type="text" id="share-link" readonly>
  <a id="share-anchor" href="#">Share link</a>
  <p id="meta"></p>
</div>
"""
            script = UPLOAD_JS + """
document.getElementById('file').addEventListener('change', function () {
  if (this.files.length) sbUpload(this.files[0]);
});
"""
            return self._send(_page("Peer to peer transfer", body, script))

        if path.startswith("/s/"):
            file_id = path[3:]
            record = UPLOADS.get(file_id)
            if not record:
                return self._send(b"<h1>410 Gone</h1>", 410)
            if _expired(record):
                return self._send(b"<h1>410 Gone - link expired</h1>", 410)
            # ?ttl=N：首次访问时起算，N 秒后该链接（含下载动作）返回 410。
            if "ttl" in query and "ttl_deadline" not in record:
                seconds = max(0.0, float(query.get("ttl") or 0))
                record["ttl_seconds"] = seconds
                record["ttl_deadline"] = time.monotonic() + seconds
            if record.get("one_time") and record.get("consumed"):
                return self._send(b"<h1>410 Gone - link already used</h1>", 410)
            if query.get("password") == "1":
                body = f"""
<p>This file is password protected. Enter password to download.</p>
<p id="filename">{record['filename']}</p>
<form><input type="password" name="pass"><button type="submit">Unlock</button></form>
"""
                return self._send(_page("Password required", body))

            policy = query.get("policy", "anonymous")
            extra = ""
            if policy == "p2p":
                extra = ("<p>Keep this tab open. The sender must stay online "
                         "(peer-to-peer, WebRTC).</p>")
            if query.get("one") == "1":
                extra += ("<p id=\"onetext\">This is a one-time link. "
                          "The file is deleted after download.</p>")
            if query.get("expires") == "1":
                extra += '<p id="expiry">Link expires in 09:59</p>'
            if query.get("session") == "1":
                extra += "<p>This link works only in the original browser session.</p>"

            if query.get("nodead") == "1":
                trigger = '<button type="button" id="download">Download</button>'
            elif query.get("direct") == "1":
                trigger = '<a id="download" href="/dl/%s">Download file</a>' % file_id
            elif query.get("html") == "1":
                trigger = '<a id="download" href="/d/%s?html=1" download>Download file</a>' % file_id
            else:
                params = []
                if query.get("one") == "1":
                    params.append("one=1")
                if query.get("tamper") == "1":
                    params.append("tamper=1")
                suffix = ("?" + "&".join(params)) if params else ""
                trigger = ('<a id="download" href="/d/%s%s" download>Download file</a>'
                           % (file_id, suffix))

            body = f"""
{extra}
<p id="filename">{record['filename']}</p>
<p>{record['size']} bytes · uploaded {record['uploaded_at']}</p>
<label>Share link <input type="text" id="copy-link" readonly value="{self._base()}/s/{file_id}"></label>
<p>{trigger}</p>
<a href="//{self._base()[7:]}/s/{file_id}">scheme-less link</a>
<a class="ad" href="https://doubleclick.net/x">Sponsored</a>
"""
            return self._send(_page("Your file is ready", body))

        if path.startswith("/dl/"):
            file_id = path[4:]
            record = UPLOADS.get(file_id)
            if not record:
                return self._send(b"not found", 404, "text/plain")
            if _expired(record):
                return self._send(b"<h1>410 Gone - link expired</h1>", 410)
            # ?fail=once：第一次 503，之后 200 —— 模拟「暂时失败不等于是过期」。
            if query.get("fail") == "once" and not record.get("failed_once"):
                record["failed_once"] = True
                return self._send(b"<h1>503 Service Unavailable</h1>", 503)
            if query.get("html") == "1":
                return self._send(b"<!DOCTYPE html><html><body>Not a file</body></html>")
            if query.get("one") == "1":
                if record.get("consumed"):
                    return self._send(b"<h1>410 Gone</h1>", 410)
                record["one_time"] = True
                record["consumed"] = True
            record["downloads"] = int(record.get("downloads") or 0) + 1
            if query.get("as") == "html":
                # 站点把 HTML 当文件托管：内容类型 text/html、无 attachment（F09/F13 交互）
                return self._send(record["data"], 200, "text/html; charset=utf-8")
            return self._send(
                record["data"], 200, "application/octet-stream",
                {"Content-Disposition": f'attachment; filename="{record["filename"]}"'},
            )

        if path.startswith("/d/"):
            file_id = path[3:]
            record = UPLOADS.get(file_id)
            if not record:
                return self._send(b"not found", 404, "text/plain")
            if _expired(record):
                return self._send(b"<h1>410 Gone - link expired</h1>", 410)
            # ?fail=once：第一次 503，第二次正常返回；用于区分「暂态失败」与「已过期」
            if query.get("fail") == "once" and not record.get("failed_once"):
                record["failed_once"] = True
                return self._send(b"<h1>503 Service Unavailable</h1>", 503)
            if query.get("html") == "1":
                return self._send(b"<!DOCTYPE html><html><body>Error: file unavailable</body></html>")
            if query.get("one") == "1":
                if record.get("consumed"):
                    return self._send(b"<h1>410 Gone</h1>", 410)
                record["one_time"] = True
                record["consumed"] = True
            delay = float(query.get("delay", "0") or 0)
            if delay > 0:
                import time as _time
                _time.sleep(min(delay, 60))
            data = record["data"]
            if query.get("tamper") == "1" and data:
                data = bytes([data[0] ^ 0xFF]) + data[1:]
            record["downloads"] = int(record.get("downloads") or 0) + 1
            if query.get("as") == "html":
                # 站点把 HTML 当文件托管：内容类型 text/html、无 attachment（F09/F13 交互）
                return self._send(data, 200, "text/html; charset=utf-8")
            return self._send(
                data, 200, "application/octet-stream",
                {"Content-Disposition": f'attachment; filename="{record["filename"]}"'},
            )

        if path.startswith("/status/"):
            # 公开状态查询：只读，不消耗下载次数、不触发一次性语义（Step9 前置）。
            file_id = path[8:]
            record = UPLOADS.get(file_id)
            if not record:
                return self._json({"exists": False, "id": file_id}, 404)
            remaining = _remaining(record)
            return self._json({
                "exists": True,
                "id": file_id,
                "filename": record.get("filename", ""),
                "size": record.get("size", 0),
                "consumed": bool(record.get("consumed")),
                "one_time": bool(record.get("one_time")),
                "failed_once": bool(record.get("failed_once")),
                "downloads": int(record.get("downloads") or 0),
                "ttl_seconds": record.get("ttl_seconds"),
                "remaining_seconds": None if remaining is None else round(remaining, 2),
                "expired": _expired(record),
            })

        if path.startswith("/auth/"):
            file_id = path[6:]
            body = """
<p>Sign in to download this file. An account is required.</p>
<form><input type="password" name="pass"><button type="submit">Sign in</button></form>
"""
            return self._send(_page("Sign in required", body))

        if path in ("/help", "/terms", "/login", "/pricing", "/ads/promo"):
            return self._send(_page("Info page", "<p>Nothing to upload here.</p>"))

        return self._send(b"<h1>404</h1>", 404)

    # ---- POST ----
    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""

        if parsed.path == "/api/upload":
            filename = unquote(self.headers.get("X-Filename") or "upload.bin")
            file_id = self._store(filename, raw)
            return self._json({
                "share_url": f"/s/{file_id}",
                "filename": filename,
                "size": len(raw),
            })

        if parsed.path == "/api/upload-form":
            filename, data = self._parse_multipart(raw, self.headers.get("Content-Type", ""))
            file_id = self._store(filename or "upload.bin", data)
            self.send_response(303)
            self.send_header("Location", f"/s/{file_id}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        return self._json({"error": "not found"}, 404)

    def _store(self, filename: str, data: bytes) -> str:
        # T23：高熵 token 要求「字母+数字」；原来的 hex[:10] 有约 5% 概率
        # 截出纯数字串，会让分享链接偶发判低熵（门禁随机变红）。
        # 固定补一个字母前缀，保持随机性又贴近真实站点 token。
        file_id = "a" + uuid.uuid4().hex[:9]
        UPLOADS[file_id] = {
            "filename": filename,
            "data": data,
            "size": len(data),
            "uploaded_at": datetime.now().isoformat(timespec="seconds"),
        }
        return file_id

    @staticmethod
    def _parse_multipart(raw: bytes, content_type: str) -> tuple[str, bytes]:
        match = re.search(r'boundary="?([^";]+)"?', content_type or "")
        if not match:
            return "", raw
        boundary = ("--" + match.group(1)).encode()
        for part in raw.split(boundary):
            if b'name="file"' not in part:
                continue
            name_match = re.search(rb'filename="([^"]*)"', part)
            filename = name_match.group(1).decode("utf-8", "ignore") if name_match else ""
            body = part.split(b"\r\n\r\n", 1)[1] if b"\r\n\r\n" in part else b""
            return filename, body.rstrip(b"\r\n--")
        return "", raw


class FixtureServer:
    """上下文管理器：启动/关闭本地服务，给出 base URL。"""

    def __init__(self) -> None:
        self._httpd: socketserver.ThreadingTCPServer | None = None
        self.base_url = ""

    def __enter__(self) -> "FixtureServer":
        self._httpd = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()
        self.base_url = f"http://127.0.0.1:{self._httpd.server_address[1]}"
        return self

    def __exit__(self, *exc_info) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None


def start() -> FixtureServer:
    return FixtureServer()
