"""业务退回异常。

所有「整笔退回 / 改报退回」都抛 LedgerError，由 main 中的异常处理器
转换成合适的 HTTP 状态码，且事务回滚、原账照旧。
"""

from __future__ import annotations

from typing import Any


class LedgerError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}
