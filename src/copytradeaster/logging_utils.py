"""Secret-safe logging setup, redaction filters, and audit exports."""

from __future__ import annotations

import logging
import os
import re
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from copytradeaster.audit_log import log_control_audit as log_control_audit
from copytradeaster.audit_log import log_onboarding_audit as log_onboarding_audit

DEFAULT_LOG_PATH = Path("data/logs/copytradeaster.log")
DEFAULT_LOG_MAX_BYTES = 10 * 1024 * 1024
DEFAULT_LOG_BACKUP_COUNT = 5
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

_HANDLER_KIND, _CONSOLE, _FILE = "_copytradeaster_handler_kind", "console", "file"
_SAFE_FRAGMENT = re.compile(r"[^A-Za-z0-9_.:-]+")
_ADDRESS = re.compile(r"(?i)^(?:0x)?[0-9a-f]{40}$")
_REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)(wss?://[^\s/]+/ws/)([A-Za-z0-9_-]{16,})"), r"\1<redacted>"),
    (
        re.compile(r"(?P<base>(?:(?:https?|wss?)://|/)[^\s?\"'<>]+)\?[^\s\"'<>]+", re.I),
        r"\g<base>?<redacted>",
    ),
    (re.compile(r"bot\d{8,12}:[A-Za-z0-9_-]{30,}"), "bot<redacted-bot-token>"),
    (re.compile(r"\b\d{8,12}:[A-Za-z0-9_-]{35,}\b"), "<redacted-bot-token>"),
    (
        re.compile(
            r"(?i)(?<![A-Za-z0-9_])(?P<key>private[_ -]?key|api[_ -]?key|access[_ -]?token|token|"
            r"signature|secret|listen[_ -]?key|x-telegram-init-data|init[_ -]?data|ticket|hash|"
            r"user|signer)\s*[:=]\s*(?P<value>[^\s,;&\"'<>]+)"
        ),
        r"\g<key>=<redacted>",
    ),
    (re.compile(r"(?i)(?<![0-9a-f])(?:0x)?[0-9a-f]{130}(?![0-9a-f])"), "<redacted-sig>"),
    (re.compile(r"(?i)(?<![0-9a-f])0x[0-9a-f]{64}(?![0-9a-f])"), "0x<redacted>"),
    (re.compile(r"(?i)(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])"), "<redacted-hex64>"),
    (re.compile(r"(?i)(?<![0-9a-f])0x[0-9a-f]{40}(?![0-9a-f])"), "0x<redacted>"),
)
_NET_MODS = ("httpx", "httpcore", "websockets", "aiohttp", "aiogram", "copytradeaster.aster")


def redact(secret: str) -> str:
    if not secret:
        return secret
    prefix = "0x" if secret.startswith("0x") else secret[:2]
    return f"{prefix}***" if len(secret) <= len(prefix) + 4 else f"{prefix}***{secret[-4:]}"


def get_logger(name: str = "copytradeaster") -> logging.Logger:
    return logging.getLogger(name)


def safe_fragment(value: Any, fallback: str = "unknown", limit: int = 80) -> str:
    if isinstance(value, bool):
        return fallback
    if isinstance(value, int):
        return str(value) if value != 0 else fallback
    text = str(value or "")
    if _ADDRESS.fullmatch(text.strip()):
        return "redacted"
    return _SAFE_FRAGMENT.sub("_", text)[:limit].strip("_") or fallback


def error_category(exc: BaseException, *, separator: str = "_") -> str:
    if (code := getattr(exc, "code", None)) is None:
        return safe_fragment(type(exc).__name__, "error")
    if code == 0 and separator == ":":
        return "aster"
    return f"aster{separator}{safe_fragment(code, 'error')}"


def _redact_handler_message(message: str) -> str:
    for pattern, replacement in _REDACT_PATTERNS:
        message = pattern.sub(replacement, message)
    return message


def _is_network_or_client_exception(exc: BaseException | None) -> bool:
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        mod = getattr(type(exc), "__module__", "") or ""
        if (
            mod.startswith(_NET_MODS)
            or getattr(exc, "request", None) is not None
            or getattr(exc, "response", None) is not None
        ):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


class _SecretSafeFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return _redact_handler_message(super().format(record))


class _SecretSafeHandlerFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover
            return True
        safe_message = _redact_handler_message(message)
        if safe_message != message:
            record.msg, record.args, record.exc_info, record.exc_text = safe_message, (), None, None
        elif record.exc_info and _is_network_or_client_exception(
            record.exc_info[1] if isinstance(record.exc_info, tuple) else None
        ):
            record.exc_info = record.exc_text = None
        return True


class _OwnerOnlyRotatingFileHandler(RotatingFileHandler):
    def _open(self):
        stream = super()._open()
        try:
            os.fchmod(stream.fileno(), 0o600)
        except (AttributeError, OSError):
            os.chmod(self.baseFilename, 0o600)
        return stream


def _sync_handler(
    root: logging.Logger, kind: str, keep: logging.Handler | None, fmt: logging.Formatter
) -> None:
    for h in [h for h in root.handlers if getattr(h, _HANDLER_KIND, None) == kind]:
        if h is not keep:
            root.removeHandler(h)
            h.close()
    if keep is not None:
        if keep not in root.handlers:
            setattr(keep, _HANDLER_KIND, kind)
            keep.addFilter(_SecretSafeHandlerFilter())
            root.addHandler(keep)
        keep.setFormatter(fmt)


def _find(root: logging.Logger, kind: str) -> logging.Handler | None:
    return next((h for h in root.handlers if getattr(h, _HANDLER_KIND, None) == kind), None)


def setup_logging(
    level: str = "INFO",
    *,
    log_path: str | Path | None = DEFAULT_LOG_PATH,
    max_bytes: int = DEFAULT_LOG_MAX_BYTES,
    backup_count: int = DEFAULT_LOG_BACKUP_COUNT,
) -> None:
    """Configure idempotent secret-safe console and rotating file sinks."""
    root = logging.getLogger()
    root.setLevel(level.upper())
    fmt = _SecretSafeFormatter(LOG_FORMAT)
    _sync_handler(root, _CONSOLE, _find(root, _CONSOLE) or logging.StreamHandler(sys.stderr), fmt)
    if log_path is None:
        file_handler: logging.Handler | None = None
    else:
        if max_bytes <= 0 or backup_count < 0:
            raise ValueError("log_max_bytes must be positive and log_backup_count non-negative")
        path = Path(log_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        existing = _find(root, _FILE)
        if existing and Path(getattr(existing, "baseFilename", "")).resolve() == path.resolve():
            existing.maxBytes, existing.backupCount = max_bytes, backup_count
            file_handler = existing
        else:
            file_handler = _OwnerOnlyRotatingFileHandler(
                path, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8"
            )
    _sync_handler(root, _FILE, file_handler, fmt)
    # httpx logs signed request URLs (containing signatures) at INFO.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
