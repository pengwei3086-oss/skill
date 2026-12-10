"""登录模态 / 可选密码 / 显式 policy 信号判据（T23，F-R7-12）。

背景：R7 补跑里 ``share2file.com`` 的「Set a password (optional)」与
``upload.my`` 的 cookie 横幅都被旧规则当成登录模态（旧规则只看「有没有可见
密码框」），于是已经上传成功的链接被丢掉，记成 ``AUTH_REQUIRED``。

新口径只有两种才算 ``AUTH_REQUIRED``：

1. **认证型密码框** —— 可见密码框 + 用户名/邮箱/登录/注册文案（密码框上下文
   或页面标题），且不是「可选密码 / 设置密码保护」、不在 cookie 横幅里；
2. **登录对话框** —— 可见 dialog 含登录文案，且不是 cookie/consent 横幅。

「给分享链接设置可选密码」的页面**不算登录**，继续取链。
policy 也只认这里采到的显式文本，不拿正文里的营销词改判。
"""

from __future__ import annotations

import re

#: 在页面里采集可见密码框的上下文、可见 dialog、可见按钮文案。
#: 不做语义判定——判定全在 Python 侧 ``classify_auth_signals``，便于单测。
_JS_AUTH_SIGNALS = r"""() => {
  function vis(el) {
    try {
      const s = window.getComputedStyle(el);
      if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') return false;
      const r = el.getBoundingClientRect();
      return r.width > 2 && r.height > 2;
    } catch (e) { return false; }
  }
  function zone(el) {
    let p = el;
    const z = [];
    for (let i = 0; p && i < 5; i++) {
      z.push(String(p.className || ''), String(p.id || ''));
      p = p.parentElement;
    }
    return z.join(' ');
  }
  function context(el) {
    const out = [];
    try {
      if (el.labels) for (const l of el.labels) out.push(l.innerText || '');
    } catch (e) { /* label 读不到就用下面的兜底 */ }
    out.push(el.getAttribute('aria-label') || '', el.getAttribute('placeholder') || '');
    out.push(el.getAttribute('name') || '', el.id || '');
    let p = el.parentElement;
    for (let i = 0; p && i < 3; i++) {
      out.push(p.innerText || '');
      p = p.parentElement;
    }
    const form = el.closest ? el.closest('form') : null;
    if (form) out.push(form.innerText || '');
    return out.join(' ').slice(0, 600);
  }
  const pws = Array.from(document.querySelectorAll('input[type=password]')).filter(vis);
  const password_inputs = pws.map(p => ({
    text: context(p), zone: zone(p),
    placeholder: p.getAttribute('placeholder') || '',
    aria: p.getAttribute('aria-label') || '',
  }));
  const dialogs = Array.from(document.querySelectorAll(
    '[role=dialog], dialog, [role=alertdialog]'
  )).filter(vis).map(d => ({
    text: (((d.innerText || '') + ' ' + (d.getAttribute('aria-label') || '')).trim()).slice(0, 400),
    zone: zone(d),
  }));
  const buttons = Array.from(document.querySelectorAll(
    'button, a[role=button], input[type=submit]'
  )).filter(vis).map(b => (
    ((b.innerText || '') + ' ' + (b.value || '') + ' ' + (b.getAttribute('aria-label') || '')).trim().slice(0, 120)
  )).filter(Boolean).slice(0, 120);
  return {url: location.href, title: document.title || '',
          password_inputs: password_inputs, dialogs: dialogs, buttons: buttons};
}"""


_LOGIN_RE = re.compile(
    r"sign\s*in|sign-in|log\s*in|login|sign\s*up|sign-up|"
    r"create\s+(a\s+)?(free\s+)?account|register|"
    r"username|user\s*name|e-?mail|"
    r"登录|登入|注册|вход|войти|anmelden|connexion|iniciar sesi",
    re.I,
)
#: 「可选密码」——给分享链接加保护，不是要登录站点
_OPTIONAL_RE = re.compile(
    r"optional|set\s+(a\s+)?password|choose\s+(a\s+)?password|"
    r"password\s+protect|protect\s+[^.]{0,40}password|add\s+(a\s+)?password|"
    r"密码保护|可选|自行设置",
    re.I,
)
_COOKIE_RE = re.compile(r"cookie|consent|gdpr|privacy\s*notice|隐私政策", re.I)
_P2P_RE = re.compile(
    r"sender must stay online|sender stays online|keep this tab open|"
    r"keep this page open|peer-to-peer|peer to peer|webrtc|发送方必须在线|发送方在线",
    re.I,
)
_PAID_GATE_RE = re.compile(
    r"upgrade|subscribe|premium|paid\s+plan|only\s+available\s+on\s+paid|"
    r"付费|升级会员|开通会员",
    re.I,
)


def collect_auth_signals(session) -> dict:
    """从页面采原始信号；读取失败不能阻断执行。"""
    try:
        raw = session.page.evaluate(_JS_AUTH_SIGNALS)
    except Exception:
        raw = {}
    return raw if isinstance(raw, dict) else {}


def classify_auth_signals(data: dict) -> dict:
    """把原始信号判成「是否真的要求登录」+ 显式 policy 文本。"""
    title = str(data.get("title") or "")
    pws = data.get("password_inputs") or []
    dialogs = data.get("dialogs") or []
    buttons = data.get("buttons") or []

    hits: list[dict] = []
    auth_password = False
    optional_password = False
    cookie_banner = False
    for pw in pws:
        text = str(pw.get("text") or "")
        zone = str(pw.get("zone") or "")
        optional = bool(_OPTIONAL_RE.search(text))
        in_cookie = bool(_COOKIE_RE.search(zone) or _COOKIE_RE.search(text))
        if optional:
            optional_password = True
        if in_cookie:
            cookie_banner = True
        if optional or in_cookie:
            continue
        # 登录文案要么在密码框所属表单/上下文里，要么就在页面标题（"Login required"）
        if _LOGIN_RE.search(text) or _LOGIN_RE.search(title):
            auth_password = True
            hits.append({"kind": "password_input", "text": text[:120]})

    login_dialog = False
    for dialog in dialogs:
        text = str(dialog.get("text") or "")
        zone = str(dialog.get("zone") or "")
        if _COOKIE_RE.search(zone) or _COOKIE_RE.search(text):
            cookie_banner = True
            continue
        if _LOGIN_RE.search(text):
            login_dialog = True
            hits.append({"kind": "dialog", "text": text[:120]})
            break

    explicit_auth_text = " ".join(str(h.get("text") or "") for h in hits)
    if auth_password:
        explicit_auth_text = f"{explicit_auth_text} {title}".strip()
    explicit_paid_text = " ".join(
        str(b) for b in buttons if _PAID_GATE_RE.search(str(b))
    )
    # P2P 只认可见按钮/对话框里的显式文案，不认正文里的功能说明
    explicit_p2p_text = " ".join(
        [str(b) for b in buttons if _P2P_RE.search(str(b))] +
        [str(d.get("text") or "") for d in dialogs if _P2P_RE.search(str(d.get("text") or ""))]
    )
    # 产品页 vs 博客文章：标题直接写「Upgrade to Pro」/「Peer to peer transfer」/
    # 「Login required」时，正文里的门槛说明也是显式信号；文章页（How to share files）
    # 则只认按钮/dialog，正文里的营销词不算——R7 补跑的假 policy 都是后者。
    body_signals_allowed = bool(
        _LOGIN_RE.search(title) or _PAID_GATE_RE.search(title) or _P2P_RE.search(title)
    )
    auth_required = bool(auth_password or login_dialog)
    return {
        "found": auth_required,
        "auth_required": auth_required,
        "hits": hits,
        "has_visible_password": bool(pws),
        "auth_password": auth_password,
        "optional_password": optional_password,
        "cookie_banner": cookie_banner,
        "login_dialog": login_dialog,
        "explicit_auth_text": explicit_auth_text,
        "explicit_paid_text": explicit_paid_text,
        "explicit_p2p_text": explicit_p2p_text,
        "body_signals_allowed": body_signals_allowed,
    }
