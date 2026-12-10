"""浏览器会话封装（Step3）：一个站点一个 context，可在同一页面里反复「观察 → 动作 → 等待 → 再观察」。

与 Step1/Step2 的区别：

- **不再打开即关闭**：``SessionManager.open()`` 返回 ``BrowserSession``，页面保持活动，
  直到 ``session.close()``；不同站点用各自独立的 context，互不共享 Cookie/存储。
- **定位器重算**：每次观察都重新生成选择器，每次动作都在**当前页面**重新解析；
  旧快照里的选择器不会被缓存复用。
- **选择器有范围**：``nth-of-type`` 只在同级同类元素间编号（修复原来按整页同类标签累计的 bug），
  并优先使用 id、``data-testid``、``name``、``aria-label`` 等稳定属性；命中多个时明确报错。
- **条件等待**：``wait_for(models.Condition)`` 支持元素出现/隐藏/可交互、URL 变化、
  文本出现、下载事件等，不用固定 sleep 硬等。
- **资源可回收**：会话、上下文、浏览器、Playwright 逐层在 ``finally`` 里关闭；
  超时和异常分支同样走关闭路径。

术语：
- ``PageSnapshot``：某一时刻的观察结果（兼容 Step1 的字段名，analyzer 可继续使用）。
- ``frame``：iframe 链路字符串，如 ``iframe#up``、``iframe#a >> iframe#b``；空串表示主文档。
- ``ControlInfo.selector``：在该控件所属 frame 内唯一的 CSS 选择器。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from training.config import CONFIG
from training.errors import (
    AmbiguousLocatorError,
    BrowserError,
    ConditionTimeout,
    LocatorError,
    LocatorNotFoundError,
    NoProgressError,
    UnsupportedScenario,
)
from training.models import Condition

#: 默认单步超时
DEFAULT_ACTION_TIMEOUT_MS = 15000
#: 连续无进展上限（动作次数）
DEFAULT_MAX_NO_PROGRESS = 3


# --------------------------------------------------------------------------- #
# 数据结构
# --------------------------------------------------------------------------- #
@dataclass
class ControlInfo:
    """页面上一个可交互控件的描述。"""

    tag: str                      # input / button / a / textarea / select / label
    control_type: str             # file_input / text_input / button / link / select / check / other
    selector: str                 # 该控件在其所属 frame 内唯一的选择器
    selector_kind: str = "css"    # css / xpath
    name: str = ""
    id: str = ""
    placeholder: str = ""
    text: str = ""                # 按钮/链接可见文本
    aria_label: str = ""          # 可访问名称
    accept: str = ""              # file input 的 accept
    label: str = ""               # 关联 <label> 文本
    frame: str = ""               # iframe 链路；空 = 主文档
    visible: bool = True
    disabled: bool = False
    checked: bool = False
    readonly: bool = False        # 只读输入框常用来显示分享链接
    value: str = ""               # 当前值（输入框/下拉框）
    unique: bool = True           # 选择器是否唯一命中
    match_count: int = 0          # 该选择器在当前 frame 内的命中数
    extra: dict = field(default_factory=dict)

    def describe(self) -> str:
        parts = [f"<{self.tag}>", f"type={self.control_type}"]
        for key, value in (
            ("name", self.name),
            ("id", self.id),
            ("text", self.text[:40]),
            ("placeholder", self.placeholder[:30]),
            ("aria", self.aria_label[:30]),
            ("label", self.label[:30]),
            ("accept", self.accept),
        ):
            if value:
                parts.append(f"{key}={value}")
        if self.frame:
            parts.append(f"frame={self.frame}")
        if not self.visible:
            parts.append("hidden")
        if self.disabled:
            parts.append("disabled")
        if not self.unique:
            parts.append(f"matches={self.match_count}")
        return " | ".join(parts)


@dataclass
class PopupInfo:
    """页面上识别到的浮层（目前主要是 Cookie / 隐私提示）。"""

    kind: str
    selector: str
    text: str = ""
    dismiss_selector: str = ""


@dataclass
class PageSnapshot:
    """一次观察的结果。字段名与 Step1 保持兼容（url/title/controls/text_sample/error）。"""

    url: str
    title: str
    controls: list[ControlInfo] = field(default_factory=list)
    text_sample: str = ""
    error: str = ""
    lang: str = ""                # <html lang> 或 meta，语言线索
    ready_state: str = ""
    frames: list[str] = field(default_factory=list)      # 可观察到的 iframe 链路
    popups: list[PopupInfo] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)    # 需要人看的不确定项
    unsupported: list[str] = field(default_factory=list)  # 明确不支持的场景及原因
    tab_count: int = 1
    captured_at: str = ""

    # ---- 兼容/辅助 ----
    def controls_of(self, control_type: str, visible_only: bool = False) -> list[ControlInfo]:
        return [
            c for c in self.controls
            if c.control_type == control_type and (c.visible or not visible_only)
        ]

    @property
    def file_inputs(self) -> list[ControlInfo]:
        return self.controls_of("file_input")

    #: T18：文件框总数（含 ``hidden`` / ``display:none``）与其中可见的数量。
    #: ``set_input_files`` 对隐藏文件框同样有效，所以「看不见」不等于「不能上传」——
    #: 旧逻辑只数可见框，会把 up6.cc 这种「入口按钮 hidden、文件框待 JS 展开」判成无入口。
    @property
    def file_inputs_total(self) -> int:
        return len(self.file_inputs)

    @property
    def file_inputs_visible(self) -> int:
        return sum(1 for c in self.file_inputs if c.visible)

    def fingerprint(self) -> tuple:
        """用于判断页面是否发生变化（进度检测）。"""
        return (self.url, self.title, len(self.controls))

    def summary(self) -> str:
        if self.error:
            return f"观察失败: {self.error}"
        return (
            f"{self.url} | 标题={self.title[:40]!r} | 控件 {len(self.controls)} 个 "
            f"(文件框 {len(self.file_inputs)}) | frame {len(self.frames)} | 浮层 {len(self.popups)}"
        )


@dataclass
class ActionResult:
    """一次动作的结果。"""

    action: str
    ok: bool
    selector: str = ""
    frame: str = ""
    value: str = ""               # extract_link 等动作的输出
    error_code: str = ""
    error: str = ""
    elapsed_ms: int = 0
    progress: bool = False        # 是否观察到页面变化

    def to_dict(self) -> dict:
        return {
            "action": self.action,
            "ok": self.ok,
            "selector": self.selector,
            "frame": self.frame,
            "value": self.value,
            "error_code": self.error_code,
            "error": self.error,
            "elapsed_ms": self.elapsed_ms,
            "progress": self.progress,
        }


# --------------------------------------------------------------------------- #
# 页面内 JS：选择器生成 + 控件采集
# --------------------------------------------------------------------------- #
# 选择器生成函数。作为字符串插入到两处：整页采集、iframe 元素定位。
_JS_PATH_FN = r"""
function sbEsc(s) {
  if (window.CSS && CSS.escape) return CSS.escape(s);
  return String(s).replace(/[^a-zA-Z0-9_-]/g, function (c) { return '\\' + c; });
}
function sbCount(root, sel) {
  try { return root.querySelectorAll(sel).length; } catch (e) { return -1; }
}
function sbAttr(tag, name, value) {
  return tag + '[' + name + '="' + String(value).replace(/\\/g, '\\\\').replace(/"/g, '\\"') + '"]';
}
function sbNth(node) {
  // nth-of-type 只在「同一父节点下的同类元素」之间编号，不再按整页同类标签累计
  const parent = node.parentElement;
  if (!parent) return '';
  const same = Array.prototype.filter.call(parent.children, function (c) {
    return c.tagName === node.tagName;
  });
  if (same.length <= 1) return '';
  return ':nth-of-type(' + (same.indexOf(node) + 1) + ')';
}
function sbLooksRandom(id) {
  // F-08-01：判断 id 是否由框架/浏览器随机生成，跨加载不稳定，不能当选择器。
  if (!id) return true;
  if (/^html5_/i.test(id)) return true;                 // Blink 生成（WebKit 上传控件）
  if (/^:r[0-9a-z]*:$/i.test(id)) return true;          // React useId
  if (/^(radix|headlessui|mui|react|ember|ext-gen|gwt-|yui_|j_id)/i.test(id)) return true;
  if (/^[0-9a-f]{8,}$/i.test(id)) return true;          // 纯哈希
  if (/\d{6,}/.test(id)) return true;                   // 长数字串（时间戳/自增）
  if (id.length >= 18 && /[a-z]/i.test(id) && /\d/.test(id)) return true; // 前缀+长随机
  return false;
}
function sbPath(root, el) {
  const tag = el.tagName.toLowerCase();
  const candidates = [];
  // 稳定 id（语义化、短、跨加载不变）优先；随机 id 一律跳过，改用下面更强的属性兜底。
  if (el.id && !sbLooksRandom(el.id)) candidates.push('#' + sbEsc(el.id));
  ['data-testid', 'data-test', 'data-qa'].forEach(function (a) {
    const v = el.getAttribute && el.getAttribute(a);
    if (v) candidates.push(sbAttr(tag, a, v));
  });
  const name = el.getAttribute && el.getAttribute('name');
  if (name) candidates.push(sbAttr(tag, 'name', name));
  const aria = el.getAttribute && el.getAttribute('aria-label');
  if (aria) candidates.push(sbAttr(tag, 'aria-label', aria));
  const ty = el.getAttribute && el.getAttribute('type');
  if (ty) candidates.push(sbAttr(tag, 'type', ty));
  const ph = el.getAttribute && el.getAttribute('placeholder');
  if (ph) candidates.push(sbAttr(tag, 'placeholder', ph));
  for (let i = 0; i < candidates.length; i++) {
    if (sbCount(root, candidates[i]) === 1) return candidates[i];
  }
  // 逐级拼接到最近的「唯一 id 祖先」，形成有父节点范围的 CSS
  const parts = [];
  let node = el;
  let guard = 0;
  while (node && node.nodeType === 1 && guard++ < 15) {
    if (node !== el && node.id && !sbLooksRandom(node.id)
        && sbCount(root, '#' + sbEsc(node.id)) === 1) {
      parts.unshift('#' + sbEsc(node.id));
      return parts.join(' > ');
    }
    parts.unshift(node.tagName.toLowerCase() + sbNth(node));
    node = node.parentElement;
  }
  return parts.join(' > ');
}
"""

_COLLECT_BODY = r"""
function sbClassify(el) {
  const tag = el.tagName.toLowerCase();
  const type = (el.getAttribute('type') || '').toLowerCase();
  if (tag === 'input' && type === 'file') return 'file_input';
  if (tag === 'input' && ['text','email','password','number','search','url','tel'].indexOf(type) >= 0) return 'text_input';
  if (tag === 'input' && (type === 'checkbox' || type === 'radio')) return 'check';
  if (tag === 'input' && (type === 'submit' || type === 'button')) return 'button';
  if (tag === 'button' || el.getAttribute('role') === 'button') return 'button';
  if (tag === 'a' || el.getAttribute('role') === 'link') return 'link';
  if (tag === 'textarea') return 'text_input';
  if (tag === 'select') return 'select';
  if (el.getAttribute('contenteditable') === 'true') return 'text_input';
  return 'other';
}
function sbVisible(el) {
  const style = window.getComputedStyle(el);
  if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
  const rect = el.getBoundingClientRect();
  return rect.width > 0 && rect.height > 0;
}
function sbRegion(el) {
  // F-08-02：页头/导航/页脚/大标题里的 <a> 是导航，不是提交控件。
  let node = el;
  let guard = 0;
  while (node && node.nodeType === 1 && guard++ < 12) {
    const t = node.tagName.toLowerCase();
    if (t === 'header' || t === 'nav' || t === 'footer' || t === 'aside') return 'chrome';
    if (t === 'h1' || t === 'h2' || t === 'h3') return 'heading';
    node = node.parentElement;
  }
  return '';
}
function sbNearFile(el) {
  // 提交控件通常在同一个 form 里，或与文件框同级/邻级。
  // T19（F-R6-20）：不能把 <body>/<html> 当容器——body 的直接子节点（右下角浮标）
  // 会把全站的文件框算成「邻近」，sharebeam 的 #sgBtn 就是这么被当成提交的。
  // 另外 position:fixed 的浮标是视口级装饰，一律不算邻近。
  try {
    const style = (window.getComputedStyle && el.nodeType === 1) ? window.getComputedStyle(el) : null;
    if (style && style.position === 'fixed') return false;
    const form = el.closest && el.closest('form');
    if (form && form.querySelector('input[type="file"]')) return true;
    let anc = el.parentElement;
    for (let depth = 0; anc && depth < 2; depth++) {
      if (anc.querySelector && anc.querySelector('input[type="file"]')) {
        if (anc !== document.body && anc !== document.documentElement) return true;
        // body/html 要特殊对待：极简页面（文件框与按钮都是 body 直接子节点，
        // 见测试 fixture /click.html）仍然成立；但「body 里深处的上传区」不算邻近，
        // 否则页脚、右下角浮标都会变成 near_file（sharebeam 的 #sgBtn）。
        if (anc.querySelector(':scope > input[type="file"]')) return true;
        return false;
      }
      anc = anc.parentElement;
    }
    return false;
  } catch (e) { return false; }
}
function sbNearFileGeom(el) {
  // T22（F-R7-07）：几何邻近。容器判据（父/祖父里有文件框）抓不到「跨容器但视觉
  // 上就贴在文件框下面」的布局，执行期护栏一直用的是坐标判定，两边口径必须一致，
  // 否则规划放行、执行拒点（securetransfer 的 Send files 就在上传卡片下方）。
  // 阈值 300/600px 与 training/submit_policy.py 的 NEAR_TOP_PX/NEAR_LEFT_PX 对齐；
  // position:fixed 的浮标是视口级装饰，不算邻近（sharebeam 的 #sgBtn）。
  try {
    const style = (window.getComputedStyle && el.nodeType === 1) ? window.getComputedStyle(el) : null;
    if (style && style.position === 'fixed') return false;
    const r = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
    if (!r || (!r.width && !r.height)) return false;
    const files = document.querySelectorAll('input[type="file"]');
    for (let i = 0; i < files.length; i++) {
      const fr = files[i].getBoundingClientRect ? files[i].getBoundingClientRect() : null;
      if (!fr) continue;
      if (Math.abs(r.top - fr.top) < 300 && Math.abs(r.left - fr.left) < 600) return true;
    }
    return false;
  } catch (e) { return false; }
}
function sbInDialog(el) {
  // F-08-05：对话框与 cookie banner 里的「Continue / Accept」是同意按钮，不是提交。
  let node = el;
  let guard = 0;
  while (node && node.nodeType === 1 && guard++ < 12) {
    const t = node.tagName.toLowerCase();
    if (t === 'dialog') return true;
    const role = (node.getAttribute && (node.getAttribute('role') || '')).toLowerCase();
    if (role === 'dialog' || role === 'alertdialog') return true;
    if (t !== 'body' && t !== 'html') {
      const cls = (typeof node.className === 'string') ? node.className : '';
      const blob = ((node.id || '') + ' ' + cls + ' ' + (node.getAttribute && node.getAttribute('aria-label') || '')).toLowerCase();
      // T13c：法语 GDPR 缩写 `rgpd`（largefile 的 `#rgpd_ok_btn`）之前漏在这里。
      if (/cookie|consent|consentement|gdpr|rgpd/.test(blob)) return true;
    }
    node = node.parentElement;
  }
  return false;
}
function sbDescribe(el, root, shadowHost) {
  const tag = el.tagName.toLowerCase();
  let selector = sbPath(root, el);
  let count = sbCount(root, selector);
  if (shadowHost) {
    const hostSel = sbPath(document, shadowHost);
    const inner = selector;
    selector = hostSel + ' >> ' + inner;
    count = sbCount(shadowHost.shadowRoot, inner);
  }
  let label = '';
  try {
    if (el.labels && el.labels.length) label = (el.labels[0].innerText || '').trim().slice(0, 60);
  } catch (e) {}
  const value = (el.value === undefined || el.value === null) ? '' : String(el.value);
  return {
    tag: tag,
    control_type: sbClassify(el),
    selector: selector,
    selector_kind: 'css',
    name: el.getAttribute('name') || '',
    id: el.id || '',
    placeholder: el.getAttribute('placeholder') || '',
    text: ((el.innerText || el.textContent || '') + '').trim().slice(0, 120),
    aria_label: el.getAttribute('aria-label') || '',
    accept: el.getAttribute('accept') || '',
    label: label,
    frame: '',
    visible: sbVisible(el),
    disabled: !!(el.disabled || el.getAttribute('aria-disabled') === 'true'),
    checked: !!el.checked,
    readonly: !!(el.readOnly || el.hasAttribute('readonly')),
    value: value.slice(0, 200),
    unique: count === 1,
    match_count: count,
    in_shadow: !!shadowHost,
    href: el.getAttribute('href') || '',
    region: sbRegion(el),
    in_form: !!(el.closest && el.closest('form')),
    near_file: sbNearFile(el),
    // T22（F-R7-07）：几何邻近单独采一份，交给 submit_policy.can_submit 与容器判据
    // 取「或」——规划期与执行期都用这一对字段，不再各写一套。
    near_file_geom: sbNearFileGeom(el),
    in_dialog: sbInDialog(el),
    // T17：表单归属——同一页可能有联系/反馈表单，它们的 submit 不是上传提交。
    // 这里把「所属 form 里有几个 file input」一并采回来，规划期与执行期共用。
    form_has_file: (function () {
      const f = el.closest && el.closest('form');
      return f ? f.querySelectorAll('input[type="file"]').length : 0;
    })(),
    form_id: (function () {
      const f = el.closest && el.closest('form');
      return f ? (f.id || '') : '';
    })(),
    form_action: (function () {
      const f = el.closest && el.closest('form');
      return f ? (f.getAttribute('action') || '') : '';
    })(),
    form_index: (function () {
      const f = el.closest && el.closest('form');
      if (!f) return -1;
      return Array.prototype.indexOf.call(document.querySelectorAll('form'), f);
    })(),
    // T14：菜单/侧栏/模式开关的语义线索——这类控件文案里常带 upload/send，
    // 但点下去只会展开菜单或切模式，不是提交（file.kiwi 的 #upload-more-trigger 就是）。
    role: (el.getAttribute('role') || '').toLowerCase(),
    aria_haspopup: el.getAttribute('aria-haspopup') || '',
    aria_expanded: el.getAttribute('aria-expanded') || '',
    aria_pressed: el.getAttribute('aria-pressed') || '',
    // T19（F-R6-21）：控件自身包含几个 file input。dropzone / picker 的容器
    // （uploadzipfile 的 div[aria-label="Upload a ZIP file"]）会命中 >0，
    // 它是「打开文件选择框」的本体，不是提交/启动按钮。
    contains_file: (el.querySelectorAll ? el.querySelectorAll('input[type="file"]').length : 0),
    // T19：视口浮标（客服/建议/主题切换）不是上传控件，留痕便于排查
    fixed_position: !!((window.getComputedStyle && window.getComputedStyle(el).position === 'fixed')),
    tag_index: 0
  };
}
"""

_COLLECT_JS = "() => {" + _JS_PATH_FN + _COLLECT_BODY + r"""
  const SELECTOR = 'input, button, a, textarea, select, [role=button], [role=link], [contenteditable="true"]';
  const controls = [];
  const customTags = [];
  let shadowOpen = 0;

  function walk(root, host) {
    let nodes = [];
    try { nodes = root.querySelectorAll(SELECTOR); } catch (e) { nodes = []; }
    Array.prototype.forEach.call(nodes, function (el) {
      try { controls.push(sbDescribe(el, root, host)); } catch (e) {}
      if (el.shadowRoot && !el.__sbVisited) { el.__sbVisited = true; shadowOpen += 1; walk(el.shadowRoot, el); }
    });
    // 找带 shadow root 但自身不在 SELECTOR 里的宿主（例如自定义元素 <x-upload>）
    let all = [];
    try { all = root.querySelectorAll('*'); } catch (e) { all = []; }
    const limit = Math.min(all.length, 4000);
    for (let i = 0; i < limit; i++) {
      const el = all[i];
      if (el.shadowRoot && !el.__sbVisited) {
        el.__sbVisited = true;
        shadowOpen += 1;
        walk(el.shadowRoot, el);
      }
      if (el.tagName && el.tagName.indexOf('-') > 0) {
        const t = el.tagName.toLowerCase();
        if (customTags.indexOf(t) < 0) customTags.push(t);
      }
    }
  }
  walk(document, null);

  // Cookie / 隐私浮层
  const cookieWords = ['cookie', 'consent', 'consentement', 'gdpr', 'rgpd', 'privacy', 'banner', 'notice'];
  const acceptWords = ['accept', 'agree', 'allow', 'got it', 'ok', '同意', '接受', '允许', '我知道了', '确认',
                       'akzeptieren', 'aceptar', 'принять', 'accepter', 'accetta'];
  const popups = [];
  let boxes = [];
  try { boxes = document.querySelectorAll('div, section, aside, footer, [role=dialog]'); } catch (e) { boxes = []; }
  const boxLimit = Math.min(boxes.length, 3000);
  for (let i = 0; i < boxLimit && popups.length < 3; i++) {
    const el = boxes[i];
    const cls = (typeof el.className === 'string') ? el.className : '';
    const blob = ((el.id || '') + ' ' + cls + ' ' + (el.getAttribute('aria-label') || '')).toLowerCase();
    if (!cookieWords.some(function (w) { return blob.indexOf(w) >= 0; })) continue;
    if (!sbVisible(el)) continue;
    const rect = el.getBoundingClientRect();
    if (rect.height < 20) continue;
    let dismiss = '';
    const btns = el.querySelectorAll('button, a, [role=button]');
    for (let j = 0; j < btns.length; j++) {
      const label = ((btns[j].innerText || '') + ' ' + (btns[j].getAttribute('aria-label') || '')).toLowerCase();
      if (acceptWords.some(function (w) { return label.indexOf(w) >= 0; })) {
        dismiss = sbPath(document, btns[j]);
        break;
      }
    }
    popups.push({kind: 'cookie', selector: sbPath(document, el),
                 text: ((el.innerText || '') + '').trim().slice(0, 120), dismiss: dismiss});
  }

  const metaLang = document.querySelector('meta[http-equiv="content-language"]');
  const bodyText = document.body ? (document.body.innerText || '') : '';

  return {
    url: location.href,
    title: document.title,
    html_lang: document.documentElement.getAttribute('lang') || '',
    meta_lang: metaLang ? (metaLang.getAttribute('content') || '') : '',
    ready_state: document.readyState,
    body_text: bodyText.slice(0, 2000),
    controls: controls,
    popups: popups,
    shadow_open: shadowOpen,
    custom_tags: customTags,
    file_inputs: document.querySelectorAll('input[type=file]').length
  };
}"""

#: 给 iframe 元素本身算一个选择器（在其父文档里唯一）
_JS_FRAME_SELECTOR = "(el) => {" + _JS_PATH_FN + "  return sbPath(document, el); }"

#: 轻量页面指纹（进度检测）
_JS_FINGERPRINT = r"""() => ({
  url: location.href,
  title: document.title,
  count: document.querySelectorAll('input, button, a, textarea, select, [role=button]').length,
  text: document.body ? (document.body.innerText || '').length : 0
})"""


#: F-08-06：只有「超时」和「连接层错误」才值得重试一次
_NAV_RETRY_HINTS = ("timeout", "net::err", "econnreset", "connection reset",
                    "tunnel connection failed", "err_connection")

#: 这些错误重试也不会变（证书/域名/URL/被自己中止），直接返回第一次的结果
_NAV_NO_RETRY_HINTS = ("cert_", "err_cert", "name_not_resolved", "err_name",
                       "err_invalid_url", "err_aborted", "err_ssl")


def _should_retry_nav(error: str) -> bool:
    text = (error or "").lower()
    if any(hint in text for hint in _NAV_NO_RETRY_HINTS):
        return False
    return any(hint in text for hint in _NAV_RETRY_HINTS)


def _goto_once(session, url: str, wait_until: str, timeout_ms: int) -> str:
    try:
        response = session.page.goto(url, wait_until=wait_until, timeout=timeout_ms)
        session.last_status = int(getattr(response, "status", 0) or 0) if response else 0
        session._settle_after_load()
        return ""
    except Exception as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"


def _nav_with_retry(
    session, url: str, wait_until: str, timeout_ms: int, allow_retry: bool = True
) -> str:
    """打开页面；超时/网络错误时用 3 倍超时**再试一次**（有界，最多两次）。

    浏览器导航比 curl 慢很多（R3 实测 3–10 倍），默认 12s 会把只是慢的站点
    误判成 ``page_error``。这里不提高默认值，而是让「慢一次」有机会自愈：
    重试只在失败后发生，成功路径的耗时完全不变。

    重试前必须换一个新 page：上一次导航还挂在浏览器里，在同一个 page 上再
    ``goto`` 会立刻以 ``net::ERR_ABORTED`` 失败（本地实测三种绕法里只有换页
    有效），那样「重试」等于没试。

    分享页探测会关掉这一层重试（``allow_retry=False``）：探测自己有「2 次尝试 + 120s 总预算」，
    两处重试叠加会让最坏耗时变成 2×2 次导航，预算就控不住了。
    """
    first = _goto_once(session, url, wait_until, timeout_ms)
    if not first:
        return ""
    if not allow_retry or not _should_retry_nav(first):
        return first
    session.nav_retry = True
    session.nav_attempts = 2
    try:
        session._replace_page()
    except Exception:  # noqa: BLE001 - 换页失败就退回原 page 再试
        pass
    second = _goto_once(session, url, wait_until, timeout_ms * 3)
    if not second:
        return ""
    return f"{first}（重试 {timeout_ms * 3}ms 仍失败: {second}）"


# --------------------------------------------------------------------------- #
# 会话
# --------------------------------------------------------------------------- #
class BrowserSession:
    """一个站点的活动会话：持有一个 context 及其页面，可反复观察与操作。"""

    def __init__(self, manager: "SessionManager", context, page, entry_url: str = "") -> None:
        self.manager = manager
        self.context = context
        self.page = page
        self.entry_url = entry_url
        self.error = ""
        self.action_count = 0
        self.started_at = time.time()
        self.max_no_progress = DEFAULT_MAX_NO_PROGRESS
        self.consecutive_no_progress = 0
        self.actions: list[dict] = []
        self._frame_chain_cache: dict[Any, str] = {}
        self.nav_attempts = 1          # F-08-06：导航总尝试次数（含重试）
        self.nav_retry = False         # 是否因超时/网络错误重试过
        self._downloads: list[Any] = []
        self._url_before_action: str = ""
        self._closed = False
        #: 最近一次导航的 HTTP 状态码（0 表示未拿到响应，如导航失败或非 HTTP）
        self.last_status: int = 0
        page.set_default_timeout(CONFIG.get("page_timeout_ms", 8000))
        # 下载监听必须在任何触发动作之前注册：会话一建立就挂上
        page.on("download", self._on_download)
        self._known_pages = 1
        # 新标签页（target=_blank）同样要挂下载监听，否则切页后下载事件会丢
        context.on("page", self._on_new_page)

    def _on_download(self, download) -> None:
        self._downloads.append(download)

    def _on_new_page(self, new_page) -> None:
        try:
            new_page.set_default_timeout(CONFIG.get("page_timeout_ms", 8000))
            new_page.on("download", self._on_download)
        except Exception:  # noqa: BLE001 - 页面可能已经关掉
            pass

    # ---- 生命周期 ----
    def __enter__(self) -> "BrowserSession":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def close(self) -> None:
        """关闭页面与上下文；重复调用安全。"""
        if self._closed:
            return
        self._closed = True
        try:
            if not self.page.is_closed():
                self.page.close()
        except Exception:
            pass
        try:
            self.context.close()
        except Exception:
            pass

    @property
    def closed(self) -> bool:
        return self._closed

    # ---- 导航 ----
    def _replace_page(self):
        """在同一条 context 里换一个新 page（导航重试用）。Cookie / 存储都保留。"""
        old = self.page
        page = self.context.new_page()
        page.set_default_timeout(CONFIG.get("page_timeout_ms", 8000))
        page.on("download", self._on_download)
        self.page = page
        try:
            if not old.is_closed():
                old.close()
        except Exception:  # noqa: BLE001
            pass
        return page

    def goto(self, url: str, timeout_ms: int | None = None) -> str:
        """在当前页面导航（复用同一 context，不清 Cookie）。

        F-08-06：超时/网络错误时按 3 倍超时重试一次，并置 ``nav_retry``。
        """
        timeout = timeout_ms or CONFIG.get("nav_timeout_ms", 12000)
        self.error = _nav_with_retry(self, url, "domcontentloaded", timeout)
        if self.error:
            self.last_status = 0
        return self.error

    def _settle_after_load(self, budget_ms: int = 2500) -> None:
        """等页面安静下来：优先用 networkidle，超时就算了（不阻塞观察）。"""
        try:
            self.page.wait_for_load_state("networkidle", timeout=budget_ms)
        except Exception:
            pass

    # ---- 观察 ----
    def observe(self, settle: bool = False) -> PageSnapshot:
        """采集当前页面的控件、iframe、浮层与语言线索。

        ``settle=True`` 时先等一次短暂网络空闲（异步控件渲染用），默认不等待，
        需要等具体元素请用 ``wait_for``。
        """
        if self._closed:
            return PageSnapshot(url="", title="", error="会话已关闭")
        if settle:
            self._settle_after_load(1500)

        try:
            self._sync_pages()
            page = self.page
            urls = [p.url for p in self.context.pages]
            warnings: list[str] = []
            unsupported: list[str] = []

            main = self._snapshot_frame(page.main_frame, "")
            snapshot = PageSnapshot(
                url=main.get("url", "") or page.url,
                title=main.get("title", ""),
                controls=[],
                text_sample=main.get("body_text", ""),
                lang=main.get("html_lang") or main.get("meta_lang", ""),
                ready_state=main.get("ready_state", ""),
                tab_count=len(urls),
                captured_at=datetime.now().isoformat(timespec="seconds"),
            )
            if not main:
                snapshot.error = "主文档观察失败"
                return snapshot

            self._frame_chain_cache = {}
            self._add_frame_controls(snapshot, main, "", warnings, unsupported)

            for frame in page.frames:
                if frame == page.main_frame:
                    continue
                chain = self._frame_chain(frame)
                data = self._snapshot_frame(frame, chain)
                if not data:
                    unsupported.append(f"FRAME_EVALUATE_FAILED: frame '{chain or frame.url}' 无法读取，内部控件未纳入")
                    continue
                snapshot.frames.append(chain)
                self._add_frame_controls(snapshot, data, chain, warnings, unsupported)

            for raw in main.get("popups", []):
                snapshot.popups.append(
                    PopupInfo(
                        kind=raw.get("kind", "unknown"),
                        selector=raw.get("selector", ""),
                        text=raw.get("text", ""),
                        dismiss_selector=raw.get("dismiss", ""),
                    )
                )

            # 明确记录“看不到但可能存在”的情况，不假装没有上传控件
            custom_tags = main.get("custom_tags", []) or []
            if not snapshot.file_inputs and custom_tags:
                warnings.append(
                    "未发现文件输入框，但页面含自定义元素 "
                    + ", ".join(custom_tags[:5])
                    + "；若其使用 closed shadow root，内部控件无法检查"
                )
                unsupported.append("CLOSED_SHADOW_ROOT_POSSIBLE: 自定义元素的 closed shadow root 不可见")
            if main.get("shadow_open"):
                warnings.append(f"检测到 {main.get('shadow_open')} 个开放 shadow root，已尝试穿透采集")
            if snapshot.tab_count > 1:
                warnings.append(
                    f"当前上下文有 {snapshot.tab_count} 个标签页；"
                    f"活动页为 {snapshot.url}"
                    + ("（已接管动作后新开的标签页）" if snapshot.tab_count == self._known_pages else "")
                )

            snapshot.warnings = warnings
            snapshot.unsupported = unsupported
            return snapshot
        except Exception as exc:  # noqa: BLE001
            return PageSnapshot(url=self.page.url if not self.page.is_closed() else "",
                                title="", error=f"{type(exc).__name__}: {exc}")

    def _sync_pages(self) -> None:
        """动作可能打开新标签页：接管最新打开的那个，而不是只统计数量。

        只有「这次动作之后多出来的、且不是空白页」的新页才接管；原页仍活着且没有
        新页时保持不动。这样 ``nth-of-type`` 之类的定位仍然作用在当前活动页上。
        """
        pages = [p for p in self.context.pages if not p.is_closed()]
        if not pages:
            return
        if self.page.is_closed():
            self.page = pages[-1]
            self._known_pages = len(pages)
            return
        if len(pages) > self._known_pages:
            newest = pages[-1]
            if newest is not self.page:
                try:
                    blank = newest.url in ("", "about:blank")
                except Exception:  # noqa: BLE001
                    blank = True
                if not blank:
                    self.page = newest
        self._known_pages = len(pages)

    def _snapshot_frame(self, frame, chain: str) -> dict:
        try:
            data = frame.evaluate(_COLLECT_JS)
            data["_chain"] = chain
            return data
        except Exception:
            return {}

    def _add_frame_controls(
        self,
        snapshot: PageSnapshot,
        data: dict,
        chain: str,
        warnings: list[str],
        unsupported: list[str],
    ) -> None:
        for raw in data.get("controls", []):
            raw["frame"] = chain
            snapshot.controls.append(_to_control(raw))
        if data.get("file_inputs", 0) and not any(
            c.control_type == "file_input" and c.frame == chain for c in snapshot.controls
        ):
            # 页面上有 file input，但没被采集器拿到（例如在 closed shadow 内）
            unsupported.append(
                f"FILE_INPUT_NOT_COLLECTED: frame '{chain or 'main'}' 报告 {data['file_inputs']} 个 file input 但控件列表缺失"
            )

    def _frame_chain(self, frame) -> str:
        """把 iframe 链路算成 'iframe#a >> iframe#b' 形式。"""
        if frame in self._frame_chain_cache:
            return self._frame_chain_cache[frame]
        parts: list[str] = []
        current = frame
        guard = 0
        while current is not None and current.parent_frame is not None and guard < 6:
            guard += 1
            selector = ""
            try:
                handle = current.frame_element()
                selector = handle.evaluate(_JS_FRAME_SELECTOR) or ""
            except Exception:
                selector = ""
            if not selector:
                name = current.name or ""
                selector = f"iframe[name={name}]" if name else "iframe"
            parts.append(selector)
            current = current.parent_frame
        chain = " >> ".join(reversed(parts))
        self._frame_chain_cache[frame] = chain
        return chain

    def frame_paths(self) -> list[str]:
        return [self._frame_chain(f) for f in self.page.frames if f is not self.page.main_frame]

    def _frame_by_path(self, path: str):
        """把观察时的 frame 链路还原成当前页面里的 frame 对象。"""
        if not path:
            return self.page.main_frame
        for frame in self.page.frames:
            if frame is self.page.main_frame:
                continue
            if self._frame_chain(frame) == path:
                return frame
        raise LocatorNotFoundError(
            f"frame 上下文不存在: {path}",
            "页面可能已经跳转或 iframe 被替换，请重新 observe 后再操作",
        )

    def _fingerprint(self) -> tuple:
        """轻量页面指纹，用于判断动作后页面是否真的有变化。"""
        try:
            data = self.page.evaluate(_JS_FINGERPRINT)
            return (data.get("url"), data.get("title"), data.get("count"), data.get("text"))
        except Exception:
            return (self.page.url if not self.page.is_closed() else "", "", 0, 0)

    # ---- 动作 ----
    def act(
        self,
        action: str,
        selector: str = "",
        value: str = "",
        frame: str = "",
        timeout_ms: int | None = None,
    ) -> ActionResult:
        """在当前页面执行一个动作。定位器每次都重新解析，不复用旧快照。"""
        started = time.time()
        timeout = timeout_ms or DEFAULT_ACTION_TIMEOUT_MS
        result = ActionResult(action=action, ok=False, selector=selector, frame=frame)
        fingerprint_before = self._fingerprint()
        self._url_before_action = self.page.url

        try:
            if action == "navigate":
                if not value:
                    raise BrowserError("navigate 需要目标地址")
                self.goto(value, timeout_ms=timeout)
                result.ok = not self.error
                if not result.ok:
                    result.error_code = "NETWORK_ERROR"
                    result.error = self.error
            elif action == "upload_file":
                locator = self._locator(selector, frame)
                self._require_type(locator, selector, "file")
                locator.set_input_files(value, timeout=timeout)
                result.ok = True
            elif action == "fill":
                locator = self._locator(selector, frame)
                locator.fill(value, timeout=timeout)
                result.ok = True
            elif action == "click":
                locator = self._locator(selector, frame)
                self._require_actionable(locator, selector)
                locator.click(timeout=timeout)
                result.ok = True
            elif action == "select":
                locator = self._locator(selector, frame)
                try:
                    locator.select_option(label=value, timeout=timeout)
                except Exception:
                    locator.select_option(value=value, timeout=timeout)
                result.ok = True
            elif action == "check":
                locator = self._locator(selector, frame)
                if str(value).lower() == "false":
                    locator.uncheck(timeout=timeout)
                else:
                    locator.check(timeout=timeout)
                result.ok = True
            elif action == "extract_link":
                locator = self._locator(selector, frame)
                result.value = self._read_link(locator)
                result.ok = bool(result.value)
                if not result.ok:
                    result.error_code = "LINK_NOT_FOUND"
                    result.error = "控件里没有可用的链接值"
            elif action == "download":
                target = selector or value
                path = self.click_and_download(target, frame=frame, timeout_ms=timeout)
                result.value = path
                result.ok = bool(path)
            elif action == "wait":
                if selector:
                    self.wait_for(Condition("element_visible", target=selector, timeout_ms=timeout))
                else:
                    # 显式等待动作：没有条件可等时才退化为定时等待
                    self.page.wait_for_timeout(timeout)
                result.ok = True
            elif action == "verify":
                raise UnsupportedScenario(
                    "verify 是校验动作，请在会话层用 wait_for() 执行",
                    reason="VERIFY_NOT_AN_ACTION",
                )
            else:
                raise UnsupportedScenario(f"会话层不支持动作 {action}", reason="UNKNOWN_ACTION")
        except NoProgressError:
            raise
        except (LocatorError, UnsupportedScenario):
            # 定位歧义/找不到/不支持的场景属于规划或契约错误，直接抛出，避免调用方忽略
            raise
        except BrowserError as exc:
            result.error_code = getattr(exc, "code", "BROWSER_ERROR")
            result.error = exc.message
        except Exception as exc:  # noqa: BLE001 - Playwright 异常类型不稳定
            result.error_code = _classify_playwright_error(exc)
            result.error = f"{type(exc).__name__}: {exc}"

        result.elapsed_ms = int((time.time() - started) * 1000)
        if result.ok:
            try:
                self.page.wait_for_timeout(150)  # 进度检测用的最小抖动，不是等待手段
                after = self._fingerprint()
                result.progress = after != fingerprint_before
            except Exception:
                result.progress = False
            if result.progress:
                self.consecutive_no_progress = 0
            else:
                self.consecutive_no_progress += 1
                if self.consecutive_no_progress > self.max_no_progress:
                    self.actions.append(result.to_dict())
                    raise NoProgressError(
                        f"连续 {self.consecutive_no_progress} 步没有页面变化，停止以免空转",
                        "检查动作是否点到了无效控件，或页面是否卡在加载中",
                    )

        self.action_count += 1
        self.actions.append(result.to_dict())
        return result

    # ---- 定位器 ----
    def locator_count(self, selector: str, frame: str = "") -> int:
        """只统计命中数量，不抛异常（-1 表示表达式本身无效）。

        执行器在动作前用它做「歧义预检」：命中多个必须明确失败，
        而不是默认点第一个；命中 0 个不在此处判失败，交给动作自身的等待。
        """
        if not selector:
            return -1
        try:
            return self._frame_by_path(frame).locator(selector).count()
        except Exception:
            return -1

    def _locator(self, selector: str, frame: str = ""):
        """在当前页面重新解析选择器：0 个报找不到，多个报歧义。"""
        if not selector:
            raise LocatorNotFoundError("缺少定位表达式", "动作必须带 selector")
        target_frame = self._frame_by_path(frame)
        locator = target_frame.locator(selector)
        try:
            count = locator.count()
        except Exception as exc:  # noqa: BLE001
            raise LocatorNotFoundError(f"定位表达式无效: {selector} ({exc})") from exc
        if count == 0:
            raise LocatorNotFoundError(
                f"定位不到元素: {selector}" + (f"（frame={frame}）" if frame else ""),
                "页面可能已跳转或控件尚未渲染，请重新 observe 或先 wait_for",
            )
        if count > 1:
            raise AmbiguousLocatorError(
                f"定位命中 {count} 个元素，拒绝默认取第一个: {selector}",
                selector=selector,
                match_count=count,
                hint="请使用更具体的选择器（id / 父节点范围 / aria-label）",
            )
        return locator

    def _require_type(self, locator, selector: str, input_type: str) -> None:
        actual = locator.evaluate("el => (el.getAttribute('type') || '').toLowerCase()")
        if actual != input_type:
            raise LocatorNotFoundError(
                f"控件类型不符: {selector} 的 type={actual or '(空)'}，期望 {input_type}",
                "上传前必须确认目标是 input[type=file]",
            )

    def _require_actionable(self, locator, selector: str) -> None:
        try:
            if not locator.is_visible():
                raise LocatorNotFoundError(f"控件不可见: {selector}", "可先关闭遮挡浮层或滚动到元素")
            if not locator.is_enabled():
                raise LocatorNotFoundError(f"控件被禁用: {selector}")
        except LocatorNotFoundError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise LocatorNotFoundError(f"无法检查控件状态: {selector} ({exc})") from exc

    def read_link(self, selector: str, frame: str = "") -> str:
        """读取控件里的链接/文本值（定位不唯一会抛错，不会静默取第一个）。"""
        return self._read_link(self._locator(selector, frame))

    @staticmethod
    def _read_link(locator) -> str:
        try:
            return locator.evaluate(
                """el => {
                    if (el.tagName === 'A') return el.href || '';
                    if (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA') return el.value || '';
                    return (el.innerText || el.textContent || '').trim();
                }"""
            ) or ""
        except Exception:
            return ""

    # ---- 条件等待 ----
    def wait_for(
        self, condition: Condition, timeout_ms: int | None = None, frame: str = ""
    ) -> bool:
        """等待一个结构化条件成立；超时抛 ConditionTimeout。

        支持：element_visible / element_hidden / element_present / element_enabled /
        url_changed / url_matches / text_visible / text_absent / value_equals /
        download_started。
        其余（link_found、file_exists、hash_matches）属于执行器语义，这里明确拒绝。
        """
        if condition is None:
            raise UnsupportedScenario("wait_for 需要 condition", reason="MISSING_CONDITION")
        timeout = timeout_ms or condition.timeout_ms or DEFAULT_ACTION_TIMEOUT_MS
        ctype = condition.type
        target_frame = self._frame_by_path(frame)

        try:
            if ctype == "element_visible":
                target_frame.locator(condition.target).first.wait_for(state="visible", timeout=timeout)
            elif ctype == "element_hidden":
                target_frame.locator(condition.target).first.wait_for(state="hidden", timeout=timeout)
            elif ctype == "element_present":
                # T21（F-R7-01）：只要挂到 DOM 就算成立，可见/隐藏都可以。
                target_frame.locator(condition.target).first.wait_for(state="attached", timeout=timeout)
            elif ctype == "element_enabled":
                self._wait_until(
                    lambda: self._is_enabled(condition.target, frame), timeout,
                    f"元素可交互 {condition.target}",
                )
            elif ctype == "url_changed":
                # 以「执行动作前的 URL」为基准，而不是调用 wait_for 时的 URL
                baseline = self._url_before_action or self.page.url
                self.page.wait_for_url(lambda url: url != baseline, timeout=timeout)
            elif ctype == "url_matches":
                self.page.wait_for_url(re.compile(condition.value), timeout=timeout)
            elif ctype == "text_visible":
                target_frame.get_by_text(condition.value, exact=False).first.wait_for(
                    state="visible", timeout=timeout
                )
            elif ctype == "text_absent":
                self._wait_until(
                    lambda: target_frame.get_by_text(condition.value, exact=False).count() == 0,
                    timeout,
                    f"文本消失 {condition.value}",
                )
            elif ctype == "value_equals":
                self._wait_until(
                    lambda: self._read_value(condition.target, frame) == condition.value,
                    timeout,
                    f"{condition.target} 的值等于 {condition.value}",
                )
            elif ctype == "download_started":
                self.wait_for_download(timeout_ms=timeout)
            else:
                raise UnsupportedScenario(
                    f"会话层不处理条件类型 {ctype}",
                    reason=f"CONDITION_NOT_BROWSER_LEVEL:{ctype}",
                    hint="link_found/file_exists/hash_matches 由执行器（Step5/6）判定",
                )
            return True
        except (UnsupportedScenario, NoProgressError):
            raise
        except ConditionTimeout:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ConditionTimeout(
                f"条件未在 {timeout}ms 内成立: {condition.describe()}",
                condition=ctype,
                hint=f"底层错误: {type(exc).__name__}: {exc}",
            ) from exc

    def _wait_until(self, predicate, timeout_ms: int, label: str, interval_ms: int = 200) -> bool:
        deadline = time.time() + timeout_ms / 1000
        while time.time() < deadline:
            try:
                if predicate():
                    return True
            except Exception:
                pass
            time.sleep(interval_ms / 1000)
        raise ConditionTimeout(f"等待超时（{timeout_ms}ms）: {label}", condition=label)

    def _is_enabled(self, selector: str, frame: str = "") -> bool:
        locator = self._frame_by_path(frame).locator(selector).first
        return locator.is_visible() and locator.is_enabled()

    def _read_value(self, selector: str, frame: str = "") -> str:
        try:
            return self._frame_by_path(frame).locator(selector).first.input_value(timeout=1000)
        except Exception:
            return ""

    # ---- 上传完成 / 下载 ----
    def wait_for_upload_complete(
        self, marker_selector: str = "", timeout_ms: int | None = None
    ) -> dict:
        """等待“上传完成”迹象。

        有 ``marker_selector`` 时等该元素出现（站点自己的完成标识）；
        没有时退化为「file input 已选中文件 + 网络空闲」，**只能作为弱证据**，
        真正的成功判定要看分享链接与文件哈希（Step5/Step6）。
        """
        timeout = timeout_ms or 60000
        evidence: dict = {"method": "", "marker": marker_selector, "elapsed_ms": 0}
        started = time.time()
        if marker_selector:
            self.wait_for(Condition("element_visible", target=marker_selector, timeout_ms=timeout))
            evidence["method"] = "marker_visible"
        else:
            def _files_selected() -> bool:
                return self.page.evaluate(
                    "() => Array.from(document.querySelectorAll('input[type=file]')).some(i => i.files && i.files.length > 0)"
                )

            self._wait_until(_files_selected, timeout, "file input 已选中文件")
            self._settle_after_load(3000)
            evidence["method"] = "file_selected_and_network_idle"
        evidence["elapsed_ms"] = int((time.time() - started) * 1000)
        return evidence

    def wait_for_download(self, timeout_ms: int | None = None):
        """等待下载事件。

        监听在会话创建时就已注册（早于任何触发动作），这里只负责等第一次事件。
        """
        timeout = timeout_ms or 60000
        deadline = time.time() + timeout / 1000
        while time.time() < deadline:
            if self._downloads:
                return self._downloads[-1]
            time.sleep(0.1)
        raise ConditionTimeout(f"未在 {timeout}ms 内收到下载事件", condition="download_started")

    def click_and_download(
        self,
        selector: str,
        save_path: str = "",
        frame: str = "",
        timeout_ms: int | None = None,
        save_dir: str = "",
    ) -> str:
        """点击并保存下载文件，返回落盘路径。监听在点击之前注册。

        ``save_path`` 给完整文件路径；``save_dir`` 给目录，文件名取浏览器建议名并去重。
        两者都不给时落到 ``<output_dir>/downloads``（仅供调试）。
        """
        timeout = timeout_ms or 60000
        if not hasattr(self, "_downloads"):
            self._downloads = []
        locator = self._locator(selector, frame)
        self._require_actionable(locator, selector)
        try:
            with self.page.expect_download(timeout=timeout) as info:
                locator.click(timeout=timeout)
            download = info.value
        except Exception as exc:  # noqa: BLE001
            raise ConditionTimeout(
                f"点击后没有触发下载: {selector}",
                condition="download_started",
                hint=f"{type(exc).__name__}: {exc}",
            ) from exc

        if save_path:
            target = Path(save_path)
        else:
            base = Path(save_dir) if save_dir else Path(CONFIG["output_dir"]) / "downloads"
            target = _unique_download_path(base, download.suggested_filename or "download.bin")
        target.parent.mkdir(parents=True, exist_ok=True)
        download.save_as(str(target))
        self._downloads.append(download)
        return str(target)

    # ---- 浮层 ----
    def dismiss_popups(self) -> list[dict]:
        """尝试关闭 Cookie / 隐私浮层，返回实际执行的动作（不保证站点真的消失）。"""
        done: list[dict] = []
        snapshot = self.observe()
        for popup in snapshot.popups:
            if not popup.dismiss_selector:
                done.append({"kind": popup.kind, "selector": popup.selector, "dismissed": False,
                             "reason": "未找到接受按钮"})
                continue
            try:
                locator = self._locator(popup.dismiss_selector)
                locator.click(timeout=5000)
                done.append({"kind": popup.kind, "selector": popup.selector,
                             "dismiss": popup.dismiss_selector, "dismissed": True})
            except BrowserError as exc:
                done.append({"kind": popup.kind, "selector": popup.selector, "dismissed": False,
                             "reason": exc.message})
        return done

    # ---- 统计 ----
    def stats(self) -> dict:
        return {
            "entry_url": self.entry_url,
            "current_url": self.page.url if not self.page.is_closed() else "",
            "action_count": self.action_count,
            "elapsed_seconds": round(time.time() - self.started_at, 2),
            "consecutive_no_progress": self.consecutive_no_progress,
            "max_no_progress": self.max_no_progress,
            "actions": list(self.actions),
        }


def _unique_download_path(directory: Path, suggested: str) -> Path:
    """在目标目录里生成不冲突的文件名（同名文件不覆盖，避免复用历史下载）。"""
    name = Path(str(suggested or "download.bin").replace("\\", "/")).name or "download.bin"
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name)[:120] or "download.bin"
    directory.mkdir(parents=True, exist_ok=True)
    candidate = directory / name
    stem, suffix = candidate.stem, candidate.suffix
    index = 1
    while candidate.exists():
        candidate = directory / f"{stem}-{index}{suffix}"
        index += 1
    return candidate


def _to_control(raw: dict) -> ControlInfo:
    return ControlInfo(
        tag=raw.get("tag", ""),
        control_type=raw.get("control_type", "other"),
        selector=raw.get("selector", ""),
        selector_kind=raw.get("selector_kind", "css"),
        name=raw.get("name", ""),
        id=raw.get("id", ""),
        placeholder=raw.get("placeholder", ""),
        text=raw.get("text", ""),
        aria_label=raw.get("aria_label", ""),
        accept=raw.get("accept", ""),
        label=raw.get("label", ""),
        frame=raw.get("frame", ""),
        visible=bool(raw.get("visible", True)),
        disabled=bool(raw.get("disabled", False)),
        checked=bool(raw.get("checked", False)),
        readonly=bool(raw.get("readonly", False)),
        value=raw.get("value", ""),
        unique=bool(raw.get("unique", True)),
        match_count=int(raw.get("match_count", 0) or 0),
        extra={
            "href": raw.get("href", ""),
            "in_shadow": raw.get("in_shadow", False),
            "region": raw.get("region", ""),
            "in_form": bool(raw.get("in_form", False)),
            "near_file": bool(raw.get("near_file", False)),
            # T22（F-R7-07）：几何邻近（300/600px，fixed 除外）——与 near_file 取或
            "near_file_geom": bool(raw.get("near_file_geom", False)),
            "in_dialog": bool(raw.get("in_dialog", False)),
            # T17：表单归属（见 analyzer._pick_submit）
            "form_has_file": int(raw.get("form_has_file") or 0),
            "form_id": str(raw.get("form_id") or ""),
            "form_action": str(raw.get("form_action") or ""),
            "form_index": int(raw.get("form_index") if raw.get("form_index") is not None else -1),
            # T14：菜单/开关语义（见 analyzer._is_menu_like）
            "role": str(raw.get("role") or "").lower(),
            "aria_haspopup": str(raw.get("aria_haspopup") or ""),
            "aria_expanded": str(raw.get("aria_expanded") or ""),
            "aria_pressed": str(raw.get("aria_pressed") or ""),
            # T19：控件自身含 file input（dropzone/picker 本体）与视口浮标
            "contains_file": int(raw.get("contains_file") or 0),
            "fixed_position": bool(raw.get("fixed_position", False)),
        },
    )


def _classify_playwright_error(exc: Exception) -> str:
    name = type(exc).__name__
    text = str(exc).lower()
    if "timeout" in name.lower() or "timeout" in text:
        return "TIMEOUT"
    if "net::" in text or "connection" in text or "dns" in text:
        return "NETWORK_ERROR"
    return "BROWSER_ERROR"


# --------------------------------------------------------------------------- #
# 管理器
# --------------------------------------------------------------------------- #
class SessionManager:
    """管理 Playwright 实例与多个隔离会话。"""

    def __init__(
        self,
        headless: bool | None = None,
        proxy: str | None = None,
        launch_args: list[str] | None = None,
    ) -> None:
        self.headless = CONFIG.get("headless", True) if headless is None else headless
        self.proxy = CONFIG.get("proxy", "") if proxy is None else proxy
        self.launch_args = launch_args or []
        self._pw = None
        self._browser = None
        self._sessions: list[BrowserSession] = []
        self.opened_count = 0

    # ---- 生命周期 ----
    def start(self) -> "SessionManager":
        if self._browser is not None:
            return self
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        kwargs: dict[str, Any] = {"headless": self.headless}
        if self.proxy:
            kwargs["proxy"] = {"server": self.proxy}
        if self.launch_args:
            kwargs["args"] = self.launch_args
        self._browser = self._pw.chromium.launch(**kwargs)
        return self

    @property
    def is_started(self) -> bool:
        return self._browser is not None

    def __enter__(self) -> "SessionManager":
        return self.start()

    def __exit__(self, *exc_info) -> None:
        self.close()

    def open(
        self,
        url: str,
        wait_until: str = "domcontentloaded",
        timeout_ms: int | None = None,
        context_options: dict | None = None,
        allow_nav_retry: bool = True,
    ) -> BrowserSession:
        """新建隔离上下文并打开页面。打开失败不抛异常，错误记在 session.error。

        ``allow_nav_retry=False`` 时不做 3× 超时重试，耗时严格由调用方给的
        ``timeout_ms`` 决定（分享页探测的 120s 总预算靠它兜住）。
        """
        self.start()
        assert self._browser is not None
        options = {"ignore_https_errors": True}
        if context_options:
            options.update(context_options)
        context = self._browser.new_context(**options)
        page = context.new_page()
        session = BrowserSession(self, context, page, entry_url=url)
        self._sessions.append(session)
        self.opened_count += 1
        timeout = timeout_ms or CONFIG.get("nav_timeout_ms", 12000)
        session.error = _nav_with_retry(
            session, url, wait_until, timeout, allow_retry=allow_nav_retry
        )
        return session

    def close(self) -> None:
        """关闭所有会话、浏览器与 Playwright；异常也继续清理。"""
        for session in self._sessions:
            try:
                session.close()
            except Exception:
                pass
        self._sessions.clear()
        try:
            if self._browser is not None:
                self._browser.close()
        except Exception:
            pass
        self._browser = None
        try:
            if self._pw is not None:
                self._pw.stop()
        except Exception:
            pass
        self._pw = None

    def stats(self) -> dict:
        return {
            "started": self.is_started,
            "sessions_opened": self.opened_count,
            "sessions_alive": len([s for s in self._sessions if not s.closed]),
        }


def open_session(url: str, headless: bool | None = None) -> tuple[SessionManager, BrowserSession]:
    """一次性便捷入口：返回 (manager, session)，调用方负责 manager.close()。"""
    manager = SessionManager(headless=headless)
    session = manager.open(url)
    return manager, session
