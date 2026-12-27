"""Group names, version tokens and inert, per-topic instructions for agents."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, Field

from serverpilot.models import Endpoint, ServerGroup
from serverpilot.timeutil import json_dump, json_load

DirectoryEntry = Endpoint | ServerGroup
GuideTopic = Literal["environment", "data", "network", "storage"]


def single_line(value: str) -> str:
    if not value.strip() or any(unicodedata.category(c) in {"Cc", "Cf", "Zp", "Zl"} for c in value):
        raise ValueError("use a single line of visible text")
    return unicodedata.normalize("NFC", value.strip())


GroupName = Annotated[str, Field(min_length=1, max_length=120), AfterValidator(single_line)]
Version = Annotated[str, Field(min_length=1, max_length=128)]

# Reject common accidental pastes. No guide text ever enters an executable
# field, regardless of whether it matches these patterns.
_SENSITIVE = re.compile(
    r"-----BEGIN |://[^/\s@]+@|\b(?:https?|all)_proxy\b|"
    r"(?:\b|_)(?:password|passwd|secret|token|authorization|api[_ -]?key|proxy)\s*[:=]|"
    r"\b(?:bearer\s+\S+|sk-[a-z0-9_-]{10,}|gh[pousr]_[a-z0-9_]{10,}|AKIA[A-Z0-9]{16})\b|"
    r"(?:^|\s)(?:ssh-(?:rsa|ed25519)|ecdsa-sha2-\w+)\s+",
    re.IGNORECASE,
)
_SCRIPT = re.compile(
    r"^#!|^\$\s+|&&|\|\||\$\(|\x60|(?:^|[;|]\s*)(?:"
    r"(?:bash|sh|zsh|sudo|ssh|curl|wget|export|echo|rm|eval|exec|chmod)\s+|"
    r"(?:python[0-9.]*|source)\s+(?:[-./~$]|\S+\.(?:py|sh)(?:\s|$)|activate\b)|"
    r"(?:pip[0-9.]*|conda)\s+(?:install|uninstall|run|activate|deactivate)\b|"
    r"[A-Z_][A-Z_0-9]*=)"
)


def reusable_text(value: str) -> str:
    value = single_line(value)
    if _SENSITIVE.search(value) or _SCRIPT.search(value):
        raise ValueError("describe a reusable fact without commands, credentials or proxy details")
    return value


GuideFact = Annotated[str, Field(min_length=1, max_length=500), AfterValidator(reusable_text)]
GuidePatch = Annotated[dict[GuideTopic, GuideFact | None], Field(min_length=1, max_length=4)]


def version(entry: DirectoryEntry) -> str:
    # Bind even a recycled name or endpoint ID to the observed incarnation.
    def timestamp(value: datetime) -> str:
        return (value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()

    raw = [entry.__tablename__, entry.id, timestamp(entry.created_at), timestamp(entry.updated_at)]
    return hashlib.sha256(json_dump(raw).encode()).hexdigest()[:32]


def merge_guide(entry: DirectoryEntry, patch: GuidePatch | None, source: str, now: datetime) -> bool:
    if not patch:
        return False
    guide = json_load(entry.guide_json or "{}")
    topics = guide.setdefault("topics", {})
    revision = guide.get("revision", 0) + 1
    changed = False
    for topic, value in patch.items():
        if value == topics.get(topic, {}).get("text"):
            continue
        changed = True
        if value is None:
            topics.pop(topic)
        else:
            topics[topic] = {
                "text": value, "source": source, "updated_at": now.isoformat(), "revision": revision,
            }
    if changed:
        guide["revision"] = revision
        entry.guide_json = json_dump(guide)
    return changed


def guide_detail(entry: DirectoryEntry) -> dict[str, Any]:
    guide = json_load(entry.guide_json or "{}")
    topics = guide.get("topics", {})
    return {
        "guide": {topic: item["text"] for topic, item in topics.items()},
        "guide_sources": {
            topic: {k: v for k, v in item.items() if k != "text"} for topic, item in topics.items()
        },
        "guide_revision": guide.get("revision", 0),
    }
