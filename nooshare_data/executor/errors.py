"""Executor 模块共享错误基类。"""

from __future__ import annotations


class ExecutorCodedError(ValueError):
    """带错误码的基类，所有执行器异常均继承此类。

    错误码用于加密返回给调用方，必须稳定且语义明确。
    """

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code
