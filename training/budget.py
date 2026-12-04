"""模型调用预算（Step8 第二阶段）。

目的：一次批量跑几十个站点时，不能因为某几个站点反复重试就把模型额度打光。
预算在**进程内**计数，默认不限（``LLM_MAX_CALLS=0``），由命令行
``--llm-max-calls`` 或环境变量设置。

语义：

- ``max_calls == 0`` 表示不限，``used`` 仍然累计，用于统计；
- 超出预算时不抛到批处理层，而是抛 ``ModelBudgetExceeded``，由
  ``analyzer._try_llm`` 捕获后降级到规则，并把这个原因记进 ``llm_error``；
- 计数是进程级共享的，多线程并发时用锁保护，只保证总次数不超，不保证
  哪个站点先用。
"""

from __future__ import annotations

import threading

from training.errors import ModelBudgetExceeded


class ModelBudget:
    def __init__(self, max_calls: int = 0) -> None:
        self.max_calls = max(0, int(max_calls or 0))
        self._used = 0
        self._rejected = 0
        self._lock = threading.Lock()

    # -- 计数 ------------------------------------------------------------- #
    def try_acquire(self, n: int = 1) -> bool:
        """申请 n 次调用额度；Python 3.9 起无 bool 参数，保持显式。"""
        n = max(1, int(n))
        with self._lock:
            if self.max_calls and self._used + n > self.max_calls:
                self._rejected += 1
                return False
            self._used += n
            return True

    def acquire_or_raise(self, n: int = 1) -> None:
        if not self.try_acquire(n):
            raise ModelBudgetExceeded(
                f"模型调用预算已用尽（上限 {self.max_calls} 次，已用 {self._used} 次）",
                "提高 --llm-max-calls 或清空 LLM_MAX_CALLS；本次已降级到规则规划",
            )

    # -- 查询 ------------------------------------------------------------- #
    @property
    def used(self) -> int:
        return self._used

    @property
    def rejected(self) -> int:
        return self._rejected

    @property
    def remaining(self) -> int | None:
        if not self.max_calls:
            return None
        return max(0, self.max_calls - self._used)

    @property
    def exhausted(self) -> bool:
        return bool(self.max_calls) and self._used >= self.max_calls

    def snapshot(self) -> dict:
        return {
            "max_calls": self.max_calls or None,
            "used": self._used,
            "rejected": self._rejected,
            "remaining": self.remaining,
            "unlimited": not self.max_calls,
        }

    def reset(self) -> None:
        with self._lock:
            self._used = 0
            self._rejected = 0


_GLOBAL = ModelBudget()
_GLOBAL_LOCK = threading.Lock()


def configure(max_calls: int) -> ModelBudget:
    """设置进程级预算；``0`` 表示不限。"""
    global _GLOBAL
    with _GLOBAL_LOCK:
        _GLOBAL = ModelBudget(max_calls)
        return _GLOBAL


def get_budget() -> ModelBudget:
    return _GLOBAL


def snapshot() -> dict:
    return _GLOBAL.snapshot()
