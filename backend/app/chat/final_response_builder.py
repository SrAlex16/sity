"""
build_final_ai_response — finalization stage for the AI chat response path.

Covers, in order:
  1. Persist AIUsage row
  2. build_budget_snapshot (fresh token count after persist)
  3. write_log ai_call_completed / ai_call_failed
  4. ResponseGuard (pseudo tool call / content guard)
  5. save_chat_message (sity role)
  6. set_last_refusal if refusal_mode
  7. Return ChatMessageResponse via ai_final_response

Does NOT handle:
  - Tool loop
  - Provider calls
  - Prompts or personality
  - Early returns (local_final, sensor_*)
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from typing import Any, Callable

from sqlalchemy import text
from sqlmodel import Session

from app.api.schemas import ChatArtifact, ChatMessageResponse
from app.chat.budget_snapshot import build_budget_snapshot
from app.chat.response_factory import ai_final_response
from app.chat.response_guard import ResponseGuard
from app.core.refusal_tracker import set_last_refusal
from app.cortex.schemas import AIResponse
from app.memory.models import AIUsage
from app.trace.logger import write_log

_TURN_LOAD_RE = re.compile(r"<R:([+-]?\d+)>\s*\Z")

# ---------------------------------------------------------------------------
# Voseo normalizer — post-process es-ES responses via Haiku
# ---------------------------------------------------------------------------

_HAIKU_MODEL = "claude-haiku-4-5-20251001"
_MAX_VOSEO_NORM_CHARS = 2000

# Pre-filter: cheap check before calling Haiku. Matches the pronoun "vos",
# the copula "sos", and accented-stem+s verb forms (querés, tenés, podés…).
# False positives (estás, más) are acceptable — Haiku returns unchanged text.
_VOSEO_DETECT_RE = re.compile(
    r"\bvos\b"
    r"|\bsos\b"
    r"|\b\w+[áéíóú]s\b",
    re.IGNORECASE,
)

_VOSEO_SYSTEM = (
    "Eres un corrector de dialecto español. "
    "Tu única tarea es detectar y corregir voseo rioplatense en el texto dado.\n\n"
    "Registro objetivo: castellano de España con tuteo. "
    "Usa: tú, te, contigo, quieres, puedes, tienes, haces. "
    "Nunca: vos, querés, tenés, podés, hacés, sos (cópula), ni ninguna otra forma de voseo "
    "(verbal, pronominal, imperativa, subjuntiva, etc.).\n\n"
    "Reglas:\n"
    "1. Si el texto contiene CUALQUIER forma de voseo, reescribe SOLO esas formas a tuteo. "
    "No cambies nada más.\n"
    "2. Si no hay voseo, devuelve el texto EXACTAMENTE igual, sin ningún cambio.\n"
    "Responde SOLO con el texto resultante, empezando directamente con la primera palabra del texto. "
    "No escribas frases como 'El texto no contiene voseo', 'Devuelvo el texto', "
    "'No hay cambios necesarios', 'A continuación' ni ningún otro comentario o prefijo. "
    "Sin explicaciones. Sin prefijos. Sin sufijos."
)

# Shared post-processing helpers for both dialect correctors (voseo + lexicon).
# Detects rewrite-marker patterns that Haiku uses to announce the corrected text in
# multi-block reasoning: "Reescrito sin voseo:\n\n{text}", "Texto corregido:\n\n{text}", etc.
# The last occurrence in the response is used — any reasoning before the final marker is dropped.
_DIALECT_REWRITE_MARKER_RE = re.compile(
    r"(?i)"
    r"(?:reescrito\s+sin\s+voseo"
    r"|texto\s+corregido"
    r"|sin\s+voseo"
    r"|versión\s+corregida"
    r")\s*:\s*\n\n"
)

# Detects single-line meta-commentary that Haiku occasionally leaks before the real text,
# separated by "\n\n". Only matches clear reasoning markers — never legitimate Spanish text.
_DIALECT_META_PREFIX_RE = re.compile(
    r"(?i)"
    r"\bel texto\b|"
    r"\beste texto\b|"
    r"\bno (?:hay|contiene|se encontr[oó])\b|"
    r"\bdevuelvo\b|"
    r"\bhe (?:correg|revisado|detectado)\b|"
    r"\ba continuaci[oó]n\b|"
    r"\baquí (?:est[áa]|tienes)\b|"
    r"\bsin cambios\b|"
    r"\bel resultado\b|"
    r"\btexto (?:corregido|original|resultante)\b"
)


def _normalize_voseo_haiku(text: str, *, trace_id: str) -> str:
    """Detect and correct voseo rioplatense via Haiku. Returns original on any failure."""
    if not _VOSEO_DETECT_RE.search(text):
        return text
    if len(text) > _MAX_VOSEO_NORM_CHARS:
        return text
    provider_name = os.getenv("SITY_AI_PROVIDER", "anthropic")
    try:
        from app.cortex.providers.factory import build_ai_provider
        from app.cortex.schemas import AIRequest
        provider = build_ai_provider(provider_name, model=_HAIKU_MODEL)
        request = AIRequest(
            trace_id=trace_id,
            task_type="voseo_normalization",
            system_prompt=_VOSEO_SYSTEM,
            user_message=text,
            max_tokens=1500,
            tools_enabled=False,
        )
        response = provider.generate(request)
        if response.ok and response.text and len(response.text.strip()) > 5:
            candidate = response.text.strip()
            # Post-processing layer 1: multi-block reasoning with a rewrite marker.
            # Pattern: "...analysis...\n\nReescrito sin voseo:\n\n{text}" — use text
            # after the LAST such marker (handles self-correction mid-reasoning).
            _marker_hits = list(_DIALECT_REWRITE_MARKER_RE.finditer(candidate))
            if _marker_hits:
                _after_marker = candidate[_marker_hits[-1].end():].strip()
                if _after_marker:
                    candidate = _after_marker
            else:
                # Post-processing layer 2: single-line meta-prefix before first \n\n.
                # Pattern: "Meta commentary\n\n{actual text}"
                if "\n\n" in candidate:
                    before, _, after = candidate.partition("\n\n")
                    before_s = before.strip()
                    after_s = after.strip()
                    if (
                        "\n" not in before_s
                        and _DIALECT_META_PREFIX_RE.search(before_s)
                        and after_s
                    ):
                        candidate = after_s
            return candidate
        return text
    except Exception:
        return text


_LEXICON_SYSTEM = (
    "Eres un corrector de registro dialectal español. "
    "Tu única tarea es detectar y corregir vocabulario, expresiones, modismos o "
    "giros propios del español de Hispanoamérica en un texto que debe sonar como "
    "castellano de España — sin importar si la palabra concreta aparece o no en "
    "ningún ejemplo que se te haya dado antes. Juzga por tu conocimiento del "
    "español real de cada región, no por una lista fija. "
    "No toques voseo ni conjugaciones (ya se corrige en otro paso). "
    "No cambies nada que ya suene natural en España.\n\n"
    "Reglas:\n"
    "1. Si detectas regionalismo(s) latinoamericano(s), reescribe SOLO esas partes "
    "a su equivalente natural en España. No cambies el resto del texto.\n"
    "2. Si no detectas ninguno, devuelve el texto EXACTAMENTE igual.\n"
    "Responde SOLO con el texto resultante, empezando directamente con la primera "
    "palabra. Sin explicaciones, prefijos ni comentarios."
)


def _normalize_lexicon_register(text: str, *, trace_id: str) -> str:
    """Detect and correct Latin-American lexical regionalism via Haiku.

    No regex pre-filter — there is no grammatical marker common to all lexical
    regionalisms. Only guards: minimum length (> 15 chars stripped) and the same
    character cap as the voseo normalizer. Returns original on any failure.
    """
    if len(text.strip()) <= 15:
        return text
    if len(text) > _MAX_VOSEO_NORM_CHARS:
        return text
    provider_name = os.getenv("SITY_AI_PROVIDER", "anthropic")
    try:
        from app.cortex.providers.factory import build_ai_provider
        from app.cortex.schemas import AIRequest
        provider = build_ai_provider(provider_name, model=_HAIKU_MODEL)
        request = AIRequest(
            trace_id=trace_id,
            task_type="lexicon_register_normalization",
            system_prompt=_LEXICON_SYSTEM,
            user_message=text,
            max_tokens=1500,
            tools_enabled=False,
        )
        response = provider.generate(request)
        if response.ok and response.text and len(response.text.strip()) > 5:
            candidate = response.text.strip()
            _marker_hits = list(_DIALECT_REWRITE_MARKER_RE.finditer(candidate))
            if _marker_hits:
                _after_marker = candidate[_marker_hits[-1].end():].strip()
                if _after_marker:
                    candidate = _after_marker
            else:
                if "\n\n" in candidate:
                    before, _, after = candidate.partition("\n\n")
                    before_s = before.strip()
                    after_s = after.strip()
                    if (
                        "\n" not in before_s
                        and _DIALECT_META_PREFIX_RE.search(before_s)
                        and after_s
                    ):
                        candidate = after_s
            return candidate
        return text
    except Exception:
        return text


def strip_turn_load_tag(text: str) -> tuple[str, str | None]:
    """Strip trailing <R:N> tag. Returns (cleaned_text, raw_N_or_None)."""
    # Normalize Unicode MINUS SIGN U+2212 → ASCII hyphen-minus U+002D
    # Claude occasionally outputs U+2212 in negative turn-load tags.
    normalized = text.replace("−", "-")
    m = _TURN_LOAD_RE.search(normalized)
    if m:
        return _TURN_LOAD_RE.sub("", normalized).rstrip(), m.group(1)
    return text, None


def _append_pending_load(session: Session, session_id: str, load: int) -> None:
    """Atomically append a turn_load to SocialProfile.pending_loads_json.

    Uses a single INSERT...ON CONFLICT...DO UPDATE with json_insert so that
    concurrent calls for the same user_id cannot lose each other's writes.
    SQLite serializes all writes; the single statement is the critical unit.
    """
    try:
        user_id = int(session_id.split(":", 1)[1])
    except (IndexError, ValueError):
        return
    now_str = datetime.now(timezone.utc).isoformat()
    session.execute(
        text(
            "INSERT INTO socialprofile"
            " (user_id, familiarity, trust_honesty, trust_intentions, trust_competence,"
            "  trust_reliability, affinity, comfort, respect, attachment, conflict, uncertainty,"
            "  pending_loads_json, created_at)"
            " VALUES (:uid, 0.0, 0.5, 0.5, 0.5, 0.5, 0.0, 0.5, 0.5, 0.0, 0.0, 0.5,"
            "         json_array(:load), :now)"
            " ON CONFLICT(user_id) DO UPDATE"
            " SET pending_loads_json ="
            "   json_insert(COALESCE(socialprofile.pending_loads_json, '[]'), '$[#]', :load)"
        ),
        {"uid": user_id, "load": load, "now": now_str},
    )


def build_final_ai_response(
    *,
    session: Session,
    trace_id: str,
    response: AIResponse,
    daily_budget: int,
    warning_threshold: float,
    critical_threshold: float,
    get_today_token_usage: Callable[[Session], int],
    save_message: Callable[..., Any],
    refusal_mode: bool,
    user_message: str,
    updated_parameters: list[str],
    artifacts: list[ChatArtifact],
    tone_meta: str | None = None,
    output_mode: str = "text",
    source_channel: str = "web",
    session_id: str = "",
    language_override: str = "auto",
    tool_names_json: str | None = None,
    tool_results_json: str | None = None,
) -> ChatMessageResponse:
    # 1. Persist AIUsage row
    usage_row = AIUsage(
        trace_id=trace_id,
        session_id=None,
        provider=response.provider,
        model=response.model,
        task_type="chat_message",
        input_tokens=response.usage.input_tokens,
        output_tokens=response.usage.output_tokens,
        estimated_cost=0.0,
        latency_ms=response.latency_ms,
        fallback_used=response.fallback_used,
        success=response.ok,
        error_type=response.error_type,
    )
    session.add(usage_row)
    session.commit()

    # 2. Budget snapshot (after persist so daily_used is current)
    snap = build_budget_snapshot(
        daily_used=get_today_token_usage(session),
        daily_budget=daily_budget,
        warning_threshold=warning_threshold,
        critical_threshold=critical_threshold,
    )

    # 3. Completion log
    write_log(
        level="INFO" if response.ok else "ERROR",
        module="cortex",
        event="ai_call_completed" if response.ok else "ai_call_failed",
        trace_id=trace_id,
        payload={
            "provider": response.provider,
            "model": response.model,
            "latency_ms": response.latency_ms,
            "input_tokens": response.usage.input_tokens,
            "output_tokens": response.usage.output_tokens,
            "cache_creation_tokens": response.usage.cache_creation_tokens,
            "cache_read_tokens": response.usage.cache_read_tokens,
            "fallback_used": response.fallback_used,
            "error_type": response.error_type,
            "daily_used_tokens": snap.daily_used,
            "daily_ratio": snap.daily_ratio,
        },
    )

    # 4. ResponseGuard
    guard_result = ResponseGuard().validate_final_text(response.text)
    if not guard_result.allowed:
        write_log(
            level="WARN",
            module="chat",
            event="model_response_blocked",
            trace_id=trace_id,
            payload={"reason": guard_result.reason},
        )
    response.text = guard_result.text

    # 4.5. Strip <R:N> turn-load tag — must happen before save_message and before
    # the text reaches the user or TTS. The strip is unconditional when the tag is
    # present; storing the load value only happens for user: sessions with valid values.
    response.text, _raw_load = strip_turn_load_tag(response.text)
    if _raw_load is not None:
        try:
            _load_val = int(_raw_load)
            if not (-2 <= _load_val <= 2):
                raise ValueError(f"out of range: {_load_val}")
            if session_id.startswith("user:"):
                _append_pending_load(session, session_id, _load_val)
        except (ValueError, TypeError):
            write_log(
                level="WARN",
                module="social",
                event="turn_load_tag_invalid",
                trace_id=trace_id,
                payload={"raw_value": _raw_load, "session_id": session_id},
            )
    elif session_id.startswith("user:"):
        write_log(
            level="WARN",
            module="social",
            event="turn_load_tag_missing",
            trace_id=trace_id,
            payload={"session_id": session_id},
        )

    # 4.6. Normalize voseo → tuteo for es-ES and auto (default Spanish) responses via Haiku.
    # Pre-filter avoids Haiku call on clean responses. Fallback: original on API failure.
    # Never applied to es-419 (correct register there) or other languages.
    if language_override in ("es-ES", "auto") and response.text:
        _corrected = _normalize_voseo_haiku(response.text, trace_id=trace_id)
        if _corrected != response.text:
            write_log(
                level="INFO",
                module="persona",
                event="voseo_normalized",
                trace_id=trace_id,
                payload={"session_id": session_id, "language_override": language_override},
            )
            response.text = _corrected

    # 4.6b. Normalize Latin-American lexical regionalism for es-ES and auto via Haiku.
    # No regex pre-filter (no common grammatical marker for lexical regionalisms).
    # Guard: len > 15 chars. Fallback: original on API failure.
    if language_override in ("es-ES", "auto") and response.text:
        _corrected = _normalize_lexicon_register(response.text, trace_id=trace_id)
        if _corrected != response.text:
            write_log(
                level="INFO",
                module="persona",
                event="lexicon_register_normalized",
                trace_id=trace_id,
                payload={"session_id": session_id, "language_override": language_override},
            )
            response.text = _corrected

    # 5. Persist assistant message
    # Cancelled turns still need a Sity row so the history never has two
    # consecutive user messages (which the Anthropic API rejects).
    _text_to_save = (
        "Has cancelado la operación."
        if response.error_type == "cancelled"
        else response.text
    )
    save_message(role="sity", text=_text_to_save, trace_id=trace_id,
                 tone_meta=tone_meta, output_mode=output_mode, source_channel=source_channel,
                 tool_names_json=tool_names_json, tool_results_json=tool_results_json)

    # 6. Track refusal if applicable
    if refusal_mode:
        set_last_refusal(
            session_id=session_id,
            user_message=user_message,
            assistant_message=response.text,
            trace_id=trace_id,
        )

    # 6.5. Trigger background social profile update if pending_loads threshold reached.
    # save_message (step 5) already committed, so the pending load is visible to the query.
    if session_id.startswith("user:"):
        try:
            from app.social.update import maybe_trigger_social_update
            maybe_trigger_social_update(session, session_id, trace_id)
        except Exception as _social_exc:
            write_log(
                level="WARN", module="social",
                event="social_update_trigger_failed", trace_id=trace_id,
                payload={"error": str(_social_exc)[:300], "error_type": type(_social_exc).__name__},
            )

    # 7. Return response
    return ai_final_response(
        trace_id=trace_id,
        response=response,
        daily_used=snap.daily_used,
        daily_budget=snap.daily_budget,
        daily_ratio=snap.daily_ratio,
        warnings=snap.warnings,
        updated_parameters=updated_parameters,
        artifacts=artifacts,
    )
