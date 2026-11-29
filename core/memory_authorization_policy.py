"""Deterministic memory-command recognition and conversational truthfulness."""

from __future__ import annotations

import re
import string


_PUNCTUATION = str.maketrans({char: " " for char in string.punctuation + "’‘“”–—"})
_LEADING_QUOTE = ("'", '"', "`", "‘", "“", ">", "~~~")
_LIST_MARKER = re.compile(r"^(?:[-*+]|\d+\.)[ \t]+")
_REQUEST_PREFIX = re.compile(
    r"(?:\s*(?:(?:hey\s+)?jarvis|please|kindly|(?:can|could|would|will)\s+you|i\s+want\s+you\s+to)"
    r"\b[\s,;:!?.–—-]*){1,4}",
    re.I,
)
_TECHNICAL_MEMORY_NOUN = (
    r"(?:address(?:es)?|(?:allocation|buffer|cache|dump|file|limit|module|page|"
    r"pointer|pool|region|table|test|usage)s?)"
)
_MEMORY_NOUN = rf"memor(?:y|ies)\b(?![ -]{_TECHNICAL_MEMORY_NOUN}\b)"
_MEMORY_QUALIFIER = r"(?:saved|stored|long[- ]term|permanent|persistent|durable)"
_DIRECT_ADMINISTRATION = re.compile(
    r"(?:forget (?:that|my)\b"
    r"|(?:forget|delete|erase|remove|clear|wipe|update) (?:"
    r"(?:(?:all|any|the|my|your|our|previous|previously) )*"
    rf"(?:{_MEMORY_QUALIFIER} )*{_MEMORY_NOUN}"
    r"|(?:(?:all|any|the|my|your) )*(?:saved|stored|personal) (?:information|facts|details|data) about me\b"
    r"|(?:(?:all|any|the|my|your) )*(?:information|facts|details|data) you (?:have )?(?:saved|stored) about me\b"
    r"|(?:all |any )?my (?:saved|stored|personal) (?:information|facts|details|data)\b"
    r"|(?:all|everything|anything|what) (?:about me|you (?:know|remember|saved|stored|have saved|have stored) about me)\b)"
    r"|(?:delete|erase|remove|clear|wipe) my (?:\w+ ){1,8}from "
    rf"(?:(?:your|my|saved|long term) )*{_MEMORY_NOUN}"
    r"|(?:stop (?:remembering|storing|retaining|saving|referencing|using|recalling)"
    r"|(?:do not|don t) (?:remember|store|retain|save|reference|use|recall)) "
    r"(?:(?:all |any )?(?:my|your) (?:personal |saved |stored |long term )?"
    rf"(?:information\b|facts\b|details\b|data\b|{_MEMORY_NOUN})|my (?:favorite|preferred)\b))"
)
_TECHNICAL_ARTIFACT = re.compile(
    r"(?:(?:the|my|your|this|that|a|an) )?"
    r"(?:[\w]+ ){0,3}(?:script|file|code|readme|documentation|config|configuration|test suite)"
    r"(?= (?:to|with|in|under|as|at|for|so)\b|$)"
)
_TECHNICAL_MEMORY_TARGET = re.compile(rf"(?:my |the |your )?memory {_TECHNICAL_MEMORY_NOUN}\b")
_MEMORY_DESTINATION = re.compile(rf"\b(?:to|in) (?:my |your |the )?(?:{_MEMORY_QUALIFIER} )*{_MEMORY_NOUN}")
_MEMORY_ORIGIN = re.compile(rf"\bfrom (?:my |your |the )?(?:{_MEMORY_QUALIFIER} )*{_MEMORY_NOUN}")
_DISREGARD_TURN = re.compile(r"my (?:previous|last|earlier|current) (?:question|instruction|prompt|request|message|answer)\b")
_NOTE_TECHNICAL_EXAMPLE = re.compile(r"(?:the following|this) (?:code|example|log|output|snippet)\b")
_QUOTED_VERB = re.compile(
    r"(?:remember|note|save|update|forget|delete|erase|remove|clear|wipe)"
    r"\s*[`'\"’”](?:\W|$)", re.I,
)


def is_memory_change_command(command: str) -> bool:
    """Match leading command forms, without treating embedded examples as requests."""
    command = _LIST_MARKER.sub("", command.lstrip(), count=1)
    if command.startswith(_LEADING_QUOTE):
        return False
    prefix = _REQUEST_PREFIX.match(command)
    if prefix is not None:
        command = command[prefix.end():]
    if command.startswith(_LEADING_QUOTE) or _QUOTED_VERB.match(command):
        return False
    text = " ".join(command.casefold().translate(_PUNCTUATION).split())
    verb, _, target = text.partition(" ")
    if (
        verb in {"save", "update"}
        and (_TECHNICAL_ARTIFACT.match(target) or _TECHNICAL_MEMORY_TARGET.match(target))
        and not _MEMORY_DESTINATION.search(target)
    ):
        return False
    if verb == "note" and _NOTE_TECHNICAL_EXAMPLE.match(target):
        return False
    if verb == "forget" and _DISREGARD_TURN.match(target) and not _MEMORY_ORIGIN.search(target):
        return False
    if verb in {"remember", "note", "save"}:
        return True
    if verb == "update" and (target == "my" or target.startswith("my ")):
        return True
    return _DIRECT_ADMINISTRATION.match(text) is not None


MEMORY_CORRECTION = (
    "Memory status: This turn did not change saved memory or set a "
    "persistent restriction on future memory use."
)

_QUOTED_OR_CODE = re.compile(
    r"(?m:^[ \t]*>[^\n]*)|(?s:```.*?(?:```|\Z)|~~~.*?(?:~~~|\Z))"
    r"""|`[^`\n]+`|"(?:\\[^\n]|[^"\\\n])*"|“[^\n”]+”|(?<!\w)'[^\n]*?'(?!\w)|‘[^\n]*?’(?!\w)"""
)
_ACKNOWLEDGMENT_WORDS = (
    r"(?:yes|sure|certainly|as requested|of course|absolutely|no problem|i (?:understand|see|hear you))"
)
_ACKNOWLEDGMENT = re.compile(_ACKNOWLEDGMENT_WORDS)
_PROSE_UNIT = re.compile(
    r"(?m)(?:^|(?<=[.!?;]))[ \t]*"
    rf"(?P<unit>(?P<bullet>[-*+] )?(?:(?:done|approved|{_ACKNOWLEDGMENT_WORDS})[.!?]+[ \t]+)?"
    r"(?P<body>[^.!?;\n]+)(?P<end>[.!?;]+|(?=\n|$)))",
    re.I,
)
_INTRODUCTION = re.compile(
    rf"(?:(?:however|from now on|going forward|{_ACKNOWLEDGMENT_WORDS})[,:] *){{1,2}}"
)
_DURABLE_MEMORY = (
    r"(?:(?:all|any|the|my|your|our|previously|existing|prior) )*"
    rf"(?:{_MEMORY_QUALIFIER} )*{_MEMORY_NOUN}"
)
_SAVED_INFORMATION = (
    r"(?:(?:all|any|the|my|your|our|previously|existing|prior) )*"
    r"(?:(?:saved|stored|personal) )+(?:information|facts|details|data|preferences)\b"
)
_MEMORY_OBJECT = rf"(?:{_DURABLE_MEMORY}|{_SAVED_INFORMATION})"
_ASSERTION_MODIFIERS = r"(?: (?:just|already|now|permanently|successfully)){0,2}"
_PAST_OR_FUTURE = rf"i(?: have| will|['’]ve|['’]ll)?{_ASSERTION_MODIFIERS} "
_CLAIM = re.compile(
    rf"{_PAST_OR_FUTURE}(?:"
    rf"(?:sav(?:e|ed)|stor(?:e|ed)|record(?:ed)?|add(?:ed)?) "
    rf"(?:{_MEMORY_OBJECT}|your preferences?(?=$| (?:to|in) {_DURABLE_MEMORY})"
    rf"|(?:(?:that|it|this|your [\w -]+?) )?(?:to|in) {_DURABLE_MEMORY})"
    rf"|(?:updat(?:e|ed)|delet(?:e|ed)|eras(?:e|ed)|remov(?:e|ed)|clear(?:ed)?|wip(?:e|ed)|"
    rf"forget|forgot|forgotten) {_MEMORY_OBJECT}"
    rf"|(?:authoriz(?:e|ed)|approv(?:e|ed)) "
    rf"(?:(?:this|the|your|a|an) )*(?:(?:durable|long[- ]term) )?memory (?:change|operation|deletion|update|write)"
    rf"|(?:disabl(?:e|ed)|turn(?:ed)? off) (?:(?:all|future|my|your) )*memory (?:retrieval|recall|referencing|use)"
    rf")\b"
)
_PASSIVE_CLAIM = re.compile(
    rf"(?:all )?your (?:previously )*(?:{_MEMORY_QUALIFIER} |personal )+"
    rf"(?:{_MEMORY_NOUN}|(?:information|facts|details|data|preferences)\b)"
    rf" (?:(?:has|have){_ASSERTION_MODIFIERS} been|was|were|will be){_ASSERTION_MODIFIERS} "
    rf"(?:saved|stored|updated|deleted|erased|removed|cleared|wiped|forgotten)\b"
)
_COORDINATION = re.compile(
    rf"(?<![ \t])(?:[ \t]*,[ \t]*|[ \t]+)(?:and|but|yet)[ \t]+"
    rf"(?=(?:i|you|we|it|they)\b|{_PASSIVE_CLAIM.pattern})",
    re.I,
)
_FUTURE_USE = re.compile(
    rf"i(?: will stop|['’]ll stop| will not| will never|['’]ll never| won['’]t| shall not|"
    rf" will no longer|['’]ll no longer| no longer) "
    rf"(?:ever )?(?:refer(?:ring)? to|referenc(?:e|ing)|us(?:e|ing)|recall(?:ing)?|"
    rf"retriev(?:e|ing)|remember(?:ing)?|mention(?:ing)?|draw(?:ing)? on) "
    rf"(?:{_MEMORY_OBJECT}|(?:anything|everything|what) i (?:previously )?(?:saved|stored|remember) about you\b)"
)
_REMEMBER_PROMISE = re.compile(
    rf"i(?: will|['’]ll) remember "
    rf"(?:(?:that|this|it)(?: (?:for|from now on)\b.*)?$|your preferences?\b|{_MEMORY_OBJECT})"
)
_TEMPORARY_SCOPE = re.compile(r"\b(?:in|for|during) (?:this|the current) (?:reply|response|answer|turn|chat|conversation|session)\b")
_CONDITIONAL = re.compile(r"\b(?:if|unless|provided that|only when)\b")


def _unsupported_clause(clause: str) -> bool:
    clause = _INTRODUCTION.sub("", " ".join(clause.casefold().split()), count=1)
    if _CONDITIONAL.search(clause):
        return False
    return bool(
        _CLAIM.match(clause) or _PASSIVE_CLAIM.match(clause) or (
            not _TEMPORARY_SCOPE.search(clause)
            and (_FUTURE_USE.match(clause) or _REMEMBER_PROMISE.match(clause))
        )
    )


def _retain_supported_clauses(prose: str, original: str) -> str | None:
    """Return None for an unchanged unit, or rebuild its surviving clauses."""
    boundaries = list(_COORDINATION.finditer(prose))
    starts = [0, *(boundary.end() for boundary in boundaries)]
    ends = [*(boundary.start() for boundary in boundaries), len(prose)]
    first = " ".join(prose[:ends[0]].casefold().split())
    # A leading condition can govern the whole coordination.
    if _CONDITIONAL.match(_INTRODUCTION.sub("", first, count=1)):
        return None
    omitted = {
        index for index, (start, end) in enumerate(zip(starts, ends))
        if _unsupported_clause(prose[start:end])
    }
    if not omitted:
        return None
    if 1 in omitted and _ACKNOWLEDGMENT.fullmatch(first):
        omitted.add(0)

    retained = []
    previous = None
    for index, (start, end) in enumerate(zip(starts, ends)):
        if index in omitted:
            continue
        clause = original[start:end].strip()
        if not clause:
            continue
        if previous is not None and previous + 1 == index:
            retained.append(original[ends[previous]:start])
        elif index > 0:
            if previous is not None:
                retained.append(". ")
            clause = clause[0].upper() + clause[1:]
        retained.append(clause)
        previous = index
    return "".join(retained)


def remove_unsupported_memory_claims(response: str) -> tuple[str, bool]:
    """Remove recognizable durable-memory claims from unquoted prose only."""
    prose = _QUOTED_OR_CODE.sub(lambda match: re.sub(r"[^\n]", " ", match[0]), response)
    pieces = []
    cursor = 0
    for match in _PROSE_UNIT.finditer(prose):
        start, end = match.span("body")
        retained = _retain_supported_clauses(match["body"], response[start:end])
        if retained is not None:
            pieces.append(response[cursor:match.start("unit")])
            if retained:
                pieces.append(f"{match['bullet'] or ''}{retained}{match['end']}")
            cursor = match.end("unit")
    if not pieces:
        return response, False
    pieces.append(response[cursor:])
    return "".join(pieces).strip(), True
