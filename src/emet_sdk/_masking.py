"""Customer-side masking: rules set in configure(redaction=...) and applied before a turn leaves the process."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any

KEY_VARIABLE = "EMET_REDACTION_KEY"
MIN_KEY_BYTES = 32
PLACEHOLDER_PREFIX = "Client_"
MANIFEST_VERSION = 1

# What hide= can withhold. "user" drops the user passed to turn(); "user_messages" the text the user typed
HIDE_CATEGORIES = ("tool_arguments", "tool_results", "retrieval_documents", "user_messages", "user")
HIDE_PLACEHOLDERS = {
    "tool_arguments": "[HIDDEN:tool_arguments]",
    "tool_results": "[HIDDEN:tool_result]",
    "retrieval_documents": "[HIDDEN:retrieval_documents]",
    "user_messages": "[HIDDEN:user_message]",
}
_TRUE = ("1", "true", "yes", "on")

EMAIL = re.compile(r"(?<![\w.%+\-])[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}(?!\w)")
CARD = re.compile(r"(?<![\w.,])\d(?:[ \-]?\d){12,18}(?![\w]|[.,]\d)")
PHONE = re.compile(
    r"(?<![\w+.,])(?:\+\d{1,3}[ .\-]?)?(?:\(\d{1,4}\)[ .\-]?)?\d{2,4}(?:[ .\-]\d{2,4}){1,4}(?![\w]|[.,]\d)"
)
DATE = re.compile(r"\d{4}-\d{1,2}-\d{1,2}|\d{1,2}/\d{1,2}/\d{2,4}")
# Characters that join a name into a larger token, such as an id, a host or a path
_JOINERS = r"\w\-./@:"


def _luhn(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char) * (2 if index % 2 else 1)
        total += value - 9 if value > 9 else value
    return total % 10 == 0


def _card(match: re.Match[str]) -> bool:
    digits = re.sub(r"\D", "", match.group())
    return 13 <= len(digits) <= 19 and _luhn(digits)


def _phone(match: re.Match[str]) -> bool:
    text = match.group()
    digits = re.sub(r"\D", "", text)
    if DATE.search(text):
        return False
    if text.startswith(("+", "(")):
        return 9 <= len(digits) <= 15
    separators = set(re.findall(r"[ .\-]", text))
    # Without + or brackets, one kind of - or . separator; 1.000.000 amounts and IP addresses are not phones
    if len(separators) != 1 or separators == {" "}:
        return False
    if separators == {"."} and all(len(group) <= 3 for group in text.split(".")[1:]):
        return False
    return 10 <= len(digits) <= 15


# Checked in this order; a card number is also a run of digit groups
Accept = Callable[[re.Match[str]], bool]
PII_PATTERNS: dict[str, tuple[re.Pattern[str], Accept]] = {
    "email": (EMAIL, lambda _match: True),
    "credit_card": (CARD, _card),
    "phone": (PHONE, _phone),
}


class Redaction:
    """Masking rules applied inside your process before a turn is sent. See the README for each option."""

    def __init__(
        self,
        *,
        hide: Iterable[str] = (),
        hide_tools: Iterable[str] = (),
        terms: Mapping[str, Iterable[str]] | None = None,
        patterns: Mapping[str, str] | None = None,
        pii: Iterable[str] = (),
        fields: Iterable[str] = (),
        mask: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        key: str | bytes | None = None,
    ) -> None:
        self.hide = frozenset(hide)
        unknown = self.hide - set(HIDE_CATEGORIES)
        if unknown:
            raise ValueError(f"Unknown hide categories: {sorted(unknown)}. Use {list(HIDE_CATEGORIES)}.")
        self.hide_tools = frozenset(hide_tools)
        self.pii = tuple(name for name in PII_PATTERNS if name in set(pii))
        unknown = set(pii) - set(PII_PATTERNS)
        if unknown:
            raise ValueError(f"Unknown pii patterns: {sorted(unknown)}. Use {list(PII_PATTERNS)}.")
        try:
            self.patterns = {name: re.compile(pattern) for name, pattern in (patterns or {}).items()}
        except re.error as error:
            raise ValueError(f"A redaction pattern does not compile: {error}") from error
        self.fields = frozenset(field.lower() for field in fields)
        self.mask = mask
        if key is None:
            key = os.environ.get(KEY_VARIABLE, "").strip() or None
        self.key = key.encode("utf-8") if isinstance(key, str) else key
        self._placeholders: dict[str, str] = {}
        self._display: dict[str, str] = {}
        self._terms: re.Pattern[str] | None = None
        if terms:
            self._compile_terms(terms)

    def _compile_terms(self, terms: Mapping[str, Iterable[str]]) -> None:
        if not self.key or len(self.key) < MIN_KEY_BYTES:
            raise ValueError(
                f"terms needs a key of at least {MIN_KEY_BYTES} bytes, passed as key= or set in {KEY_VARIABLE}. "
                "Keep it secret: anyone holding it can test guesses against the placeholders."
            )
        owners: dict[str, str] = {}
        for name, aliases in terms.items():
            spelled = [alias.strip() for alias in [name, *aliases] if alias.strip()]
            placeholder = PLACEHOLDER_PREFIX + hmac.new(self.key, name.lower().encode(), hashlib.sha256).hexdigest()[:8]
            if placeholder in self._display:
                raise ValueError(f"Two terms share a placeholder: {name!r}. Rename one of them.")
            self._display[placeholder] = spelled[1] if len(spelled) > 1 else spelled[0]
            for alias in spelled:
                alias = _norm(alias)
                owner = owners.setdefault(alias, name)
                if owner != name:
                    raise ValueError(f"The alias {alias!r} belongs to both {owner!r} and {name!r}.")
                self._placeholders[alias] = placeholder
        # Longest first, so "Acme Corp" wins over "Acme"; spaces in an alias match any run of whitespace
        alternatives = sorted(self._placeholders, key=len, reverse=True)
        body = "|".join(r"\s+".join(re.escape(word) for word in alias.split()) for alias in alternatives)
        # The whole token holding the name is replaced, so a name inside an id, host or path never leaks in part
        self._terms = re.compile(
            rf"(?<![{_JOINERS}])[{_JOINERS}]*?(?<!\w)(?P<term>{body})(?!\w)[{_JOINERS}]*(?<![.:\-/])",
            re.IGNORECASE,
        )

    @property
    def placeholder_names(self) -> dict[str, str]:
        """Each placeholder and the name it stands for, to show real names in your own app."""
        return dict(self._display)

    def placeholder(self, name: str) -> str | None:
        """The placeholder sent for a term or any of its aliases, or None when it is not a term."""
        return self._placeholders.get(_norm(name))

    def reveal(self, text: str) -> str:
        """Puts the real names back into text that came from Emet, such as a report's answer."""
        for placeholder, name in self._display.items():
            text = text.replace(placeholder, name)
        return text

    def hides(self, category: str) -> bool:
        return category in self.hide

    def masks_field(self, key: str) -> bool:
        return key.lower() in self.fields

    def text(self, text: str, counts: dict[str, int]) -> str:
        """Applies the customer's patterns, the built-in personal data patterns, then the terms."""
        for name, pattern in self.patterns.items():
            text, replaced = pattern.subn(f"[REDACTED:{name}]", text)
            _add(counts, name, replaced)
        for name in self.pii:
            pattern, accept = PII_PATTERNS[name]

            def replace(match: re.Match[str], name: str = name, accept: Accept = accept) -> str:
                if not accept(match):
                    return match.group()
                _add(counts, name, 1)
                return f"[REDACTED:{name}]"

            text = pattern.sub(replace, text)
        if self._terms is not None:
            terms = self._terms

            def swap(match: re.Match[str]) -> str:
                _add(counts, "term", 1)
                return self._placeholders[_norm(match.group("term"))]

            text = terms.sub(swap, text)
        return text

    def manifest(self, counts: Mapping[str, int]) -> dict[str, Any]:
        """What ran on this turn, for Emet to say which checks masking weakened. Never names a term."""
        manifest: dict[str, Any] = {
            "version": MANIFEST_VERSION,
            "hidden": sorted(self.hide),
            "hidden_tools": len(self.hide_tools),
            "rules": sorted([*self.patterns, *self.pii, *(["term"] if self._terms else [])]),
            "fields": len(self.fields),
            "counts": dict(sorted(counts.items())),
        }
        if self._terms is not None:
            manifest["placeholder_prefix"] = PLACEHOLDER_PREFIX
        return manifest


def _norm(name: str) -> str:
    return " ".join(name.lower().split())


def _add(counts: dict[str, int], name: str, count: int) -> None:
    if count:
        counts[name] = counts.get(name, 0) + count


def from_environment(code: Redaction | None) -> Redaction | None:
    """Adds the EMET_HIDE_* switches. Environment can only add hiding, never remove what code hides."""
    hidden = {c for c in HIDE_CATEGORIES if os.environ.get(f"EMET_HIDE_{c.upper()}", "").strip().lower() in _TRUE}
    if code is None:
        return Redaction(hide=hidden) if hidden else None
    code.hide = code.hide | hidden
    return code
