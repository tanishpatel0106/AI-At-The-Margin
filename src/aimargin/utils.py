"""Small shared helpers: logging, hashing, JSON IO, safe numerics."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import math
import os
from pathlib import Path
from typing import Any

_LOGGING_READY = False


def get_logger(name: str) -> logging.Logger:
    global _LOGGING_READY
    if not _LOGGING_READY:
        level = os.environ.get("AIM_LOG_LEVEL", "INFO").upper()
        logging.basicConfig(
            level=getattr(logging, level, logging.INFO),
            format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
            datefmt="%H:%M:%S",
        )
        # One INFO line per HTTP request drowns the progress bars; keep httpx to warnings and up
        # unless AIM_LOG_LEVEL=DEBUG asks for everything.
        if level != "DEBUG":
            logging.getLogger("httpx").setLevel(logging.WARNING)
        from .progress import install_logging_hook

        install_logging_hook()
        _LOGGING_READY = True
    return logging.getLogger(name)


def load_dotenv(path: Path, override: bool = False) -> list[str]:
    """Load ``KEY=value`` lines from a .env file into ``os.environ``; return the names set.

    Variables already set in the shell win unless ``override``. Handles ``export KEY=...``,
    quotes, blank values (skipped) and ``# comments`` (whole-line, or after whitespace when the
    value is unquoted). Values are never logged.
    """
    if not path.is_file():
        return []
    loaded: list[str] = []
    lines = path.read_text(encoding="utf-8").splitlines()
    for i in range(len(lines)):
        line = lines[i].strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not key.replace("_", "").isalnum():
            continue
        value = value.strip()
        if value[:1] in ("'", '"') and value.count(value[0]) >= 2:
            value = value[1:value.index(value[0], 1)]
        elif value.startswith("#"):  # `KEY=   # comment`: a blank value
            value = ""
        else:
            for marker in (" #", "\t#"):
                if marker in value:
                    value = value[:value.index(marker)]
            value = value.strip()
        if not value or (key in os.environ and not override):
            continue
        os.environ[key] = value
        loaded.append(key)
    return loaded


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def utc_now_iso() -> str:
    return utc_now().isoformat(timespec="seconds")


def stable_hash(obj: Any, length: int = 16) -> str:
    """Deterministic short hash of any JSON-serialisable object."""
    text = json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]


def write_json(path: Path, data: Any, indent: int | None = 2) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    # Strict JSON: browsers reject NaN / Infinity, so non-finite floats become null.
    clean = _finite_only(data)
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(clean, handle, ensure_ascii=False, indent=indent, default=_json_default, allow_nan=False)
    os.replace(tmp, path)


def _finite_only(value: Any) -> Any:
    """Copy of ``value`` with every NaN / +-Infinity float (incl. numpy scalars and arrays) replaced by None."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        out = {}
        keys = list(value.keys())
        for i in range(len(keys)):
            out[keys[i]] = _finite_only(value[keys[i]])
        return out
    if isinstance(value, (list, tuple)):
        items = []
        for i in range(len(value)):
            items.append(_finite_only(value[i]))
        return items
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    if hasattr(value, "tolist"):  # numpy arrays and scalars, pandas Series
        try:
            return _finite_only(value.tolist())
        except Exception:
            return value
    return value


def read_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _json_default(value: Any) -> Any:
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    if hasattr(value, "item"):
        try:
            return value.item()
        except Exception:
            pass
    if hasattr(value, "tolist"):
        return value.tolist()
    return str(value)


def to_float(value: Any) -> float | None:
    """Parse numbers like '12.5', '12.5%', '$1,000' or 7; anything else is None."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return None
        return float(value)
    text = str(value).strip().replace(",", "").replace("$", "").replace("%", "")
    if text == "":
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def clean_number(value: Any) -> float | None:
    """Like to_float but also maps pandas/numpy NA to None."""
    if value is None:
        return None
    try:
        if value != value:  # NaN check that works for numpy scalars too
            return None
    except Exception:
        pass
    return to_float(value)


def as_date(value: Any) -> dt.date | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    text = str(value).strip()
    if text == "" or text.lower() in ("none", "nat", "nan"):
        return None
    try:
        return dt.date.fromisoformat(text[:10])
    except ValueError:
        return None


def round_or_none(value: Any, digits: int = 4) -> float | None:
    number = clean_number(value)
    if number is None:
        return None
    return round(number, digits)
