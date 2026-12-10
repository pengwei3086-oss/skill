"""T22（F-R7-07）：提交控件「能不能点」的**唯一**判据。

R7-A / R7 重测暴露的问题不是「规划器没有表单判据」，而是**三处判据各写一套**：

- 规划期 ``_pick_submit``：``in_form`` 要求 ``form_has_file > 0``，否则要求
  ``control.extra["near_file"]``（``sbNearFile`` 的**容器**语义：父/祖父节点里有文件框）；
- 执行期护栏 ``_JS_SUBMIT_FORM``：只算**几何**远近（``|top| < 300 && |left| < 600``）；
- T21 重观察 ``_submit_control_usable``：复用执行期那套。

于是 ``securetransfer.fr`` / ``share2file.com`` / ``khamli.com`` 这类「无 ``<form>``
+ 竖向堆叠」的 SPA 在规划期是 ``near_file=true``（容器或浮层判定宽松），执行期是
``near=false``（几何超阈值）→ 必撞 ``SUBMIT_FORM_MISMATCH``；三站一凑，停批规则把
整批打断。

T22 的做法：把判据收成一个函数，规划期、执行期、重观察**同一份**：

    可以点 = 所属 form 里有文件框
             或「不在任何 form 内 且 邻近文件框（容器邻近 或 几何邻近）」

两个"邻近"都保留，是因为它们各有盲区：容器判据抓得住「同一卡片里但坐标跳开」的
布局，几何判据抓得住「跨容器但视觉上就贴在文件框下面」的布局。任一成立即可点，
但**必须**由同一个函数下结论，避免规划放行、执行拒点。
"""

from __future__ import annotations

#: 几何邻近阈值（像素），与 ``browser._JS_SUBMIT_FORM`` 里的常量必须一致。
NEAR_TOP_PX = 300
NEAR_LEFT_PX = 600

#: 规划期写进 ``details["submit_rejected"]`` 的原因码。
REASON_FORM_MISMATCH = "FORM_MISMATCH_RISK"
REASON_FORM_HAS_NO_FILE = "FORM_HAS_NO_FILE"


def near_by_geometry(rect: dict | None, file_rects) -> bool:
    """``rect`` 与任一文件框是否在阈值内（纯函数，便于本地 fixture 断言）。

    ``rect`` 形如 ``{"top": 120.0, "left": 40.0}``；取不到坐标（隐藏元素）即判否。
    """
    if not rect:
        return False
    try:
        top = float(rect.get("top"))
        left = float(rect.get("left"))
    except (TypeError, ValueError):
        return False
    for other in file_rects or ():
        if not other:
            continue
        try:
            dy = abs(top - float(other.get("top")))
            dx = abs(left - float(other.get("left")))
        except (TypeError, ValueError):
            continue
        if dy < NEAR_TOP_PX and dx < NEAR_LEFT_PX:
            return True
    return False


def can_submit(
    *,
    has_form: bool,
    form_has_file: int,
    near_file: bool = False,
    near_geom: bool = False,
) -> tuple[bool, str]:
    """提交控件是否可以用（点下去是"提交这次上传"，不是别的东西）。

    返回 ``(ok, reason)``；``reason`` 为空表示通过，否则是可以写进
    ``submit_rejected`` / 错误码的自由文本码。
    """
    if has_form:
        if int(form_has_file or 0) > 0:
            return True, ""
        # 表单里没有文件框：这就是联系/反馈/订阅表单的 submit。
        return False, REASON_FORM_HAS_NO_FILE
    if near_file or near_geom:
        return True, ""
    return False, REASON_FORM_MISMATCH


def can_submit_control(control, *, near_geom: bool = False) -> tuple[bool, str]:
    """规划期便捷入口：直接用 ``Control`` 上已采好的字段下结论。

    防御性：误传 ``Candidate``（包装对象）时自动取 ``.control``——T22 首版就因为
    传了 Candidate，``getattr(extra)`` 拿到空 dict，把「选后才出现」的按钮一律判死。
    """
    if not hasattr(control, "extra") and hasattr(control, "control"):
        control = control.control
    extra = getattr(control, "extra", {}) or {}
    return can_submit(
        has_form=bool(extra.get("in_form")),
        form_has_file=int(extra.get("form_has_file") or 0),
        near_file=bool(extra.get("near_file")),
        near_geom=bool(near_geom if near_geom else extra.get("near_file_geom")),
    )
