"""Enriquecedor v2.0 de detalles reales (misiones, spawns, bonus y guías de mazos)."""

from __future__ import annotations

import html
import logging
import re
from dataclasses import replace
from typing import Any
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup

from src.config import REQUEST_TIMEOUT_SEC, URLS
from src.models import AlertItem, FeaturedPokemon, ShinyStatus
from src.scrapers import fetch_text_safe

LOGGER = logging.getLogger(__name__)
_TAG_RE = re.compile(r"<[^>]+>")
_STOPWORDS = {"the", "and", "with", "for", "event", "events", "pokemon", "tcg", "pocket", "2025", "2026", "2027"}


def _unescape_clean(text: str) -> str:
    """Decodifica entidades HTML simples o dobles frecuentes en portales de eventos."""
    return " ".join(
        html.unescape(html.unescape(text)).replace("Pok&émon", "Pokémon").split()
    )


def _clean_text(text: str, limit: int = 420) -> str:
    """Normaliza espacios y conserva la explicación completa sin cortar frases en mitad."""
    clean = _unescape_clean(text)
    if len(clean) <= limit:
        return clean
    clipped = clean[: limit - 3]
    last_dot = max(clipped.rfind(". "), clipped.rfind("! "), clipped.rfind("? "))
    if last_dot >= limit // 2:
        return clean[: last_dot + 1].strip()
    return clipped.rsplit(" ", 1)[0].rstrip(" ,;:") + "..."


def _dedupe_keep_order(values: list[str], limit: int) -> list[str]:
    """Elimina duplicados preservando el orden original."""
    seen: set[str] = set()
    out: list[str] = []
    for val in values:
        key = val.lower()
        if val and key not in seen:
            seen.add(key)
            out.append(val)
            if len(out) >= limit:
                break
    return out


def parse_serebii_detail_html(detail_html: str) -> tuple[str | None, list[str]]:
    """Extrae resumen, bonus, Pokémon salvajes, misiones y cartas/sobres de Serebii."""
    soup = BeautifulSoup(detail_html, "html.parser")
    root = soup.select_one("main") or soup

    intro: str | None = None
    for p in root.find_all("p"):
        txt = " ".join(p.get_text(" ", strip=True).split())
        if len(txt) >= 35 and "serebii.net" not in txt.lower():
            intro = _clean_text(txt, limit=420)
            break

    bonuses: list[str] = []
    spawns: list[str] = []
    tasks: list[str] = []
    cards_or_packs: list[str] = []

    has_event_shop = "event shop exchange ticket" in root.get_text(" ", strip=True).lower()
    for tbl in root.select("table.dextab, table.dextable"):
        trs = tbl.find_all("tr", recursive=False)
        if not trs:
            tbody = tbl.find("tbody", recursive=False)
            trs = tbody.find_all("tr", recursive=False) if tbody else []
        if len(trs) < 2:
            continue

        header = [c.get_text(" ", strip=True).lower() for c in trs[0].find_all(["th", "td"], recursive=False)]
        if header == ["effect", "type"]:
            for tr in trs[1:]:
                cols = [_unescape_clean(c.get_text(" ", strip=True)) for c in tr.find_all(["th", "td"], recursive=False)]
                if len(cols) >= 2 and cols[0]:
                    bonuses.append(f"{cols[0]} ({cols[1]})" if cols[1] else cols[0])

        elif header[:3] == ["no.", "pic", "name"] and len(header) <= 7:
            for tr in trs[1:]:
                cells = tr.find_all(["th", "td"], recursive=False)
                if len(cells) >= 3:
                    a_tag = cells[2].find("a")
                    name_txt = _unescape_clean(a_tag.get_text(" ", strip=True) if a_tag else cells[2].get_text(" ", strip=True))
                    if name_txt:
                        spawns.append(name_txt)

        elif header and header[0] == "task":
            rew_idx = header.index("reward") if "reward" in header else -1
            qty_idx = header.index("quantity") if "quantity" in header else -1
            for tr in trs[1:]:
                cells = tr.find_all(["th", "td"], recursive=False)
                cols = [_unescape_clean(c.get_text(" ", strip=True)) for c in cells]
                if not cols or not cols[0]:
                    continue
                reward = cols[rew_idx] if (0 <= rew_idx < len(cols) and cols[rew_idx]) else ""
                qty = cols[qty_idx] if (0 <= qty_idx < len(cols) and cols[qty_idx]) else ""
                if not reward:
                    reward = next((c for c in cols[1:] if c and not c.isdigit()), "")
                if not reward and has_event_shop:
                    # Serebii deja vacío el icono de Cupón de Tienda de Evento (`items/.png`)
                    if any("/items/.png" in str(img.get("src") or "").lower() for img in tr.find_all("img")):
                        reward = "Cupón de evento"
                if reward and qty and qty.isdigit():
                    reward_full = f"{qty}× {reward}"
                else:
                    reward_full = reward
                tasks.append(f"{cols[0]} → {reward_full}" if reward_full else cols[0])

        elif "card name" in header or "booster packs" in header:
            idx = header.index("card name") if "card name" in header else header.index("booster packs")
            for tr in trs[1:]:
                cols = [_unescape_clean(c.get_text(" ", strip=True)) for c in tr.find_all(["th", "td"], recursive=False)]
                if len(cols) > idx and cols[idx]:
                    cards_or_packs.append(cols[idx])

    bullets: list[str] = []
    if bonuses:
        bullets.append("Bonuses: " + "; ".join(_dedupe_keep_order(bonuses, 5)))
    if spawns:
        bullets.append("Wild spawns: " + ", ".join(_dedupe_keep_order(spawns, 8)))
    if tasks:
        # Prioriza hitos de victoria/combate arriba junto con el resto de misiones completas (hasta 16)
        dedup_tasks = _dedupe_keep_order(tasks, 16)
        win_first = [t for t in dedup_tasks if re.match(r"^(?:win|gana)\s+\d+", t, re.I)]
        other_tasks = [t for t in dedup_tasks if t not in win_first]
        ordered_tasks = win_first + other_tasks
        bullets.append("Missions: " + " | ".join(ordered_tasks))
    if cards_or_packs:
        bullets.append("Featured cards/packs: " + ", ".join(_dedupe_keep_order(cards_or_packs, 6)))

    return intro, bullets


def _infer_reward_from_cell(cell) -> str:
    """Extrae recompensa textual o desde nombre de icono en tablas de PTCGPocket.gg."""
    txt = cell.get_text(" ", strip=True)
    if txt:
        return txt
    img = cell.find("img")
    if not img:
        return ""
    hint = f"{img.get('alt', '')} {img.get('src', '')}".lower()
    if "battlecoin" in hint or "_coin_" in hint or "coin." in hint:
        return "Moneda del evento"
    if "deckshield" in hint or "sleeve" in hint:
        return "Fundas del evento"
    if "playmat" in hint:
        return "Tapete del evento"
    if "backdrop" in hint:
        return "Fondo del evento"
    if "emblem" in hint:
        return "Emblema del evento"
    if "shopticket" in hint or "ticket" in hint:
        return "Cupón de evento"
    if "hourglass" in hint:
        return "Relojes de Arena"
    if "shinedust" in hint or "stardust" in hint:
        return "Polvo Iris"
    if "promo" in hint or "pack" in hint:
        return "Sobre Promo"
    if "wonder" in hint:
        return "Reloj Mágico"
    return ""


def parse_ptcgpocket_detail_html(detail_html: str) -> tuple[str | None, list[str]]:
    """Extrae descripción y misiones clave reales de un artículo de PTCGPocket.gg."""
    soup = BeautifulSoup(detail_html, "html.parser")
    content = soup.select_one(".entry-content") or soup

    intro: str | None = None
    for p in content.find_all("p"):
        txt = " ".join(p.get_text(" ", strip=True).split())
        if len(txt) >= 40 and "everything you need to know" not in txt.lower():
            intro = _clean_text(txt, limit=420)
            break

    skip_heads = {"mission", "missions", "mission type", "wins", "task", "day", "rank", "type", "tier", "card", "event"}
    skip_tails = {"reward", "rewards", "mission type", "win points", "quantity", "amount", "progress"}
    missions: list[str] = []
    for tbl in content.select("table"):
        trs = tbl.find_all("tr")
        if not trs:
            continue
        hdr_cells = [c.get_text(" ", strip=True).lower() for c in trs[0].find_all(["th", "td"], recursive=False)]
        prog_idx = hdr_cells.index("progress") if "progress" in hdr_cells else -1
        amt_idx = hdr_cells.index("amount") if "amount" in hdr_cells else -1
        for tr in trs:
            raw_cells = tr.find_all(["th", "td"], recursive=False)
            if len(raw_cells) < 2:
                continue
            texts = [c.get_text(" ", strip=True) for c in raw_cells]
            if not texts[0] or texts[0].lower() in skip_heads or texts[-1].lower() in skip_tails:
                continue
            reward_parts: list[str] = []
            task_txt = texts[0]
            # Tablas estilo Day | Mission Type | Reward (donde la última columna no es Progress)
            if len(raw_cells) == 3 and prog_idx == -1 and texts[1] and texts[2] and not texts[2].isdigit():
                task_txt = f"{texts[0]} ({texts[1]})"
                reward_txt = _infer_reward_from_cell(raw_cells[2])
                if reward_txt:
                    reward_parts.append(reward_txt)
            else:
                for idx_c, cell in enumerate(raw_cells[1:], 1):
                    if idx_c == prog_idx or re.fullmatch(r"\d+/\d+", cell.get_text(strip=True)):
                        continue
                    val = _infer_reward_from_cell(cell)
                    if val:
                        if idx_c == amt_idx and val.isdigit() and reward_parts:
                            reward_parts[-1] = f"{val}× {reward_parts[-1]}"
                        else:
                            reward_parts.append(val)
            reward_str = " ".join(reward_parts).strip()
            missions.append(f"{task_txt} → {reward_str}" if reward_str else task_txt)

    bullets: list[str] = []
    if missions:
        bullets.append("Missions: " + " | ".join(_dedupe_keep_order(missions, 16)))
    return intro, bullets


def _extract_search_keywords(title: str) -> str:
    """Extrae 2 palabras clave del título para consultar guías de mazos."""
    tokens = re.findall(r"[A-Za-z0-9]+", title)
    kept = [t for t in tokens if t.lower() not in _STOPWORDS and len(t) > 2]
    return " ".join(kept[:2]) or title[:25]


def select_best_deck_post(
    posts: list[dict[str, Any]],
    *,
    exclude_url: str,
) -> tuple[str, str] | None:
    """Selecciona únicamente guías reales de mazos o Tier List desde WP JSON."""
    best: tuple[int, str, str] | None = None
    for post in posts:
        link = (post.get("link") or "").strip()
        raw_title = (post.get("title") or {}).get("rendered") or ""
        title = html.unescape(_TAG_RE.sub("", raw_title)).strip()
        if not link or not title or link.rstrip("/") == exclude_url.rstrip("/"):
            continue

        lower = title.lower()
        if "deck" not in lower and "tier list" not in lower:
            continue

        score = 5 if "deck" in lower else 0
        if "tier list" in lower:
            score += 4
        if "best" in lower or "meta" in lower:
            score += 2
        if best is None or score > best[0]:
            best = (score, link, title)

    return (best[1], best[2]) if best else None


def find_tcgp_deck_guide(session: requests.Session, item: AlertItem) -> tuple[str, str]:
    """Busca guía de mazos en PTCGPocket.gg o devuelve enlace al Tier List oficial."""
    query = _extract_search_keywords(item.title)
    try:
        resp = session.get(
            URLS["ptcgpocket_gg_wp_search"],
            params={"per_page": 5, "search": query, "_fields": "link,title"},
            timeout=REQUEST_TIMEOUT_SEC,
        )
        if resp.ok:
            picked = select_best_deck_post(resp.json(), exclude_url=item.url)
            if picked:
                return picked
    except Exception as exc:
        LOGGER.warning("[Enricher Deck] No se pudo consultar guías para '%s': %s", item.title, exc)

    return URLS["ptcgpocket_gg_tier_list"], "Mejores Mazos y Tier List (PTCGPocket.gg)"


def _normalize_img_url(raw_url: str | None, base_url: str = "") -> str:
    """Normaliza URLs de imágenes (relativas y con espacios como 'Mega Skarmory.png')."""
    if not raw_url:
        return ""
    u = raw_url.strip()
    if not u or u.startswith("data:"):
        return ""
    if base_url and not u.startswith(("http://", "https://")):
        u = urljoin(base_url, u)
    parts = urlsplit(u)
    safe_path = quote(parts.path, safe="/:@!$&'()*+,;=-._~%")
    return urlunsplit((parts.scheme, parts.netloc, safe_path, parts.query, parts.fragment))


def _norm_pkmn_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())


def derive_leekduck_shiny_url(img_url: str | None) -> str | None:
    """Deriva la URL oficial del sprite Shiny en LeekDuck CDN (incl. Dinamax/formas) sin llamadas extra."""
    if not img_url or "cdn.leekduck.com" not in img_url:
        return None
    low = img_url.lower()
    if "_shiny." in low or ".s.icon." in low or "/shiny%20" in low:
        return img_url
    if low.endswith(".icon.png"):
        return img_url[:-9] + ".s.icon.png"
    if "pokemon_icon_" in low and low.endswith(".png"):
        return img_url[:-4] + "_shiny.png"
    return None


_ATTACK_PAIR_RE = re.compile(
    r"\b(?:get\s+(?:a|an)\s+)?([A-Z][A-Za-z'-]+(?:\s+[A-Z][A-Za-z'-]+)?)\s+"
    r"(?:(?:caught|encountered)\s+(?:from|in)\s+[^.]*?\s+)?"
    r"(?:that\s+knows|will\s+know)\s+the\s+(?:Charged|Fast)\s+Attack\s+([A-Z][A-Za-z'-]+(?:\s+[A-Z][A-Za-z'-]+){0,2})",
)


_PAID_HEADING_RE = re.compile(r"\b(?:event\s+ticket|ticket|boleto|entrada|paid|deluxe|premium)\b", re.I)
_PRICE_RE = re.compile(r"(?:US)?\$\s*\d+(?:\.\d{2})?(?:\s*USD)?", re.I)
_PTCGP_DT_RE = re.compile(
    r"([A-Za-z]{3,9})\s+(\d{1,2}),?\s+(\d{4})(?:\s+at\s+(\d{1,2}):(\d{2})\s*(AM|PM)\s*UTC)?",
    re.I,
)
_MONTH_MAP_EN = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_MON_ES_SHORT = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic")


def _parse_ptcgp_utc_to_cot_date(text: str) -> str | None:
    """Convierte 'Dec 25, 2026 at 6:00 AM UTC' a fecha ISO en hora Colombia (UTC-5)."""
    from datetime import datetime, timedelta, timezone

    m = _PTCGP_DT_RE.search(text or "")
    if not m:
        return None
    mon = _MONTH_MAP_EN.get(m.group(1).lower())
    if not mon:
        return None
    day, year = int(m.group(2)), int(m.group(3))
    hour = int(m.group(4)) if m.group(4) else 6
    minute = int(m.group(5)) if m.group(5) else 0
    ampm = (m.group(6) or "AM").upper()
    if ampm == "PM" and hour != 12:
        hour += 12
    elif ampm == "AM" and hour == 12:
        hour = 0
    try:
        dt_utc = datetime(year, mon, day, hour, minute, tzinfo=timezone.utc)
        dt_cot = dt_utc.astimezone(timezone(timedelta(hours=-5)))
        return dt_cot.date().isoformat()
    except ValueError:
        return None


def extract_ptcgpocket_event_period_html(detail_html: str) -> tuple[str | None, str | None, str | None]:
    """Extrae fecha exacta de inicio y fin ('Event Period Start: ... End: ...') en PTCGPocket.gg."""
    soup = BeautifulSoup(detail_html, "html.parser")
    content = soup.select_one(".entry-content") or soup
    txt = " ".join(content.get_text(" ", strip=True).split())
    m_start = re.search(r"Start:\s*([A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4}(?:\s+at\s+\d{1,2}:\d{2}\s*(?:AM|PM)\s*UTC)?)", txt, re.I)
    m_end = re.search(r"End:\s*([A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4}(?:\s+at\s+\d{1,2}:\d{2}\s*(?:AM|PM)\s*UTC)?)", txt, re.I)
    s_iso = _parse_ptcgp_utc_to_cot_date(m_start.group(1)) if m_start else None
    e_iso = _parse_ptcgp_utc_to_cot_date(m_end.group(1)) if m_end else None
    if not s_iso and not e_iso:
        return None, None, None
    sched = None
    if s_iso and e_iso:
        sy, sm, sd = (int(x) for x in s_iso.split("-"))
        ey, em, ed = (int(x) for x in e_iso.split("-"))
        sched = f"Del {sd:02d} {_MON_ES_SHORT[sm - 1]} {sy} al {ed:02d} {_MON_ES_SHORT[em - 1]} {ey}"
    elif s_iso:
        sy, sm, sd = (int(x) for x in s_iso.split("-"))
        sched = f"Desde el {sd:02d} {_MON_ES_SHORT[sm - 1]} {sy}"
    return s_iso, e_iso, sched


def _bonus_list_heading_text(bonus_list_el) -> str:
    """Devuelve el texto del encabezado <h2>/<h3> más cercano que precede a un .bonus-list."""
    prev_h = bonus_list_el.find_previous(["h2", "h3"])
    return prev_h.get_text(" ", strip=True) if prev_h else ""


def extract_leekduck_ticket_bonuses(soup: BeautifulSoup | None) -> tuple[str | None, list[str]]:
    """Separa los bonos exclusivos de Boleto de Pago (tienda) y extrae su precio (ej. US$4.99)."""
    if soup is None:
        return None, []
    price: str | None = None
    paid_bonuses: list[str] = []

    for h in soup.select("h2, h3"):
        ht = h.get_text(" ", strip=True)
        if not _PAID_HEADING_RE.search(ht):
            continue
        sib = h.find_next_sibling()
        steps = 0
        while sib and sib.name != "h2" and steps < 6:
            if not price and sib.name in ("p", "div"):
                m_pr = _PRICE_RE.search(sib.get_text(" ", strip=True))
                if m_pr:
                    raw_p = m_pr.group(0).strip()
                    price = raw_p if raw_p.upper().startswith("US$") else f"US{raw_p}" if raw_p.startswith("$") else raw_p
            if "bonus-list" in (sib.get("class") or []):
                for el in sib.select(".bonus-text"):
                    txt = _unescape_clean(el.get_text(" ", strip=True))
                    if txt:
                        paid_bonuses.append(txt)
            sib = sib.find_next_sibling()
            steps += 1

    return price, _dedupe_keep_order(paid_bonuses, 6)


def extract_leekduck_bonuses_and_attack(
    soup: BeautifulSoup | None,
    ev_data: dict[str, Any] | None = None,
) -> tuple[list[str], str | None]:
    """Extrae SOLO bonificaciones GRATIS y ataque destacado (Legacy) desde LeekDuck + ScrapedDuck."""
    raw_bonuses: list[str] = []
    extra = (ev_data or {}).get("extraData") or {}

    spotlight = extra.get("spotlight") or {}
    if spotlight.get("bonus"):
        raw_bonuses.append(str(spotlight["bonus"]).strip())
    cday = extra.get("communityday") or {}
    for b in cday.get("bonuses") or []:
        if b.get("text"):
            raw_bonuses.append(str(b["text"]).strip())

    featured_attack: str | None = None
    if soup is not None:
        for bl in soup.select(".bonus-list"):
            # Nunca mezclar bonos de Boleto de Pago dentro de las bonificaciones gratis
            if _PAID_HEADING_RE.search(_bonus_list_heading_text(bl)):
                continue
            for el in bl.select(".bonus-text"):
                txt = _unescape_clean(el.get_text(" ", strip=True))
                if txt:
                    raw_bonuses.append(txt)

        # Extrae ataque exclusivo desde [H2/H3] Featured Attack(s) o Moves (incluye sub-H2 de nombre de ataque)
        attack_texts: list[str] = []
        for h in soup.select("h2, h3"):
            ht = h.get_text(" ", strip=True).lower()
            if any(k in ht for k in ("featured attack", "moves", "exclusive move")):
                sib = h.find_next_sibling()
                steps = 0
                while sib and steps < 8:
                    if sib.name == "h2":
                        sub_ht = sib.get_text(" ", strip=True).lower()
                        if any(stop in sub_ht for stop in ("shiny", "sales", "graphic", "bonus", "research", "ticket", "raid", "spawn", "feature")):
                            break
                    txt = _unescape_clean(sib.get_text(" ", strip=True))
                    if txt:
                        attack_texts.append(txt)
                    sib = sib.find_next_sibling()
                    steps += 1
        blob = " ".join(attack_texts)
        pairs = _ATTACK_PAIR_RE.findall(blob)
        if pairs:
            cleaned_pairs: list[str] = []
            for mon_nm, mv_nm in pairs:
                mon_clean = re.sub(r"^(?:Armored\s+)?", lambda m: m.group(0), mon_nm).strip()
                mv_clean = mv_nm.strip(" .,;:")
                entry = f"{mon_clean}: {mv_clean}"
                if entry not in cleaned_pairs:
                    cleaned_pairs.append(entry)
            featured_attack = " / ".join(cleaned_pairs[:2])
        elif attack_texts:
            # Respaldo si el párrafo nombra "Charged Attack X" sin el patrón anterior
            m_mv = re.search(r"(?:Charged|Fast)\s+Attack\s+([A-Z][A-Za-z'-]+(?:\s+[A-Z][A-Za-z'-]+){0,2})", blob)
            if m_mv:
                featured_attack = m_mv.group(1).strip(" .,;:")

    dedup = _dedupe_keep_order(raw_bonuses, 8)
    # Si hay bonificaciones más concretas, omite el genérico "Increased Spawns" para aprovechar los 4 cuadros
    rich = [b for b in dedup if b.lower() not in ("increased spawns", "mayor aparición salvaje")]
    final_bonuses = (rich or dedup)[:6]
    return final_bonuses, featured_attack


def _infer_leekduck_role(heading_text: str, parent_classes: list[str] | None = None) -> str:
    """Mapea encabezados de sección de LeekDuck a etiquetas cortas en español."""
    h = (heading_text or "").lower()
    pcls = " ".join(c.lower() for c in (parent_classes or []))
    if "-dmax" in pcls or any(k in h for k in ("max battle", "dynamax", "gigantamax", "max monday")):
        return "Dinamax"
    if "5-star" in h or "five-star" in h:
        return "Raid 5★"
    if "3-star" in h or "three-star" in h:
        return "Raid 3★"
    if "1-star" in h or "one-star" in h:
        return "Raid 1★"
    if "mega" in h:
        return "Mega Raid"
    if "shadow" in h:
        return "Oscuro"
    if "debut" in h:
        return "Debut"
    if "raid" in h:
        return "Incursión"
    if "egg" in h or "hatch" in h:
        return "Huevos"
    if "research" in h:
        return "Misiones"
    if "wild" in h or "spawn" in h:
        return "Salvaje"
    if "featured" in h:
        return "Destacado"
    return ""


def _role_priority(role: str, can_be_shiny: bool | None) -> tuple[int, int]:
    """Prioriza jefes 5★/Mega/Dinamax, Shiny activos en incursiones/destacados y debuts."""
    r = (role or "").lower()
    if any(k in r for k in ("raid 5", "mega raid", "dinamax")):
        tier = 0
    elif can_be_shiny is True and any(k in r for k in ("debut", "raid", "incurs", "hora destac", "comunidad", "destacado")):
        tier = 1
    elif "debut" in r:
        tier = 2
    elif any(k in r for k in ("raid 3", "raid 1", "incurs", "hora destac", "comunidad", "destacado")):
        tier = 3
    elif any(k in r for k in ("huevos", "misiones", "oscuro")):
        tier = 4
    else:
        tier = 5
    shiny_rank = 0 if can_be_shiny is True else (1 if can_be_shiny is False else 2)
    return (tier, shiny_rank)


_NO_SHINY_RE = re.compile(
    r"(?:will not be available|won'?t be available|cannot be encountered as shiny|"
    r"not available (?:as|in) shiny|shiny forms? not available|no estar[aá] disponible.*variocolor)",
    re.IGNORECASE,
)
_YES_SHINY_RE = re.compile(
    r"(?:may encounter a? ?shiny|can be (?:encountered as )?shiny|shiny .+ will debut|"
    r"increased chance of encountering shiny|encuentro variocolor|probabilidad aumentada.*shiny)",
    re.IGNORECASE,
)
_BOOSTED_SHINY_RE = re.compile(
    r"(?:increased chance of encountering shiny|boosted shiny|probabilidad aumentada)",
    re.IGNORECASE,
)


def _build_shiny_summary(
    pokemon: list[FeaturedPokemon],
    *,
    explicit_no_shiny: bool = False,
    explicit_yes_shiny: bool = False,
    boosted_shiny: bool = False,
    extra_shiny_names: list[str] | None = None,
) -> tuple[ShinyStatus, str | None]:
    """Determina el estado Shiny real ('active', 'unavailable' o 'unknown') sin falsos positivos."""
    shiny_names: list[str] = [p.name for p in pokemon if p.can_be_shiny is True]
    for nm in extra_shiny_names or []:
        if not nm:
            continue
        low_nm = nm.lower()
        if any(low_nm == s.lower() or f"mega {low_nm}" == s.lower() for s in shiny_names):
            continue
        shiny_names.append(nm)

    if shiny_names or explicit_yes_shiny:
        boost_tag = " (prob. aumentada)" if boosted_shiny else ""
        if shiny_names:
            shown = ", ".join(shiny_names[:3])
            extra_cnt = len(shiny_names) - 3
            suffix = f" (+{extra_cnt})" if extra_cnt > 0 else ""
            return "active", f"Shiny ACTIVO{boost_tag}: {shown}{suffix}"
        return "active", f"Shiny ACTIVO en este evento{boost_tag}"

    if explicit_no_shiny or (pokemon and all(p.can_be_shiny is False for p in pokemon)):
        return "unavailable", "Shiny NO disponible en este evento (confirmado)"

    return "unknown", None


def extract_scrapedduck_visuals(
    ev_data: dict[str, Any],
) -> tuple[str | None, list[FeaturedPokemon], ShinyStatus, str | None]:
    """Extrae banner, sprites Pokémon y estado Shiny desde events.json de ScrapedDuck."""
    if not ev_data:
        return None, [], "unknown", None

    banner = _normalize_img_url(ev_data.get("image")) or None
    extra = ev_data.get("extraData") or {}
    mon_list: list[FeaturedPokemon] = []
    shiny_names: list[str] = []
    explicit_no = False

    spotlight = extra.get("spotlight") or {}
    if spotlight:
        sp_can = spotlight.get("canBeShiny")
        sp_list = spotlight.get("list") or []
        if sp_list:
            for p in sp_list:
                nm = str(p.get("name") or "").strip()
                img = _normalize_img_url(p.get("image"))
                can_sh = p.get("canBeShiny") if "canBeShiny" in p else sp_can
                if nm and img:
                    is_sh = bool(can_sh) if can_sh is not None else None
                    mon_list.append(
                        FeaturedPokemon(
                            name=nm,
                            image_url=img,
                            can_be_shiny=is_sh,
                            shiny_image_url=derive_leekduck_shiny_url(img) if is_sh is True else None,
                            role="Hora Destacada",
                        )
                    )
        elif spotlight.get("name") and spotlight.get("image"):
            sp_img = _normalize_img_url(spotlight["image"])
            is_sh = bool(sp_can) if sp_can is not None else None
            mon_list.append(
                FeaturedPokemon(
                    name=str(spotlight["name"]).strip(),
                    image_url=sp_img,
                    can_be_shiny=is_sh,
                    shiny_image_url=derive_leekduck_shiny_url(sp_img) if is_sh is True else None,
                    role="Hora Destacada",
                )
            )
        if sp_can is False and not any(m.can_be_shiny for m in mon_list):
            explicit_no = True

    raids = extra.get("raidbattles") or {}
    if raids:
        shiny_map: dict[str, str] = {}
        for s in raids.get("shinies") or []:
            snm = str(s.get("name") or "").strip()
            simg = _normalize_img_url(s.get("image"))
            if snm:
                shiny_names.append(snm)
                if simg:
                    shiny_map[_norm_pkmn_key(snm)] = simg
        bosses = raids.get("bosses") or []
        for b in bosses:
            bnm = str(b.get("name") or "").strip()
            bimg = _normalize_img_url(b.get("image"))
            can_sh = b.get("canBeShiny")
            if bnm and bimg:
                s_img = shiny_map.get(_norm_pkmn_key(bnm))
                is_sh = True if (can_sh is True or s_img) else (False if can_sh is False else None)
                role = "Mega Raid" if bnm.lower().startswith("mega ") else "Incursión"
                mon_list.append(
                    FeaturedPokemon(
                        name=bnm,
                        image_url=bimg,
                        can_be_shiny=is_sh,
                        shiny_image_url=s_img,
                        role=role,
                    )
                )
        if bosses and all(b.get("canBeShiny") is False for b in bosses) and not shiny_names:
            explicit_no = True

    cday = extra.get("communityday") or {}
    if cday:
        cd_shiny_map: dict[str, str] = {}
        for s in cday.get("shinies") or []:
            snm = str(s.get("name") or "").strip()
            simg = _normalize_img_url(s.get("image"))
            if snm:
                shiny_names.append(snm)
                if simg:
                    cd_shiny_map[_norm_pkmn_key(snm)] = simg
        for p in cday.get("spawns") or []:
            pnm = str(p.get("name") or "").strip()
            pimg = _normalize_img_url(p.get("image"))
            if pnm and pimg:
                s_img = cd_shiny_map.get(_norm_pkmn_key(pnm))
                is_sh = True if (s_img or _norm_pkmn_key(pnm) in cd_shiny_map) else None
                mon_list.append(
                    FeaturedPokemon(
                        name=pnm,
                        image_url=pimg,
                        can_be_shiny=is_sh,
                        shiny_image_url=s_img,
                        role="Día Comunidad",
                    )
                )

    status, note = _build_shiny_summary(
        mon_list,
        explicit_no_shiny=explicit_no,
        extra_shiny_names=shiny_names,
    )
    return banner, mon_list[:8], status, note


def parse_leekduck_visuals_html(
    raw_html: str,
    *,
    base_url: str = "https://leekduck.com/",
) -> tuple[str | None, list[FeaturedPokemon], ShinyStatus, str | None]:
    """Extrae banner, sprites reales con su rol y estado Shiny exacto desde HTML de LeekDuck."""
    soup = BeautifulSoup(raw_html, "html.parser")
    og = soup.select_one('meta[property="og:image"]')
    banner = _normalize_img_url(og.get("content") if og else None, base_url=base_url) or None

    # Analiza la sección [H2/H3] Shiny para confirmar disponibilidad o indisponibilidad oficial
    shiny_section_texts: list[str] = []
    for h in soup.select("h2, h3"):
        if "shiny" in h.get_text(" ", strip=True).lower():
            sib = h.find_next_sibling()
            while sib and sib.name not in ("h2", "h3"):
                if sib.name == "p":
                    txt = " ".join(sib.get_text(" ", strip=True).split())
                    if txt:
                        shiny_section_texts.append(txt)
                sib = sib.find_next_sibling()

    shiny_blob = " ".join(shiny_section_texts)
    explicit_no_shiny = bool(_NO_SHINY_RE.search(shiny_blob))
    explicit_yes_shiny = bool(_YES_SHINY_RE.search(shiny_blob)) and not explicit_no_shiny
    boosted_shiny = bool(_BOOSTED_SHINY_RE.search(shiny_blob))

    shiny_gallery: dict[str, str] = {}
    shiny_gallery_names: list[str] = []
    ordered_keys: list[str] = []
    merged_by_key: dict[str, FeaturedPokemon] = {}
    any_shiny_icon_present = False

    for li in soup.select(".pkmn-list-item"):
        prev_h = li.find_previous(["h2", "h3", "h4"])
        h_txt = prev_h.get_text(" ", strip=True) if prev_h else ""
        nm_el = li.select_one(".pkmn-name")
        img_el = li.select_one(".pkmn-list-img img")
        raw_name = _unescape_clean(nm_el.get_text(" ", strip=True)) if nm_el else ""
        img_url = _normalize_img_url(img_el.get("src") if img_el else None, base_url=base_url)
        if not raw_name or not img_url:
            continue

        # Detecta la galería exclusiva de sprites Shiny para no duplicar Pokémon en la lista principal
        is_shiny_gallery = "shiny" in h_txt.lower() or "_shiny" in img_url.lower() or "/shiny%20" in img_url.lower()
        if is_shiny_gallery:
            shiny_gallery[_norm_pkmn_key(raw_name)] = img_url
            shiny_gallery_names.append(raw_name)
            continue

        display_name = raw_name
        if "copy2019" in img_url.lower() and "clone" not in display_name.lower():
            display_name = f"Clone {display_name}"

        has_icon = bool(li.select_one(".shiny-icon"))
        if has_icon:
            any_shiny_icon_present = True
        parent_cls = list(li.parent.get("class") or []) if li.parent else []
        role = _infer_leekduck_role(h_txt, parent_cls)
        if display_name.lower().startswith("mega ") and role in ("Incursión", ""):
            role = "Mega Raid"
        key = _norm_pkmn_key(display_name)
        can_sh: bool | None = True if has_icon else (False if explicit_no_shiny else None)

        if key in merged_by_key:
            prev_fp = merged_by_key[key]
            best_role = prev_fp.role if _role_priority(prev_fp.role, True)[0] <= _role_priority(role, True)[0] else role
            merged_by_key[key] = replace(
                prev_fp,
                can_be_shiny=True if (prev_fp.can_be_shiny is True or can_sh is True) else (prev_fp.can_be_shiny if prev_fp.can_be_shiny is not None else can_sh),
                role=best_role or prev_fp.role or role,
            )
        else:
            ordered_keys.append(key)
            merged_by_key[key] = FeaturedPokemon(
                name=display_name,
                image_url=img_url,
                can_be_shiny=can_sh,
                role=role,
            )

    final_mons: list[FeaturedPokemon] = []
    for key in ordered_keys:
        fp = merged_by_key[key]
        s_img = shiny_gallery.get(key)
        # También intenta empatar "Mega Skarmory" con "Skarmory" en galería shiny
        if not s_img and fp.name.lower().startswith("mega "):
            s_img = shiny_gallery.get(_norm_pkmn_key(fp.name[5:]))
        can_sh = fp.can_be_shiny
        if explicit_no_shiny:
            can_sh = False
        elif s_img and can_sh is None:
            can_sh = True
        elif any_shiny_icon_present and can_sh is None:
            # En páginas donde LeekDuck marca .shiny-icon activamente, los sin ícono no tienen shiny activo
            can_sh = False
        if can_sh is True and not s_img:
            s_img = derive_leekduck_shiny_url(fp.image_url)
        final_mons.append(replace(fp, can_be_shiny=can_sh, shiny_image_url=s_img))

    # Ordena priorizando Jefes Raid 5★ / Mega / Dinamax / Debuts y Pokémon con Shiny activo
    indexed = list(enumerate(final_mons))
    indexed.sort(key=lambda pair: (*_role_priority(pair[1].role, pair[1].can_be_shiny), pair[0]))
    sorted_mons = [fp for _, fp in indexed][:8]

    status, note = _build_shiny_summary(
        sorted_mons,
        explicit_no_shiny=explicit_no_shiny,
        explicit_yes_shiny=explicit_yes_shiny or bool(shiny_gallery),
        boosted_shiny=boosted_shiny,
        extra_shiny_names=shiny_gallery_names if not explicit_no_shiny else [],
    )
    return banner, sorted_mons, status, note


_JP_ROMAJI_TO_PKMN: dict[str, str] = {
    "MADATSUBOMI": "Bellsprout",
    "UTSUDON": "Weepinbell",
    "UTSUBOT": "Victreebel",
    "HERACROS": "Heracross",
    "FOKKO": "Fennekin",
    "TERUNA": "Braixen",
    "MAFOXY": "Delphox",
    "BUFFRON": "Bouffalant",
    "MERRIEP": "Mareep",
    "MOKOKO": "Flaaffy",
    "DENRYU": "Ampharos",
    "POCHAMA": "Piplup",
    "POTTAISHI": "Prinplup",
    "EMPERTE": "Empoleon",
    "EIEVUI": "Eevee",
    "LIZARDON": "Charizard",
    "KAMEX": "Blastoise",
    "FUSHIGIBANA": "Venusaur",
    "HOUOU": "Ho-Oh",
    "GEKKOUGA": "Greninja",
    "KAIROS": "Pinsir",
    "KAIRYU": "Dragonite",
    "YUKIMENO": "Froslass",
    "NYASPER": "Espurr",
    "CHIRAMII": "Minccino",
    "DELIBIRD": "Delibird",
    "PURIN": "Jigglypuff",
    "NYARTH": "Meowth",
    "KODUCK": "Psyduck",
    "KOIKING": "Magikarp",
    "KABIGON": "Snorlax",
    "SIRNIGHT": "Gardevoir",
    "GABURIAS": "Garchomp",
    "BANGIRAS": "Tyranitar",
    "HASSAM": "Scizor",
    "BLACKY": "Umbreon",
    "EIFIE": "Espeon",
    "NINFIA": "Sylveon",
    "GLACIA": "Glaceon",
    "LEAFIA": "Leafeon",
    "THUNDERS": "Jolteon",
    "SHOWERS": "Vaporeon",
    "BOOSTER": "Flareon",
}

_CPK_TOKEN_RE = re.compile(r"cPK_\d+_\d+_\d+_([A-Za-z0-9]+?)(?:_(?:C|U|R|RR|AR|SR|SAR|UR|IM|EX))?(?:\.[0-9a-f]+)?\.", re.I)


def _tcgp_asset_label_and_role(src: str, alt: str = "") -> tuple[str, str]:
    """Deduce nombre limpio en español y rol para imágenes de cartas/premios TCG Pocket."""
    low = f"{alt} {src}".lower()
    if "cpk_" in low or "/th/promo" in low or "/card/" in low:
        # Intenta leer el nombre del Pokémon desde alt o desde el token interno cPK_..._NOMBRE_
        clean_alt = re.sub(r"^imgi_\d+_|_c\.[0-9a-f]+$|cPK_\d+_\d+_\d+_", "", alt, flags=re.I).strip(" _-")
        cand = clean_alt if (clean_alt and not clean_alt.isdigit() and len(clean_alt) >= 3 and "imgi" not in clean_alt.lower()) else ""
        if not cand:
            m_tok = _CPK_TOKEN_RE.search(src)
            if m_tok:
                cand = m_tok.group(1).strip(" _-")
        if cand:
            key = re.sub(r"[^A-Z0-9]+", "", cand.upper())
            mapped = _JP_ROMAJI_TO_PKMN.get(key)
            if mapped:
                return mapped, "Carta Promo"
            if key not in ("PROMO", "CARD", "CPK", "PACK"):
                return cand.replace("_", " ").title(), "Carta Promo"
        return "Carta Promo", "Carta Promo"
    if "emblem" in low:
        if "_gol" in low or "gold" in low:
            return "Emblema Oro", "Emblema"
        if "_sil" in low or "silver" in low:
            return "Emblema Plata", "Emblema"
        if "_brz" in low or "bronze" in low:
            return "Emblema Bronce", "Emblema"
        if "_nor" in low or "part" in low:
            return "Emblema Evento", "Emblema"
        return "Emblema", "Emblema"
    if "deckshield" in low or "sleeve" in low:
        return "Fundas del evento", "Accesorio"
    if "battlecoin" in low or "_coin_" in low:
        return "Moneda del evento", "Accesorio"
    if "playmat" in low:
        return "Tapete del evento", "Accesorio"
    if "icon_board" in low or "backdrop" in low:
        return "Fondo / Vitrina", "Accesorio"
    if "pack_icon" in low or "/promo/" in low:
        clean_alt = _unescape_clean(alt)
        if clean_alt and len(clean_alt) <= 32:
            return clean_alt, "Sobre"
        return "Sobre Promo", "Sobre"
    if "packhourglass" in low or "pack_charger" in low or "pack-hourglass" in low:
        return "Relojes de Sobres", "Premio"
    if "challenge_charger" in low or "wonder" in low:
        return "Relojes Mágicos", "Premio"
    if "shopticket" in low or "ticket" in low:
        return "Cupón de evento", "Cupón"
    return "", ""


def extract_ptcgpocket_visuals_html(
    detail_html: str,
    *,
    base_url: str = "https://ptcgpocket.gg/",
) -> tuple[str | None, list[FeaturedPokemon]]:
    """Extrae banner oficial y cartas promo / emblemas / premios visuales desde PTCGPocket.gg."""
    soup = BeautifulSoup(detail_html, "html.parser")
    og = soup.select_one('meta[property="og:image"]')
    banner = _normalize_img_url(og.get("content") if og else None, base_url=base_url) or None
    content = soup.select_one(".entry-content") or soup

    assets: list[FeaturedPokemon] = []
    seen_urls: set[str] = set()
    seen_generic_labels: set[str] = set()
    for im in content.find_all("img"):
        raw_src = im.get("data-src") or im.get("src") or ""
        img_url = _normalize_img_url(raw_src, base_url=base_url)
        if not img_url or img_url == banner or img_url in seen_urls:
            continue
        low_u = img_url.lower()
        if any(bad in low_u for bad in ("gravatar", "avatar", "logo", "emoji", "s.w.org")):
            continue
        alt = str(im.get("alt") or "")
        label, role = _tcgp_asset_label_and_role(img_url, alt)
        if not label:
            continue
        # Permite múltiples cartas promo/emblemas distintos, pero evita repetir el mismo reloj/cupón
        if role not in ("Carta Promo", "Emblema", "Sobre") and label in seen_generic_labels:
            continue
        seen_urls.add(img_url)
        seen_generic_labels.add(label)
        assets.append(
            FeaturedPokemon(
                name=label,
                image_url=img_url,
                can_be_shiny=None,
                role=role,
            )
        )

    role_rank = {"Carta Promo": 0, "Emblema": 1, "Sobre": 2, "Accesorio": 3, "Premio": 4, "Cupón": 5}
    assets.sort(key=lambda a: role_rank.get(a.role, 9))
    return banner, assets[:6]


def extract_serebii_tcgp_visuals_html(
    detail_html: str,
    *,
    base_url: str = "https://www.serebii.net/tcgpocket/",
) -> tuple[str | None, list[FeaturedPokemon]]:
    """Extrae banner oficial y cartas promo / sobres desde páginas de eventos de Serebii TCGP."""
    soup = BeautifulSoup(detail_html, "html.parser")
    og = soup.select_one('meta[property="og:image"]')
    banner = _normalize_img_url(og.get("content") if og else None, base_url=base_url) or None
    root = soup.select_one("main") or soup

    if not banner:
        for im in root.find_all("img"):
            src = str(im.get("src") or "")
            low = src.lower()
            if "/tcgpocket/" in low and low.endswith((".jpg", ".jpeg", ".png")) and "/image/" not in low and "/th/" not in low and "/promo/" not in low:
                banner = _normalize_img_url(src, base_url=base_url)
                break

    assets: list[FeaturedPokemon] = []
    seen: set[str] = set()
    for im in root.find_all("img"):
        src = str(im.get("src") or "")
        low = src.lower()
        if not any(pat in low for pat in ("/tcgpocket/th/", "/tcgpocket/promo/", "/tcgpocket/card/")):
            continue
        img_url = _normalize_img_url(src, base_url=base_url)
        if not img_url or img_url in seen:
            continue
        seen.add(img_url)
        alt = _unescape_clean(str(im.get("alt") or ""))
        if "/promo/" in low:
            role = "Sobre"
            name = alt or "Sobre Promo"
        else:
            role = "Carta Promo"
            # Intenta leer el nombre de la carta desde el enlace vecino en la misma fila
            tr = im.find_parent("tr")
            card_nm = ""
            if tr:
                a_links = [
                    a.get_text(" ", strip=True)
                    for a in tr.find_all("a")
                    if a.get_text(" ", strip=True)
                    and not re.match(r"^Promo-[A-Z0-9]+$", a.get_text(" ", strip=True), re.I)
                ]
                if a_links:
                    card_nm = a_links[0]
            clean_alt = "" if re.match(r"^Promo-[A-Z0-9]+$", alt, re.I) else alt
            name = card_nm or clean_alt or "Carta Promo"
        assets.append(FeaturedPokemon(name=name[:30], image_url=img_url, can_be_shiny=None, role=role))
        if len(assets) >= 6:
            break

    # Respaldo directo: si la página de Serebii enlaza cartas (/tcgpocket/<set>/<num>.shtml),
    # carga automáticamente la imagen real de cada carta (/tcgpocket/<set>/<num>.jpg) sin duplicar nombres
    if len(assets) < 6:
        seen_card_names = {a.name.lower() for a in assets if a.role == "Carta Promo"}
        card_href_re = re.compile(r"^(/tcgpocket/([a-z0-9_-]+)/0*(\d+)\.shtml)$", re.I)
        for a in root.find_all("a"):
            href = str(a.get("href") or "").strip()
            m_c = card_href_re.match(href)
            if not m_c:
                continue
            num_int = int(m_c.group(3))
            if num_int <= 0:
                continue
            c_url = f"https://www.serebii.net/tcgpocket/{m_c.group(2)}/{num_int}.jpg"
            if c_url in seen:
                continue
            raw_lbl = _unescape_clean(a.get_text(" ", strip=True))
            raw_lbl = re.sub(r"^\d+\s*[-–]?\s*", "", raw_lbl)
            raw_lbl = re.sub(r"\s*[-–]\s*", " ", raw_lbl).strip()
            if not raw_lbl or raw_lbl[:30].lower() in seen_card_names:
                continue
            seen.add(c_url)
            seen_card_names.add(raw_lbl[:30].lower())
            assets.append(FeaturedPokemon(name=raw_lbl[:30], image_url=c_url, can_be_shiny=None, role="Carta Promo"))
            if len(assets) >= 6:
                break
    return banner, assets


def extract_serebii_visuals_html(
    detail_html: str,
    *,
    base_url: str = "https://www.serebii.net/pokemongo/",
) -> tuple[str | None, list[FeaturedPokemon], ShinyStatus, str | None]:
    """Extrae banner, sprites Pokémon e íconos shiny desde páginas de eventos de Serebii GO."""
    soup = BeautifulSoup(detail_html, "html.parser")
    root = soup.select_one("main") or soup

    banner: str | None = None
    for img in root.find_all("img"):
        src = str(img.get("src") or "").strip()
        low = src.lower()
        if "/pokemongo/" in low and low.endswith((".jpg", ".jpeg", ".png")) and "/icons/" not in low and "/pokemon/" not in low:
            banner = _normalize_img_url(src, base_url=base_url)
            break

    mons: list[FeaturedPokemon] = []
    seen: set[str] = set()
    for tbl in root.select("table.dextab, table.dextable"):
        trs = tbl.find_all("tr", recursive=False)
        if not trs:
            tbody = tbl.find("tbody", recursive=False)
            trs = tbody.find_all("tr", recursive=False) if tbody else []
        if len(trs) < 2:
            continue
        header = [c.get_text(" ", strip=True).lower() for c in trs[0].find_all(["th", "td"], recursive=False)]
        if header[:3] != ["no.", "pic", "name"]:
            continue
        for tr in trs[1:]:
            cells = tr.find_all(["th", "td"], recursive=False)
            if len(cells) < 3:
                continue
            a_tag = cells[2].find("a")
            nm = _unescape_clean(a_tag.get_text(" ", strip=True) if a_tag else cells[2].get_text(" ", strip=True))
            pic_img = cells[1].find("img")
            pic_src = _normalize_img_url(pic_img.get("src") if pic_img else None, base_url=base_url)
            if not nm or not pic_src:
                continue
            key = _norm_pkmn_key(nm)
            if key in seen:
                continue
            seen.add(key)
            row_imgs = [str(im.get("src") or "").lower() for im in tr.find_all("img")]
            has_shiny = any("shiny.png" in s or "shiny" in s for s in row_imgs)
            mons.append(
                FeaturedPokemon(
                    name=nm,
                    image_url=pic_src,
                    can_be_shiny=True if has_shiny else None,
                    role="Destacado",
                )
            )
            if len(mons) >= 8:
                break

    full_txt = root.get_text(" ", strip=True)
    explicit_no = bool(_NO_SHINY_RE.search(full_txt))
    status, note = _build_shiny_summary(mons, explicit_no_shiny=explicit_no)
    return banner, mons, status, note


def _merge_visual_metadata(
    primary_banner: str | None,
    primary_mons: list[FeaturedPokemon],
    primary_status: ShinyStatus,
    primary_note: str | None,
    fallback_banner: str | None,
    fallback_mons: list[FeaturedPokemon],
    fallback_status: ShinyStatus,
    fallback_note: str | None,
) -> tuple[str | None, tuple[FeaturedPokemon, ...], ShinyStatus, str | None]:
    """Combina metadatos visuales de HTML (más ricos) con JSON de ScrapedDuck sin perder datos."""
    banner = primary_banner or fallback_banner
    mons = primary_mons or fallback_mons
    if primary_status != "unknown":
        status, note = primary_status, primary_note
    else:
        status, note = fallback_status, fallback_note
    return banner, tuple(mons[:8]), status, note


def parse_scrapedduck_extra(ev_data: dict[str, Any]) -> list[str]:
    """Extrae bonificaciones, Pokémon, incursiones y variocolor desde events.json."""
    extra = ev_data.get("extraData") or {}
    bullets: list[str] = []
    bonuses: list[str] = []
    featured: list[str] = []
    shinies: list[str] = []

    spotlight = extra.get("spotlight") or {}
    if spotlight:
        if spotlight.get("bonus"):
            bonuses.append(str(spotlight["bonus"]))
        names = [p["name"] for p in (spotlight.get("list") or []) if p.get("name")]
        featured.extend(names)
        if spotlight.get("canBeShiny") and spotlight.get("name"):
            shinies.append(str(spotlight["name"]))

    cday = extra.get("communityday") or {}
    if cday:
        featured.extend(p["name"] for p in (cday.get("spawns") or []) if p.get("name"))
        bonuses.extend(b["text"] for b in (cday.get("bonuses") or []) if b.get("text"))
        shinies.extend(s["name"] for s in (cday.get("shinies") or []) if s.get("name"))

    raids = extra.get("raidbattles") or {}
    if raids:
        featured.extend(b["name"] for b in (raids.get("bosses") or []) if b.get("name"))
        shinies.extend(s["name"] for s in (raids.get("shinies") or []) if s.get("name"))

    if bonuses:
        bullets.append("Bonuses: " + "; ".join(_dedupe_keep_order(bonuses, 3)))
    if featured:
        bullets.append("Featured Pokémon: " + ", ".join(_dedupe_keep_order(featured, 6)))
    if shinies:
        bullets.append("Shinies available: " + ", ".join(_dedupe_keep_order(shinies, 4)))
    return bullets


def _enrich_scrapedduck(
    session: requests.Session,
    item: AlertItem,
    events_cache: dict[str, dict[str, Any]],
) -> tuple[str | None, list[str], str | None, tuple[FeaturedPokemon, ...], ShinyStatus, str | None, tuple[str, ...], str | None, tuple[str, ...], str | None]:
    """Enriquece eventos de ScrapedDuck usando events.json y página HTML de LeekDuck (gratis vs pago)."""
    intro: str | None = None

    if not events_cache:
        try:
            resp = session.get(URLS["scrapedduck_events_full"], timeout=REQUEST_TIMEOUT_SEC)
            if resp.ok:
                for ev in resp.json():
                    if ev.get("eventID"):
                        events_cache[ev["eventID"]] = ev
        except Exception as exc:
            LOGGER.warning("[Enricher ScrapedDuck] Error cargando events.json: %s", exc)

    ev_id = item.uid.removeprefix("scrapedduck:")
    ev_data = events_cache.get(ev_id, {})
    bullets = parse_scrapedduck_extra(ev_data)
    sd_banner, sd_mons, sd_status, sd_note = extract_scrapedduck_visuals(ev_data)

    html_banner: str | None = None
    html_mons: list[FeaturedPokemon] = []
    html_status: ShinyStatus = "unknown"
    html_note: str | None = None
    soup: BeautifulSoup | None = None

    if "leekduck.com" in item.url:
        try:
            raw_html = fetch_text_safe(session, item.url)
            soup = BeautifulSoup(raw_html, "html.parser")
            desc = soup.select_one(".event-description")
            if desc:
                intro = _clean_text(desc.get_text(" ", strip=True), limit=420)

            free_dom_bonuses: list[str] = []
            for bl in soup.select(".bonus-list"):
                if _PAID_HEADING_RE.search(_bonus_list_heading_text(bl)):
                    continue
                for el in bl.select(".bonus-text"):
                    txt = _unescape_clean(el.get_text(" ", strip=True))
                    if txt:
                        free_dom_bonuses.append(txt)
            dom_bonuses = _dedupe_keep_order(free_dom_bonuses, 4)
            dom_spawns = _dedupe_keep_order(
                [_unescape_clean(el.get_text(" ", strip=True)) for el in soup.select(".pkmn-list .pkmn-name")],
                8,
            )
            if dom_bonuses and not any(b.startswith("Bonuses:") for b in bullets):
                bullets.append("Bonuses: " + "; ".join(dom_bonuses))
            if dom_spawns and not any(b.startswith("Featured Pokémon:") for b in bullets):
                bullets.append("Featured Pokémon: " + ", ".join(dom_spawns))

            html_banner, html_mons, html_status, html_note = parse_leekduck_visuals_html(
                raw_html,
                base_url=item.url,
            )
        except Exception as exc:
            LOGGER.warning("[Enricher LeekDuck] Sin detalle extra (%s).", exc)

    ev_bonuses, feat_attack = extract_leekduck_bonuses_and_attack(soup, ev_data)
    ticket_price, paid_bonuses = extract_leekduck_ticket_bonuses(soup)

    banner, mons, shiny_status, shiny_note = _merge_visual_metadata(
        html_banner,
        html_mons,
        html_status,
        html_note,
        sd_banner or item.banner_image_url,
        sd_mons,
        sd_status,
        sd_note,
    )
    return (
        intro,
        bullets,
        banner,
        mons,
        shiny_status,
        shiny_note,
        tuple(ev_bonuses),
        ticket_price,
        tuple(paid_bonuses),
        feat_attack,
    )


def _enrich_pogolive_es(session: requests.Session, item: AlertItem) -> tuple[str | None, str | None]:
    """Extrae el primer párrafo útil y el banner oficial og:image de Pokémon GO Live."""
    intro: str | None = None
    banner: str | None = None
    try:
        raw_html = fetch_text_safe(session, item.url)
        soup = BeautifulSoup(raw_html, "html.parser")
        og = soup.select_one('meta[property="og:image"]')
        if og and og.get("content"):
            banner = _normalize_img_url(og.get("content"), base_url=item.url) or None
        for p in soup.select("main p, article p"):
            txt = " ".join(p.get_text(" ", strip=True).split())
            lower = txt.lower()
            if any(bad in lower for bad in ("cookie", "privacidad", "niantic", "©")):
                continue
            if (len(txt) >= 45 and "entrenadores" in lower) or len(txt) >= 65:
                intro = _clean_text(txt, limit=420)
                break
    except Exception as exc:
        LOGGER.warning("[Enricher POGO Live] Sin detalle extra (%s).", exc)
    return intro, banner


def enrich_alert_item(
    session: requests.Session,
    item: AlertItem,
    events_cache: dict[str, dict[str, Any]] | None = None,
) -> AlertItem:
    """Enriquece alertas de eventos/noticias con misiones, spawns, bonus, sprites Pokémon y Shiny."""
    if item.kind == "code":
        return item

    cache = events_cache if events_cache is not None else {}
    intro: str | None = None
    bullets: list[str] = []
    banner_url: str | None = item.banner_image_url
    featured_mons: tuple[FeaturedPokemon, ...] = item.featured_pokemon
    shiny_status: ShinyStatus = item.shiny_status
    shiny_note: str | None = item.shiny_note
    event_bonuses: tuple[str, ...] = item.event_bonuses
    paid_ticket_price: str | None = item.paid_ticket_price
    paid_ticket_bonuses: tuple[str, ...] = item.paid_ticket_bonuses
    featured_attack: str | None = item.featured_attack
    starts_on: str | None = item.starts_on
    expires_at: str | None = item.expires_at
    schedule_label: str | None = item.schedule_label

    try:
        if "serebii.net" in item.url:
            raw_html = fetch_text_safe(session, item.url)
            intro, bullets = parse_serebii_detail_html(raw_html)
            if item.game == "pogo":
                sb, sm, ss, sn = extract_serebii_visuals_html(raw_html, base_url=item.url)
                banner_url, featured_mons, shiny_status, shiny_note = _merge_visual_metadata(
                    sb, sm, ss, sn, banner_url, list(featured_mons), shiny_status, shiny_note
                )
                for b in bullets:
                    if b.startswith("Bonuses:"):
                        event_bonuses = tuple(
                            seg.strip() for seg in b.split(":", 1)[1].split(";") if seg.strip()
                        )[:6]
                        break
            elif item.game == "tcgp":
                tb, tm = extract_serebii_tcgp_visuals_html(raw_html, base_url=item.url)
                banner_url = tb or banner_url
                if tm:
                    featured_mons = tuple(tm)
        elif item.uid.startswith("scrapedduck:"):
            (
                intro,
                bullets,
                banner_url,
                featured_mons,
                shiny_status,
                shiny_note,
                event_bonuses,
                paid_ticket_price,
                paid_ticket_bonuses,
                featured_attack,
            ) = _enrich_scrapedduck(session, item, cache)
        elif "ptcgpocket.gg" in item.url:
            raw_html = fetch_text_safe(session, item.url)
            intro, bullets = parse_ptcgpocket_detail_html(raw_html)
            tb, tm = extract_ptcgpocket_visuals_html(raw_html, base_url=item.url)
            banner_url = tb or banner_url
            if tm:
                featured_mons = tuple(tm)
            p_start, p_end, p_sched = extract_ptcgpocket_event_period_html(raw_html)
            if p_start:
                starts_on = p_start
            if p_start and p_end:
                expires_at = f"{p_start} al {p_end}"
            elif p_end:
                expires_at = p_end
            if p_sched:
                schedule_label = p_sched
        elif "pokemongolive.com" in item.url:
            intro, pg_banner = _enrich_pogolive_es(session, item)
            banner_url = pg_banner or banner_url
    except Exception as exc:
        LOGGER.warning("[Enricher] Sin detalle extra para %s: %s", item.uid, exc)

    deck_url = item.deck_guide_url
    deck_title = item.deck_guide_title
    if item.game == "tcgp":
        deck_url, deck_title = find_tcgp_deck_guide(session, item)

    return replace(
        item,
        summary=intro or item.summary,
        guide_bullets=tuple(bullets[:4]),
        deck_guide_url=deck_url,
        deck_guide_title=deck_title,
        starts_on=starts_on,
        expires_at=expires_at,
        schedule_label=schedule_label,
        banner_image_url=banner_url,
        featured_pokemon=featured_mons,
        shiny_status=shiny_status,
        shiny_note=shiny_note,
        event_bonuses=event_bonuses,
        paid_ticket_price=paid_ticket_price,
        paid_ticket_bonuses=paid_ticket_bonuses,
        featured_attack=featured_attack,
    )
