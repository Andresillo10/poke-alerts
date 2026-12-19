"""Traductor ligero EN -> ES con protección de códigos alfanuméricos y glosario Pokémon."""

from __future__ import annotations

import logging
import re
import time

from dataclasses import replace

import requests

from src.config import REQUEST_TIMEOUT_SEC
from src.glossary import (
    GLOSSARY_PATTERN,
    apply_post_translation_fixes,
    format_pokemon_name_es,
    lookup_spanish_term,
)
from src.models import AlertItem

LOGGER = logging.getLogger(__name__)
_URL_RE = re.compile(r"https?://\S+")
_TOKEN_OR_DATE_RE = re.compile(r"\bXPK\d+X\b|\d{4}-\d{2}-\d{2}|\bal\b|[0-9:×★*/.,;:|→\-+]+")
_TRANSLATE_CACHE: dict[str, str] = {}
_GOOGLE_RATE_LIMITED = False


def _needs_remote_translation(masked: str) -> bool:
    """Evita llamadas remotas innecesarias cuando solo hay fechas, números o tokens ya traducidos."""
    leftover = _TOKEN_OR_DATE_RE.sub(" ", masked)
    alpha_words = re.findall(r"[A-Za-z]{3,}", leftover)
    return len(alpha_words) >= 2


def _call_mymemory_api(text: str) -> str:
    """Traductor de respaldo gratuito (español latinoamericano) cuando Google Translate limita por IP."""
    resp = requests.get(
        "https://api.mymemory.translated.net/get",
        params={"q": text[:450], "langpair": "en|es-MX"},
        timeout=REQUEST_TIMEOUT_SEC,
    )
    resp.raise_for_status()
    data = resp.json()
    translated = str((data.get("responseData") or {}).get("translatedText") or "").strip()
    if not translated or "MYMEMORY WARNING" in translated.upper() or int(data.get("responseStatus") or 0) != 200:
        raise RuntimeError("MyMemory sin respuesta útil")
    return translated


def _call_translate_api(text: str) -> str:
    """Traduce texto EN->ES-LATAM (`es-419`) con Google Translate y respaldo automático en MyMemory."""
    global _GOOGLE_RATE_LIMITED
    if not _GOOGLE_RATE_LIMITED:
        try:
            resp = requests.get(
                "https://translate.googleapis.com/translate_a/single",
                params={"client": "gtx", "sl": "en", "tl": "es-419", "dt": "t", "q": text},
                timeout=REQUEST_TIMEOUT_SEC,
            )
            if resp.status_code == 429:
                _GOOGLE_RATE_LIMITED = True
                resp.raise_for_status()
            resp.raise_for_status()
            payload = resp.json()
            out = "".join(segment[0] for segment in payload[0] if segment and segment[0])
            if out:
                return out
        except Exception as exc:
            if "429" in str(exc):
                _GOOGLE_RATE_LIMITED = True
            LOGGER.info("Google Translate es-419 no disponible (%s); probando deep-translator.", exc)

        try:
            from deep_translator import GoogleTranslator

            translated = GoogleTranslator(source="en", target="es").translate(text)
            if translated:
                return translated
        except ImportError:
            pass
        except Exception as exc:
            if "429" in str(exc):
                _GOOGLE_RATE_LIMITED = True
            LOGGER.warning("Fallo deep-translator (%s); usando respaldo MyMemory.", exc)

    return _call_mymemory_api(text)


def translate_en_to_es(
    text: str,
    *,
    protected_tokens: list[str] | None = None,
    enable_remote: bool = True,
) -> str:
    """Traduce al español protegiendo códigos exactos, URLs y términos del glosario."""
    clean = " ".join(text.split())
    if not clean:
        return ""

    replacements: dict[str, str] = {}

    def make_token(original_or_es: str) -> str:
        token = f"XPK{len(replacements)}X"
        replacements[token] = original_or_es
        return token

    working = apply_post_translation_fixes(clean)
    for raw_code in protected_tokens or []:
        if raw_code:
            working = working.replace(raw_code, make_token(raw_code))

    working = _URL_RE.sub(lambda m: make_token(m.group(0)), working)
    working = GLOSSARY_PATTERN.sub(
        lambda m: make_token(lookup_spanish_term(m.group(0))),
        working,
    )

    if enable_remote and _needs_remote_translation(working):
        cached = _TRANSLATE_CACHE.get(working)
        if cached is not None:
            working = cached
        else:
            try:
                translated = _call_translate_api(working)
                _TRANSLATE_CACHE[working] = translated
                working = translated
                time.sleep(0.15)
            except Exception as exc:
                LOGGER.warning("No se pudo traducir remotamente (%s); usando glosario local.", exc)

    for token, value in replacements.items():
        working = re.sub(re.escape(token), lambda _, v=value: v, working, flags=re.IGNORECASE)

    working = apply_post_translation_fixes(working)
    return " ".join(working.split())


def localize_alert_item(item: AlertItem, *, enable_remote: bool = True) -> AlertItem:
    """Localiza título, resumen, detalles v2.0 y guía de mazos sin alterar códigos."""
    if item.language == "es":
        if not item.deck_guide_title:
            return item
        return item.with_spanish_copy(
            title=item.title,
            summary=item.summary,
            deck_guide_title=translate_en_to_es(item.deck_guide_title, enable_remote=enable_remote),
        )

    protected = [item.promo_code] if item.promo_code else []
    title_es = translate_en_to_es(item.title, protected_tokens=protected, enable_remote=enable_remote)
    summary_es = translate_en_to_es(item.summary, protected_tokens=protected, enable_remote=enable_remote)
    rewards_es = (
        translate_en_to_es(item.rewards, protected_tokens=protected, enable_remote=enable_remote)
        if item.rewards
        else None
    )
    expires_es = (
        translate_en_to_es(item.expires_at, protected_tokens=protected, enable_remote=enable_remote)
        if item.expires_at
        else None
    )
    bullets_es = tuple(
        translate_en_to_es(b, protected_tokens=protected, enable_remote=enable_remote)
        for b in item.guide_bullets
    )
    deck_title_es = (
        translate_en_to_es(item.deck_guide_title, enable_remote=enable_remote)
        if item.deck_guide_title
        else None
    )
    bonuses_es = tuple(
        translate_en_to_es(b, protected_tokens=protected, enable_remote=enable_remote)
        for b in item.event_bonuses
    )
    paid_bonuses_es = tuple(
        translate_en_to_es(b, protected_tokens=protected, enable_remote=enable_remote)
        for b in item.paid_ticket_bonuses
    )
    attack_es = (
        translate_en_to_es(item.featured_attack, protected_tokens=protected, enable_remote=enable_remote)
        if item.featured_attack
        else None
    )
    mons_es = tuple(
        replace(fp, name=format_pokemon_name_es(fp.name))
        for fp in item.featured_pokemon
    )
    shiny_note_es = (
        apply_post_translation_fixes(item.shiny_note)
        if item.shiny_note
        else None
    )
    loc_item = item.with_spanish_copy(
        title=title_es,
        summary=summary_es,
        rewards=rewards_es,
        expires_at=expires_es,
        guide_bullets=bullets_es,
        deck_guide_title=deck_title_es,
        event_bonuses=bonuses_es,
        paid_ticket_bonuses=paid_bonuses_es,
        featured_attack=attack_es,
    )
    return replace(loc_item, featured_pokemon=mons_es, shiny_note=shiny_note_es)
