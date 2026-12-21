"""Secret redaction, cleanup and the customer's masking rules. Secret patterns match the ones Emet uses elsewhere."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from emet_sdk._masking import PLACEHOLDER_PREFIX

if TYPE_CHECKING:
    from emet_sdk._masking import Redaction

# (kind, pattern, group kept in front of the redaction)
EMET_KEY = re.compile(r"\b[A-Za-z0-9]{8}\.[A-Za-z0-9]{32}\b")
SECRET_PATTERNS: list[tuple[str, re.Pattern[str], int]] = [
    (
        "private_key",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
        0,
    ),
    ("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}"), 0),
    ("openai_key", re.compile(r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{32,}"), 0),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), 0),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})\b"), 0),
    ("gitlab_token", re.compile(r"\bglpat-[A-Za-z0-9_\-]{20,}"), 0),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"), 0),
    ("slack_webhook", re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/]+"), 0),
    ("stripe_key", re.compile(r"\b[rs]k_(?:live|test)_[A-Za-z0-9]{16,}"), 0),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"), 0),
    ("npm_token", re.compile(r"\bnpm_[A-Za-z0-9]{36}\b"), 0),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"), 0),
    ("emet_key", EMET_KEY, 0),
    ("bearer_token", re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._~+/=\-]{16,}"), 1),
    ("url_password", re.compile(r"([a-z][a-z0-9+.\-]*://[^/\s:@]+:)[^/\s@]+(?=@)"), 1),
    # NAME=value where the name says secret. The value needs a digit and must not be a call or subscript
    (
        "secret_assignment",
        re.compile(
            r"(?i)(\b[A-Z0-9_]*(?:SECRET|TOKEN|PASSWORD|PASSWD|API_?KEY|ACCESS_?KEY|PRIVATE_?KEY)[A-Z0-9_]*\s*[:=]\s*[\"']?)"
            r"(?=[A-Za-z0-9_\-./+=]*\d)[A-Za-z0-9_\-./+=]{12,}(?![A-Za-z0-9_\-./+=(\[])"
        ),
        1,
    ),
]

# A string or number under a key named like this is a credential, whatever it looks like
SENSITIVE_KEY = re.compile(
    r"(?i)\A(?:.*[_.\-])?(?:password|passwd|secret|token|api_?key|access_?key|private_?key|authorization|credentials?)\Z"
)

# A long run of base64 characters mixing cases and digits is file content, not text
BASE64_RUN = re.compile(r"^(?=[^a-z]*[a-z])(?=[^A-Z]*[A-Z])(?=[^0-9]*[0-9])[A-Za-z0-9+/\r\n]{4096,}={0,2}\s*$")
LONE_SURROGATE = re.compile("[\ud800-\udfff]")

# JSON text nested deeper is never decoded: the decoder and every walk after it recurse once per level
JSON_DEPTH_MAX = 200
# The cap plus the levels the envelope puts around a value
SCRUB_DEPTH_MAX = JSON_DEPTH_MAX + 8
# Re-encoding doubles the escapes of every JSON string held in a JSON string, so only a few layers are read
STRING_LAYERS_MAX = 8
_STRING_LAYER = SCRUB_DEPTH_MAX // STRING_LAYERS_MAX
NESTED_TOO_DEEP = "[application/json not sent: nested too deeply]"
_JSON_STRING = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"?', re.DOTALL)
_JSON_BRACKETS = re.compile(r"[\[{]+|[\]}]+")


class NestedTooDeep(ValueError):
    """The text is JSON nested past the cap, so it was not decoded."""


def nests_deeper(text: str, limit: int) -> bool:
    """Whether the JSON array or object that text opens with nests past limit levels, counted without decoding it."""
    if text.count("[") + text.count("{") <= limit or not text.lstrip().startswith(("[", "{")):
        return False
    depth = 0
    for run in _JSON_BRACKETS.finditer(_JSON_STRING.sub("", text)):
        brackets = run.group()
        if brackets[0] in "[{":
            depth += len(brackets)
            if depth > limit:
                return True
        else:
            depth -= len(brackets)
            if depth <= 0:
                return False
    return False


def load_json(
    text: str, limit: int = JSON_DEPTH_MAX, pairs: Callable[[list[tuple[str, Any]]], Any] | None = None
) -> Any:
    """Decodes JSON text. Raises NestedTooDeep, a ValueError, for text nested past limit levels."""
    if nests_deeper(text, limit):
        raise NestedTooDeep
    try:
        return json.loads(text, object_pairs_hook=pairs)
    except RecursionError:
        raise NestedTooDeep from None


def redact(text: str, secrets: tuple[str, ...] = ()) -> tuple[str, int]:
    """Returns the text with secrets replaced by [REDACTED:kind], and how many were replaced."""
    count = 0
    for secret in secrets:
        if secret and secret in text:
            count += text.count(secret)
            text = text.replace(secret, "[REDACTED:emet_key]")
    for kind, pattern, keep in SECRET_PATTERNS:

        def replace(match: re.Match[str], kind: str = kind, keep: int = keep) -> str:
            return f"{match.group(keep) if keep else ''}[REDACTED:{kind}]"

        text, replaced = pattern.subn(replace, text)
        count += replaced
    return text, count


def clean_text(text: str) -> str:
    """Drops NUL characters and replaces lone surrogates, both of which Emet rejects."""
    return LONE_SURROGATE.sub("�", text.replace("\x00", ""))


def media_descriptor(media_type: str, data: str | bytes | bytearray) -> str:
    """Describes inline file content by type, size and digest instead of sending it."""
    if isinstance(data, (bytes, bytearray)):
        raw = bytes(data)
    else:
        try:
            raw = base64.b64decode("".join(data.split()), validate=True)
        except (binascii.Error, ValueError):
            raw = clean_text(data).encode("utf-8")
    return f"[{media_type or 'binary'} not sent: {len(raw)} bytes, sha256 {hashlib.sha256(raw).hexdigest()}]"


def walk(value: Any, transform: Callable[[str], str]) -> Any:
    """Applies transform to every string, keys included, and turns non-finite numbers into null."""
    if isinstance(value, str):
        return transform(value)
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {
            transform(key) if isinstance(key, str) else key: walk(item, transform)
            for key, item in value.items()  # pyright: ignore[reportUnknownVariableType]
        }
    if isinstance(value, list | tuple):
        return [walk(item, transform) for item in value]  # pyright: ignore[reportUnknownVariableType]
    return value


class Scrubber:
    """Redacts and cleans every string, counting redactions per rule."""

    def __init__(self, secrets: tuple[str, ...] = (), redaction: Redaction | None = None) -> None:
        self.secrets = secrets
        self.redaction = redaction
        self.redactions = 0
        self.counts: dict[str, int] = {}
        self._keyed = 0
        self.outer = 0

    def fixed(self, text: str) -> str:
        """Cleans a field name, a fixed value or an id Emet pairs on. The customer's rules never see it."""
        text, count = redact(clean_text(text), self.secrets)
        self.redactions += count
        if count and self.redaction is not None:
            self.counts["secret"] = self.counts.get("secret", 0) + count
        return text

    def field(self, key: str) -> str | None:
        """The marker that replaces the value under a key the fields rule names, or None."""
        if self.redaction is None or not self.redaction.masks_field(key):
            return None
        self._count("field")
        return f"[MASKED:{key.lower()[:64]}]"

    def text(self, text: str) -> str:
        if BASE64_RUN.match(text):
            return media_descriptor("base64", text.strip())
        text = self.fixed(text)
        if self.redaction is not None:
            before = sum(self.counts.values())
            text = self.redaction.text(text, self.counts)
            self.redactions += sum(self.counts.values()) - before
        return text

    def __call__(self, value: Any, keep_keys: bool = False, depth: int | None = None) -> Any:
        """Masks the app's data, keys included. keep_keys leaves the outer keys, which the envelope wrote."""
        if depth is None:
            depth = self.outer
        if isinstance(value, dict | list | tuple) and depth >= SCRUB_DEPTH_MAX:
            return NESTED_TOO_DEEP
        if isinstance(value, dict):
            out: dict[Any, Any] = {}
            for key, item in value.items():  # pyright: ignore[reportUnknownVariableType]
                if not isinstance(key, str):
                    out[key] = self(item, depth=depth + 1)
                    continue
                name = self.fixed(key) if keep_keys else self.text(key)
                if self.redaction is not None and self.redaction.masks_field(key):
                    self._count("field")
                    out[name] = f"[MASKED:{name.lower()[:64]}]"
                elif _credential(item) and SENSITIVE_KEY.match(key):
                    self._count("secret_field")
                    out[name] = "[REDACTED:secret_field]"
                else:
                    out[name] = self(item, depth=depth + 1)
            return out
        # OpenTelemetry hands nested sequences over as tuples
        if isinstance(value, list | tuple):
            return [self(item, depth=depth + 1) for item in value]  # pyright: ignore[reportUnknownVariableType]
        if isinstance(value, str):
            try:
                decoded, repeated = _json_container(value, min(JSON_DEPTH_MAX, SCRUB_DEPTH_MAX - depth))
            except NestedTooDeep:
                # Key rules cannot be applied inside text that is not decoded
                self._keyed += 1
                return media_descriptor("application/json", value)
            if decoded is not None:
                redactions, keyed = self.redactions, self._keyed
                masked = self(decoded, depth=_inside(decoded, depth))
                if repeated:
                    # Only the last value of a repeated key was checked, so the earlier ones are never sent
                    self._keyed += 1
                    return json.dumps(masked, ensure_ascii=False)
                # Without a policy only a key rule or a secret behind an escape rewrites the text
                if masked != decoded and (self.redaction is not None or self._keyed != keyed):
                    return json.dumps(masked, ensure_ascii=False)
                if self.redaction is None:
                    found = self.redactions - redactions
                    self.redactions = redactions
                    written = walk(value, self.text)
                    return self._unescaped(written, depth, masked, redactions + found) if found else written
        number = isinstance(value, int) and not isinstance(value, bool)
        if self.redaction is not None and (number or (isinstance(value, float) and math.isfinite(value))):
            digits = str(value)
            counts: dict[str, int] = {}
            masked = self.redaction.text(digits, counts)
            if masked != digits and not re.search(r"\d", _PLACEHOLDERS.sub("", masked)):
                for name, count in counts.items():
                    self.counts[name] = self.counts.get(name, 0) + count
                self.redactions += 1
                return masked
        return walk(value, self.text)

    def _unescaped(self, written: str, depth: int, masked: Any, counted: int) -> str:
        """JSON text redacted as written, or re-encoded when its decoded strings still hold a secret."""
        try:
            rest, _ = _json_container(written, min(JSON_DEPTH_MAX, SCRUB_DEPTH_MAX - depth))
        except NestedTooDeep:
            rest = None
        if rest is not None and Scrubber(self.secrets)(rest, depth=_inside(rest, depth)) == walk(rest, clean_text):
            return written
        self.redactions = counted
        return json.dumps(masked, ensure_ascii=False)

    def _count(self, name: str) -> None:
        self.redactions += 1
        self._keyed += 1
        if self.redaction is not None:
            self.counts[name] = self.counts.get(name, 0) + 1


_PLACEHOLDERS = re.compile(r"\[REDACTED:[^\]]*\]|" + re.escape(PLACEHOLDER_PREFIX) + r"[0-9a-f]+")


def _inside(decoded: Any, depth: int) -> int:
    """The depth at which the value decoded from JSON text is walked."""
    return depth + _STRING_LAYER if isinstance(decoded, str) else depth


def _credential(value: Any) -> bool:
    return (isinstance(value, str) and value != "") or (isinstance(value, int | float) and not isinstance(value, bool))


def _json_container(text: str, limit: int = JSON_DEPTH_MAX) -> tuple[Any, bool]:
    """A JSON object, array or string held in text, or None, and whether any object in it repeats a key.

    A string counts only when it holds an escape. Raises NestedTooDeep for an object or array nested past limit levels,
    and for a string when limit leaves no level.
    """
    stripped = text.lstrip()
    if not stripped.startswith(("{", "[", '"')) or (stripped.startswith('"') and "\\" not in text):
        return None, False
    repeated = False

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        nonlocal repeated
        members = dict(items)
        repeated = repeated or len(members) != len(items)
        return members

    try:
        decoded: Any = load_json(text, limit, pairs)
    except NestedTooDeep:
        raise
    except ValueError:
        return None, False
    if not isinstance(decoded, dict | list | str):
        return None, False
    if isinstance(decoded, str) and limit <= 0:
        raise NestedTooDeep
    return decoded, repeated  # pyright: ignore[reportUnknownVariableType]
