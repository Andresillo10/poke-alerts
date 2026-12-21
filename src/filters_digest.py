"""Resumen semanal corto de filtros copiables de Pokémon GO (domingos >=18:00 COT)."""

from __future__ import annotations

import html
from datetime import date, datetime, timedelta, timezone

from src.config import DASHBOARD_FILTERS_URL, DASHBOARD_PUBLIC_URL, TELEGRAM_CAPTION_LIMIT
from src.pogo_intel import CD_DEC_2026_EVO_FILTER

_COT_TZ = timezone(timedelta(hours=-5))
_CD_DEC_2026_LAST_DAY = date(2026, 12, 13)

SAFE_CLEANUP_FILTER = (
    "0*,1*,2*&!variocolor&!oscuro&!favorito&!4*&!legendario&!mítico&!ultrabeast&!suerte&!evento&!dinamax&!gigamax"
)
TODAY_CLEANUP_FILTER = "antigüedad0&0*,1*,2*&!variocolor&!favorito&!oscuro"
PVP_IV_FILTER = "0-1ataque&3-4defensa&3-4ps"
SHADOW_FRUSTRATION_FILTER = "oscuro&@frustración"


def build_weekly_filters_message(
    *,
    week_label: str,
    today_cot: date | None = None,
) -> tuple[str, dict[str, list[list[dict[str, str]]]]]:
    """Construye el listado semanal corto de filtros Pokémon GO (1 toque para copiar en Telegram)."""
    ref_day = today_cot or datetime.now(timezone.utc).astimezone(_COT_TZ).date()
    show_cd_dec_2026 = ref_day <= _CD_DEC_2026_LAST_DAY

    lines = [
        f"🔍 <b>Filtros Rápidos Pokémon GO • Domingo</b> ✨",
        f"🗓️ <i>Semana {html.escape(week_label)} • Toca cualquier código para copiarlo</i>",
        "",
        "🏆 <b>100% Perfectos (Hundos):</b> <code>4*</code>",
        "⚔️ <b>Raids y Liga Máster:</b> <code>3*,4*</code>",
        f"🥊 <b>PvP (Súper / Ultra):</b> <code>{html.escape(PVP_IV_FILTER)}</code>",
        "",
        f"🧹 <b>Limpieza segura (protege valiosos):</b>\n<code>{html.escape(SAFE_CLEANUP_FILTER)}</code>",
        f"📅 <b>Limpiar capturas de hoy:</b>\n<code>{html.escape(TODAY_CLEANUP_FILTER)}</code>",
        f"😈 <b>Oscuros con Frustración:</b> <code>{html.escape(SHADOW_FRUSTRATION_FILTER)}</code>",
    ]

    if show_cd_dec_2026:
        lines.extend(
            [
                "",
                "✨ <b>Especial CD Dic 2026 (12–13 dic., SOLO 2026):</b>",
                f"<code>{html.escape(CD_DEC_2026_EVO_FILTER)}</code>",
                "<blockquote>⚠️ <i>NO 2025 • Bisharp pide 1 incursión Siniestro/Acero de compañero.</i></blockquote>",
            ]
        )
    else:
        lines.extend(
            [
                "⚡ <b>Listos para evolucionar:</b> <code>evolucionar</code>",
                "🌀 <b>Dinamax y Gigamax:</b> <code>dinamax,gigamax</code>",
                "",
                "<blockquote>💡 <i>Abre la herramienta web para ver +20 filtros, armar los tuyos y guardar favoritos.</i></blockquote>",
            ]
        )

    rows: list[list[dict[str, str]]] = [
        [{"text": "🛠️ Abrir Herramienta y Constructor de Filtros", "url": DASHBOARD_FILTERS_URL}],
    ]
    if show_cd_dec_2026:
        rows.append([{"text": "✨ Ver 14 evoluciones CD Dic 2026", "url": f"{DASHBOARD_PUBLIC_URL}#cd2026"}])
    else:
        rows.append([{"text": "🌐 Abrir Panel de Eventos", "url": DASHBOARD_PUBLIC_URL}])

    return "\n".join(lines)[:TELEGRAM_CAPTION_LIMIT], {"inline_keyboard": rows}
