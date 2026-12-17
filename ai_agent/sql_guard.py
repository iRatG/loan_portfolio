"""Защита базы от записи: URI только для чтения и проверка прямого SQL.

Модуль не зависит от LangChain, чтобы его можно было тестировать без ключей API.
"""
from __future__ import annotations

import re
from pathlib import Path

READ_ONLY_MESSAGE = "Разрешены только запросы SELECT (одна инструкция SELECT или WITH … SELECT)."

_LINE_COMMENT = re.compile(r"--[^\n]*")
_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_STRING = re.compile(r"'(?:[^']|'')*'")


def readonly_sqlite_uri(db_path: str | Path) -> str:
    """URI SQLAlchemy, открывающий файл SQLite только на чтение."""
    return f"sqlite:///file:{Path(db_path).resolve().as_posix()}?mode=ro&uri=true"


def is_read_only_sql(sql: str) -> bool:
    """True, если запрос — одна инструкция SELECT или WITH … SELECT."""
    s = _BLOCK_COMMENT.sub(" ", _LINE_COMMENT.sub(" ", sql or ""))
    s = _STRING.sub("''", s).strip().rstrip(";").strip()
    if not s or ";" in s:
        return False
    first = s.split(None, 1)[0].upper()
    return first in {"SELECT", "WITH"}
