"""Finding PII in text: a small ``Detector`` interface with two implementations.

- ``RegexDetector`` is deterministic, needs no model and is what the tests use. It recognises emails, phone
  numbers, card numbers (Luhn-checked), SSN-like ids, account and routing numbers (with context, or as bare long
  digit runs), US street addresses and the names that sit in recognisable spots (titles, "my name is", greetings,
  "QuickPay to ...").
- ``PresidioDetector`` runs Microsoft Presidio's analyzer (spaCy small English model for names, plus its built-in
  email, phone, card, SSN and bank-number recognisers) and adds everything the regex detector finds. Presidio is
  therefore never less protective than the fallback.

Detectors only *find* spans. Choosing placeholders and replacing text is ``redaction.py``'s job.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol

PiiType = Literal["PERSON", "EMAIL", "PHONE", "CARD", "ACCOUNT", "ROUTING", "SSN", "ADDRESS"]
PII_TYPES: tuple[PiiType, ...] = ("PERSON", "EMAIL", "PHONE", "CARD", "ACCOUNT", "ROUTING", "SSN", "ADDRESS")


@dataclass(frozen=True)
class Span:
    start: int
    end: int
    type: PiiType
    score: float = 1.0


class Detector(Protocol):
    def detect(self, text: str, *, ner: bool = True) -> list[Span]:
        """Return PII spans in ``text`` (may overlap). ``ner=False`` skips statistical name recognition."""
        ...


def resolve_overlaps(spans: list[Span]) -> list[Span]:
    """Keep the best of any overlapping spans (highest score, then longest) and return them in text order."""
    kept: list[Span] = []
    for span in sorted(spans, key=lambda s: (-s.score, -(s.end - s.start), s.start)):
        if span.end > span.start and all(span.end <= k.start or span.start >= k.end for k in kept):
            kept.append(span)
    return sorted(kept, key=lambda s: s.start)


def luhn_valid(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2 == 1:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def _digits(value: str) -> str:
    return re.sub(r"\D", "", value)


def _is_card(value: str) -> bool:
    digits = _digits(value)
    return 13 <= len(digits) <= 19 and luhn_valid(digits)


_NOT_NAMES = frozenset(
    {
        "there", "everyone", "customer", "team", "again", "bank", "sir", "madam", "support", "all", "you", "sorry",
        "account", "card", "savings", "checking", "credit", "debit", "corp", "inc", "llc", "payroll", "transfer",
        "payment", "services", "service", "agent", "assistant", "help", "regards",
    }
)  # fmt: skip


def _plausible_name(value: str) -> bool:
    words = re.findall(r"[A-Za-z]+", value)
    return bool(words) and not any(word.lower() in _NOT_NAMES for word in words)


@dataclass(frozen=True)
class Rule:
    type: PiiType
    pattern: re.Pattern[str]
    score: float
    group: int = 0  # which regex group is the PII (0 = the whole match)
    check: Callable[[str], bool] | None = None


def _rule(
    type_: PiiType, pattern: str, score: float, *, group: int = 0, check: Callable[[str], bool] | None = None
) -> Rule:
    return Rule(type_, re.compile(pattern), score, group, check)


_NAME = r"[A-Z][a-z]+(?:[ -][A-Z][a-z]+){0,2}"
_STREET_SUFFIX = (
    r"(?:Street|St|Avenue|Ave|Road|Rd|Lane|Ln|Boulevard|Blvd|Drive|Dr|Court|Ct|Place|Pl|Way|Terrace|Ter|"
    r"Parkway|Pkwy|Circle|Cir|Highway|Hwy)"
)
_UNIT = r"(?:,?\s+(?:Apt|Apartment|Suite|Ste|Unit|Floor|Fl)\.?\s*#?\s*[\w-]+)"
_CITY_STATE_ZIP = (
    r"(?:,\s*[A-Z][a-z]+(?:\s[A-Z][a-z]+){0,2}"
    r"(?:,?\s+[A-Z]{2}\b(?:\s+\d{5}(?:-\d{4})?)?|,?\s+\d{5}(?:-\d{4})?))"
)

RULES: tuple[Rule, ...] = (
    _rule("EMAIL", r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}", 0.99),
    # Runs of digits joined by single spaces or hyphens; kept only if they are a Luhn-valid 13-19 digit number.
    _rule("CARD", r"(?<![\w.])\d+(?:[ -]\d+)*(?![\d])", 0.97, check=_is_card),
    _rule("SSN", r"(?<![\w-])\d{3}[- ]\d{2}[- ]\d{4}(?![\w-])", 0.97),
    _rule("SSN", r"(?i)\b(?:ssn|social security(?: number)?)\W{0,12}(\d{9})(?!\d)", 0.9, group=1),
    _rule(
        "ROUTING",
        r"(?i)\b(?:routing|aba|rtn)(?:\s+(?:number|no\.?|num\.?|#))?\s*(?:is|:|=|#)?\s*(\d{9})(?!\d)",
        0.9,
        group=1,
    ),
    _rule(
        "ACCOUNT",
        r"(?i)\b(?:account|acct|a/c)(?:\s+(?:number|no\.?|num\.?|#))?\s*(?:is|:|=|#)?\s*(\d{6,17})(?!\d)",
        0.85,
        group=1,
    ),
    _rule("PHONE", r"(?<![\w+])\+\d{1,3}[\s.-]?\(?\d{1,4}\)?(?:[\s.-]?\d{2,4}){2,4}(?!\w)", 0.8),
    _rule("PHONE", r"(?<![\w.+-])(?:1[\s.-])?(?:\(\d{3}\)\s?|\d{3}[\s.-])\d{3}[\s.-]\d{4}(?![\w-])", 0.8),
    _rule(
        "ADDRESS",
        rf"(?<!\w)\d{{1,6}}\s+(?:[A-Z][\w'.-]*\s+){{0,4}}?{_STREET_SUFFIX}\b\.?{_UNIT}?{_CITY_STATE_ZIP}?",
        0.9,
    ),
    # Names that sit in recognisable spots. Free-standing names are left to Presidio's NER.
    _rule("PERSON", rf"\b(?:Mr|Mrs|Ms|Miss|Mx|Dr|Prof)\.?\s+{_NAME}", 0.9, check=_plausible_name),
    _rule(
        "PERSON",
        rf"(?i:\bmy name is|\bname is|\bname:|\bcardholder:?|\baccount holder:?)\s+({_NAME})",
        0.9,
        group=1,
        check=_plausible_name,
    ),
    _rule(
        "PERSON",
        rf"\b(?:Hi|Hello|Hey|Dear|Thanks|Thank you),?\s+({_NAME})\b",
        0.9,
        group=1,
        check=_plausible_name,
    ),
    _rule(
        "PERSON",
        rf"\b(?:QuickPay|Zelle|Venmo|P2P|[Tt]ransfer|[Pp]ayment|[Pp]aid|[Ss]ent|[Rr]eceived)\s+(?:to|from)\s+"
        rf"({_NAME})",
        0.9,
        group=1,
        check=_plausible_name,
    ),
    # Any other long digit run: weaker than the rules above, but still never shown to a model.
    _rule("ACCOUNT", r"(?<![\w.])\d{8,17}(?!\w|\.\d)", 0.4),
)


class RegexDetector:
    """Deterministic detector: no model, same answer every time."""

    def detect(self, text: str, *, ner: bool = True) -> list[Span]:
        spans: list[Span] = []
        for rule in RULES:
            for match in rule.pattern.finditer(text):
                start, end = match.span(rule.group)
                if start < 0 or (rule.check is not None and not rule.check(text[start:end])):
                    continue
                spans.append(Span(start, end, rule.type, rule.score))
        return spans


# Presidio entity name -> our type. Everything else Presidio can find (dates, locations, URLs...) is ignored.
_PRESIDIO_ENTITIES: dict[str, PiiType] = {
    "PERSON": "PERSON",
    "EMAIL_ADDRESS": "EMAIL",
    "PHONE_NUMBER": "PHONE",
    "CREDIT_CARD": "CARD",
    "US_SSN": "SSN",
    "US_ITIN": "SSN",
    "US_BANK_NUMBER": "ACCOUNT",
    "IBAN_CODE": "ACCOUNT",
}
MIN_PRESIDIO_SCORE = 0.3


class PresidioDetector:
    """Presidio analyzer (spaCy small model) plus the regex rules. The model loads on first use."""

    def __init__(self, spacy_model: str = "en_core_web_sm", *, min_score: float = MIN_PRESIDIO_SCORE) -> None:
        self._spacy_model = spacy_model
        self._min_score = min_score
        self._regex = RegexDetector()
        self._analyzer: object | None = None
        self._lock = threading.Lock()

    def warm_up(self) -> None:
        """Load the spaCy model now (raises if it is not installed) instead of on the first message."""
        self._engine()

    def _engine(self):  # presidio is imported lazily, so its types are not annotated
        if self._analyzer is None:
            with self._lock:
                if self._analyzer is None:
                    import logging

                    from presidio_analyzer import AnalyzerEngine
                    from presidio_analyzer.nlp_engine import NlpEngineProvider

                    nlp = NlpEngineProvider(
                        nlp_configuration={
                            "nlp_engine_name": "spacy",
                            "models": [{"lang_code": "en", "model_name": self._spacy_model}],
                        }
                    ).create_engine()
                    # Presidio's debug logging prints the text it analyses; keep it at warnings and above.
                    logging.getLogger("presidio-analyzer").setLevel(logging.WARNING)
                    self._analyzer = AnalyzerEngine(nlp_engine=nlp, supported_languages=["en"])
        return self._analyzer

    def detect(self, text: str, *, ner: bool = True) -> list[Span]:
        spans = self._regex.detect(text, ner=ner)
        if not text.strip():
            return spans
        entities = [name for name, kind in _PRESIDIO_ENTITIES.items() if ner or kind != "PERSON"]
        results = self._engine().analyze(text=text, language="en", entities=entities, score_threshold=self._min_score)
        spans.extend(
            Span(r.start, r.end, _PRESIDIO_ENTITIES[r.entity_type], float(r.score))
            for r in results
            if r.entity_type in _PRESIDIO_ENTITIES
        )
        return spans


def build_detector(engine: str, *, spacy_model: str = "en_core_web_sm") -> Detector:
    if engine == "regex":
        return RegexDetector()
    if engine == "presidio":
        return PresidioDetector(spacy_model)
    raise ValueError(f"Unknown PII engine {engine!r}; use 'presidio' or 'regex'.")
