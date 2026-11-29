"""Bounded recognition of conversational exact-memory questions."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import re


class MemoryConcept(Enum):
    PREFERRED_DATABASE = "preferred_database"
    FAVORITE_SHIP = "favorite_ship"
    FAVORITE_COLOR = "favorite_color"
    WIFE_NAME = "wife_name"
    WORKPLACE = "workplace"
    TACO_TUESDAY_DRINK = "taco_tuesday_drink"
    TEST_PROJECT = "test_project"


STORAGE_ALIASES = {
    MemoryConcept.PREFERRED_DATABASE: (
        "my preferred database", "my favorite database", "preferred database", "favorite database",
        "preferred_database", "favorite_database",
    ),
    MemoryConcept.FAVORITE_SHIP: (
        "my favorite ship", "favorite_ship", "favorite ship", "my favorite cruise ship", "favorite cruise ship",
    ),
    MemoryConcept.FAVORITE_COLOR: ("my favorite color", "favorite_color", "favorite color"),
    MemoryConcept.WIFE_NAME: ("my wife's name", "wife_name", "wife's name"),
    MemoryConcept.WORKPLACE: ("my workplace", "workplace"),
    MemoryConcept.TACO_TUESDAY_DRINK: ("my taco tuesday drink", "taco_tuesday_drink", "taco tuesday drink"),
    MemoryConcept.TEST_PROJECT: ("my test project", "test_project", "test project"),
}
CONCEPT_BY_KEY = {key: concept for concept, keys in STORAGE_ALIASES.items() for key in keys}


@dataclass(frozen=True)
class RecallRequest:
    # None requests the whole conversational inventory. A string is a literal key.
    target: MemoryConcept | str | None = None


_INVENTORY_QUESTIONS = {"what do you remember", "what do you remember about me"}
_CONCEPT_QUESTIONS = {
    "what database do i prefer": MemoryConcept.PREFERRED_DATABASE,
    "what database does marty prefer": MemoryConcept.PREFERRED_DATABASE,
    "what database do i like": MemoryConcept.PREFERRED_DATABASE,
    "what database does marty like": MemoryConcept.PREFERRED_DATABASE,
    "what cruise ship do i like": MemoryConcept.FAVORITE_SHIP,
    "what cruise ship does marty like": MemoryConcept.FAVORITE_SHIP,
    "what ship do i like": MemoryConcept.FAVORITE_SHIP,
    "what ship does marty like": MemoryConcept.FAVORITE_SHIP,
    "who is my wife": MemoryConcept.WIFE_NAME,
    "who's my wife": MemoryConcept.WIFE_NAME,
    "where do i work": MemoryConcept.WORKPLACE,
    "where does marty work": MemoryConcept.WORKPLACE,
    "who do i work for": MemoryConcept.WORKPLACE,
    "who does marty work for": MemoryConcept.WORKPLACE,
}
_ADDRESS = re.compile(r"^jarvis\s*[:,]\s*")
_PERSONAL_QUESTION = re.compile(r"(?:what|who|where)(?: is|'s) my (.+)")
_NAMING_SUFFIX = re.compile(r" (?:called|named)$")
_KEY_WORD = r"[^\W_]+(?:['_-][^\W_]+)*"
_LITERAL_TARGET = re.compile(rf"{_KEY_WORD}(?: {_KEY_WORD}){{0,7}}")
_CLAUSE_WORDS = frozenset({
    "also", "and", "are", "but", "can", "compare", "does", "doing", "explain", "how", "is", "or",
    "should", "then", "what", "when", "where", "which", "who", "why", "will", "write",
})
_TECHNICAL_TARGET = re.compile(
    r"(?:ip(?:v[46])? address|camera resolution|operating system|memory systems?"
    r"|(?:hardware|platform|model|llm|runtime) (?:running|using)"
    r"|(?:cpu|disk|gpu|memory|ram|system) (?:capacity|load|speed|status|temperature|usage))\b"
)


def recognize_memory_recall(command: str) -> RecallRequest | None:
    """Recognize a single complete recall question without storage or context."""
    if len(command) >= 500 or command.splitlines() != [command]:
        return None

    text = " ".join(command.lower().replace("’", "'").split()).rstrip(" .?!,")
    text = _ADDRESS.sub("", text, count=1)
    if text in _INVENTORY_QUESTIONS:
        return RecallRequest()
    if text in _CONCEPT_QUESTIONS:
        return RecallRequest(_CONCEPT_QUESTIONS[text])

    question = _PERSONAL_QUESTION.fullmatch(text)
    if question is None:
        return None
    target = _NAMING_SUFFIX.sub("", question[1], count=1)
    key = f"my {target}"
    concept = CONCEPT_BY_KEY.get(key) or CONCEPT_BY_KEY.get(target)
    if concept is not None:
        return RecallRequest(concept)
    if (
        len(target) <= 96
        and _LITERAL_TARGET.fullmatch(target)
        and not _CLAUSE_WORDS.intersection(target.split())
        and not _TECHNICAL_TARGET.match(target.replace("-", " ").replace("_", " "))
    ):
        return RecallRequest(key)
    return None
