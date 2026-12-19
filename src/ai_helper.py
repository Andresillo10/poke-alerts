"""Capa de IA opcional ($0 Free Tier con Google AI Studio) con rotación automática de modelos."""

from __future__ import annotations

import logging
import os
import re
from typing import Any

import requests

LOGGER = logging.getLogger(__name__)

# Cadena ordenada de modelos Gemini vigentes (dic 2026) con fallback automático ante 404/429.
# `gemini-flash-latest` apunta automáticamente al Flash vigente sin quedar atado a versiones obsoletas.
DEFAULT_GEMINI_MODELS: tuple[str, ...] = (
    "gemini-flash-latest",
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
    "gemini-2.5-flash",
)

_ACTIVE_MODEL_CACHE: str | None = None
_FORBIDDEN_PLACEHOLDER_RE = re.compile(r"\b(undefined|null|none|lorem ipsum)\b", re.I)


def get_gemini_model_candidates() -> list[str]:
    """Devuelve lista ordenada sin duplicados de modelos Gemini a probar."""
    env_model = os.environ.get("GEMINI_MODEL", "").strip()
    ordered: list[str] = []
    if _ACTIVE_MODEL_CACHE:
        ordered.append(_ACTIVE_MODEL_CACHE)
    if env_model and env_model not in ordered:
        ordered.append(env_model)
    for m in DEFAULT_GEMINI_MODELS:
        if m not in ordered:
            ordered.append(m)
    return ordered


def reset_gemini_model_cache() -> None:
    """Reinicia el caché en memoria del modelo saludable (útil para pruebas)."""
    global _ACTIVE_MODEL_CACHE
    _ACTIVE_MODEL_CACHE = None


def call_gemini_text(
    prompt: str,
    *,
    response_mime_type: str | None = None,
    temperature: float = 0.2,
    max_output_tokens: int = 512,
    timeout: int = 18,
) -> str | None:
    """Ejecuta generateContent usando la cadena de modelos vigentes; devuelve None si no hay clave o falla."""
    global _ACTIVE_MODEL_CACHE
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None

    gen_cfg: dict[str, Any] = {
        "temperature": temperature,
        "maxOutputTokens": max_output_tokens,
    }
    if response_mime_type:
        gen_cfg["responseMimeType"] = response_mime_type

    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": gen_cfg,
    }

    for model in get_gemini_model_candidates():
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        try:
            resp = requests.post(
                url,
                params={"key": api_key},
                json=payload,
                timeout=timeout,
            )
        except requests.RequestException as exc:
            LOGGER.warning("[Gemini IA] Error de red con %s: %s", model, exc)
            continue

        if resp.status_code in (404, 429, 500, 502, 503, 504):
            LOGGER.info("[Gemini IA] Modelo %s devolvió HTTP %d; probando siguiente modelo.", model, resp.status_code)
            continue
        if not resp.ok:
            LOGGER.warning("[Gemini IA] Error HTTP %d con %s: %s", resp.status_code, model, resp.text[:180])
            return None

        try:
            data = resp.json()
            text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
        except Exception as exc:
            LOGGER.warning("[Gemini IA] Respuesta inesperada de %s: %s", model, exc)
            continue

        if text:
            _ACTIVE_MODEL_CACHE = model
            return text

    return None


def polish_short_tip_es(
    *,
    game_label: str,
    title: str,
    base_tip: str,
    highlights: list[str] | tuple[str, ...] = (),
    max_chars: int = 155,
) -> str:
    """Pule opcionalmente con IA un consejo breve y claro en español (fallback determinista inmediato)."""
    clean_base = " ".join((base_tip or "").split()).strip()
    if not clean_base:
        return ""
    if not os.environ.get("GEMINI_API_KEY", "").strip():
        return clean_base if len(clean_base) <= max_chars else clean_base[: max_chars - 1].rsplit(" ", 1)[0] + "…"

    bullets_ctx = "; ".join(h for h in highlights[:4] if h)
    prompt = (
        "Reescribe en ESPAÑOL LATINOAMERICANO natural (Colombia/LATAM, nunca modismos de España como 'móvil' u 'ordenador') "
        "y MUY CORTO (1 sola frase, máximo 145 caracteres, sin emojis ni comillas) "
        "qué debe hacer el jugador para aprovechar este evento. NO inventes fechas, premios ni códigos. "
        "Conserva cualquier advertencia crítica (como 'NO 2025', 'Bisharp', 'sin Frustración' o 'sin combates').\n"
        f"Juego: {game_label}\n"
        f"Evento: {title}\n"
        f"Guía base: {clean_base}\n"
        f"Detalles: {bullets_ctx}\n"
        "Respuesta:"
    )
    polished = call_gemini_text(prompt, temperature=0.1, max_output_tokens=90, timeout=12)
    if not polished:
        return clean_base if len(clean_base) <= max_chars else clean_base[: max_chars - 1].rsplit(" ", 1)[0] + "…"

    polished = " ".join(polished.strip().strip('"«»\'').split())
    if (
        not polished
        or len(polished) < 25
        or len(polished) > max_chars + 15
        or _FORBIDDEN_PLACEHOLDER_RE.search(polished)
    ):
        return clean_base if len(clean_base) <= max_chars else clean_base[: max_chars - 1].rsplit(" ", 1)[0] + "…"

    # Guarda palabras de seguridad críticas si venían en la guía base
    low_base = clean_base.lower()
    low_pol = polished.lower()
    for critical in ("no 2025", "bisharp", "sin combates", "no toca combatir"):
        if critical in low_base and critical not in low_pol:
            return clean_base if len(clean_base) <= max_chars else clean_base[: max_chars - 1].rsplit(" ", 1)[0] + "…"

    return polished[:max_chars]
