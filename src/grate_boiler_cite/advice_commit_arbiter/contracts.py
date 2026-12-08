from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

from grate_boiler_cite.boiler_audit_sqlite.contracts import CommittedAdviceRecord
from grate_boiler_cite.revoked_ref_quarantine.contracts import QuarantineEntry


class ArbiterActionKind(str, Enum):
    EARLY_EMIT_NARRATIVE = "early_emit_narrative"
    RECORD_CITATION = "record_citation"
    STAGE_ADJUSTMENT = "stage_adjustment"
    COMMIT_ADVICE = "commit_advice"
    DEDUPLICATED_ADVICE = "deduplicated_advice"
    QUARANTINE_REJECTED = "quarantine_rejected"


@dataclass(frozen=True)
class ArbitratedDecision:
    action: ArbiterActionKind
    session_id: str
    unit_id: str
    policy_version: int
    narrative_text: str = ""
    citation_key: str = ""
    citation_active: bool | None = None
    advice: CommittedAdviceRecord | None = None
    quarantine: QuarantineEntry | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action.value,
            "session_id": self.session_id,
            "unit_id": self.unit_id,
            "policy_version": self.policy_version,
            "narrative_text": self.narrative_text,
            "citation_key": self.citation_key,
            "citation_active": self.citation_active,
            "advice": None if self.advice is None else self.advice.to_dict(),
            "quarantine": None if self.quarantine is None else self.quarantine.to_dict(),
            "detail": self.detail,
        }


@dataclass(frozen=True)
class SessionArbiterSummary:
    session_id: str
    unit_id: str
    bound_policy_version: int
    early_emitted_chars: int
    staged_adjustments: int
    committed_count: int
    deduplicated_count: int
    quarantined_count: int
    stale_blocked: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "unit_id": self.unit_id,
            "bound_policy_version": self.bound_policy_version,
            "early_emitted_chars": self.early_emitted_chars,
            "staged_adjustments": self.staged_adjustments,
            "committed_count": self.committed_count,
            "deduplicated_count": self.deduplicated_count,
            "quarantined_count": self.quarantined_count,
            "stale_blocked": self.stale_blocked,
        }
