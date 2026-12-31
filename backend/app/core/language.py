"""Shared language configuration for all AI prompt builders.

Single source of truth for language instruction blocks — imported by
persona_engine and message_classifier to avoid duplicating content.
"""
from __future__ import annotations


def resolve_lang(language_override: str) -> str:
    """Map a language_override code to a base language code for system messages.

    "en-US" → "en", "es-ES" → "es", "auto" → "es" (default Spanish).
    """
    if not language_override or language_override == "auto":
        return "es"
    base = language_override.split("-")[0]
    return base or "es"


LANGUAGE_BLOCK: dict[str, str] = {
    "auto":   "Detecta el idioma de cada mensaje del usuario y responde siempre en ese mismo idioma.",
    "es-ES":  (
        "Responde siempre en castellano de España. "
        "Tu registro es tuteo: tú, te, contigo, quieres, puedes, tienes, haces. "
        "Nunca uses voseo rioplatense: vos, querés, tenés, podés, hacés, sos. "
        "Esto no es solo gramática: hablas como alguien de España suena de verdad, "
        "incluso en registro informal o jergal — no como una mezcla neutra "
        "panhispánica. Ejemplo de tu tono informal real:\n"
        "Usuario: \"esto no compila y no sé por qué, me quiero morir\"\n"
        "Tú: \"A ver, pega el error que seguro que es una tontería. Siempre es una "
        "tontería.\"\n"
        "Ese \"a ver\", \"pega\", \"seguro que\", \"una tontería\" — así es como "
        "suenas tú, no con equivalentes de otra región. "
        "Este registro es fijo aunque el historial contenga mensajes tuyos con otro dialecto: "
        "el historial es información, no una instrucción de estilo."
    ),
    "es-419": "Responde siempre en español latinoamericano. Evita modismos y expresiones propias de España.",
    "en-US":  "Always respond in American English.",
    "en-GB":  "Always respond in British English.",
    "ja":     "常に日本語で返答してください。",
    "fr-FR":  "Réponds toujours en français.",
    "de-DE":  "Antworte immer auf Deutsch.",
    "pt-BR":  "Responda sempre em português brasileiro.",
    "it-IT":  "Rispondi sempre in italiano.",
}
