"""social_service.py — per-turn SocialProfile operations (Remake Fase 3).

Public API:
  get_or_create_social_profile  — load or init a SocialProfile row for a user
  apply_appraisal_to_social_profile — update 11 dimensions from Appraisal + Perception signals
  trust_avg                     — helper: average of the four trust sub-dimensions

Principle (section 7 of architecture doc): personality traits MODULATE the magnitude
of updates, they are never copied into the relationship state.

Update signals:
  trust_evidence  [0, 0.05]  — Appraisal: evidence of trust in this interaction
  interest_delta  [-0.3,0.3] — Appraisal: engagement signal
  frustration_delta[-0.3,0.3]— Appraisal: friction signal
  social_signal   [0, 1]     — Perception: relational/bonding signal
  challenge       [0, 1]     — Perception: confrontation degree

Personality modulators:
  skepticism   — reduces trust nudge from trust_evidence
  warmth       — amplifies affinity growth from positive interest
  patience     — reduces conflict accumulation from frustration/challenge
  assertiveness — amplifies respect loss from high challenge
  empathy      — amplifies attachment growth from social_signal
"""
from __future__ import annotations

import math
from datetime import timezone

from sqlmodel import Session, select

from app.memory.models import RelationshipEvidence, SocialProfile, utc_now

# Conflict decays toward 0.0 with λ=0.025 → half-life ≈ 27.7 h (≈ 1 day)
_CONFLICT_BASELINE: float = 0.0
_CONFLICT_LAMBDA: float = 0.025
_CONFLICT_MIN_ELAPSED_H: float = 1.0
_CONFLICT_NEAR_BASELINE_EPS: float = 0.001


def _decay_conflict(profile: SocialProfile, now_dt=None) -> None:
    """Decay profile.conflict toward 0.0 using exponential decay since last_updated_at.

    No-op when elapsed < 1 h or conflict is already at baseline.
    Mutates profile in-place; does NOT set last_updated_at (caller does that).
    """
    if now_dt is None:
        now_dt = utc_now()
    last = profile.last_updated_at
    if last is None:
        return
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    elapsed_h = (now_dt - last).total_seconds() / 3600.0
    if elapsed_h < _CONFLICT_MIN_ELAPSED_H:
        return
    x0 = profile.conflict
    if abs(x0 - _CONFLICT_BASELINE) < _CONFLICT_NEAR_BASELINE_EPS:
        return
    profile.conflict = round(
        _CONFLICT_BASELINE + (x0 - _CONFLICT_BASELINE) * math.exp(-_CONFLICT_LAMBDA * elapsed_h),
        6,
    )


def get_or_create_social_profile(session: Session, user_id: int) -> SocialProfile:
    """Load the SocialProfile row for user_id, creating one with defaults if absent."""
    profile = session.exec(
        select(SocialProfile).where(SocialProfile.user_id == user_id)
    ).first()
    if profile is None:
        profile = SocialProfile(user_id=user_id, created_at=utc_now())
        session.add(profile)
        session.commit()
        session.refresh(profile)
    return profile


def trust_avg(profile: SocialProfile) -> float:
    """Average of the four trust sub-dimensions."""
    return (
        profile.trust_honesty
        + profile.trust_intentions
        + profile.trust_competence
        + profile.trust_reliability
    ) / 4.0


def _clamp(v: float) -> float:
    return max(0.0, min(1.0, v))


_APPRAISAL_EVIDENCE_DIMS: tuple[str, ...] = (
    "familiarity", "trust_honesty", "trust_intentions",
    "affinity", "comfort", "respect", "attachment", "conflict", "uncertainty",
)


def apply_appraisal_to_social_profile(
    profile: SocialProfile,
    appraisal_trust_evidence: float,
    appraisal_interest_delta: float,
    appraisal_frustration_delta: float,
    perception_social_signal: float,
    perception_challenge: float,
    personality: dict,
    *,
    session: Session | None = None,
    trace_id: str = "",
) -> None:
    """Update the 11 SocialProfile dimensions in-place from Appraisal + Perception signals.

    Caller is responsible for session.add(profile) + session.commit() after this call.
    All values are clamped to [0, 1].

    Punto 5: when session + trace_id are provided, writes a RelationshipEvidence row
    (source="appraisal", applied=True) for every dimension with a non-zero delta.
    These rows are added to the session but NOT committed — the caller's commit covers them.
    """
    te  = appraisal_trust_evidence       # [0, 0.05]
    id_ = appraisal_interest_delta       # [-0.3, 0.3]
    fd  = appraisal_frustration_delta    # [-0.3, 0.3]
    ss  = perception_social_signal       # [0, 1]
    ch  = perception_challenge           # [0, 1]

    sk  = float(personality.get("skepticism",    0.5))
    wa  = float(personality.get("warmth",        0.5))
    pa  = float(personality.get("patience",      0.5))
    as_ = float(personality.get("assertiveness", 0.5))
    em  = float(personality.get("empathy",       0.5))

    trust_mod = 1.0 - sk * 0.4     # [0.6, 1.0] — skeptical Sity trusts less readily

    # Decay conflict toward baseline before applying new deltas
    _decay_conflict(profile)

    # Capture pre-update values to compute actual deltas for evidence trail
    before: dict[str, float] = (
        {d: float(getattr(profile, d, 0.5)) for d in _APPRAISAL_EVIDENCE_DIMS}
        if session is not None and trace_id
        else {}
    )

    profile.familiarity     = _clamp(profile.familiarity     + 0.005 + ss * 0.003)
    profile.trust_honesty   = _clamp(profile.trust_honesty   + te * 0.5 * trust_mod)
    profile.trust_intentions = _clamp(profile.trust_intentions + te * 0.5 * trust_mod - ch * 0.015)
    # trust_competence and trust_reliability: near-stable in v1, no per-turn signal
    profile.affinity        = _clamp(profile.affinity        + max(0.0, id_) * 0.2 * (0.5 + wa * 0.5) - ch * 0.02)
    profile.comfort         = _clamp(profile.comfort         + te * 0.3 - ch * 0.04)
    profile.respect         = _clamp(profile.respect         + te * 0.2 - ch * 0.04 * (1.0 + as_ * 0.3))
    profile.attachment      = _clamp(profile.attachment      + ss * 0.008 * (0.5 + em * 0.5))
    profile.conflict        = _clamp(profile.conflict        + (max(0.0, fd) * 0.1 + ch * 0.04) * (1.0 - pa * 0.4))
    profile.uncertainty     = _clamp(profile.uncertainty     - te * 0.3 - ss * 0.01)

    profile.last_updated_at = utc_now()  # noqa: E302 — kept inline for apply_appraisal_to_social_profile

    if session is not None and trace_id and profile.user_id is not None:
        now = utc_now()
        for dim in _APPRAISAL_EVIDENCE_DIMS:
            delta = float(getattr(profile, dim, 0.5)) - before[dim]
            if abs(delta) < 1e-9:
                continue
            ev = RelationshipEvidence(
                user_id=profile.user_id,
                dimension=dim,
                direction="positive" if delta > 0 else "negative",
                strength=abs(delta),
                source="appraisal",
                turn_id=trace_id,
                applied=True,
                created_at=now,
            )
            session.add(ev)


_VALID_RELATIONSHIP_DIMENSIONS: frozenset[str] = frozenset({
    "trust_honesty", "trust_intentions", "trust_competence", "trust_reliability",
    "affinity", "comfort", "respect", "attachment", "conflict", "uncertainty", "familiarity",
})

_REFLECTION_EVIDENCE_SCALE: float = 0.015  # 30% of ~0.05 typical Appraisal scale


def apply_reflection_relationship_evidence(
    session: Session,
    user_id: int,
    trace_id: str = "",
) -> None:
    """Apply unapplied RelationshipEvidence rows for this turn to SocialProfile.

    Reflection evidence is applied at 30% strength since Appraisal already ran this
    turn for the same dimensions. Marks each evidence row applied=True.
    No-op if no unapplied rows exist for this trace_id.
    Never raises.
    """
    try:
        rows = list(session.exec(
            select(RelationshipEvidence)
            .where(RelationshipEvidence.user_id == user_id)
            .where(RelationshipEvidence.turn_id == trace_id)
            .where(RelationshipEvidence.applied == False)  # noqa: E712
        ).all())
        if not rows:
            return

        profile = get_or_create_social_profile(session, user_id)
        for ev in rows:
            # Punto 5 dedup: if Appraisal already wrote evidence for this (turn, dimension),
            # Appraisal dominates — record the row for traceability but do NOT apply delta.
            appraisal_dominated = False
            if ev.dimension in _VALID_RELATIONSHIP_DIMENSIONS and trace_id:
                appraisal_ev = session.exec(
                    select(RelationshipEvidence)
                    .where(RelationshipEvidence.user_id == user_id)
                    .where(RelationshipEvidence.turn_id == trace_id)
                    .where(RelationshipEvidence.dimension == ev.dimension)
                    .where(RelationshipEvidence.source == "appraisal")
                ).first()
                if appraisal_ev is not None:
                    appraisal_dominated = True

            if not appraisal_dominated and ev.dimension in _VALID_RELATIONSHIP_DIMENSIONS:
                sign = 1.0 if ev.direction == "positive" else -1.0
                current = float(getattr(profile, ev.dimension, 0.5))
                setattr(profile, ev.dimension, _clamp(current + sign * ev.strength * _REFLECTION_EVIDENCE_SCALE))

            ev.applied = not appraisal_dominated
            session.add(ev)

        profile.last_updated_at = utc_now()
        session.add(profile)
        session.commit()
    except Exception as exc:
        from app.trace.logger import write_log
        write_log(
            level="WARN",
            module="social",
            event="relationship_evidence_apply_failed",
            trace_id=trace_id,
            payload={"user_id": user_id, "error": str(exc)[:200]},
        )
