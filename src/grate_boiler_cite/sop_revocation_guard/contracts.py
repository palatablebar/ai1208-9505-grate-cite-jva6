from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class GuardDecision(str, Enum):
    ALLOW = "allow"
    BLOCK_REVOKED_SOP = "block_revoked_sop"
    BLOCK_UNKNOWN_SOP = "block_unknown_sop"
    BLOCK_SAFETY_BOUND = "block_safety_bound"
    BLOCK_STALE_VERSION = "block_stale_version"


@dataclass(frozen=True)
class SafetyBoundsConfig:
    min_furnace_temp_c: float = 850.0
    max_furnace_temp_c: float = 1150.0
    min_flue_o2_pct: float = 4.5
    max_flue_o2_pct: float = 11.0
    max_damper_delta_pct: float = 15.0
    min_grate_speed_hz: float = 10.0
    max_grate_speed_hz: float = 60.0
    min_bed_height_mm: float = 220.0
    max_bed_height_mm: float = 950.0
    low_temp_throttle_guard_c: float = 880.0
    low_temp_max_air_cut_pct: float = -8.0

    def validate(self) -> None:
        if self.min_furnace_temp_c >= self.max_furnace_temp_c:
            raise ValueError("min_furnace_temp_c must be < max_furnace_temp_c")
        if self.min_flue_o2_pct >= self.max_flue_o2_pct:
            raise ValueError("min_flue_o2_pct must be < max_flue_o2_pct")
        if self.max_damper_delta_pct <= 0.0:
            raise ValueError("max_damper_delta_pct must be positive")
        if self.min_grate_speed_hz >= self.max_grate_speed_hz:
            raise ValueError("min_grate_speed_hz must be < max_grate_speed_hz")
        if self.min_bed_height_mm >= self.max_bed_height_mm:
            raise ValueError("min_bed_height_mm must be < max_bed_height_mm")

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SafetyBoundsConfig":
        cfg = cls(
            min_furnace_temp_c=float(raw.get("min_furnace_temp_c", 850.0)),
            max_furnace_temp_c=float(raw.get("max_furnace_temp_c", 1150.0)),
            min_flue_o2_pct=float(raw.get("min_flue_o2_pct", 4.5)),
            max_flue_o2_pct=float(raw.get("max_flue_o2_pct", 11.0)),
            max_damper_delta_pct=float(raw.get("max_damper_delta_pct", 15.0)),
            min_grate_speed_hz=float(raw.get("min_grate_speed_hz", 10.0)),
            max_grate_speed_hz=float(raw.get("max_grate_speed_hz", 60.0)),
            min_bed_height_mm=float(raw.get("min_bed_height_mm", 220.0)),
            max_bed_height_mm=float(raw.get("max_bed_height_mm", 950.0)),
        )
        cfg.validate()
        return cfg


@dataclass(frozen=True)
class CitationCheckOutcome:
    citation_key: str
    is_active: bool
    is_revoked: bool
    title: str
    reason: str
    policy_version: int
    allowed_params: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "citation_key": self.citation_key,
            "is_active": self.is_active,
            "is_revoked": self.is_revoked,
            "title": self.title,
            "reason": self.reason,
            "policy_version": self.policy_version,
            "allowed_params": list(self.allowed_params),
        }


@dataclass(frozen=True)
class AdjustmentGuardReport:
    allowed: bool
    decision: GuardDecision
    reason_code: str
    policy_version: int
    active_cites: tuple[str, ...]
    revoked_cites: tuple[str, ...]
    unknown_cites: tuple[str, ...]
    bound_violations: tuple[str, ...]
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "decision": self.decision.value,
            "reason_code": self.reason_code,
            "policy_version": self.policy_version,
            "active_cites": list(self.active_cites),
            "revoked_cites": list(self.revoked_cites),
            "unknown_cites": list(self.unknown_cites),
            "bound_violations": list(self.bound_violations),
            "detail": self.detail,
        }
