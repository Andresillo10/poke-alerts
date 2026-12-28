"""Cliente amigable para enviar tarjetas PNG, láminas QR de barajas y botones a Telegram."""

from __future__ import annotations

import html
import json
import logging
import time
import urllib.parse
from pathlib import Path

import requests

from src.ai_helper import polish_short_tip_es
from src.config import (
    DASHBOARD_FILTERS_URL,
    DASHBOARD_PUBLIC_URL,
    REQUEST_TIMEOUT_SEC,
    TELEGRAM_CAPTION_LIMIT,
    TELEGRAM_GAME_NAMES,
    TELEGRAM_KIND_HEADERS,
    TELEGRAM_MAX_MILESTONES,
    TELEGRAM_SHORT_CAPTION_TARGET,
)
from src.code_digest import (
    ActiveCodeEntry,
    build_weekly_codes_caption,
    build_weekly_codes_keyboard,
)
from src.deck_qr import (
    ENERGY_ID_LABELS_ES,
    BuiltDeck,
    build_qr_download_url,
    describe_deck_strategy,
)
from src.event_guide import (
    build_event_action_guide,
    classify_event_activities,
    extract_event_milestones,
)
from src.glossary import format_usd_to_cop_colombia
from src.models import AlertItem, build_topic_key, canonical_topic_signature, format_item_dates_es
from src.pogo_intel import PogoTacticalCard

LOGGER = logging.getLogger(__name__)


_ENERGY_EMOJI_ES: dict[str, str] = {
    "Planta": "🌿 Planta",
    "Fuego": "🔥 Fuego",
    "Agua": "💧 Agua",
    "Rayo": "⚡ Rayo",
    "Eléctrico": "⚡ Rayo",
    "Psíquico": "🔮 Psíquico",
    "Lucha": "🥊 Lucha",
    "Oscuro": "🌙 Oscuro",
    "Siniestro": "🌙 Oscuro",
    "Metálico": "⚙️ Metálico",
    "Acero": "⚙️ Metálico",
    "Dragón": "🐉 Dragón",
    "Incoloro": "⭐ Incoloro",
}


def _game_icon(game: str) -> str:
    """Devuelve el emoji distintivo del juego."""
    return "⚡" if game == "pogo" else "🃏"


def _title_emoji(item: AlertItem) -> str:
    """Elige un emoji contextual para el título de la alerta."""
    if item.kind == "code":
        return "🎁"
    if item.kind == "news":
        return "📣"
    low = item.title.lower()
    if any(k in low for k in ("incursión", "incursiones", "raid", "megaincurs")):
        return "⚔️"
    if any(k in low for k in ("destacado", "spotlight")):
        return "🔦"
    if any(k in low for k in ("dinamax", "dynamax", "gigamax", "gigantamax", "lunes max", "combates max")):
        return "🌀"
    if any(k in low for k in ("emblema", "emblem", "liga", "clasificatorio", "ranked")):
        return "🏆"
    if any(k in low for k in ("comunidad", "community", "aniversario", "fiestas", "año nuevo")):
        return "🎉"
    return "✨"


def _milestone_prefix(text: str) -> str:
    """Asigna un emoji limpio a un hito si no trae uno al inicio."""
    if text[:1] in ("🔥", "✨", "🌿", "🃏", "⚔️", "📅", "📦", "🏅", "🎯", "🎁", "🎉"):
        return ""
    low = text.lower()
    if any(k in low for k in ("victoria", "emblema", "gana ")):
        return "🏅 "
    if any(k in low for k in ("inicia sesión", "día ")):
        return "📅 "
    if any(k in low for k in ("sobre", "pack", "carta")):
        return "📦 "
    if any(k in low for k in ("elección mágica", "promo")):
        return "✨ "
    if any(k in low for k in ("combate", "batalla", "versus")):
        return "⚔️ "
    return "🎯 "


def _format_bullet(bullet: str) -> str:
    """Agrega ícono visual según el tipo de detalle del evento."""
    lower = bullet.lower()
    if lower.startswith(("pokémon salvajes", "estado salvaje", "wild spawns", "pokémon destacados", "featured pokémon")):
        return f"🌿 {html.escape(bullet)}"
    if lower.startswith(("misiones", "missions")):
        return f"🎯 {html.escape(bullet)}"
    if lower.startswith(("bonus", "bonificaciones")):
        return f"🔥 {html.escape(bullet)}"
    if lower.startswith(("cartas", "featured cards")):
        return f"🃏 {html.escape(bullet)}"
    if lower.startswith(("variocolor", "shinies")):
        return f"✨ {html.escape(bullet)}"
    return f"🔹 {html.escape(bullet)}"


def _shorten_line(text: str, max_len: int = 92) -> str:
    """Acorta una viñeta larga sin cortar palabras a la mitad."""
    clean = " ".join(text.split())
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1].rsplit(" ", 1)[0].rstrip(",;:") + "…"


def build_telegram_caption(item: AlertItem) -> str:
    """Construye un mensaje HTML corto, cálido, visual y accionable para Telegram."""
    game_ico = _game_icon(item.game)
    game_name = html.escape(TELEGRAM_GAME_NAMES[item.game])
    raw_header = (
        "🚀 ¡YA DISPONIBLE HOY!"
        if item.is_launch_reminder
        else TELEGRAM_KIND_HEADERS.get((item.game, item.kind), "✨ ¡Nueva alerta Pokémon!")
    )
    kind_header = html.escape(raw_header)
    title_ico = _title_emoji(item)
    title = html.escape(item.title)
    summary = html.escape(item.summary)

    milestones = extract_event_milestones(item)
    requires_battles, activities = classify_event_activities(item, milestones=milestones)

    lines = [
        f"{game_ico} <b>{game_name}</b> • {kind_header}",
        f"{title_ico} <b>{title}</b>",
    ]
    if activities and item.kind != "code":
        lines.append(" • ".join(html.escape(a) for a in activities[:2]))

    pretty_dates = item.schedule_label or format_item_dates_es(item.starts_on, item.expires_at)
    if pretty_dates:
        date_ico = "⏳" if item.kind == "code" else ("⏰" if item.schedule_label and "•" in item.schedule_label else "🗓️")
        date_label = "Válido hasta" if item.kind == "code" else ("Horario" if item.schedule_label and "•" in item.schedule_label else "Fechas")
        lines.append(f"{date_ico} <b>{date_label}:</b> {html.escape(pretty_dates)}")

    if item.game == "pogo" and item.kind != "code":
        if item.featured_pokemon:
            mon_names = [fp.name for fp in item.featured_pokemon[:4] if fp.name]
            extra_m = len(item.featured_pokemon) - len(mon_names)
            if mon_names:
                tail_m = f" (+{extra_m})" if extra_m > 0 else ""
                lines.append(f"🐾 <b>Pokémon:</b> {html.escape(', '.join(mon_names) + tail_m)}")
        if item.shiny_status == "active":
            sh_detail = (item.shiny_note or "Disponible en este evento").removeprefix("Shiny ACTIVO").lstrip(": ").strip()
            lines.append(f"✨ <b>Shiny ACTIVO:</b> {html.escape(_shorten_line(sh_detail or 'Disponible en este evento', 90))}")
        elif item.shiny_status == "unavailable":
            lines.append("🚫 <b>Shiny:</b> NO disponible en este evento (confirmado)")
        boost = detect_verified_odds_boost_es(
            game=item.game,
            title=item.title,
            summary=item.summary,
            shiny_status=item.shiny_status,
            shiny_note=item.shiny_note or "",
            bonuses=list(item.event_bonuses),
        )
        if boost:
            lines.append(f"🎯 <b>Probabilidad oficial ({html.escape(boost[0])}):</b> {html.escape(boost[1])}")
        if item.featured_attack:
            lines.append(f"💥 <b>Ataque exclusivo:</b> {html.escape(_shorten_line(item.featured_attack, 80))}")
        if item.recommended_megas:
            lines.append(f"🧬 <b>Megas (+XL):</b> {html.escape(', '.join(item.recommended_megas[:3]))}")
        if item.event_bonuses:
            free_txt = " • ".join(_shorten_line(b, 56) for b in item.event_bonuses[:3])
            lines.append(f"🆓 <b>Gratis para todos:</b> {html.escape(free_txt)}")
        if item.paid_ticket_bonuses:
            cop_str = format_usd_to_cop_colombia(item.paid_ticket_price, include_usd_ref=True) if item.paid_ticket_price else "opcional en tienda"
            paid_txt = " • ".join(_shorten_line(b, 48) for b in item.paid_ticket_bonuses[:4])
            lines.append(
                f"🎟️ <b>Solo con boleto de pago ({html.escape(cop_str)}):</b> {html.escape(paid_txt)} "
                f"<i>(en store.pokemongo.com suele dar bono extra gratis al mismo precio)</i>"
            )
    elif item.game == "tcgp" and item.kind == "event":
        if requires_battles:
            lines.append("⚔️ <b>Modo:</b> Requiere combates (revisa los mazos con QR abajo)")
        else:
            lines.append("✅ <b>Modo:</b> Sin combates (solo misiones / login / sobres)")
        if item.featured_pokemon:
            asset_names = list(dict.fromkeys(fp.name for fp in item.featured_pokemon[:4] if fp.name))
            if asset_names:
                lines.append(f"🃏 <b>Destacados:</b> {html.escape(', '.join(asset_names))}")
        tcgp_boost = detect_verified_odds_boost_es(
            game="tcgp",
            title=item.title,
            summary=item.summary,
            shiny_status="unknown",
            shiny_note="",
            bonuses=[],
        )
        if tcgp_boost:
            lines.append(f"🎯 <b>Ventaja oficial ({html.escape(tcgp_boost[0])}):</b> {html.escape(tcgp_boost[1])}")

    if item.promo_code:
        if item.rewards:
            lines.append(f"🎉 <b>Premio:</b> {html.escape(_shorten_line(item.rewards, 110))}")
        claim_where = build_claim_location_es(item.game, "code", item.title)
        lines.append(f"📍 <b>Dónde reclamar:</b> {html.escape(claim_where)}")
        lines.append("")
        lines.append(
            f"<blockquote>🔑 <b>Código (toca para copiar):</b>\n<code>{html.escape(item.promo_code)}</code></blockquote>"
        )
    else:
        raw_action = build_event_action_guide(
            item,
            milestones=milestones,
            requires_battles=requires_battles,
            compact=True,
        )
        action_txt = polish_short_tip_es(
            game_label=TELEGRAM_GAME_NAMES[item.game],
            title=item.title,
            base_tip=raw_action,
            highlights=milestones[:3],
            max_chars=165,
        )
        if action_txt:
            for dup_pref in ("Qué tienes que hacer:", "De qué trata:"):
                if action_txt.lower().startswith(dup_pref.lower()):
                    action_txt = action_txt[len(dup_pref):].strip()
            lines.append(f"<blockquote>🧭 <b>Qué tienes que hacer:</b> {html.escape(action_txt)}</blockquote>")

    if milestones and item.kind != "code":
        lines.append("🎁 <b>Premios y claves:</b>")
        for ms in milestones[:TELEGRAM_MAX_MILESTONES]:
            short_ms = _shorten_line(ms, 84)
            prefix = _milestone_prefix(short_ms)
            lines.append(f"{prefix}{html.escape(short_ms)}")
        if len(milestones) > TELEGRAM_MAX_MILESTONES:
            lines.append(f"👀 <i>+{len(milestones) - TELEGRAM_MAX_MILESTONES} detalles más en el Panel Web.</i>")
    elif item.guide_bullets and item.kind != "code" and not (item.game == "pogo" and item.event_bonuses):
        for bullet in item.guide_bullets[:2]:
            lines.append(_format_bullet(_shorten_line(bullet, 90)))
    elif not (item.kind == "code" and item.rewards) and item.kind == "code":
        short_sum = _shorten_line(summary, 110)
        if short_sum:
            lines.append(f"💬 {short_sum}")

    if item.game == "tcgp" and requires_battles:
        lines.append("⚔️ <i>Abajo van 3 mazos con QR listos para importar.</i>")
    elif item.deck_guide_title and item.game != "tcgp":
        lines.append(f"📘 <b>Guía:</b> {html.escape(_shorten_line(item.deck_guide_title, 70))}")

    caption = "\n".join(lines)
    base_target = 995 if (item.paid_ticket_bonuses or item.featured_pokemon) else TELEGRAM_SHORT_CAPTION_TARGET
    target_cap = min(TELEGRAM_CAPTION_LIMIT, base_target)
    while len(caption) > target_cap and len(lines) > 6:
        # Nunca borrar 'Qué tienes que hacer' ni el boleto de pago si hay líneas secundarias arriba/abajo
        drop_idx = next(
            (
                i for i in range(len(lines) - 1, 3, -1)
                if "Qué tienes que hacer:" not in lines[i]
                and "Solo con boleto de pago" not in lines[i]
                and "Gratis para todos:" not in lines[i]
            ),
            len(lines) - 1,
        )
        lines.pop(drop_idx)
        caption = "\n".join(lines)

    if len(caption) > TELEGRAM_CAPTION_LIMIT:
        return caption[:TELEGRAM_CAPTION_LIMIT]
    return caption


def build_single_deck_caption(
    deck: BuiltDeck,
    *,
    context_title: str,
    header_tag: str = "🃏 <b>Baraja recomendada</b>",
    extra_note: str | None = None,
) -> str:
    """Construye la explicación individual en HTML para una sola baraja con QR."""
    energy_parts = [
        _ENERGY_EMOJI_ES.get(ENERGY_ID_LABELS_ES.get(e, "?"), ENERGY_ID_LABELS_ES.get(e, "?"))
        for e in deck.energy_types
    ]
    energy = " / ".join(energy_parts)
    strategy = describe_deck_strategy(deck)
    lines = [
        f"{header_tag} • <b>{html.escape(deck.title)}</b>",
        f"{html.escape(energy)} • 🎯 {html.escape(deck.mission_tag)}",
        f"<blockquote>💡 <b>Explicación:</b> {html.escape(strategy)}</blockquote>",
    ]
    if extra_note:
        lines.append(f"📊 <i>{html.escape(extra_note)}</i>")
    lines.append("📲 <i>Toca «Descargar QR» para importarla directo en Barajas.</i>")
    return "\n".join(lines)[:TELEGRAM_CAPTION_LIMIT]


def build_single_deck_keyboard(
    deck: BuiltDeck,
    *,
    info_label: str,
    info_url: str,
) -> dict[str, list[list[dict[str, str]]]]:
    """Crea exactamente 2 botones por baraja: descarga del QR y enlace de contexto."""
    buttons = [{"text": "📥 Descargar QR", "url": build_qr_download_url(deck.qr_payload)}]
    if info_url:
        buttons.append({"text": info_label, "url": info_url})
    return {"inline_keyboard": [buttons]}


def build_event_deep_link(canon_id: str) -> str:
    """Construye enlace directo al modal de un evento específico en el Panel Web."""
    if not DASHBOARD_PUBLIC_URL:
        return ""
    if not canon_id:
        return DASHBOARD_PUBLIC_URL
    return f"{DASHBOARD_PUBLIC_URL}?ev={urllib.parse.quote(canon_id, safe='')}"


def build_inline_keyboard(item: AlertItem) -> dict[str, list[list[dict[str, str]]]]:
    """Crea botones URL directos para canje, panel web CK10 (deep-link al evento) y detalle oficial."""
    row1: list[dict[str, str]] = []
    if item.redeem_url:
        row1.append({"text": "🎁 Canjear código", "url": item.redeem_url})
    elif item.game == "pogo" and item.paid_ticket_bonuses:
        row1.append({"text": "🛒 Tienda Web oficial (bono extra)", "url": "https://store.pokemongo.com/"})
    if item.url:
        row1.append({"text": "🔎 Ver detalle", "url": item.url})
    if item.deck_guide_url:
        row1.append({"text": "🃏 Mazos recomendados", "url": item.deck_guide_url})
    rows: list[list[dict[str, str]]] = [row1] if row1 else []
    if DASHBOARD_PUBLIC_URL:
        if item.game == "pogo" and "comunidad" in item.title.lower() and "diciembre" in item.title.lower():
            dash_url = f"{DASHBOARD_PUBLIC_URL}#cd2026"
        else:
            tkey = build_topic_key(item)
            cid = canonical_topic_signature(tkey) or tkey
            dash_url = build_event_deep_link(cid)
        rows.append([{"text": "🌐 Abrir ficha interactiva (Panel Web)", "url": dash_url}])
    return {"inline_keyboard": rows}


def detect_verified_odds_boost_es(
    *,
    game: str,
    title: str,
    summary: str = "",
    shiny_status: str = "unknown",
    shiny_note: str = "",
    bonuses: list[str] | None = None,
) -> tuple[str, str] | None:
    """Devuelve (tasa_oficial, paso_a_paso) solo para probabilidades/ventajas 100% comprobadas (0 mitos)."""
    blob = " ".join([title or "", summary or "", shiny_note or "", " ".join(bonuses or [])]).lower()
    if game == "pogo":
        if shiny_status == "unavailable":
            return None
        if any(k in blob for k in ("raid day", "día de incursiones", "dia de incursiones")):
            return ("Shiny ~1/10", "Usa los pases diarios gratis en Gimnasios y activa Mega del mismo tipo (+XL).")
        if any(k in blob for k in ("research day", "día de investigación", "dia de investigacion")):
            return ("Shiny ~1/10", "Gira Poképaradas distintas y completa las tareas de campo del evento.")
        if any(k in blob for k in ("hatch day", "día de eclosiones", "dia de eclosiones")):
            return ("Shiny ~1/10", "Vacía huevos antes de iniciar y gira Poképaradas para huevos de 2 km del evento.")
        if any(k in blob for k in ("community day", "día de la comunidad", "dia de la comunidad")):
            return ("Shiny ~1/25", "Activa Incienso (3h), usa Captura Rápida y atrapa todo en la ventana del evento.")
        if shiny_status == "active" and any(k in blob for k in ("raid hour", "hora de incursiones", "5-star", "5 estrellas", "legendari")):
            return ("Shiny ~1/20", "Aprovecha pases gratis/verdes en Gimnasios o Hora de Incursiones (miércoles 6–7 p. m.).")
        if shiny_status == "active" and any(k in blob for k in ("increased chance", "mayor probabilidad", "shiny boost", "permaboost")):
            return ("Shiny Boost oficial", "Enfócate en las especies destacadas del evento (salvaje/misiones/huevos).")
        return None

    if game == "tcgp":
        if any(k in blob for k in ("sneak peek", "vistazo")):
            return ("Vistazo Elección Mágica", "Entra a Inicio ➔ Elección Mágica para ver 1 carta gratis antes de elegir.")
        if any(k in blob for k in ("outbreak", "aparición masiva", "aparicion masiva", "chansey")):
            return ("Elección Chansey / Gratis", "Revisa Inicio ➔ Elección Mágica cada hora para sacar cartas promo/EX.")
        if any(k in blob for k in ("drop event", "evento botín", "evento botin")):
            return ("Sobre Promo 100% Experto", "Juega Combates ➔ Solo ➔ Evento en dificultad Experto (sobre garantizado).")
    return None


def build_claim_location_es(game: str, kind: str, title: str = "") -> str:
    """Devuelve la ruta exacta paso a paso de dónde ingresar a reclamar según el juego y tipo."""
    low = (title or "").lower()
    if kind == "code":
        if game == "pogo":
            return "Web oficial store.pokemongolive.com/offer-redemption (o botón «Canjear» abajo con tu cuenta GO)"
        return "gift.pokemontcgpocket.com/es/ con tu ID de apoyo (Menú ☰ ➔ ID de apoyo) y recoge en Inicio ➔ Regalos 🎁"
    if game == "pogo":
        if any(k in low for k in ("investigac", "misi", "research", "temporal")):
            return "Pokémon GO ➔ Binoculares (abajo derecha) ➔ pestaña Eventos / Hoy"
        if any(k in low for k in ("incursi", "raid", "max", "dinamax", "gigamax")):
            return "Pokémon GO ➔ Mapa (Gimnasios / Nodos de Energía) y Binoculares ➔ Eventos"
        return "Pokémon GO ➔ Binoculares (abajo derecha) ➔ pestaña Hoy / Eventos"
    if any(k in low for k in ("elección mágica", "wonder pick", "outbreak", "chansey")):
        return "TCG Pocket ➔ Inicio ➔ Elección Mágica y Misiones"
    if any(k in low for k in ("drop", "combate", "solo", "botín", "emblema", "ranked")):
        return "TCG Pocket ➔ Combates ➔ Solo / Eventos y luego Inicio ➔ Misiones"
    return "TCG Pocket ➔ Inicio ➔ Misiones / Regalos 🎁"


def build_last_chance_message(
    events: list[dict],
) -> tuple[str, dict[str, list[list[dict[str, str]]]]]:
    """Construye un único mensaje compacto de '⚠️ ¡Último día!' indicando juego exacto y dónde reclamar."""
    lines = [
        "⏳ <b>¡ÚLTIMO DÍA HOY!</b> — No dejes vencer estas recompensas:",
        "",
    ]
    row_btns: list[dict[str, str]] = []
    for ev in events[:5]:
        game = str(ev.get("game") or "pogo")
        g_ico = "⚡" if game == "pogo" else "🃏"
        g_name = "Pokémon GO" if game == "pogo" else "Pokémon TCG Pocket"
        title = html.escape(str(ev.get("title") or "Evento"))
        kind = str(ev.get("kind") or "event")
        where = html.escape(build_claim_location_es(game, kind, str(ev.get("title") or "")))
        if kind == "code" and ev.get("promo_code"):
            code = html.escape(str(ev["promo_code"]))
            rew = html.escape(_shorten_line(str(ev.get("rewards") or "Recompensa gratis"), 65))
            lines.append(
                f"🎁 {g_ico} <b>{g_name}</b> — Código: <code>{code}</code>\n"
                f"   🎉 {rew}\n"
                f"   📍 <i>Dónde reclamar: {where}</i>"
            )
            if ev.get("redeem_url") and len(row_btns) < 2:
                row_btns.append({"text": f"🎁 Canjear {ev['promo_code'][:12]}", "url": str(ev["redeem_url"])})
        else:
            extra = ""
            boost = detect_verified_odds_boost_es(
                game=game,
                title=str(ev.get("title") or ""),
                summary=str(ev.get("summary") or ""),
                shiny_status=str(ev.get("shiny_status") or "unknown"),
                shiny_note=str(ev.get("shiny_note") or ""),
                bonuses=[str(b) for b in (ev.get("event_bonuses") or [])],
            )
            if boost:
                extra = f" • 🎯 {html.escape(boost[0])}"
            elif ev.get("shiny_status") == "active":
                extra = " • ✨ Shiny activo"
            elif game == "tcgp":
                extra = " • ⚔️ Con mazos QR" if ev.get("recommended_decks") else " • ✅ Sin combates"
            lines.append(
                f"🔥 {g_ico} <b>{g_name}</b> — <b>{title}</b>{extra}\n"
                f"   📍 <i>Dónde entrar: {where}</i>"
            )
    lines.append("")
    lines.append("💡 <i>Toca el botón abajo para abrir el canje directo o el Panel Web antes de medianoche.</i>")
    rows: list[list[dict[str, str]]] = [row_btns] if row_btns else []
    if DASHBOARD_PUBLIC_URL:
        rows.append([{"text": "📡 Ver Radar de Hoy en Panel Web", "url": DASHBOARD_PUBLIC_URL}])
    return "\n".join(lines)[:TELEGRAM_CAPTION_LIMIT], {"inline_keyboard": rows}


def build_pre_event_reminder_message(
    ev: dict,
    *,
    mins_left: int,
) -> tuple[str, dict[str, list[list[dict[str, str]]]]]:
    """Construye recordatorio ultra-corto ~1 hora antes de un evento puntual de Pokémon GO."""
    title = html.escape(str(ev.get("title") or "Evento Pokémon GO"))
    sched = html.escape(str(ev.get("schedule_label") or "Hoy"))
    lines = [
        f"⏰ <b>¡EMPIEZA EN ~{mins_left} MIN!</b> • ⚡ Pokémon GO",
        f"🔥 <b>{title}</b>",
        f"🗓️ <b>Horario:</b> {sched}",
    ]
    if ev.get("shiny_status") == "active":
        lines.append(f"✨ <b>{html.escape(str(ev.get('shiny_note') or 'Shiny ACTIVO'))}</b>")
    elif ev.get("shiny_status") == "unavailable":
        lines.append("🚫 <b>Shiny:</b> NO disponible en este evento")
    pre_boost = detect_verified_odds_boost_es(
        game=str(ev.get("game") or "pogo"),
        title=str(ev.get("title") or ""),
        summary=str(ev.get("summary") or ""),
        shiny_status=str(ev.get("shiny_status") or "unknown"),
        shiny_note=str(ev.get("shiny_note") or ""),
        bonuses=[str(b) for b in (ev.get("event_bonuses") or [])],
    )
    if pre_boost:
        lines.append(f"🎯 <b>Probabilidad oficial ({html.escape(pre_boost[0])}):</b> {html.escape(pre_boost[1])}")
    bonuses = ev.get("event_bonuses") or []
    if bonuses:
        lines.append("🎁 <b>Bonos:</b> " + html.escape(" • ".join(str(b) for b in bonuses[:3])))
    megas = ev.get("recommended_megas") or []
    if megas:
        lines.append(f"🧬 <b>Activa Mega (+XL):</b> {html.escape(', '.join(str(m) for m in megas[:3]))}")
    if ev.get("featured_attack"):
        lines.append(f"💥 <b>Ataque exclusivo:</b> {html.escape(str(ev['featured_attack']))}")
    if ev.get("search_filter"):
        lines.append(f"🔍 <b>Filtro rápido:</b> <code>{html.escape(str(ev['search_filter']))}</code>")

    cid = str(ev.get("id") or "")
    rows: list[list[dict[str, str]]] = []
    if DASHBOARD_PUBLIC_URL:
        rows.append([{"text": "🌐 Abrir ficha y PC 100% IV", "url": build_event_deep_link(cid)}])
    if DASHBOARD_FILTERS_URL:
        rows.append([{"text": "🛠️ Filtros GO Copiables", "url": DASHBOARD_FILTERS_URL}])
    return "\n".join(lines)[:TELEGRAM_CAPTION_LIMIT], {"inline_keyboard": rows}


def _post_telegram_api(
    *,
    bot_token: str,
    method: str,
    data: dict[str, str],
    image_path: Path | None = None,
) -> None:
    """Ejecuta una llamada Telegram Bot API con reintentos ante red, 429 y 5xx."""
    api_url = f"https://api.telegram.org/bot{bot_token}/{method}"
    req_timeout = max(REQUEST_TIMEOUT_SEC, 25) if image_path is not None else REQUEST_TIMEOUT_SEC
    max_attempts = 3
    for attempt in range(max_attempts):
        try:
            if image_path is not None:
                with image_path.open("rb") as photo_file:
                    resp = requests.post(
                        api_url,
                        data=data,
                        files={"photo": (image_path.name, photo_file, "image/png")},
                        timeout=req_timeout,
                    )
            else:
                resp = requests.post(api_url, data=data, timeout=req_timeout)
        except requests.RequestException as exc:
            if attempt < max_attempts - 1:
                wait_s = 1.5 * (attempt + 1)
                LOGGER.warning(
                    "Error de red temporal en Telegram (%s, intento %d/%d); reintentando en %.1fs.",
                    exc,
                    attempt + 1,
                    max_attempts,
                    wait_s,
                )
                time.sleep(wait_s)
                continue
            raise RuntimeError(f"Telegram network error tras {max_attempts} intentos: {exc}") from exc

        if resp.status_code == 429 and attempt < max_attempts - 1:
            try:
                retry_after = int(resp.json().get("parameters", {}).get("retry_after", 3))
            except Exception:
                retry_after = 3
            LOGGER.warning("Rate limit Telegram (429); esperando %ss.", retry_after)
            time.sleep(retry_after + 0.5)
            continue

        if resp.status_code >= 500 and attempt < max_attempts - 1:
            wait_s = 1.5 * (attempt + 1)
            LOGGER.warning(
                "Telegram HTTP %d (intento %d/%d); reintentando en %.1fs.",
                resp.status_code,
                attempt + 1,
                max_attempts,
                wait_s,
            )
            time.sleep(wait_s)
            continue

        if not resp.ok:
            raise RuntimeError(f"Telegram HTTP {resp.status_code}: {resp.text[:300]}")
        return


def _post_photo_to_telegram(
    *,
    bot_token: str,
    chat_id: str,
    caption: str,
    image_path: Path,
    keyboard_json: str | None = None,
) -> None:
    """Envía una imagen PNG con reintento automático ante límites 429 de Telegram."""
    data: dict[str, str] = {
        "chat_id": chat_id,
        "caption": caption,
        "parse_mode": "HTML",
    }
    if keyboard_json:
        data["reply_markup"] = keyboard_json
    _post_telegram_api(
        bot_token=bot_token,
        method="sendPhoto",
        data=data,
        image_path=image_path,
    )


def send_telegram_text(
    *,
    bot_token: str,
    chat_id: str,
    text: str,
    reply_markup: dict[str, list[list[dict[str, str]]]] | None = None,
) -> None:
    """Envía un mensaje HTML corto a Telegram con botones opcionales."""
    data: dict[str, str] = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
    if reply_markup:
        data["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
    _post_telegram_api(
        bot_token=bot_token,
        method="sendMessage",
        data=data,
    )


def build_dec_cd_2026_reminder_message(evo_filter: str) -> tuple[str, dict[str, list[list[dict[str, str]]]]]:
    """Construye el recordatorio corto del Community Day Diciembre 2026 con filtro y condiciones."""
    text = (
        "✨ <b>Recordatorio • Community Day Dic 2026 (12–13 dic.)</b>\n"
        "⏳ <b>Evolución Legacy:</b> sáb 9:00 a. m. a dom 9:00 p. m. (spawns 2–5 p. m.)\n"
        "🚫 <b>SOLO 2026 (NO 2025):</b> no evoluciones Pokémon de 2025.\n"
        "⚠️ <b>Condiciones:</b>\n"
        "• <b>Bisharp ➔ Kingambit:</b> ponlo de compañero y vence <b>1 incursión Siniestro/Acero</b>.\n"
        "• <b>Zorua:</b> solo normal (NO Hisui) • <b>Oscuros:</b> solo si ya olvidaron Frustración.\n"
        "📋 <b>Filtro evolución 2026 (toca para copiar):</b>\n"
        f"<code>{html.escape(evo_filter)}</code>\n"
        "💡 <i>Tip: farmea sáb/dom y evoluciona el dom 5–8:30 p. m. con GPS firme.</i>"
    )
    keyboard = {
        "inline_keyboard": [
            [{"text": "✨ Ver 14 evoluciones y Manual de Filtros", "url": f"{DASHBOARD_PUBLIC_URL}#cd2026"}],
            [{"text": "🛠️ Abrir Herramienta de Filtros Copiables", "url": DASHBOARD_FILTERS_URL}],
        ]
    }
    return text, keyboard


def send_telegram_photo(
    *,
    bot_token: str,
    chat_id: str,
    item: AlertItem,
    image_path: Path,
) -> None:
    """Envía la tarjeta PNG principal del evento o código promocional."""
    _post_photo_to_telegram(
        bot_token=bot_token,
        chat_id=chat_id,
        caption=build_telegram_caption(item),
        image_path=image_path,
        keyboard_json=json.dumps(build_inline_keyboard(item), ensure_ascii=False),
    )


def send_telegram_single_deck(
    *,
    bot_token: str,
    chat_id: str,
    deck: BuiltDeck,
    card_path: Path,
    context_title: str,
    header_tag: str,
    info_label: str,
    info_url: str,
    extra_note: str | None = None,
) -> None:
    """Envía una tarjeta PNG individual con explicación y 2 botones (QR + contexto)."""
    caption = build_single_deck_caption(
        deck,
        context_title=context_title,
        header_tag=header_tag,
        extra_note=extra_note,
    )
    keyboard = build_single_deck_keyboard(deck, info_label=info_label, info_url=info_url)
    _post_photo_to_telegram(
        bot_token=bot_token,
        chat_id=chat_id,
        caption=caption,
        image_path=card_path,
        keyboard_json=json.dumps(keyboard, ensure_ascii=False),
    )


def build_pogo_tactical_caption(
    card: PogoTacticalCard,
    *,
    header_tag: str = "⚡ <b>Guía táctica Pokémon GO</b>",
) -> str:
    """Construye el pie de foto de una tarjeta GO con filtro de búsqueda copiable."""
    lines = [
        f"{header_tag} • <b>{html.escape(card.title)}</b>",
        f"<blockquote>🎯 {html.escape(card.subtitle)}\n💡 {html.escape(card.explanation)}</blockquote>",
        f"🔍 <b>Filtro GO (toca para copiar):</b>\n<code>{html.escape(card.search_string)}</code>",
    ]
    return "\n".join(lines)[:TELEGRAM_CAPTION_LIMIT]


def build_pogo_tactical_keyboard(
    card: PogoTacticalCard,
    *,
    fallback_url: str = "",
) -> dict[str, list[list[dict[str, str]]]]:
    """Construye botón contextual URL para tarjetas tácticas de Pokémon GO + herramienta de filtros."""
    target = card.info_url or fallback_url
    rows: list[list[dict[str, str]]] = []
    if target:
        rows.append([{"text": card.info_label, "url": target}])
    if DASHBOARD_FILTERS_URL:
        rows.append([{"text": "🛠️ Más filtros copiables GO", "url": DASHBOARD_FILTERS_URL}])
    return {"inline_keyboard": rows}


def send_telegram_pogo_card(
    *,
    bot_token: str,
    chat_id: str,
    card: PogoTacticalCard,
    card_path: Path,
    header_tag: str = "⚡ <b>Guía táctica Pokémon GO</b>",
    fallback_url: str = "",
) -> None:
    """Envía una tarjeta táctica PNG (1080×720) de Pokémon GO a Telegram."""
    caption = build_pogo_tactical_caption(card, header_tag=header_tag)
    keyboard = build_pogo_tactical_keyboard(card, fallback_url=fallback_url)
    _post_photo_to_telegram(
        bot_token=bot_token,
        chat_id=chat_id,
        caption=caption,
        image_path=card_path,
        keyboard_json=json.dumps(keyboard, ensure_ascii=False),
    )


def send_telegram_weekly_filters(
    *,
    bot_token: str,
    chat_id: str,
    caption: str,
    card_path: Path,
    reply_markup: dict[str, list[list[dict[str, str]]]] | None = None,
) -> None:
    """Envía la tarjeta PNG semanal de Filtros Rápidos Pokémon GO con filtros copiables."""
    _post_photo_to_telegram(
        bot_token=bot_token,
        chat_id=chat_id,
        caption=caption[:TELEGRAM_CAPTION_LIMIT],
        image_path=card_path,
        keyboard_json=json.dumps(reply_markup, ensure_ascii=False) if reply_markup else None,
    )


def send_telegram_pre_event_reminder(
    *,
    bot_token: str,
    chat_id: str,
    caption: str,
    card_path: Path,
    reply_markup: dict[str, list[list[dict[str, str]]]] | None = None,
) -> None:
    """Envía el recordatorio ~1h antes con la infografía PNG del Pokémon destacado."""
    _post_photo_to_telegram(
        bot_token=bot_token,
        chat_id=chat_id,
        caption=caption[:TELEGRAM_CAPTION_LIMIT],
        image_path=card_path,
        keyboard_json=json.dumps(reply_markup, ensure_ascii=False) if reply_markup else None,
    )


def send_telegram_last_chance(
    *,
    bot_token: str,
    chat_id: str,
    caption: str,
    card_path: Path,
    reply_markup: dict[str, list[list[dict[str, str]]]] | None = None,
) -> None:
    """Envía la tarjeta PNG de '¡Último día hoy!' para códigos y eventos por vencer."""
    _post_photo_to_telegram(
        bot_token=bot_token,
        chat_id=chat_id,
        caption=caption[:TELEGRAM_CAPTION_LIMIT],
        image_path=card_path,
        keyboard_json=json.dumps(reply_markup, ensure_ascii=False) if reply_markup else None,
    )


def send_telegram_field_research(
    *,
    bot_token: str,
    chat_id: str,
    caption: str,
    card_path: Path,
    reply_markup: dict[str, list[list[dict[str, str]]]] | None = None,
) -> None:
    """Envía la infografía PNG AE-1 de Misiones de Campo activas de Pokémon GO."""
    _post_photo_to_telegram(
        bot_token=bot_token,
        chat_id=chat_id,
        caption=caption[:TELEGRAM_CAPTION_LIMIT],
        image_path=card_path,
        keyboard_json=json.dumps(reply_markup, ensure_ascii=False) if reply_markup else None,
    )


def send_telegram_tcgp_secret_mission(
    *,
    bot_token: str,
    chat_id: str,
    caption: str,
    card_path: Path,
    reply_markup: dict[str, list[list[dict[str, str]]]] | None = None,
) -> None:
    """Envía la infografía PNG de una Misión Secreta TCG Pocket con imágenes reales de sus cartas."""
    _post_photo_to_telegram(
        bot_token=bot_token,
        chat_id=chat_id,
        caption=caption[:TELEGRAM_CAPTION_LIMIT],
        image_path=card_path,
        keyboard_json=json.dumps(reply_markup, ensure_ascii=False) if reply_markup else None,
    )


def send_telegram_weekly_codes(
    *,
    bot_token: str,
    chat_id: str,
    entries: list[ActiveCodeEntry],
    card_path: Path,
    week_label: str,
) -> None:
    """Envía la tarjeta consolidada de códigos semanales de los domingos a las 08:23 PM COT."""
    caption = build_weekly_codes_caption(entries, week_label=week_label)
    keyboard = build_weekly_codes_keyboard(entries)
    _post_photo_to_telegram(
        bot_token=bot_token,
        chat_id=chat_id,
        caption=caption,
        image_path=card_path,
        keyboard_json=json.dumps(keyboard, ensure_ascii=False) if keyboard.get("inline_keyboard") else None,
    )
    if len(entries) > 4:
        extra_lines = [
            "📋 <b>Listado completo de códigos activos esta semana:</b>",
            *[
                f"• <b>{html.escape(e.game_label)}</b>: <code>{html.escape(e.code)}</code> — {html.escape(e.rewards_es)} ({html.escape(e.window_label)})"
                for e in entries[4:]
            ],
        ]
        send_telegram_text(bot_token=bot_token, chat_id=chat_id, text="\n".join(extra_lines)[:4000])
