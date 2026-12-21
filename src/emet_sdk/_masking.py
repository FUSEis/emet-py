"""Customer-side masking: rules set in configure(redaction=...) and applied before a turn leaves the process."""

from __future__ import annotations

import bisect
import copy
import hashlib
import hmac
import json
import logging
import os
import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from typing import Any

KEY_VARIABLE = "EMET_REDACTION_KEY"
MIN_KEY_BYTES = 32
PLACEHOLDER_PREFIX = "Client_"
MANIFEST_VERSION = 1
MANIFEST_MAX_BYTES = 4096
RESERVED_RULES = frozenset({"pattern", "term", "secret", "field", "secret_field", "email"})

HIDE_CATEGORIES = ("tool_arguments", "tool_results", "retrieval_documents", "user_messages", "user", "system_prompt")
HIDE_PLACEHOLDERS = {
    "tool_arguments": "[HIDDEN:tool_arguments]",
    "tool_results": "[HIDDEN:tool_result]",
    "retrieval_documents": "[HIDDEN:retrieval_documents]",
    "user_messages": "[HIDDEN:user_message]",
}
HIDDEN_TOOL_ERROR = "[HIDDEN:tool_error]"
_TRUE = ("1", "true", "yes", "on")
_FALSE = ("", "0", "false", "no", "off")

logger = logging.getLogger("emet_sdk")

_ESCAPED = r"(?<=\\[nrtbf])"
EMAIL = re.compile(r"(?<![\w.%+\-])[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}(?!\w)")
_GAP = r"(?:[ \t\-_]|%20|\.(?=\w))+"
_GAP_TEXT = re.compile(r"(?:[\s\-_.]|%20)+")
PII_PATTERNS: dict[str, re.Pattern[str]] = {"email": EMAIL}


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
        self.hide = frozenset(_names(hide, "hide", "tool_results"))
        unknown = self.hide - set(HIDE_CATEGORIES)
        if unknown:
            raise ValueError(f"Unknown hide categories: {sorted(unknown)}. Use {list(HIDE_CATEGORIES)}.")
        self.hide_tools = frozenset(_names(hide_tools, "hide_tools", "crm_lookup"))
        chosen = set(_names(pii, "pii", "email"))
        unknown = chosen - set(PII_PATTERNS)
        if unknown:
            raise ValueError(f"Unknown pii patterns: {sorted(unknown)}. Use {list(PII_PATTERNS)}.")
        self.pii = tuple(name for name in PII_PATTERNS if name in chosen)
        taken = sorted(name for name in (patterns or {}) if name in RESERVED_RULES or name.startswith("hidden:"))
        if taken:
            raise ValueError(f"Pattern names {taken} are taken by built-in rules. Rename them.")
        try:
            self.patterns = {name: re.compile(pattern) for name, pattern in (patterns or {}).items()}
        except re.error as error:
            raise ValueError(f"A redaction pattern does not compile: {error}") from error
        self.fields = frozenset(field.lower() for field in _names(fields, "fields", "account_number"))
        self.mask = mask
        if key is None:
            key = os.environ.get(KEY_VARIABLE, "").strip() or None
        self.key = key.encode("utf-8") if isinstance(key, str) else key
        self._placeholders: dict[str, str] = {}
        self._display: dict[str, str] = {}
        self._terms: re.Pattern[str] | None = None
        self._accented: dict[str, set[str]] = {}
        if terms:
            self._compile_terms(terms)
        self._markers = self._compile_markers()

    def _compile_markers(self) -> re.Pattern[str]:
        """The exact markers this SDK writes, which later rules must leave whole."""
        from emet_sdk._redact import SECRET_PATTERNS

        kinds = {kind for kind, _, _ in SECRET_PATTERNS} | {"emet_key", "secret_field", "term"}
        kinds |= {*self.patterns, *self.pii}
        markers = [*HIDE_PLACEHOLDERS.values(), HIDDEN_TOOL_ERROR, *(f"[REDACTED:{kind}]" for kind in kinds)]
        markers += [f"[MASKED:{field[:64]}]" for field in self.fields]
        markers += list(self._display)
        body = "|".join(re.escape(marker) for marker in sorted(markers, key=len, reverse=True))
        return re.compile(f"({body})")

    def _compile_terms(self, terms: Mapping[str, Iterable[str]]) -> None:
        if not self.key or len(self.key) < MIN_KEY_BYTES:
            raise ValueError(
                f"terms needs a key of at least {MIN_KEY_BYTES} bytes, passed as key= or set in {KEY_VARIABLE}. "
                "Keep it secret: anyone holding it can test guesses against the placeholders."
            )
        owners: dict[str, str] = {}
        accented: dict[str, set[str]] = {}
        plain: set[str] = set()
        for name, aliases in terms.items():
            spelled = [alias.strip() for alias in [name, *_names(aliases, f"terms[{name!r}]", name)] if alias.strip()]
            if not spelled:
                raise ValueError("A term needs a name or an alias that is not blank.")
            placeholder = (
                PLACEHOLDER_PREFIX + hmac.new(self.key, name.lower().encode(), hashlib.sha256).hexdigest()[:12]
            )
            if placeholder in self._display:
                raise ValueError(f"Two terms share a placeholder: {name!r}. Rename one of them.")
            self._display[placeholder] = spelled[1] if len(spelled) > 1 else spelled[0]
            for spelling in spelled:
                alias = _norm(spelling)
                if not alias:
                    continue
                owner = owners.setdefault(alias, name)
                if owner != name:
                    raise ValueError(f"The alias {alias!r} belongs to both {owner!r} and {name!r}.")
                self._placeholders[alias] = placeholder
                strict = _strict(spelling)
                if strict == alias:
                    plain.add(alias)
                else:
                    accented.setdefault(alias, set()).add(strict)
        self._accented = {alias: forms for alias, forms in accented.items() if alias not in plain}
        alternatives = sorted(self._placeholders, key=len, reverse=True)
        body = "|".join(
            ("(?<!\\d)" if alias[0].isdigit() else "")
            + _GAP.join(re.escape(word) for word in alias.split())
            + ("(?!\\d)" if alias[-1].isdigit() else "")
            for alias in alternatives
        )
        self._terms = re.compile(rf"(?:(?<![^\W\d_])|{_ESCAPED})(?P<term>{body})(?![^\W\d_])")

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
        """Applies the customer's patterns, the personal data patterns, then the terms, never rewriting a marker."""
        for name, pattern in self.patterns.items():
            text = self._replace(pattern, name, text, counts)
        for name in self.pii:
            text = self._replace(PII_PATTERNS[name], name, text, counts)
        if self._terms is not None:
            text = self._between(text, lambda gap: self._swap_terms(gap, counts))
        return text

    def _replace(self, pattern: re.Pattern[str], name: str, text: str, counts: dict[str, int]) -> str:
        """Replaces each match with its marker. A match inside a marker is left alone; one that overlaps a marker
        also takes the marker, so nothing it matched is sent."""
        spans = [match.span() for match in self._markers.finditer(text)]
        rights = [right for _, right in spans]
        out: list[str] = []
        last = 0
        for match in pattern.finditer(text):
            start, end = match.span()
            if start == end:
                continue
            # Spans are sorted and never overlap, so the ones a match touches sit together from here
            index = bisect.bisect_right(rights, start)
            if index < len(spans) and spans[index][0] <= start and end <= spans[index][1]:
                continue
            while index < len(spans) and spans[index][0] < end:
                start, end = min(start, spans[index][0]), max(end, spans[index][1])
                index += 1
            start = max(start, last)
            if end <= start:
                continue
            out += [text[last:start], f"[REDACTED:{name}]"]
            last = end
            _add(counts, name, 1)
        return "".join([*out, text[last:]]) if out else text

    def _between(self, text: str, rule: Callable[[str], str]) -> str:
        """Applies a word rule to the text between markers, so it never rewrites one."""
        pieces = self._markers.split(text)
        if len(pieces) == 1:
            return rule(text)
        return "".join(piece if index % 2 else rule(piece) for index, piece in enumerate(pieces))

    def _swap_terms(self, text: str, counts: dict[str, int]) -> str:
        folded, index = _folded(text)
        out: list[str] = []
        last = 0
        for match in self._terms.finditer(folded) if self._terms else ():
            start, end = match.span("term")
            if index is not None:
                start, end = index[start], index[end - 1] + 1
                while end < len(text) and unicodedata.combining(text[end]):
                    end += 1
            placeholder = self._owner(text[start:end])
            if placeholder is None:
                continue
            out += [text[last:start], placeholder]
            last = end
            _add(counts, "term", 1)
        return "".join([*out, text[last:]]) if out else text

    def _owner(self, matched: str) -> str | None:
        """The placeholder for matched text, None when an accented alias's accents are missing. Never raises."""
        alias = _norm(matched)
        forms = self._accented.get(alias)
        if forms is not None and _strict(matched) not in forms:
            return None
        return self._placeholders.get(alias, "[REDACTED:term]")

    def manifest(self, counts: Mapping[str, int], hidden_tools: int = 0) -> dict[str, Any]:
        """What ran on this turn, for Emet to say which checks masking weakened. Never names a term."""
        manifest: dict[str, Any] = {
            "version": MANIFEST_VERSION,
            "hidden": sorted(self.hide),
            "hidden_tools": hidden_tools,
            "rules": sorted([*self.patterns, *self.pii, *(["term"] if self._terms else [])]),
            "fields": len(self.fields),
            "counts": dict(sorted(counts.items())),
        }
        if self._terms is not None:
            manifest["placeholder_prefix"] = PLACEHOLDER_PREFIX
        if self.mask is not None:
            manifest["mask"] = True
        if len(json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > MANIFEST_MAX_BYTES:
            # Customer pattern names are the only part without a bound: count them as one rule
            named = set(self.patterns)
            pattern_total = sum(count for name, count in counts.items() if name in named)
            manifest["rules"] = sorted([*(name for name in manifest["rules"] if name not in named), "pattern"])
            kept = {k: v for k, v in counts.items() if k not in named}
            if pattern_total:
                kept["pattern"] = pattern_total
            manifest["counts"] = dict(sorted(kept.items()))
        return manifest


def _fold(text: str) -> str:
    """Folds case and accents the way IGNORECASE matching does."""
    folded = unicodedata.normalize("NFKD", text.casefold())
    return "".join(c for c in folded if not unicodedata.combining(c)).replace("\u0131", "i").replace("\u2019", "'")


def _words(text: str) -> str:
    return " ".join(_GAP_TEXT.sub(" ", text).rstrip(".").split())


def _norm(name: str) -> str:
    return _words(_fold(name))


def _strict(name: str) -> str:
    """Like _norm, but keeps accents."""
    return _words(unicodedata.normalize("NFC", name.casefold()).replace("\u2019", "'"))


_FOLDS: dict[str, str] = {}


def _folded(text: str) -> tuple[str, list[int] | None]:
    """Text with case and accents folded, and for each folded character the index of its original one."""
    if text.isascii():
        return text.lower(), None
    pieces = [_FOLDS.get(c) or _FOLDS.setdefault(c, _fold(c)) if not c.isascii() else c.lower() for c in text]
    index = [position for position, piece in enumerate(pieces) for _ in piece]
    return "".join(pieces), index


def _names(value: Any, argument: str, example: str) -> tuple[str, ...]:
    """A list of names; a bare string would be read one character at a time and mask nothing."""
    if isinstance(value, str | bytes):
        raise TypeError(f"{argument} takes a list, such as {argument}=[{example!r}], not a single string.")
    names = tuple(value)
    if not all(isinstance(name, str) for name in names):
        raise TypeError(f"{argument} takes a list of strings.")
    return names


def _add(counts: dict[str, int], name: str, count: int) -> None:
    if count:
        counts[name] = counts.get(name, 0) + count


def from_environment(code: Redaction | None) -> Redaction | None:
    """Adds the EMET_HIDE_* switches. Environment can only add hiding, never remove what code hides.

    An unknown EMET_HIDE_* name, or a value that is neither true nor false, raises, so a typo never silently sends
    what it meant to hide.
    """
    known = {f"EMET_HIDE_{c.upper()}": c for c in HIDE_CATEGORIES}
    for variable in sorted(os.environ):
        if variable.startswith("EMET_HIDE_") and variable not in known:
            raise ValueError(f"{variable} is not a hiding variable; they are {', '.join(sorted(known))}.")
    hidden: set[str] = set()
    for variable, category in known.items():
        value = os.environ.get(variable, "").strip().lower()
        if value in _TRUE:
            hidden.add(category)
        elif value not in _FALSE:
            raise ValueError(f"{variable} must be true or false, not {value!r}.")
    if not hidden:
        return code
    if code is None:
        return Redaction(hide=hidden)
    combined = copy.copy(code)
    combined.hide = code.hide | hidden
    return combined
