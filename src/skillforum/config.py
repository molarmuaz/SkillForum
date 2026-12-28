"""Load org.toml and the process environment.

Numeric ceilings live in the TOML file. schemas.py enforces them.
The pepper is an environment secret and is never read from TOML.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

import tomllib
from pydantic import BaseModel, ConfigDict, Field, ValidationError

ENV_PEPPER = "SKILLFORUM_API_KEY_PEPPER"
ENV_DB_PATH = "SKILLFORUM_DB_PATH"
ENV_CONFIG = "SKILLFORUM_CONFIG"
ENV_URL = "SKILLFORUM_URL"
ENV_API_KEY = "SKILLFORUM_API_KEY"

MIN_PEPPER_BYTES = 32
DEFAULT_DB_PATH = "skillforum.db"
DEFAULT_CONFIG_PATH = "org.toml"

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_NAMESPACE = r"[a-z][a-z0-9_]{0,15}"
_NAMESPACE_RE = re.compile(_NAMESPACE)

_SECRET_RES: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
        ),
        "[REDACTED]",
    ),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]+"), "Bearer [REDACTED]"),
    # Cover every supported key_namespace even before settings have loaded.
    (re.compile(rf"\b({_NAMESPACE}\.v1\.)[0-9a-fA-F]+\.[A-Z2-7]+=*"), r"\1[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"), "[REDACTED]"),
    (re.compile(r"\bghp_[A-Za-z0-9]{8,}\b"), "[REDACTED]"),
    (re.compile(r"\bAKIA[A-Z0-9]{8,}\b"), "[REDACTED]"),
    (re.compile(r"\bAIza[A-Za-z0-9_\-]{8,}\b"), "[REDACTED]"),
    (re.compile(r"\bxoxb-[A-Za-z0-9-]{8,}\b"), "[REDACTED]"),
    (
        re.compile(r"(?i)\b(password|secret|api_key|token)\s*=\s*\S+"),
        r"\1=[REDACTED]",
    ),
]


class ConfigError(Exception):
    """The policy file or a required environment variable is unusable."""


class ServerSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    default_search_limit: int = Field(ge=1)
    max_search_limit: int = Field(ge=0)
    expose_author_on_reads: bool


class PolicySettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    auto_hide: bool
    sandbox_required: bool
    require_approval: bool
    key_namespace: str
    user_vote_weight: float = Field(ge=0)
    test_vote_weight: float = Field(ge=0)
    agent_self_weight: float = Field(ge=0)
    ranking_mode: Literal["bayesian", "raw"]
    prior_alpha: float = Field(gt=0)
    prior_beta: float = Field(gt=0)
    relevance_weight: float = Field(ge=0)
    trust_weight: float = Field(ge=0)
    recent_outcomes_window: int = Field(ge=1)


class SearchSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    fts_max_terms: int = Field(ge=1)
    fts_max_term_chars: int = Field(ge=1)
    bm25_title_weight: float = Field(ge=0)
    bm25_description_weight: float = Field(ge=0)
    bm25_keywords_weight: float = Field(ge=0)
    bm25_services_weight: float = Field(ge=0)
    semantic_search: bool
    max_problem_statement_chars: int = Field(ge=1)


class ValidationSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    scrub_pii: bool
    allowed_emails: tuple[str, ...]
    max_title_chars: int = Field(ge=1)
    max_description_chars: int = Field(ge=1)
    max_steps_chars: int = Field(ge=1)
    max_note_chars: int = Field(ge=1)
    max_keywords: int = Field(ge=0)
    max_keyword_chars: int = Field(ge=1)
    max_services: int = Field(ge=0)
    max_service_chars: int = Field(ge=1)
    max_inline_notes: int = Field(ge=1)


class FileConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    server: ServerSettings
    policy: PolicySettings
    search: SearchSettings
    validation: ValidationSettings


@dataclass(frozen=True, repr=False)
class Settings:
    config_path: Path
    db_path: Path
    pepper: str
    server: ServerSettings
    policy: PolicySettings
    search: SearchSettings
    validation: ValidationSettings

    def __repr__(self) -> str:
        return (
            f"Settings(config_path={self.config_path!r}, db_path={self.db_path!r}, "
            "pepper='[REDACTED]')"
        )


def load_policy_file(path: Path) -> FileConfig:
    """Parse and validate a policy file. Does not read the pepper."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise ConfigError(f"cannot read UTF-8 config file: {path}") from None
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        raise ConfigError(f"invalid TOML in {path}") from None
    try:
        loaded = FileConfig.model_validate(raw)
    except ValidationError as exc:
        # Extra keys and validation messages may themselves contain secrets.
        raise ConfigError(f"invalid config in {path} ({exc.error_count()} errors)") from None
    loaded = _reject_unimplemented(loaded, path)
    return loaded


def load_settings(
    *,
    config_path: Path | None = None,
    db_path: Path | None = None,
    pepper: str | None = None,
) -> Settings:
    """Load policy plus environment. Fail fast when the pepper is missing or short."""
    resolved_config = _resolve_path(
        config_path,
        os.environ.get(ENV_CONFIG),
        DEFAULT_CONFIG_PATH,
    )
    resolved_db = _resolve_path(
        db_path,
        os.environ.get(ENV_DB_PATH),
        DEFAULT_DB_PATH,
    )
    file_config = load_policy_file(resolved_config)
    resolved_pepper = _require_pepper(
        pepper if pepper is not None else os.environ.get(ENV_PEPPER)
    )
    return Settings(
        config_path=resolved_config,
        db_path=resolved_db,
        pepper=resolved_pepper,
        server=file_config.server,
        policy=file_config.policy,
        search=file_config.search,
        validation=file_config.validation,
    )


def redact_url(url: str) -> str:
    """Drop userinfo credentials from a URL before it is logged."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if parts.username is None and parts.password is None:
        return url
    host = parts.hostname or ""
    auth = "***:***" if parts.username is None else f"{parts.username}:***"
    netloc = f"{auth}@{host}"
    if parts.port is not None:
        netloc = f"{netloc}:{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def redact_text(text: str) -> str:
    """Mask secrets and credential assignments. The matched secret is not kept."""
    redacted = text
    for pattern, replacement in _SECRET_RES:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def _resolve_path(explicit: Path | None, env_value: str | None, default: str) -> Path:
    if explicit is not None:
        chosen = explicit
    elif env_value:
        chosen = Path(env_value)
    else:
        chosen = Path(default)
    return chosen.expanduser().resolve()


def _require_pepper(pepper: str | None) -> str:
    if pepper is None or pepper == "":
        raise ConfigError(
            f"{ENV_PEPPER} is required and must be at least {MIN_PEPPER_BYTES} bytes. "
            'Generate one with: python -c "import secrets; print(secrets.token_hex(32))"'
        )
    try:
        size = len(pepper.encode("utf-8"))
    except UnicodeError:
        raise ConfigError(f"{ENV_PEPPER} must be valid UTF-8") from None
    if size < MIN_PEPPER_BYTES:
        raise ConfigError(
            f"{ENV_PEPPER} must be at least {MIN_PEPPER_BYTES} bytes"
        )
    return pepper


def _reject_unimplemented(loaded: FileConfig, path: Path) -> FileConfig:
    if loaded.policy.require_approval:
        raise ConfigError(
            f"{path}: require_approval is not implemented in v1; set it to false"
        )
    if loaded.policy.auto_hide:
        raise ConfigError(
            f"{path}: auto_hide is not implemented in v1; ranking is outcome-driven"
        )
    if loaded.search.semantic_search:
        raise ConfigError(
            f"{path}: semantic_search is reserved for v1.1 and must be false"
        )
    if not _NAMESPACE_RE.fullmatch(loaded.policy.key_namespace):
        raise ConfigError(
            f"{path}: key_namespace must match {_NAMESPACE_RE.pattern}"
        )
    if loaded.policy.relevance_weight == 0 and loaded.policy.trust_weight == 0:
        raise ConfigError(
            f"{path}: relevance_weight and trust_weight cannot both be 0"
        )
    if (
        loaded.server.max_search_limit > 0
        and loaded.server.default_search_limit > loaded.server.max_search_limit
    ):
        raise ConfigError(f"{path}: default_search_limit exceeds max_search_limit")
    normalized: list[str] = []
    seen: set[str] = set()
    for email in loaded.validation.allowed_emails:
        folded = email.casefold()
        if not _EMAIL_RE.fullmatch(folded):
            raise ConfigError(f"{path}: allowed_emails contains an invalid address")
        if folded not in seen:
            seen.add(folded)
            normalized.append(folded)
    if tuple(normalized) != loaded.validation.allowed_emails:
        validation = loaded.validation.model_copy(update={"allowed_emails": tuple(normalized)})
        return loaded.model_copy(update={"validation": validation})
    return loaded
