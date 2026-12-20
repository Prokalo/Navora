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
# Keep the original v3 checks available when verifying historical event bytes.
_LEGACY_TELEGRAM_TOKEN = re.compile(
    rf"(?<![:-])\b[0-9]{{6,}}:[A-Za-z0-9_-]{{30,}}"
    rf"|\b[0-9]{{6,}}:(?!{_UUID4}(?![A-Za-z0-9_-]))[A-Za-z0-9_-]{{30,}}"
)
# Preserve UUID tails and UUID-scoped delivery keys with all-digit commit SHAs.
_PREFIXED_TELEGRAM_TOKEN = re.compile(
    rf"(?<!-[0-9a-f]{{4}}-)(?<!{_UUID4}:merge:)(?<!{_UUID4}:deploy:)\b[0-9]{{6,}}:{_UUID4}(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)
_CREDENTIAL_KEYS = re.compile(
    r"(?i)^(?:.*[_-])?(?:password|passwd|secret|token|auth[ _-]?token|"
    r"access[_-]?token|authorization|credentials?|api[_-]?key|private[_-]?key)$"
)
_AUTHORIZATION_POLICY = {
    "default_policy": "deny",
    "allow_unrestricted_shell": False,
    "allow_agent_policy_changes": False,
}

_CREDENTIAL_ASSIGNMENT = re.compile(r"(?i)\b(?:api[_-]?key|access[_-]?token)=[^\s&;]+")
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


def _is_authorization_policy(key: str, value: JsonValue) -> bool:
    # The built-in deny-only policy uses this name for settings, without credentials.
    return (
        key == "authorization"
        and isinstance(value, dict)
        and all(
            name in _AUTHORIZATION_POLICY
            and type(setting) is type(_AUTHORIZATION_POLICY[name])
            and setting == _AUTHORIZATION_POLICY[name]
            for name, setting in value.items()
        )
    )


def redact_text(value: str, *, historical: bool = False) -> str:
    value = _LEGACY_TELEGRAM_TOKEN.sub(REDACTED, value)
    for pattern in _SECRET_VALUES:
        value = pattern.sub(REDACTED, value)
    if not historical:
        value = _PREFIXED_TELEGRAM_TOKEN.sub(REDACTED, value)
        value = _CREDENTIAL_ASSIGNMENT.sub(REDACTED, value)
    return value


def redact(value: JsonValue, *, historical: bool = False) -> JsonValue:
    if isinstance(value, str):
        return redact_text(value, historical=historical)
    if isinstance(value, dict):
        return {
            redact_text(key, historical=historical): (
                REDACTED
                if (isinstance(item, str) and _SENSITIVE_KEYS.match(key))
                or (
                    not historical
                    and _CREDENTIAL_KEYS.match(key)
                    and item is not None
                    and not isinstance(item, bool)
                    and not (isinstance(item, (dict, list, tuple)) and not item)
                    and not _is_authorization_policy(key, item)
                )
                else redact(item, historical=historical)
            )
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        return [redact(item, historical=historical) for item in value]
    return value
