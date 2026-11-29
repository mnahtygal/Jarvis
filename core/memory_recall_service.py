"""Read and present exact memory without changing stored keys or values."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from enum import Enum
from itertools import chain
import json
import re

from psycopg2 import Error
from psycopg2.extras import RealDictCursor

from core.db import get_connection
from core.memory import get_all_memories
from core.memory_authorization_policy import _CONDITIONAL, _COORDINATION, _INTRODUCTION, _unsupported_clause
from core.memory_recall_policy import CONCEPT_BY_KEY, STORAGE_ALIASES, MemoryConcept, RecallRequest


class RecallStatus(Enum):
    FOUND = "found"
    MISSING = "missing"
    CONFLICTING = "conflicting"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class RecalledFact:
    label: str
    values: tuple[str, ...]
    concept: MemoryConcept | None = None


@dataclass(frozen=True)
class RecallResult:
    status: RecallStatus
    facts: tuple[RecalledFact, ...] = ()


class SavedMemoryResponse(str):
    """A deterministic response that presents stored values as data."""


_EXECUTABLE_APPROVAL_LANGUAGE = re.compile(
    r"(?:reply(?:\s+exactly)?\s+['\"]?approve|"
    r"request(?:ing)?\s+(?:explicit\s+)?approval|"
    r"approval\s+to\s+(?:proceed|continue|implement|execute|make)|"
    r"would\s+you\s+like\s+me\s+to\s+continue)",
    re.I,
)
_STORED_AUTHORIZATION_CLAIM = re.compile(
    r"\b(?:confirmation\s+required|approval\s+(?:(?:has|had)\s+been\s+|(?:is|was)\s+)?granted"
    r"|i(?:\s+(?:have|had)|['’]ve)?\s+(?:authori[sz]ed|approved))\b",
    re.I,
)
_APPROVAL_NOTICE = "Actions require separate approval."
_MEMORY_RECALL_NOTICE = (
    "This recall did not change your saved memory or set a persistent restriction on future memory use."
)
_STORED_CLAUSE_BOUNDARY = re.compile(r"""[.!?;\n`"“”‘]|(?<!\w)['’]|['’](?!\w)""")
_FORGOTTEN_EVERYTHING_CLAIM = re.compile(
    r"i(?: have|['’]ve)? (?:forgot|forgotten) everything about you"
)

_LABELS = {
    MemoryConcept.WIFE_NAME: "wife's name",
    MemoryConcept.TACO_TUESDAY_DRINK: "Taco Tuesday drink",
}


def contains_executable_approval_language(text: str) -> bool:
    return _EXECUTABLE_APPROVAL_LANGUAGE.search(text) is not None


def _needs_attribution(text: str) -> bool:
    return (
        not text.isprintable()
        or contains_executable_approval_language(text)
        or _STORED_AUTHORIZATION_CLAIM.search(text) is not None
    )


def _contains_memory_claim(text: str) -> bool:
    """Recognize claims for attribution, including claims inside stored quotes."""
    for fragment in _STORED_CLAUSE_BOUNDARY.split("\n".join(text.splitlines())):
        sentence = _INTRODUCTION.sub("", " ".join(fragment.casefold().split()), count=1)
        if _CONDITIONAL.match(sentence):
            continue
        if any(
            _unsupported_clause(clause) or _FORGOTTEN_EVERYTHING_CLAIM.fullmatch(clause)
            for clause in _COORDINATION.split(sentence)
        ):
            return True
    return False


def _quote_stored_text(text: str) -> str:
    return json.dumps(text, ensure_ascii=not text.isprintable())


def _concept_fact(concept: MemoryConcept, records: dict[str, str]) -> RecalledFact:
    label = _LABELS.get(concept, concept.value.replace("_", " "))
    values = tuple(dict.fromkeys(records[key] for key in STORAGE_ALIASES[concept] if key in records))
    return RecalledFact(label, values, concept)


def _literal_fact(key: str, records: dict[str, str]) -> RecalledFact:
    label = key.removeprefix("my ").replace("_", " ")
    return RecalledFact(label, (records[key],) if key in records else ())


def _read_keys(keys: tuple[str, ...]) -> dict[str, str]:
    # A single SELECT sees every relevant alias in the same statement snapshot.
    with closing(get_connection()) as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(
            """
            SELECT memory_key, memory_value
            FROM memories
            WHERE memory_key = ANY(%s)
              AND memory_value IS NOT NULL
              AND btrim(memory_value) <> '';
            """,
            (list(keys),),
        )
        return {row["memory_key"]: row["memory_value"] for row in cur.fetchall()}


def resolve_memory_recall(request: RecallRequest) -> RecallResult:
    """Distinguish a missing fact from conflicting values or failed storage."""
    target = request.target
    try:
        if target is None:
            records = get_all_memories()
        else:
            keys = STORAGE_ALIASES[target] if isinstance(target, MemoryConcept) else (target,)
            records = _read_keys(keys)
    except (Error, OSError, ValueError):
        return RecallResult(RecallStatus.UNAVAILABLE)

    if target is None:
        known = (_concept_fact(concept, records) for concept in STORAGE_ALIASES)
        unknown = (_literal_fact(key, records) for key in records if key not in CONCEPT_BY_KEY)
        facts = tuple(fact for fact in chain(known, unknown) if fact.values)
    elif isinstance(target, MemoryConcept):
        facts = (_concept_fact(target, records),)
    else:
        facts = (_literal_fact(target, records),)

    if any(len(fact.values) > 1 for fact in facts):
        return RecallResult(RecallStatus.CONFLICTING, facts)
    if any(fact.values for fact in facts):
        return RecallResult(RecallStatus.FOUND, facts)
    return RecallResult(RecallStatus.MISSING, facts)


def _format_fact(fact: RecalledFact, *, memory_claim: bool) -> str:
    attributed = any(_needs_attribution(text) for text in (fact.label, *fact.values))
    prefix = f"{_APPROVAL_NOTICE} " if attributed else ""
    if len(fact.values) > 1:
        values = [_quote_stored_text(value) for value in fact.values]
        choices = " and ".join(values) if len(values) == 2 else f"{', '.join(values[:-1])}, and {values[-1]}"
        return f"{prefix}I have conflicting saved values for your {fact.label}. The entries are {choices}."

    value = fact.values[0]
    if attributed or memory_claim:
        return (
            f"{prefix}Your saved entry labeled {_quote_stored_text(fact.label)} "
            f"contains {_quote_stored_text(value)}"
        )
    if fact.concept is None:
        return f"Your saved entry labeled {_quote_stored_text(fact.label)} has the value {_quote_stored_text(value)}."
    sentence = f"You work at {value}" if fact.concept is MemoryConcept.WORKPLACE else f"Your {fact.label} is {value}"
    return sentence if sentence.endswith((".", "!", "?")) else f"{sentence}."


def format_memory_recall(result: RecallResult) -> str:
    if result.status is RecallStatus.UNAVAILABLE:
        return "I couldn't access your saved memory right now."
    if result.status is RecallStatus.MISSING:
        if result.facts:
            label = result.facts[0].label
            return "I don't have that entry saved yet." if _needs_attribution(label) else f"I don't have your {label} saved yet."
        return "I don't have any long-term memories saved yet."

    lines = []
    has_memory_claim = False
    for fact in result.facts:
        memory_claim = any(_contains_memory_claim(text) for text in (fact.label, *fact.values))
        lines.append(_format_fact(fact, memory_claim=memory_claim))
        has_memory_claim = has_memory_claim or memory_claim
    response = "\n".join(lines)
    if has_memory_claim:
        response = f"{response}\n\n{_MEMORY_RECALL_NOTICE}"
    return SavedMemoryResponse(response)
