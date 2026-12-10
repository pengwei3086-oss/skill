"""分享链接 / token 判据（T23，F-R7-11）。

背景：R7 补跑里五个站的「分享链接」其实是博客文章 slug：

* ``khamli.com/how-to/send-files-quickly-between-devices``
* ``speedyshare.app/send-files``
* ``snapshare.io/file-share-online-without-login``
* ``transfernode.link/file-too-big-for-email``
* ``tempfile.link/download/FileSenderSetup.exe``

旧规则把「路径最后一段 ≥6 位且全是 ``[A-Za-z0-9_-]``」当成高熵 token，
这几个 slug 正好符合；``/download/...`` 又命中下载端点，于是被当成分享链接，
连带把文章正文里的 ``login required`` 读成 policy 证据。

本模块只回答两件事：

1. ``is_high_entropy_token`` —— 一段路径/参数值是否像随机 token；
2. ``share_token_evidence`` —— 一条 URL 是否带「这条链接就是这个文件」的硬证据。

纯函数、无浏览器依赖，便于 check_t23 用本地数据直接断言。
"""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlsplit

#: 高熵 token 的最小长度。R7 实测的假 token 都是「多个小写词典词 + 连字符」，
#: 而真 token（``JkKSs9GHxWmI0PDyZjhuOMURp3VdNa`` / ``AbC123xY``）至少 8 位且含数字。
MIN_TOKEN_LEN = 8

#: 显式 token 参数名。值必须再过 ``is_high_entropy_token``；
#: ``e=1796842495``（时间戳）和 ``f=338754``（数字序号）不算。
TOKEN_PARAM_NAMES = frozenset({
    "token", "code", "id", "key", "hash", "cid", "share",
    "path", "file", "f", "s", "slug", "ref",
})

#: 词典词：slug 由这些词拼成，不能当随机 token。
#: 只用于「整段都能被词典词覆盖」的判定，不误伤大小写混合的随机串。
_SLUG_WORDS = frozenset({
    "a", "an", "and", "any", "are", "best", "between", "big", "code", "compare",
    "create", "devices", "download", "email", "file", "files", "for", "free",
    "from", "get", "guide", "how", "howto", "in", "into", "is", "large", "link",
    "login", "no", "of", "online", "or", "password", "protect", "quick", "quickly",
    "send", "sending", "share", "shared", "sharing", "sign", "small", "street",
    "the", "to", "too", "transfer", "up", "use", "using", "web", "without", "with",
    "you", "your", "zip",
    # T23b：驼峰拼写的安装包名（FileSenderSetup → file+sender+setup）
    "sender", "setup", "install", "installer", "manager", "client", "desktop", "probe",
})

#: 安装/程序文件：站点自己的客户端安装包，不是用户上传的文件。
#: ``FileSenderSetup.exe`` 就是 tempfile.link 拿它冒充分享链接的。
_INSTALLER_EXT_RE = re.compile(
    r"\.(?:exe|msi|dmg|apk|appimage|deb|rpm|msix)$", re.I
)

_ALPHA_RE = re.compile(r"[A-Za-z]")
_DIGIT_RE = re.compile(r"\d")


_SORTED_SLUG_WORDS = tuple(sorted(_SLUG_WORDS, key=len, reverse=True))


def _covered_by_slug_words(value: str) -> bool:
    """整串能否由词典词拼出（``-``/``_`` 分隔、连写、驼峰都算）。

    T23b：不能再用「有大写就不是 slug」早退——``FileSenderSetup.exe`` 正是
    大小写混合的词典串，而新规则允许「≥10 位大小写混合的全字母 token」。
    现在统一 lower 后做**递归回溯**覆盖：``filesendersetup`` 先试 ``files``
    会走进死路，回退到 ``file``+``sender``+``setup`` 才成立；``hnpvwmwmya``
    这类真随机串没有任何词前缀，仍是高熵。
    """
    parts = [p for p in re.split(r"[-_\s]+", (value or "").lower()) if p]
    if not parts:
        return False
    if all(p in _SLUG_WORDS for p in parts):
        return True

    def cover(rest: str, memo: dict) -> bool:
        if not rest:
            return True
        if rest in memo:
            return memo[rest]
        for word in _SORTED_SLUG_WORDS:
            if rest.startswith(word) and cover(rest[len(word):], memo):
                memo[rest] = True
                return True
        memo[rest] = False
        return False

    return cover("".join(parts), {})


#: 全字母 token 走「大小写混合」分支时的最低长度与大小写数量门槛。
MIXED_CASE_MIN_LEN = 10
MIXED_CASE_MIN_UPPER = 2
MIXED_CASE_MIN_LOWER = 2


def is_high_entropy_token(value: str) -> bool:
    """``value`` 是否像随机 token（T23b）。

    两种口径满足其一即可：

    * ≥8 位且**同时含字母与数字**；
    * ≥10 位且**大小写混合**（≥2 个大写 + ≥2 个小写字母、全字母）。

    第二种是为 ``transientfiles.com/f/hnpVwMwmYA`` 这类真站点 token 补的——
    它全字母，旧规则会误拒，导致 R7 补跑的 L3-T 站被判 `LINK_NOT_FOUND`。
    两种口径都还要过「非词典 slug」：``FileSenderSetup`` 虽然大小写混合，
    但能拆成 file+sender+setup，仍不算高熵。

    >>> is_high_entropy_token("hnpVwMwmYA")
    True
    >>> is_high_entropy_token("AbC123xY")
    True
    >>> is_high_entropy_token("FileSenderSetup")
    False
    """
    v = (value or "").strip()
    if len(v) < MIN_TOKEN_LEN:
        return False
    if re.search(r"[\s/?#&]", v):
        return False
    alpha = bool(_ALPHA_RE.search(v))
    digit = bool(_DIGIT_RE.search(v))
    alnum = alpha and digit
    upper = sum(c.isupper() for c in v)
    lower = sum(c.islower() for c in v)
    mixed_case = (
        len(v) >= MIXED_CASE_MIN_LEN
        and alpha and not digit
        and upper >= MIXED_CASE_MIN_UPPER
        and lower >= MIXED_CASE_MIN_LOWER
    )
    if not (alnum or mixed_case):
        return False
    if _covered_by_slug_words(v):
        return False
    return True


def installer_reason(url: str) -> str:
    """末段是「非高熵的安装/程序文件」时给出排除理由，否则空串。"""
    path = urlsplit(url or "").path or ""
    last = path.rstrip("/").split("/")[-1]
    if not last or not _INSTALLER_EXT_RE.search(last):
        return ""
    # /download/AbC123xY.exe 这类高熵文件名仍可能是用户上传的文件
    if is_high_entropy_token(last.rsplit(".", 1)[0]):
        return ""
    return "安装包/程序文件（*.exe 等），不是用户上传的文件"


def slug_reason(url: str) -> str:
    """路径里出现文章 slug 时给出排除理由，否则空串。

    只在**没有任何高熵证据**时成立：``/blog/how-to/AbC123xY`` 仍可能是分享页。
    """
    path = (urlsplit(url or "").path or "").lower()
    segments = [s for s in path.strip("/").split("/") if s]
    hit = any(_covered_by_slug_words(s) and len(s) >= 8 for s in segments)
    if not hit:
        return ""
    if share_token_evidence(url, token="", filename="")["ok"]:
        return ""
    return "文章/功能页 slug，不是分享链接 token"


def share_token_evidence(url: str, *, token: str = "", filename: str = "") -> dict:
    """返回 URL 的分享硬证据。

    四种来源（任一成立即可）：

    * ``test_token`` —— 测试文件标识出现在地址里；
    * ``filename`` —— 测试文件名出现在地址里；
    * ``explicit_param`` —— 显式 token/id 参数的值是高熵 token；
    * ``path_token`` —— 路径里有一段高熵 token。

    注意 ``token`` / ``filename`` 是本次上传的测试文件指纹，属于外部传入的
    比对值，不需要满足「≥8 位含数字」——文件名本身可能是 ``probe.txt``。
    """
    raw = url or ""
    blob = raw.lower()
    if token and token.lower() in blob:
        return {"ok": True, "kind": "test_token", "evidence": token[:40]}
    if filename and filename.lower() in blob:
        return {"ok": True, "kind": "filename", "evidence": filename[:40]}

    parts = urlsplit(raw)
    for name, value in parse_qsl(parts.query, keep_blank_values=False):
        if name.lower() in TOKEN_PARAM_NAMES and is_high_entropy_token(value):
            return {"ok": True, "kind": "explicit_param", "evidence": f"{name}={value[:40]}"}
    for segment in (s for s in parts.path.split("/") if s):
        clean = segment.rsplit(".", 1)[0] if _INSTALLER_EXT_RE.search(segment) else segment
        if is_high_entropy_token(clean):
            return {"ok": True, "kind": "path_token", "evidence": clean[:40]}
    return {"ok": False, "kind": "", "evidence": ""}
