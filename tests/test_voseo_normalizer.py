"""Tests for Haiku-based voseo normalizer and its integration in build_final_ai_response.

Covers:
  - Pre-filter: text with no voseo markers → Haiku not called (zero cost)
  - Pre-filter: text over _MAX_VOSEO_NORM_CHARS → Haiku not called
  - Haiku corrects known voseo form ("querés" → "quieres")
  - Haiku corrects a form the old 17-verb list would have missed ("comés")
  - Haiku returns original when text has no actual voseo (pre-filter false positive)
  - API failure → original text returned (fallback, never blocks the turn)
  - Integration: builder applies normalization for es-ES and auto (default Spanish)
  - Integration: es-419 and other languages never normalized
  - Logging: voseo_normalized event emitted exactly when correction occurs
  - R5-01: reasoning prefix leaked before the text is stripped by post-processing
  - Formas que la lista de 17 verbos habría perdido: pronombre vos, voseo subjuntivo,
    falsos negativos de hubierais, combinaciones pronombre+verbo
  - Incidente real ronda 6: multi-bloque con "Reescrito sin voseo:" seguido de señalás
  - Falsos positivos de es-419: voseo preservado cuando language_override es Rioplatense
"""
from __future__ import annotations

import os
import re
from unittest.mock import MagicMock, patch

import pytest

from app.chat.final_response_builder import (
    _normalize_voseo_haiku,
    _normalize_lexicon_register,
    _VOSEO_DETECT_RE,
    _DIALECT_REWRITE_MARKER_RE,
    _DIALECT_META_PREFIX_RE,
)


# ---------------------------------------------------------------------------
# Pre-filter (_VOSEO_DETECT_RE)
# ---------------------------------------------------------------------------

def test_prefilter_matches_vos_pronoun():
    assert _VOSEO_DETECT_RE.search("¿Qué querés hacer vos?")


def test_prefilter_matches_accented_verb():
    assert _VOSEO_DETECT_RE.search("Si querés, podemos hablar.")


def test_prefilter_matches_sos_copula():
    assert _VOSEO_DETECT_RE.search("Sos muy inteligente.")


def test_prefilter_no_match_clean_text():
    assert not _VOSEO_DETECT_RE.search("Claro que puedes hacerlo si quieres.")


# ---------------------------------------------------------------------------
# _normalize_voseo_haiku — pre-filter skips Haiku
# ---------------------------------------------------------------------------

def _mock_provider(corrected_text: str):
    """Return a mock provider that responds with corrected_text."""
    resp = MagicMock()
    resp.ok = True
    resp.text = corrected_text
    provider = MagicMock()
    provider.generate.return_value = resp
    return provider


def test_no_voseo_no_haiku_call():
    """Text without voseo markers must not call the provider."""
    text = "Claro que puedes hacerlo cuando quieras."
    with patch("app.cortex.providers.factory.build_ai_provider") as mock_build:
        result = _normalize_voseo_haiku(text, trace_id="t")
    mock_build.assert_not_called()
    assert result == text


def test_long_text_skips_haiku():
    """Text exceeding _MAX_VOSEO_NORM_CHARS must not call the provider even with voseo."""
    from app.chat.final_response_builder import _MAX_VOSEO_NORM_CHARS
    long_text = "Querés saber algo. " * (_MAX_VOSEO_NORM_CHARS // 18 + 5)
    assert len(long_text) > _MAX_VOSEO_NORM_CHARS
    with patch("app.cortex.providers.factory.build_ai_provider") as mock_build:
        result = _normalize_voseo_haiku(long_text, trace_id="t")
    mock_build.assert_not_called()
    assert result == long_text


# ---------------------------------------------------------------------------
# _normalize_voseo_haiku — Haiku corrects voseo
# ---------------------------------------------------------------------------

def test_haiku_corrects_known_voseo_form():
    """Haiku corrects a known voseo form (querés → quieres)."""
    original = "¿Qué querés hacer hoy?"
    corrected = "¿Qué quieres hacer hoy?"
    with patch("app.cortex.providers.factory.build_ai_provider",
               return_value=_mock_provider(corrected)):
        result = _normalize_voseo_haiku(original, trace_id="t")
    assert result == corrected


def test_haiku_corrects_verb_not_in_old_list():
    """Haiku corrects voseo forms the old 17-verb hardcoded list would have missed.

    'comés' (comer), 'bebés' (beber) were never in _VOSEO_SUBS.
    """
    original = "¿Comés mucho o poco?"
    corrected = "¿Comes mucho o poco?"
    with patch("app.cortex.providers.factory.build_ai_provider",
               return_value=_mock_provider(corrected)):
        result = _normalize_voseo_haiku(original, trace_id="t")
    assert result == corrected


def test_haiku_returns_original_when_no_actual_voseo():
    """Pre-filter false positive (e.g. 'más'): Haiku returns original → unchanged."""
    text = "Quiero saber más sobre este tema."
    with patch("app.cortex.providers.factory.build_ai_provider",
               return_value=_mock_provider(text)):
        result = _normalize_voseo_haiku(text, trace_id="t")
    assert result == text


def test_api_failure_returns_original():
    """Provider failure must not block the turn — original text returned."""
    original = "Querés saber algo importante."
    with patch("app.cortex.providers.factory.build_ai_provider",
               side_effect=RuntimeError("connection refused")):
        result = _normalize_voseo_haiku(original, trace_id="t")
    assert result == original


def test_provider_returns_empty_falls_back():
    """Empty provider response → fallback to original."""
    original = "¿Tenés tiempo esta tarde?"
    resp = MagicMock()
    resp.ok = True
    resp.text = ""
    provider = MagicMock()
    provider.generate.return_value = resp
    with patch("app.cortex.providers.factory.build_ai_provider", return_value=provider):
        result = _normalize_voseo_haiku(original, trace_id="t")
    assert result == original


# ---------------------------------------------------------------------------
# Integration — build_final_ai_response calls normalizer for es-ES only
# ---------------------------------------------------------------------------

def _make_mock_response(text: str):
    r = MagicMock()
    r.ok = True
    r.text = text
    r.provider = "anthropic"
    r.model = "claude-haiku-4-5-20251001"
    r.latency_ms = 100
    r.fallback_used = False
    r.error_type = None
    r.usage = MagicMock(
        input_tokens=100, output_tokens=20,
        cache_creation_tokens=0, cache_read_tokens=0,
    )
    return r


def _make_session():
    from sqlmodel import SQLModel, Session, create_engine
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    return Session(engine)


def _call_builder(text: str, language_override: str) -> str:
    from app.chat.final_response_builder import build_final_ai_response
    response = _make_mock_response(text)

    with _make_session() as session:
        result = build_final_ai_response(
            session=session,
            trace_id="trc_test_voseo",
            response=response,
            daily_budget=1_000_000,
            warning_threshold=0.8,
            critical_threshold=0.95,
            get_today_token_usage=lambda s: 0,
            save_message=MagicMock(),
            refusal_mode=False,
            user_message="hola",
            updated_parameters=[],
            artifacts=[],
            session_id="user:1",
            language_override=language_override,
        )
    return result.text


def test_builder_normalizes_voseo_for_es_es():
    corrected = "¿Qué quieres hacer hoy?"
    with patch("app.cortex.providers.factory.build_ai_provider",
               return_value=_mock_provider(corrected)):
        result = _call_builder("¿Qué querés hacer hoy?", language_override="es-ES")
    assert result == corrected


def test_builder_does_not_normalize_for_es_419():
    """es-419 (Rioplatense): voseo must be preserved — normalizer never called."""
    original = "¿Qué querés hacer hoy?"
    with patch("app.cortex.providers.factory.build_ai_provider") as mock_build:
        result = _call_builder(original, language_override="es-419")
    mock_build.assert_not_called()
    assert result == original


def test_builder_normalizes_voseo_for_auto():
    """auto resolves to default Spanish (es-ES): voseo must be normalized."""
    corrected = "¿Quieres ir al parque?"
    with patch("app.cortex.providers.factory.build_ai_provider",
               return_value=_mock_provider(corrected)):
        result = _call_builder("¿Querés ir al parque?", language_override="auto")
    assert result == corrected


def test_builder_does_not_normalize_for_en_us():
    original = "Do you want to go?"
    with patch("app.cortex.providers.factory.build_ai_provider") as mock_build:
        result = _call_builder(original, language_override="en-US")
    mock_build.assert_not_called()
    assert result == original


# ---------------------------------------------------------------------------
# Logging — voseo_normalized event emitted exactly when correction occurs
# ---------------------------------------------------------------------------

def test_voseo_normalized_event_logged_when_changed():
    corrected = "¿Qué quieres hacer?"
    logged_events: list[dict] = []

    def capture_log(**kwargs):
        logged_events.append(kwargs)

    with patch("app.chat.final_response_builder.write_log", side_effect=capture_log), \
         patch("app.cortex.providers.factory.build_ai_provider",
               return_value=_mock_provider(corrected)):
        _call_builder("¿Qué querés hacer?", language_override="es-ES")

    events = [e for e in logged_events if e.get("event") == "voseo_normalized"]
    assert len(events) == 1
    assert events[0]["module"] == "persona"
    assert events[0]["level"] == "INFO"


def test_voseo_normalized_event_not_logged_when_no_change():
    text = "Puedes hacer lo que quieras."
    logged_events: list[dict] = []

    def capture_log(**kwargs):
        logged_events.append(kwargs)

    with patch("app.chat.final_response_builder.write_log", side_effect=capture_log):
        _call_builder(text, language_override="es-ES")

    events = [e for e in logged_events if e.get("event") == "voseo_normalized"]
    assert len(events) == 0


def test_voseo_normalized_event_not_logged_for_es_419():
    logged_events: list[dict] = []

    def capture_log(**kwargs):
        logged_events.append(kwargs)

    with patch("app.chat.final_response_builder.write_log", side_effect=capture_log):
        _call_builder("Vos querés saber.", language_override="es-419")

    events = [e for e in logged_events if e.get("event") == "voseo_normalized"]
    assert len(events) == 0


# ---------------------------------------------------------------------------
# R5-01 — reasoning prefix leaked by Haiku stripped by post-processing
# ---------------------------------------------------------------------------

def test_reasoning_prefix_stripped_no_voseo_case():
    """R5-01: Haiku sometimes leaks reasoning before the unchanged text when no voseo
    is found. The post-processing must strip the prefix and return only the real text."""
    original = "Claro que puedes hacerlo si quieres."
    leaked = (
        "El texto no contiene voseo rioplatense. "
        "Devuelvo el texto exactamente igual:\n\n"
        + original
    )
    with patch("app.cortex.providers.factory.build_ai_provider",
               return_value=_mock_provider(leaked)):
        result = _normalize_voseo_haiku(original, trace_id="t")
    assert result == original


def test_reasoning_prefix_stripped_with_corrected_text():
    """R5-01: Prefix is stripped even when voseo was actually corrected."""
    original = "¿Tenés tiempo esta tarde?"
    corrected = "¿Tienes tiempo esta tarde?"
    leaked = "He corregido el voseo en el texto:\n\n" + corrected
    with patch("app.cortex.providers.factory.build_ai_provider",
               return_value=_mock_provider(leaked)):
        result = _normalize_voseo_haiku(original, trace_id="t")
    assert result == corrected


def test_reasoning_prefix_variants_stripped():
    """R5-01: Multiple known meta-commentary patterns are stripped."""
    original = "¿Qué querés hacer hoy?"
    corrected = "¿Qué quieres hacer hoy?"
    prefixes = [
        "El texto corregido es el siguiente:\n\n",
        "A continuación el texto sin voseo:\n\n",
        "Sin cambios adicionales:\n\n",
        "El resultado es:\n\n",
    ]
    for prefix in prefixes:
        leaked = prefix + corrected
        with patch("app.cortex.providers.factory.build_ai_provider",
                   return_value=_mock_provider(leaked)):
            result = _normalize_voseo_haiku(original, trace_id="t")
        assert result == corrected, (
            f"Prefix not stripped for pattern: {prefix!r}\nGot: {result!r}"
        )


def test_multiline_corrected_text_not_stripped():
    """R5-01 regression: multi-paragraph corrected text without a meta-prefix
    must be returned whole — the first paragraph must not be treated as a prefix."""
    original = "Primera cosa que tenés que hacer.\n\nSegunda que podés explorar."
    corrected = "Primera cosa que tienes que hacer.\n\nSegunda que puedes explorar."
    with patch("app.cortex.providers.factory.build_ai_provider",
               return_value=_mock_provider(corrected)):
        result = _normalize_voseo_haiku(original, trace_id="t")
    assert result == corrected


def test_voseo_system_prompt_prohibits_meta_phrases():
    """R5-01: _VOSEO_SYSTEM must explicitly instruct Haiku not to write meta-commentary."""
    from app.chat.final_response_builder import _VOSEO_SYSTEM
    assert "Devuelvo el texto" in _VOSEO_SYSTEM or "no escribas" in _VOSEO_SYSTEM.lower(), (
        "_VOSEO_SYSTEM must explicitly prohibit known meta-commentary phrases"
    )
    assert "primera palabra" in _VOSEO_SYSTEM or "empezando directamente" in _VOSEO_SYSTEM.lower()


# ---------------------------------------------------------------------------
# R5-01 regression (round 6) — multi-block reasoning with rewrite marker
# ---------------------------------------------------------------------------

def test_multiblock_reasoning_rewrite_marker_stripped():
    """R5-01 regression (round 6): Haiku emits multi-block reasoning ending with
    'Reescrito sin voseo:\\n\\n{corrected}'. The first before_s ('Usas suena...') does not
    match _VOSEO_META_PREFIX_RE, so the old single-block check was a no-op. The new
    _VOSEO_REWRITE_MARKER_RE must catch the final marker and return only what follows it.
    """
    original = "¿Tenés tiempo esta tarde?"
    corrected = "¿Tienes tiempo esta tarde?"
    leaked = (
        "Usas 'suena' en el texto y eso no es voseo. Voy a analizar...\n\n"
        "Espera: releeré más cuidadosamente.\n\n"
        "Sí, 'tenés' es voseo rioplatense.\n\n"
        "Reescrito sin voseo:\n\n"
        + corrected
    )
    with patch("app.cortex.providers.factory.build_ai_provider",
               return_value=_mock_provider(leaked)):
        result = _normalize_voseo_haiku(original, trace_id="t")
    assert result == corrected, (
        f"Multi-block reasoning with 'Reescrito sin voseo:' not stripped.\nGot: {result!r}"
    )


def test_rewrite_marker_variants_stripped():
    """R5-01: All four rewrite marker variants are stripped."""
    original = "¿Querés saber más?"
    corrected = "¿Quieres saber más?"
    markers = [
        "Reescrito sin voseo:\n\n",
        "Texto corregido:\n\n",
        "Sin voseo:\n\n",
        "Versión corregida:\n\n",
    ]
    for marker in markers:
        leaked = f"Análisis del texto...\n\n{marker}{corrected}"
        with patch("app.cortex.providers.factory.build_ai_provider",
                   return_value=_mock_provider(leaked)):
            result = _normalize_voseo_haiku(original, trace_id="t")
        assert result == corrected, (
            f"Rewrite marker not stripped for {marker!r}\nGot: {result!r}"
        )


def test_rewrite_marker_last_occurrence_wins():
    """R5-01: When multiple rewrite markers exist (self-correction), the LAST one is used."""
    original = "¿Vos tenés razón?"
    corrected = "¿Tú tienes razón?"
    first_attempt = "¿Tú tenés razón?"  # partial correction — wrong
    leaked = (
        "Primer intento:\n\n"
        "Reescrito sin voseo:\n\n"
        + first_attempt
        + "\n\nEspera, 'tenés' sigue siendo voseo.\n\n"
        "Reescrito sin voseo:\n\n"
        + corrected
    )
    with patch("app.cortex.providers.factory.build_ai_provider",
               return_value=_mock_provider(leaked)):
        result = _normalize_voseo_haiku(original, trace_id="t")
    assert result == corrected, (
        f"Last rewrite marker not used. Got: {result!r}"
    )


def test_single_block_prefix_still_works_after_rewrite_marker_added():
    """Regression: the existing single-block prefix strip still works when no rewrite
    marker is present — _VOSEO_REWRITE_MARKER_RE must not break prior behavior."""
    original = "¿Tenés tiempo esta tarde?"
    corrected = "¿Tienes tiempo esta tarde?"
    leaked = "El texto corregido es el siguiente:\n\n" + corrected
    with patch("app.cortex.providers.factory.build_ai_provider",
               return_value=_mock_provider(leaked)):
        result = _normalize_voseo_haiku(original, trace_id="t")
    assert result == corrected, (
        f"Single-block prefix strip regressed after adding rewrite marker check.\nGot: {result!r}"
    )


def test_rewrite_marker_regex_exported():
    """_DIALECT_REWRITE_MARKER_RE (formerly _VOSEO_REWRITE_MARKER_RE) is importable."""
    assert _DIALECT_REWRITE_MARKER_RE.search("Reescrito sin voseo:\n\n")
    assert _DIALECT_REWRITE_MARKER_RE.search("Texto corregido:\n\n")
    assert _DIALECT_REWRITE_MARKER_RE.search("Sin voseo:\n\n")
    assert _DIALECT_REWRITE_MARKER_RE.search("Versión corregida:\n\n")


# ---------------------------------------------------------------------------
# Formas que la lista de 17 verbos habría perdido
# (confirman que el cambio a Haiku vale frente a una lista finita de verbos)
# ---------------------------------------------------------------------------

def test_vos_pronoun_with_subjunctive_triggers_normalization() -> None:
    """'vos' como pronombre activa el pre-filtro aunque el verbo sea igual en tuteo.

    'si vos lo decidieras' — 'decidieras' es la misma forma en tuteo, pero
    el pronombre 'vos' es voseo puro. La lista de 17 verbos no habría
    detectado este caso; Haiku lo normaliza correctamente.
    """
    original = "si vos lo decidieras"
    corrected = "si tú lo decidieras"
    with patch("app.cortex.providers.factory.build_ai_provider",
               return_value=_mock_provider(corrected)):
        result = _normalize_voseo_haiku(original, trace_id="t")
    assert result == corrected


def test_hubierais_not_voseo_prefilter_does_not_trigger() -> None:
    """'hubierais llegado' no es voseo — es segunda persona del plural (vosotros).

    El pre-filtro (_VOSEO_DETECT_RE) no debe matcharlo: sin acento en 'ais',
    sin 'vos', sin 'sos'. Haiku no debe ser llamado, y el texto se devuelve intacto.
    """
    text = "Si hubierais llegado antes, habríamos podido hablar."
    assert not _VOSEO_DETECT_RE.search(text), (
        "'hubierais' no debe matcharse como voseo por el pre-filtro"
    )
    with patch("app.cortex.providers.factory.build_ai_provider") as mock_build:
        result = _normalize_voseo_haiku(text, trace_id="t")
    mock_build.assert_not_called()
    assert result == text


def test_querés_hacer_esta_tarde_normalized() -> None:
    """'querés hacer esta tarde' — forma de presente que la lista habría tenido,
    pero que aquí confirma cobertura completa del pipeline con texto coloquial."""
    original = "¿qué querés hacer esta tarde?"
    corrected = "¿qué quieres hacer esta tarde?"
    with patch("app.cortex.providers.factory.build_ai_provider",
               return_value=_mock_provider(corrected)):
        result = _normalize_voseo_haiku(original, trace_id="t")
    assert result == corrected


def test_vos_tenés_razón_double_marker_normalized() -> None:
    """Pronombre vos + verbo tenés — combinación de dos marcadores de voseo.

    La lista de 17 verbos correcta podría haberlo pillado, pero Haiku lo maneja
    mejor cuando hay ambigüedad de contexto (p.ej. 'tenés razón' sin 'vos').
    """
    original = "vos tenés razón en eso"
    corrected = "tú tienes razón en eso"
    with patch("app.cortex.providers.factory.build_ai_provider",
               return_value=_mock_provider(corrected)):
        result = _normalize_voseo_haiku(original, trace_id="t")
    assert result == corrected


# ---------------------------------------------------------------------------
# Incidente real ronda 6 — texto exacto del bug documentado
# ---------------------------------------------------------------------------

def test_r6_señalás_multiblock_exact_incident_stripped() -> None:
    """Incidente real (ronda 6, auditoria post-Remake): Haiku devolvió razonamiento
    multi-bloque con marker 'Reescrito sin voseo:' antes del texto corregido.

    El texto original de Sity contenía 'señalás'. Haiku respondió con el bloque
    de análisis exactamente como se documenta aquí. El post-procesamiento debe
    devolver solo 'Eres crítica de verdad...' y descartar el razonamiento previo.
    """
    original = "Señalás ese punto con mucha precisión."
    leaked = (
        "Usas 'señalás'... Espera: releeré completo.\n\n"
        "Encontré formas mixtas.\n\n"
        "Reescrito sin voseo:\n\n"
        "Eres crítica de verdad..."
    )
    with patch("app.cortex.providers.factory.build_ai_provider",
               return_value=_mock_provider(leaked)):
        result = _normalize_voseo_haiku(original, trace_id="t")
    assert result == "Eres crítica de verdad...", (
        f"R6 incident: razonamiento multi-bloque no eliminado. Got: {result!r}"
    )


# ---------------------------------------------------------------------------
# Falsos positivos es-419 — voseo PRESERVADO en Rioplatense
# ---------------------------------------------------------------------------

def test_builder_es419_preserves_complex_voseo() -> None:
    """es-419: texto con pronombre vos + dos verbos voseantes preservado íntegro.

    Complementa test_builder_does_not_normalize_for_es_419 con un texto más
    rico para confirmar que ningún componente del pipeline interviene.
    """
    original = "Vos sabés bien lo que querés hacer aquí."
    with patch("app.cortex.providers.factory.build_ai_provider") as mock_build:
        result = _call_builder(original, language_override="es-419")
    mock_build.assert_not_called()
    assert result == original


# ===========================================================================
# _normalize_lexicon_register — corrector de registro léxico latinoamericano
# ===========================================================================

# ---------------------------------------------------------------------------
# Guards: longitud mínima y tope de caracteres
# ---------------------------------------------------------------------------

def test_lexicon_short_text_not_sent_to_haiku():
    """len(text.strip()) <= 15 → Haiku no llamado, texto devuelto intacto."""
    with patch("app.cortex.providers.factory.build_ai_provider") as mock_build:
        result = _normalize_lexicon_register("Vale.", trace_id="t")
    mock_build.assert_not_called()
    assert result == "Vale."


def test_lexicon_exactly_15_chars_not_sent():
    text = "a" * 15
    with patch("app.cortex.providers.factory.build_ai_provider") as mock_build:
        result = _normalize_lexicon_register(text, trace_id="t")
    mock_build.assert_not_called()
    assert result == text


def test_lexicon_16_chars_calls_haiku():
    """len == 16 supera el guard — Haiku debe ser llamado."""
    text = "a" * 16
    resp = MagicMock()
    resp.ok = True
    resp.text = text
    provider = MagicMock()
    provider.generate.return_value = resp
    with patch("app.cortex.providers.factory.build_ai_provider", return_value=provider):
        _normalize_lexicon_register(text, trace_id="t")
    provider.generate.assert_called_once()


def test_lexicon_long_text_skips_haiku():
    """Texto > _MAX_VOSEO_NORM_CHARS → Haiku no llamado."""
    from app.chat.final_response_builder import _MAX_VOSEO_NORM_CHARS
    long_text = "acá " * (_MAX_VOSEO_NORM_CHARS // 4 + 5)
    assert len(long_text) > _MAX_VOSEO_NORM_CHARS
    with patch("app.cortex.providers.factory.build_ai_provider") as mock_build:
        result = _normalize_lexicon_register(long_text, trace_id="t")
    mock_build.assert_not_called()
    assert result == long_text


# ---------------------------------------------------------------------------
# Fallback en caso de fallo de API
# ---------------------------------------------------------------------------

def test_lexicon_api_failure_returns_original():
    """Excepción del provider → texto original devuelto, nunca bloquea el turno."""
    original = "Ponlo acá cuando termines, dale."
    with patch("app.cortex.providers.factory.build_ai_provider",
               side_effect=RuntimeError("timeout")):
        result = _normalize_lexicon_register(original, trace_id="t")
    assert result == original


def test_lexicon_provider_returns_empty_falls_back():
    original = "Ponlo acá cuando termines, dale."
    resp = MagicMock()
    resp.ok = True
    resp.text = ""
    provider = MagicMock()
    provider.generate.return_value = resp
    with patch("app.cortex.providers.factory.build_ai_provider", return_value=provider):
        result = _normalize_lexicon_register(original, trace_id="t")
    assert result == original


# ---------------------------------------------------------------------------
# Corrección léxica (mock del provider)
# ---------------------------------------------------------------------------

def test_lexicon_corrects_aca():
    """'acá' → 'aquí' (regionalismo típico latinoamericano)."""
    original = "Ponlo acá cuando termines."
    corrected = "Ponlo aquí cuando termines."
    with patch("app.cortex.providers.factory.build_ai_provider",
               return_value=_mock_provider(corrected)):
        result = _normalize_lexicon_register(original, trace_id="t")
    assert result == corrected


def test_lexicon_no_change_if_clean():
    """Texto ya en registro peninsular → devuelto intacto."""
    text = "Ponlo aquí cuando termines, venga."
    with patch("app.cortex.providers.factory.build_ai_provider",
               return_value=_mock_provider(text)):
        result = _normalize_lexicon_register(text, trace_id="t")
    assert result == text


# ---------------------------------------------------------------------------
# Integración — build_final_ai_response aplica corrector léxico en es-ES / auto
# ---------------------------------------------------------------------------

def test_builder_applies_lexicon_corrector_for_es_es():
    """es-ES: corrector léxico aplicado cuando Haiku cambia algo."""
    original = "Ponlo acá cuando puedas."
    corrected = "Ponlo aquí cuando puedas."
    with patch("app.cortex.providers.factory.build_ai_provider",
               return_value=_mock_provider(corrected)):
        result = _call_builder(original, language_override="es-ES")
    assert result == corrected


def test_builder_applies_lexicon_corrector_for_auto():
    """auto (español por defecto): corrector léxico aplicado."""
    original = "Ponlo acá y dale para adelante."
    corrected = "Ponlo aquí y tira para adelante."
    with patch("app.cortex.providers.factory.build_ai_provider",
               return_value=_mock_provider(corrected)):
        result = _call_builder(original, language_override="auto")
    assert result == corrected


def test_builder_does_not_apply_lexicon_corrector_for_es_419():
    """es-419: corrector léxico nunca aplicado — registro latinoamericano es correcto."""
    original = "Ponlo acá cuando puedas, dale."
    with patch("app.cortex.providers.factory.build_ai_provider") as mock_build:
        result = _call_builder(original, language_override="es-419")
    mock_build.assert_not_called()
    assert result == original


def test_builder_does_not_apply_lexicon_corrector_for_en_us():
    original = "Put it here when you can."
    with patch("app.cortex.providers.factory.build_ai_provider") as mock_build:
        result = _call_builder(original, language_override="en-US")
    mock_build.assert_not_called()
    assert result == original


# ---------------------------------------------------------------------------
# Logging — lexicon_register_normalized emitido solo cuando hay cambio
# ---------------------------------------------------------------------------

def test_lexicon_normalized_event_logged_when_changed():
    original = "Ponlo acá cuando termines."
    corrected = "Ponlo aquí cuando termines."
    logged_events: list[dict] = []

    def capture_log(**kwargs):
        logged_events.append(kwargs)

    with patch("app.chat.final_response_builder.write_log", side_effect=capture_log), \
         patch("app.cortex.providers.factory.build_ai_provider",
               return_value=_mock_provider(corrected)):
        _call_builder(original, language_override="es-ES")

    events = [e for e in logged_events if e.get("event") == "lexicon_register_normalized"]
    assert len(events) == 1
    assert events[0]["module"] == "persona"
    assert events[0]["level"] == "INFO"


def test_lexicon_normalized_event_not_logged_when_no_change():
    text = "Ponlo aquí cuando termines, venga."
    logged_events: list[dict] = []

    def capture_log(**kwargs):
        logged_events.append(kwargs)

    with patch("app.chat.final_response_builder.write_log", side_effect=capture_log), \
         patch("app.cortex.providers.factory.build_ai_provider",
               return_value=_mock_provider(text)):
        _call_builder(text, language_override="es-ES")

    events = [e for e in logged_events if e.get("event") == "lexicon_register_normalized"]
    assert len(events) == 0


def test_lexicon_normalized_event_not_logged_for_es_419():
    logged_events: list[dict] = []

    def capture_log(**kwargs):
        logged_events.append(kwargs)

    with patch("app.chat.final_response_builder.write_log", side_effect=capture_log):
        _call_builder("Ponlo acá dale.", language_override="es-419")

    events = [e for e in logged_events if e.get("event") == "lexicon_register_normalized"]
    assert len(events) == 0


# ---------------------------------------------------------------------------
# Behavior regression — llamada real a Haiku (excluida del suite diario)
# ---------------------------------------------------------------------------

@pytest.mark.behavior_regression
@pytest.mark.skipif(
    not os.getenv("ANTHROPIC_API_KEY"),
    reason="ANTHROPIC_API_KEY not set — skipping real-Haiku voseo test",
)
def test_real_haiku_corrects_forms_old_list_would_miss() -> None:
    """Haiku real corrige formas de voseo que una lista de verbos habría perdido.

    Llama al modelo real (sin mock). Detecta regressions en el prompt _VOSEO_SYSTEM
    que los tests con mock no pueden detectar: si el modelo empieza a ignorar la
    instrucción, o si un update del modelo cambia su comportamiento voseante.
    """
    text = "¿Comés bien? Si vos querés, podés cambiar de hábitos ahora mismo."
    result = _normalize_voseo_haiku(text, trace_id="br_voseo_list_miss")

    _VOSEO_FORMS = re.compile(r"\b(comés|querés|podés|vos)\b")
    m = _VOSEO_FORMS.search(result)
    assert m is None, (
        f"Haiku no eliminó la forma de voseo '{m.group()}' en: {result!r}"
    )
