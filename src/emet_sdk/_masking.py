"""Customer-side masking: rules set in configure(redaction=...) and applied before a turn leaves the process."""

from __future__ import annotations

import copy
import hashlib
import hmac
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

# What hide= can withhold. "user" drops the user passed to turn(); "user_messages" the text the user typed
HIDE_CATEGORIES = ("tool_arguments", "tool_results", "retrieval_documents", "user_messages", "user")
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

# A JSON or repr escape such as \n before a value is a boundary, though its n is a letter
_ESCAPED = r"(?<=\\[nrtbf])"
EMAIL = re.compile(r"(?<![\w.%+\-])[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}(?!\w)")
CARD = re.compile(r"(?:(?<![\w.,\-])|" + _ESCAPED + r")\d(?:[ \-]?\d){12,18}(?![\w%]|[.,\-]\d)")
# Brand prefixes and lengths, so a long id or timestamp that passes Luhn by chance is not a card
_CARD_BRANDS = (
    (r"4", (13, 16, 19)),
    (r"5[1-5]|2(?:2[2-9][1-9]|2[3-9]\d|[3-6]\d\d|7[01]\d|720)", (16,)),
    (r"3[47]", (15,)),
    (r"3(?:0[0-5]|[68])", (14, 16, 19)),
    (r"6(?:011|5|4[4-9])", (16, 19)),
    (r"35(?:2[89]|[3-8]\d)", (16, 19)),
    (r"62", (16, 17, 18, 19)),
    (r"5[06-8]|6\d", (16, 19)),  # Maestro; shorter ones are caught when written in groups of four
    (r"220[0-4]", (16, 17, 18, 19)),  # Mir
    (r"60|65|8[12]", (16,)),  # RuPay
)
PHONE = re.compile(
    r"(?:(?<![\w+.,\-/])|" + _ESCAPED + ")"
    r"(?:\+\d{1,3}(?:[ .\-]?\(?\d{1,4}\)?)(?:[ .\-]?\d{1,4}){1,5}"  # international, with +
    r"|\(\d{2,4}\)[ .\-]?\d{3,4}[ .\-]?\d{3,4}"  # area code in brackets
    r"|(?:1[ .\-])?\d{3,4}([.\-])\d{3,4}\1\d{4})"  # 415-555-0100, 0161.496.0000
    r"(?![\w%]|[.,\-]\d)"
)
DATE = re.compile(r"\d{4}-\d{1,2}-\d{1,2}|\d{1,2}/\d{1,2}/\d{2,4}")
# Signed figures grouped by , or . in thousands, such as +1,204,550 or +1.204.550, are growth, not phones
_SIGNED_FIGURE = re.compile(r"\+\d{1,3}(?:([.,])\d{3})(?:\1\d{3})*")
# What may sit between the words of an alias: Acme Corp, acme-corp, acme_corp, acme.corp, acme%20corp.
# A dot counts only inside a token, so "Target. Media" across a sentence break is two words, not one name
_GAP = r"(?:[ \t\-_]|%20|\.(?=\w))+"
_GAP_TEXT = re.compile(r"(?:[\s\-_.]|%20)+")


def _luhn(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char) * (2 if index % 2 else 1)
        total += value - 9 if value > 9 else value
    return total % 10 == 0


def _card(match: re.Match[str]) -> bool:
    text = match.group()
    digits = re.sub(r"\D", "", text)
    if len(set(re.findall(r"[ \-]", text))) > 1:
        return False
    if not _luhn(digits):
        return False
    # Written in groups of four, any brand length is a card; a bare run needs the brand's own length
    grouped = re.fullmatch(r"\d{4}([ \-])\d{4}\1\d{4}\1\d{1,7}", text) is not None
    return any(re.match(prefix, digits) and (grouped or len(digits) in lengths) for prefix, lengths in _CARD_BRANDS)


def _phone(match: re.Match[str]) -> bool:
    text = match.group()
    digits = re.sub(r"\D", "", text)
    if DATE.search(text):
        return False
    if text.startswith("+"):
        if _SIGNED_FIGURE.fullmatch(text) or re.search(r"\.\d{5,}", text):
            return False
        # +250 000 000 is growth; a phone grouped in threes, +34 612 345 678, is longer
        if re.fullmatch(r"\+\d{1,3}(?: \d{3})+", text) and len(digits) <= 10:
            return False
        # Unseparated, only the E.164 length; +12345678 impressions is a figure
        if not re.search(r"[ .\-()]", text):
            return 11 <= len(digits) <= 15
        return 8 <= len(digits) <= 15
    return 10 <= len(digits) <= 11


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

    def _compile_terms(self, terms: Mapping[str, Iterable[str]]) -> None:
        if not self.key or len(self.key) < MIN_KEY_BYTES:
            raise ValueError(
                f"terms needs a key of at least {MIN_KEY_BYTES} bytes, passed as key= or set in {KEY_VARIABLE}. "
                "Keep it secret: anyone holding it can test guesses against the placeholders."
            )
        owners: dict[str, str] = {}
        # Folded aliases whose every spelling has accents: text must keep them, so alias Rosé leaves "rose" alone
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
        # Matched on folded text, so case, accents and Unicode forms all match. Longest first, so "Acme Corp" wins
        # over "Acme". Words may be joined by space, -, _, %20 or a dot inside a token; a trailing dot is not
        # part of the match, so "Initech Co." still matches before a space
        alternatives = sorted(self._placeholders, key=len, reverse=True)
        body = "|".join(
            # A digit at either end of an alias is a word edge too, so 3M leaves 13M alone
            ("(?<!\\d)" if alias[0].isdigit() else "")
            + _GAP.join(re.escape(word) for word in alias.split())
            + ("(?!\\d)" if alias[-1].isdigit() else "")
            for alias in alternatives
        )
        # A name is a whole word: letters around it make another word, but digits, _ - . / @ : separate,
        # so acme_spend, Acme2026, acme-prod and ops@acme.example all mask the name and keep the rest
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
            text = self._swap_terms(text, counts)
        return text

    def _swap_terms(self, text: str, counts: dict[str, int]) -> str:
        folded, index = _folded(text)
        out: list[str] = []
        last = 0
        for match in self._terms.finditer(folded) if self._terms else ():
            start, end = match.span("term")
            if index is not None:
                # Back to the original text, with any combining accents after the last letter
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
        if self.mask is not None:
            # The mask function runs after this is written; Emet only learns that it ran
            manifest["mask"] = True
        return manifest


def _norm(name: str) -> str:
    """Folds case and accents the way IGNORECASE matching does, and joins the words of an alias by one space."""
    folded = "".join(c for c in unicodedata.normalize("NFKD", name.casefold()) if not unicodedata.combining(c))
    return " ".join(_GAP_TEXT.sub(" ", folded.replace("\u0131", "i").replace("\u2019", "'")).rstrip(".").split())


def _fold(letter: str) -> str:
    folded = unicodedata.normalize("NFKD", letter.casefold())
    return "".join(c for c in folded if not unicodedata.combining(c)).replace("\u0131", "i").replace("\u2019", "'")


_FOLDS: dict[str, str] = {}


def _folded(text: str) -> tuple[str, list[int] | None]:
    """Text with case and accents folded, and for each folded character the index of its original one."""
    if text.isascii():
        return text.lower(), None
    pieces = [_FOLDS.get(c) or _FOLDS.setdefault(c, _fold(c)) if not c.isascii() else c.lower() for c in text]
    index = [position for position, piece in enumerate(pieces) for _ in piece]
    return "".join(pieces), index


def _strict(name: str) -> str:
    """Like _norm, but keeps accents."""
    folded = unicodedata.normalize("NFC", name.casefold()).replace("\u2019", "'")
    return " ".join(_GAP_TEXT.sub(" ", folded).rstrip(".").split())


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
