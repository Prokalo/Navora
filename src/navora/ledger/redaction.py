"""Deterministic redaction applied before anything is persisted."""

import json
import re

from pydantic import JsonValue

REDACTED = "[REDACTED]"


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


_SENSITIVE_KEYS = re.compile(
    r"(?i)^(?:.*[_-])?(?:password|passwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token|token|"
    r"authorization|credentials?|private[_-]?key|reasoning|thinking|chain[_-]of[_-]thought)$"
)
_UUID4 = r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
# A UUID4 after digits is exempt only inside a colon/dash-joined transition key; a
# standalone `id:uuid4` credential is redacted.
# shortcut: `x:id:uuid4` or `x-id:uuid4` is still read as a key, upgrade if an adapter emits one.
_TELEGRAM_TOKEN = re.compile(
    rf"(?<![:-])\b[0-9]{{6,}}:[A-Za-z0-9_-]{{30,}}"
    rf"|\b[0-9]{{6,}}:(?!{_UUID4}(?![A-Za-z0-9_-]))[A-Za-z0-9_-]{{30,}}"
)
_SECRET_VALUES = (
    re.compile(r"\b(?:sk|gsk|rk)[-_][A-Za-z0-9_\-]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/\-]{16,}=*"),
    re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
        re.DOTALL,
    ),
    re.compile(r"(?i)(?<=password=)[^\s&;]+"),
)


def redact_text(value: str) -> str:
    value = _TELEGRAM_TOKEN.sub(REDACTED, value)
    for pattern in _SECRET_VALUES:
        value = pattern.sub(REDACTED, value)
    return value


def redact(value: JsonValue) -> JsonValue:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {
            redact_text(key): (
                REDACTED
                if isinstance(item, str) and _SENSITIVE_KEYS.match(key)
                else redact(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        return [redact(item) for item in value]
    return value
