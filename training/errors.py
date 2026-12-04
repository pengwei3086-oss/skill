"""训练模块的异常类型。

统一成少数几类，便于入口区分「用户输入问题」和「环境依赖问题」，
并给出可执行的修复提示，而不是抛一堆原始 traceback。
"""

from __future__ import annotations


class TrainingError(RuntimeError):
    """训练模块所有可预期错误的基类。"""

    #: 命令行的退出码，子类可覆盖
    exit_code = 1

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint

    def render(self) -> str:
        if self.hint:
            return f"{self.message}\n提示: {self.hint}"
        return self.message


class InputError(TrainingError):
    """输入清单/参数不可用：文件缺失、缺列、无匹配站点等。"""

    exit_code = 3


class DependencyError(TrainingError):
    """运行环境缺少依赖：openpyxl / playwright / Chromium 等。"""

    exit_code = 4


class PlanValidationError(TrainingError):
    """次序表未通过结构校验（未知动作、缺定位器、未知条件类型等）。"""

    exit_code = 6


class NotImplementedStepError(TrainingError):
    """当前 Step 尚未实现的能力，调用时明确拒绝而不是假装可用。"""

    exit_code = 5


# --------------------------------------------------------------------------- #
# 浏览器会话（Step3）：运行期错误，退出码统一为 1，靠 error_code 区分
# --------------------------------------------------------------------------- #
class BrowserError(TrainingError):
    """浏览器会话运行期可预期错误基类。"""

    exit_code = 1

    #: 机器可读原因，写入 run.error_code / 控件日志
    code = "BROWSER_ERROR"


class LocatorError(BrowserError):
    """定位表达式无法唯一解析。"""

    code = "LOCATOR_ERROR"


class LocatorNotFoundError(LocatorError):
    code = "LOCATOR_NOT_FOUND"


class AmbiguousLocatorError(LocatorError):
    """命中多个元素。禁止默认取第一个。"""

    code = "LOCATOR_AMBIGUOUS"

    def __init__(self, message: str, selector: str = "", match_count: int = 0, hint: str = "") -> None:
        super().__init__(message, hint)
        self.selector = selector
        self.match_count = match_count


class UnsupportedScenario(BrowserError):
    """当前尚不支持的场景（closed shadow root、无法访问的 frame 等），明确报原因。"""

    code = "UNSUPPORTED_SCENARIO"

    def __init__(self, message: str, reason: str = "", hint: str = "") -> None:
        super().__init__(message, hint)
        self.reason = reason or "UNKNOWN"


class ConditionTimeout(BrowserError):
    """条件等待超时。"""

    code = "TIMEOUT"

    def __init__(self, message: str, condition: str = "", hint: str = "") -> None:
        super().__init__(message, hint)
        self.condition = condition


class NoProgressError(BrowserError):
    """连续多步没有任何页面变化，停止以免空转。"""

    code = "NO_PROGRESS"


# --------------------------------------------------------------------------- #
# 执行器（Step5）：动作执行前的参数/定位检查，失败不得计为成功
# --------------------------------------------------------------------------- #
class ActionValidationError(BrowserError):
    """动作参数不合法：缺定位器、URL 协议不允许、变量缺失、文件不存在等。"""

    code = "ACTION_INVALID"


class UploadBlockedError(TrainingError):
    """上传流程被站点条件阻断：需要账号、验证码或付费。"""

    exit_code = 1

    def __init__(self, message: str, code: str = "AUTH_REQUIRED", hint: str = "") -> None:
        super().__init__(message, hint)
        self.code = code


class LinkNotFoundError(BrowserError):
    """上传完成后没有找到可用的分享链接。"""

    code = "LINK_NOT_FOUND"


# --------------------------------------------------------------------------- #
# 下载与文件校验（Step6）
# --------------------------------------------------------------------------- #
class DownloadError(BrowserError):
    """下载阶段失败：没有触发下载、直接响应不是文件等。"""

    code = "DOWNLOAD_ERROR"


class LinkConsumedError(DownloadError):
    """一次性链接已被消耗（再次访问返回 404/410 或页面提示已失效）。"""

    code = "LINK_CONSUMED"


class InvalidDownloadError(DownloadError):
    """拿到的不是文件：HTML 错误页、空响应等。"""

    code = "INVALID_FILE"


class HashMismatchError(DownloadError):
    """文件已落盘，但 SHA-256 与原文件不一致。"""

    code = "HASH_MISMATCH"


class SizeMismatchError(DownloadError):
    """文件已落盘，但字节数与原文件不一致。"""

    code = "SIZE_MISMATCH"


# --------------------------------------------------------------------------- #
# 次序表回放（Step7）
# --------------------------------------------------------------------------- #
class ReplayError(TrainingError):
    """回放前置条件不满足或回放结果无效。"""

    exit_code = 1
    code = "REPLAY_FAILED"

    def __init__(self, message: str, code: str = "", hint: str = "") -> None:
        super().__init__(message, hint)
        if code:
            self.code = code


class SequenceNotVerifiedError(ReplayError):
    """要回放的次序表不存在，或状态不是 verified。"""

    code = "SEQUENCE_NOT_VERIFIED"


class NoReplayCandidateError(ReplayError):
    """随机模式下没有满足条件的候选服务（不能退回未验证的清单）。"""

    code = "NO_REPLAY_CANDIDATE"


class SameTestFileError(ReplayError):
    """回放用了与训练时字节完全相同的测试文件。"""

    code = "REPLAY_SAME_FILE"


# --------------------------------------------------------------------------- #
# 批量与模型预算（Step8 第二阶段）
# --------------------------------------------------------------------------- #
class ModelBudgetExceeded(TrainingError):
    """模型调用次数超过本次预算；调用方应降级到规则并记录原因。"""

    exit_code = 1
    code = "LLM_BUDGET_EXCEEDED"

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message, hint)
