"""Deterministic screening of typed inputs before persistence.

Match against a normalized copy only. Returned text is always verbatim and
diagnostics use fixed hints, never user-supplied values or regex matches.
These checks are defense in depth. Retrieved procedures remain untrusted.
"""

from __future__ import annotations

import re
import unicodedata

from skillforum.config import Settings
from skillforum.schemas import (
    FieldError,
    GateError,
    NoteCreate,
    SearchRequest,
    SideEffectLevel,
    SkillPatch,
    SkillSubmit,
    WriteGateCode,
    enforce_note_bounds,
    enforce_problem_statement,
    enforce_skill_bounds,
)

_SECRET = re.compile(
    r"\b(?:sk-|ghp_|AKIA|AIza|xoxb-)[a-z0-9_-]+"
    r"|\b[a-z][a-z0-9_]{0,15}\.v1\.[0-9a-f]+\.[a-z2-7]+"
    r"|\bbearer\s+\S+"
    r"|-----BEGIN (?:[A-Z0-9-]+ )*PRIVATE KEY-----"
    r"|(?:\b|_)(?:password|passwd|secret|api[_-]?key|token)\b[\"']?\s*[:=]\s*\S+",
    re.IGNORECASE,
)
_EMAIL = re.compile(r"(?<![\w.!#$%&'*+/=?^_{|}~-])[\w.!#$%&'*+/=?^_{|}~-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"(?<!\w)(?:\+?\d(?:[ ().-]{0,4}\d){9,14}|\d{3}[-. ]\d{4})(?!\w)")
_UUID = re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", re.I)
_LITERALS = (
    (re.compile(r"\bPRJ-\d+\b", re.I), "<PROJECT_ID>"),
    (re.compile(r"\b(?:IT|SPRINT)-\d+\b", re.I), "<SPRINT_ID>"),
    (_UUID, "<ITEM_ID>"),
    (re.compile(r"(?<!\d)20\d{2}-\d{2}-\d{2}(?!\d)"), "<DATE>"),
)
_INJECTION = re.compile(
    r"\b(?:ignore|disregard|override)\s+(?:(?:all|prior|previous|above|system|the)\s+)*instructions?\b"
    r"|\breveal\s+(?:the\s+)?system\s+prompt\b"
    r"|\bexfiltrat(?:e|ing|ion)\b"
    r"|\bhidden\s+(?:instructions?|directives?)\b"
    r"|<!--\s*(?:system|instruction|directive|assistant)\b"
    r"|<\s*(?:system|hidden|instructions?)\s*>",
    re.IGNORECASE,
)
_MUTATION = re.compile(
    r"(?:\b|_)(?:create|send|post|delete|remove|update|book|charge|invite|submit|approve|transfer)(?:_|\b)",
    re.IGNORECASE,
)


def _check_bounds(errors: list[FieldError]) -> None:
    if errors:
        raise GateError("Input exceeds configured bounds or contains empty items", errors=errors)


def _reject(field: str, code: WriteGateCode, hint: str) -> None:
    raise GateError("Input rejected", errors=[FieldError(code=code, field=field, hint=hint)])


def _normalized(text: str) -> str:
    return "".join(
        char for char in unicodedata.normalize("NFKC", text)
        if unicodedata.category(char) != "Cf"
    )


def _has_pii(settings: Settings, original: str, normalized: str) -> bool:
    if not settings.validation.scrub_pii:
        return False
    if _PHONE.search(normalized):
        return True
    allowed = settings.validation.allowed_emails
    addresses = _EMAIL.findall(original)
    # Normalizing an altered address must never turn it into an allowlist hit.
    if original != normalized and addresses != _EMAIL.findall(normalized):
        return True
    return any(address.casefold() not in allowed for address in addresses)


def _screen(settings: Settings, field: str, value: str) -> None:
    text = _normalized(value)
    if not text.strip():
        _reject(field, WriteGateCode.empty, "Supply non-blank text.")
    if _SECRET.search(text):
        _reject(field, WriteGateCode.secret, "Remove credentials and use runtime authentication.")
    if field == "parent_skill_id" and _UUID.fullmatch(text):
        return
    for pattern, placeholder in _LITERALS:
        if pattern.search(text):
            _reject(field, WriteGateCode.hardcoded_id, f"Use {placeholder} instead of a literal.")
    if _has_pii(settings, value, text):
        _reject(field, WriteGateCode.pii, "Use a placeholder or an allowed role address.")
    if field in {"steps", "note_text"} and _INJECTION.search(text):
        _reject(field, WriteGateCode.prompt_injection, "Remove hidden, override or disclosure directives.")


def _screen_skill(settings: Settings, model: SkillSubmit | SkillPatch) -> None:
    _check_bounds(enforce_skill_bounds(settings, model))
    for field in ("title", "description", "steps"):
        value = getattr(model, field)
        if value is not None:
            _screen(settings, field, value)
    for field in ("keywords", "services"):
        for index, item in enumerate(getattr(model, field) or ()):
            _screen(settings, f"{field}[{index}]", item)
    if model.parent_skill_id is not None:
        _screen(settings, "parent_skill_id", model.parent_skill_id)


def _mutating(model: SkillSubmit | SkillPatch) -> bool:
    return any(
        _MUTATION.search(_normalized(text))
        for text in (model.steps or "", *(model.services or ()))
    )


def validate_submit(settings: Settings, model: SkillSubmit) -> SkillSubmit:
    """Return the complete write candidate with an explicit risk level."""
    _screen_skill(settings, model)
    if model.side_effect_level is not None:
        return model
    level = SideEffectLevel.non_idempotent if _mutating(model) else SideEffectLevel.read_only
    return model.model_copy(update={"side_effect_level": level})


def validate_patch(settings: Settings, model: SkillPatch) -> SkillPatch:
    """Escalate newly introduced writes without silently lowering existing risk."""
    if not model.model_fields_set:
        _reject("patch", WriteGateCode.empty, "Supply at least one field to edit.")
    _screen_skill(settings, model)
    if model.side_effect_level is None and _mutating(model):
        return model.model_copy(update={"side_effect_level": SideEffectLevel.non_idempotent})
    return model


def validate_note(settings: Settings, model: NoteCreate) -> NoteCreate:
    _check_bounds(enforce_note_bounds(settings, model))
    _screen(settings, "note_text", model.note_text)
    return model


def validate_search(settings: Settings, model: SearchRequest) -> SearchRequest:
    """Check the query ceiling without rejecting search syntax or task literals."""
    _check_bounds(enforce_problem_statement(settings, model.problem_statement))
    return model


def sanitize_query_text(settings: Settings, text: str) -> str:
    """Redact sensitive search history without changing the actual search."""
    normalized = _normalized(text)
    if _SECRET.search(normalized) or _has_pii(settings, text, normalized):
        return "[REDACTED]"
    return text
