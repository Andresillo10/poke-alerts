"""Misiones de Campo (Field Research) de Pokémon GO con cruce PoGoAPI Shinies y tarjeta AE-1."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import html
import io
import logging
from pathlib import Path
import re
from typing import Any

from PIL import Image, ImageDraw, ImageOps
import requests

from src.card_renderer import _clean_for_pillow, _draw_pill, _load_font, _wrap_text, apply_ck10_watermark
from src.config import CK10_SIGNATURE, DASHBOARD_FILTERS_URL, DASHBOARD_PUBLIC_URL, REQUEST_TIMEOUT_SEC, TELEGRAM_CAPTION_LIMIT

LOGGER = logging.getLogger(__name__)

SCRAPEDDUCK_RESEARCH_URL = "https://raw.githubusercontent.com/bigfoott/ScrapedDuck/data/research.json"
POGOAPI_SHINY_URL = "https://pogoapi.net/api/v1/shiny_pokemon.json"
_COT_TZ = timezone(timedelta(hours=-5))

_MONTH_ES_SHORT = {
    1: "ENE", 2: "FEB", 3: "MAR", 4: "ABR", 5: "MAY", 6: "JUN",
    7: "JUL", 8: "AGO", 9: "SEP", 10: "OCT", 11: "NOV", 12: "DIC",
}


@dataclass(frozen=True)
class ResearchReward:
    """Recompensa Pokémon de una Misión de Campo con PC 100% IV y Shiny verificado."""

    name_es: str
    raw_name: str
    image_url: str
    cp_max: int | None
    can_be_shiny: bool


@dataclass(frozen=True)
class ResearchTask:
    """Misión de Campo traducida al español latinoamericano."""

    text_es: str
    raw_text: str
    rewards: tuple[ResearchReward, ...]


def translate_research_mon_es(name: str) -> str:
    """Traduce formas regionales y disfraces comunes de Pokémon al español LATAM."""
    n = (name or "").strip()
    n = re.sub(r"^Alolan\s+(.+)$", r"\1 de Alola", n, flags=re.I)
    n = re.sub(r"^Galarian\s+(.+)$", r"\1 de Galar", n, flags=re.I)
    n = re.sub(r"^Hisuian\s+(.+)$", r"\1 de Hisui", n, flags=re.I)
    n = re.sub(r"^Paldean\s+(.+)$", r"\1 de Paldea", n, flags=re.I)
    n = re.sub(r"\s+wearing a holiday ribbon$", " (Festivo)", n, flags=re.I)
    n = re.sub(r"\s+wearing a holiday attire$", " (Festivo)", n, flags=re.I)
    n = re.sub(r"\s+wearing a.*$", " (Evento)", n, flags=re.I)
    return n


def translate_research_task_es(raw_html: str) -> str:
    """Traduce el texto de una Misión de Campo de Pokémon GO al español LATAM."""
    txt = re.sub(r"<[^>]+>", "", raw_html or "").strip()
    reps = [
        (r"^Catch (\d+) Ice-type Pokémon", r"Atrapa \1 Pokémon tipo Hielo"),
        (r"^Catch (\d+) Fire-type Pokémon", r"Atrapa \1 Pokémon tipo Fuego"),
        (r"^Catch (\d+) Water-type Pokémon", r"Atrapa \1 Pokémon tipo Agua"),
        (r"^Catch (\d+) Grass-type Pokémon", r"Atrapa \1 Pokémon tipo Planta"),
        (r"^Catch (\d+) Electric-type Pokémon", r"Atrapa \1 Pokémon tipo Eléctrico"),
        (r"^Catch (\d+) Dark-type Pokémon", r"Atrapa \1 Pokémon tipo Siniestro"),
        (r"^Catch (\d+) Fairy-type Pokémon", r"Atrapa \1 Pokémon tipo Hada"),
        (r"^Catch (\d+) Dragon-type Pokémon", r"Atrapa \1 Pokémon tipo Dragón"),
        (r"^Catch a Dragon-type Pokémon", "Atrapa 1 Pokémon tipo Dragón"),
        (r"^Catch (\d+) Normal-type Pokémon", r"Atrapa \1 Pokémon tipo Normal"),
        (r"^Catch (\d+) Flying-type Pokémon", r"Atrapa \1 Pokémon tipo Volador"),
        (r"^Catch (\d+) Pokémon with Weather Boost", r"Atrapa \1 Pokémon con clima"),
        (r"^Catch (\d+) different species of Pokémon", r"Atrapa \1 especies distintas"),
        (r"^Catch (\d+) Pokémon", r"Atrapa \1 Pokémon"),
        (r"^Spin (\d+) PokéStops or Gyms", r"Gira \1 Poképaradas o Gimnasios"),
        (r"^Win a raid", "Gana 1 incursión"),
        (r"^Win (\d+) raids?", r"Gana \1 incursiones"),
        (r"^Win a (\d+)-star or higher raid", r"Gana 1 incursión de \1★ o más"),
        (r"^Send (\d+) Gifts? to friends", r"Envía \1 regalos a amigos"),
        (r"^Send (\d+) Gifts? and add a sticker to each", r"Envía \1 regalos con calcomanía"),
        (r"^Open (\d+) Gifts?", r"Abre \1 regalos"),
        (r"^Hatch an Egg", "Eclosiona 1 Huevo"),
        (r"^Hatch (\d+) Eggs?", r"Eclosiona \1 Huevos"),
        (r"^Power up Pokémon (\d+) times?", r"Da más poder a Pokémon \1 veces"),
        (r"^Make (\d+) Great Throws?", r"Haz \1 Grandes lanzamientos"),
        (r"^Make (\d+) Nice Throws?", r"Haz \1 Buenos lanzamientos"),
        (r"^Make (\d+) Excellent Throws?", r"Haz \1 Lanzamientos excelentes"),
        (r"^Make (\d+) Curveball Throws?", r"Haz \1 lanzamientos curvos"),
        (r"^Explore (\d+) km", r"Explora \1 km"),
        (r"^Trade a Pokémon", "Intercambia 1 Pokémon"),
        (r"^Evolve a Pokémon", "Evoluciona 1 Pokémon"),
        (r"^Defeat (\d+) Team GO Rocket Grunts?", r"Derrota a \1 reclutas Rocket"),
    ]
    for pat, repl in reps:
        txt = re.sub(pat, repl, txt, flags=re.I)
    return txt


def fetch_released_shiny_names(session: requests.Session) -> set[str]:
    """Obtiene el conjunto de nombres base de Pokémon con versión Shiny liberada (PoGoAPI)."""
    try:
        resp = session.get(POGOAPI_SHINY_URL, timeout=REQUEST_TIMEOUT_SEC)
        if not resp.ok:
            return set()
        raw = resp.json()
        if not isinstance(raw, dict):
            return set()
        return {
            str(entry["name"]).strip().lower()
            for entry in raw.values()
            if isinstance(entry, dict) and entry.get("name")
        }
    except Exception as exc:
        LOGGER.warning("[FieldResearch] No se pudo consultar PoGoAPI Shinies: %s", exc)
        return set()


def is_shiny_released(mon_name: str, shiny_names: set[str]) -> bool:
    """Determina si un Pokémon (incluyendo formas regionales o disfraces) tiene Shiny liberado."""
    low = (mon_name or "").strip().lower()
    if not low or not shiny_names:
        return False
    if low in shiny_names:
        return True
    base = re.sub(r"^(alolan|galarian|hisuian|paldean)\s+", "", low)
    base = re.sub(r"\s+(wearing|with|in|costume).*$", "", base).strip()
    return base in shiny_names


def fetch_featured_field_research(
    session: requests.Session,
    *,
    limit: int = 5,
    shiny_names: set[str] | None = None,
) -> list[ResearchTask]:
    """Descarga research.json de ScrapedDuck, cruza Shinies reales y selecciona las misiones clave."""
    resp = session.get(SCRAPEDDUCK_RESEARCH_URL, timeout=REQUEST_TIMEOUT_SEC)
    resp.raise_for_status()
    raw_tasks = resp.json()
    if not isinstance(raw_tasks, list):
        return []

    sh_set = shiny_names if shiny_names is not None else fetch_released_shiny_names(session)
    return select_featured_research_tasks(raw_tasks, shiny_names=sh_set, limit=limit)


def select_featured_research_tasks(
    raw_tasks: list[dict[str, Any]],
    *,
    shiny_names: set[str],
    limit: int = 5,
) -> list[ResearchTask]:
    """Deduplica y prioriza las 5 misiones más relevantes (evento/regalos/incursiones/temporada)."""
    priority_keywords = (
        "send 5 gifts",
        "send 3 gifts",
        "win a raid",
        "win 2 raids",
        "catch 10 ice-type",
        "spin 10 pokéstops",
        "catch a dragon",
        "hatch",
        "weather boost",
        "excellent",
    )
    seen_texts: set[str] = set()
    ordered_raw: list[dict[str, Any]] = []

    for kw in priority_keywords:
        for t in raw_tasks:
            raw_txt = re.sub(r"<[^>]+>", "", str(t.get("text") or "")).strip()
            low = raw_txt.lower()
            if kw in low and low not in seen_texts and t.get("rewards"):
                seen_texts.add(low)
                ordered_raw.append(t)
                break
        if len(ordered_raw) >= limit:
            break

    if len(ordered_raw) < limit:
        for t in raw_tasks:
            raw_txt = re.sub(r"<[^>]+>", "", str(t.get("text") or "")).strip()
            low = raw_txt.lower()
            if low and low not in seen_texts and t.get("rewards"):
                seen_texts.add(low)
                ordered_raw.append(t)
                if len(ordered_raw) >= limit:
                    break

    result: list[ResearchTask] = []
    for t in ordered_raw[:limit]:
        raw_txt = re.sub(r"<[^>]+>", "", str(t.get("text") or "")).strip()
        rewards: list[ResearchReward] = []
        for r in (t.get("rewards") or [])[:4]:
            r_name = str(r.get("name") or "").strip()
            if not r_name:
                continue
            cp_raw = (r.get("combatPower") or {}).get("max")
            cp_max = int(cp_raw) if cp_raw else None
            can_sh = bool(r.get("canBeShiny")) or is_shiny_released(r_name, shiny_names)
            rewards.append(
                ResearchReward(
                    name_es=translate_research_mon_es(r_name),
                    raw_name=r_name,
                    image_url=str(r.get("image") or "").strip(),
                    cp_max=cp_max,
                    can_be_shiny=can_sh,
                )
            )
        if rewards:
            result.append(
                ResearchTask(
                    text_es=translate_research_task_es(raw_txt),
                    raw_text=raw_txt,
                    rewards=tuple(rewards),
                )
            )
    return result


def compute_field_research_hash(tasks: list[ResearchTask]) -> str:
    """Genera huella estable de las misiones activas para disparar alerta solo si cambian."""
    sig = "|".join(
        f"{t.raw_text.lower()}:{','.join(r.raw_name.lower() for r in t.rewards)}"
        for t in tasks
    )
    return hashlib.sha256(sig.encode("utf-8")).hexdigest()[:16]


def should_send_monday_field_research(
    state: dict[str, Any],
    *,
    now_utc: datetime | None = None,
) -> tuple[bool, str]:
    """Dispara recordatorio semanal de Misiones de Campo los lunes a partir de las 08:00 COT."""
    ref_utc = now_utc or datetime.now(timezone.utc)
    now_cot = ref_utc.astimezone(_COT_TZ)
    iso = now_cot.isocalendar()
    week_key = f"{iso.year}-W{iso.week:02d}"
    if now_cot.weekday() == 0 and now_cot.hour >= 8:
        if state.get("last_field_research_monday_week") != week_key:
            return True, week_key
    return False, week_key


def _draw_vgrad(img: Image.Image, c1: tuple[int, int, int], c2: tuple[int, int, int], y0: int, y1: int) -> None:
    d = ImageDraw.Draw(img)
    span = max(1, y1 - y0)
    for y in range(y0, y1):
        t = (y - y0) / span
        col = tuple(int(c1[i] + (c2[i] - c1[i]) * t) for i in range(3))
        d.line((0, y, img.width, y), fill=col)


def _download_sprites(
    tasks: list[ResearchTask],
    session: requests.Session | None,
) -> dict[str, Image.Image]:
    sprites: dict[str, Image.Image] = {}
    if session is None:
        return sprites
    for t in tasks:
        for r in t.rewards:
            if r.image_url and r.image_url not in sprites:
                try:
                    sr = session.get(r.image_url, timeout=8)
                    if sr.ok:
                        sprites[r.image_url] = Image.open(io.BytesIO(sr.content)).convert("RGBA")
                except Exception:
                    pass
    return sprites


def _paste_sprite(img: Image.Image, sprites: dict[str, Image.Image], url: str, cx: int, cy: int, size: int) -> None:
    sp = sprites.get(url)
    if not sp:
        return
    copy = sp.copy()
    copy.thumbnail((size, size), Image.Resampling.LANCZOS)
    img.paste(copy, (cx - copy.width // 2, cy - copy.height // 2), copy)


def _draw_shiny_dot(draw: ImageDraw.ImageDraw, x: int, y: int, radius: int = 11) -> None:
    """Dibuja el punto dorado con estrellita en la esquina para indicar Shiny liberado."""
    draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill="#FACC15", outline="#422006", width=2)
    draw.text((x - 5, y - 9), "*", font=_load_font("bold", 18), fill="#422006")


def resolve_active_research_window(catalog_events: list[dict[str, Any]] | None = None) -> str:
    """Extrae el rango exacto de fechas y horas del evento principal activo de Pokémon GO."""
    if catalog_events:
        skip_words = ("incursiones", "megaincursiones", "liga ", "copa ", "lunes max", "hora destacada", "hora de incursiones")
        for ev in catalog_events:
            if ev.get("game") != "pogo" or ev.get("kind") != "event" or ev.get("status") != "activo":
                continue
            title_low = str(ev.get("title") or "").lower()
            sched = str(ev.get("schedule_label") or "").strip()
            if sched and "del " in sched.lower() and not any(w in title_low for w in skip_words):
                return sched
    now_cot = datetime.now(timezone.utc).astimezone(_COT_TZ)
    return f"Rotación activa • {_MONTH_ES_SHORT[now_cot.month]} {now_cot.year}"


def render_field_research_card_ae1(
    tasks: list[ResearchTask],
    output_path: Path,
    *,
    duration_label: str = "",
    session: requests.Session | None = None,
) -> Path:
    """Renderiza la infografía oficial AE-1 (Hero Bento) de Misiones de Campo Pokémon GO."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    sprites = _download_sprites(tasks, session)

    now_cot = datetime.now(timezone.utc).astimezone(_COT_TZ)
    dur_pill = duration_label or f"Rotación activa • {_MONTH_ES_SHORT[now_cot.month]} {now_cot.year}"

    W, H = 1080, 1300
    img = Image.new("RGB", (W, H), "#090D16")
    draw = ImageDraw.Draw(img)

    # Cabecera Hero (Diseño A con fondo oficial Pokémon + Pokéball translúcida + degradado cinematográfico)
    _draw_vgrad(img, (24, 58, 118), (9, 13, 22), 0, 275)
    hero_bg_url = "https://cdn.leekduck.com/assets/img/events/events-default.jpg"
    if session is not None:
        try:
            bg_resp = session.get(hero_bg_url, timeout=8)
            if bg_resp.ok:
                bg_im = Image.open(io.BytesIO(bg_resp.content)).convert("RGBA")
                bg_im = ImageOps.fit(bg_im, (W, 275), method=Image.Resampling.LANCZOS)
                # Oscurece y funde suavemente hacia #090D16 abajo para máxima legibilidad
                overlay = Image.new("RGBA", (W, 275), (9, 13, 22, 0))
                od = ImageDraw.Draw(overlay)
                for y_line in range(275):
                    alpha = int(115 + (255 - 115) * (y_line / 274.0) ** 1.35)
                    od.line((0, y_line, W, y_line), fill=(9, 13, 22, min(255, alpha)))
                bg_comp = Image.alpha_composite(bg_im, overlay).convert("RGB")
                img.paste(bg_comp, (0, 0))
        except Exception:
            pass

    # Pokéball geométrica sutil de fondo + esfera luminosa Hero
    pb_overlay = Image.new("RGBA", (W, 275), (0, 0, 0, 0))
    pbd = ImageDraw.Draw(pb_overlay)
    pbd.ellipse((460, -70, 740, 210), outline=(56, 189, 248, 36), width=14)
    pbd.line((460, 70, 740, 70), fill=(56, 189, 248, 36), width=12)
    pbd.ellipse((568, 38, 632, 102), fill=(9, 13, 22, 140), outline=(56, 189, 248, 48), width=10)
    pbd.ellipse((690, -45, 1130, 320), fill=(21, 43, 84, 175))
    pbd.ellipse((745, 5, 1075, 275), outline=(56, 189, 248, 220), width=3)
    img.paste(Image.alpha_composite(img.crop((0, 0, W, 275)).convert("RGBA"), pb_overlay).convert("RGB"), (0, 0))

    # Sprites protagonistas flotantes en la esfera Hero
    hero_urls: list[str] = []
    for t in tasks[:3]:
        if t.rewards and t.rewards[0].image_url:
            hero_urls.append(t.rewards[0].image_url)
    if len(hero_urls) >= 1:
        _paste_sprite(img, sprites, hero_urls[0], 815, 140, 145)
    if len(hero_urls) >= 2:
        _paste_sprite(img, sprites, hero_urls[1], 955, 152, 145)
    if len(hero_urls) >= 3:
        _paste_sprite(img, sprites, hero_urls[2], 885, 200, 105)

    badge_f = _load_font("bold", 17)
    _draw_pill(draw, 40, 32, "POKÉMON GO", "#38BDF8", "#082F49", badge_f)
    _draw_pill(draw, 200, 32, "MISIONES DE CAMPO", "#FACC15", "#422006", badge_f)

    draw.text((40, 76), "MISIONES", font=_load_font("bold", 52), fill="#FFFFFF")
    draw.text((40, 130), "DE CAMPO", font=_load_font("bold", 52), fill="#38BDF8")
    # Franja destacada con fecha y hora exacta de inicio y fin
    dur_clean = _clean_for_pillow(dur_pill)
    dur_f = _load_font("bold", 17)
    dur_line = _wrap_text(draw, f"Horario: {dur_clean}", dur_f, 650, 1)[0]
    dur_w = int(draw.textlength(dur_line, font=dur_f)) + 28
    draw.rounded_rectangle((40, 194, 40 + dur_w, 226), radius=10, fill="#422006", outline="#FACC15", width=2)
    draw.text((54, 199), dur_line, font=dur_f, fill="#FDE047")
    draw.text(
        (40, 236),
        "Gira Poképaradas (fotodiscos) • Borde y punto dorado = Shiny liberado",
        font=_load_font("regular", 18),
        fill="#CBD5E1",
    )

    # Fila 1 Bento: Izquierda (Misión Estrella) + Derecha (Incursión / #2)
    if len(tasks) >= 1:
        t0 = tasks[0]
        draw.rounded_rectangle((36, 276, 616, 650), radius=26, fill="#1E1B4B", outline="#6366F1", width=3)
        _draw_pill(draw, 58, 298, "MISIÓN ESTRELLA", "#FACC15", "#422006", _load_font("bold", 16))
        t0_line = _wrap_text(draw, _clean_for_pillow(t0.text_es), _load_font("bold", 26), 535, 1)[0]
        draw.text((58, 340), t0_line, font=_load_font("bold", 26), fill="#FFFFFF")
        for ri, r in enumerate(t0.rewards[:2]):
            bx = 58 + ri * 268
            border = "#FACC15" if r.can_be_shiny else "#334155"
            draw.rounded_rectangle((bx, 386, bx + 248, 624), radius=20, fill="#0F172A", outline=border, width=3 if r.can_be_shiny else 2)
            _paste_sprite(img, sprites, r.image_url, bx + 124, 472, 124)
            if r.can_be_shiny:
                _draw_shiny_dot(draw, bx + 226, 408, radius=12)
            draw.text((bx + 18, 546), _wrap_text(draw, _clean_for_pillow(r.name_es), _load_font("bold", 18), 212, 1)[0], font=_load_font("bold", 18), fill="#FFFFFF")
            if r.cp_max:
                draw.text((bx + 18, 576), f"PC 100% IV: {r.cp_max}", font=_load_font("bold", 16), fill="#38BDF8")

    if len(tasks) >= 2:
        t1 = tasks[1]
        draw.rounded_rectangle((636, 276, W - 36, 650), radius=26, fill="#172554", outline="#38BDF8", width=3)
        _draw_pill(draw, 658, 298, "DESTACADA", "#38BDF8", "#082F49", _load_font("bold", 16))
        t1_line = _wrap_text(draw, _clean_for_pillow(t1.text_es), _load_font("bold", 25), 360, 1)[0]
        draw.text((658, 340), t1_line, font=_load_font("bold", 25), fill="#FFFFFF")
        ry = 386
        for r in t1.rewards[:3]:
            border = "#FACC15" if r.can_be_shiny else "#334155"
            draw.rounded_rectangle((658, ry, W - 58, ry + 76), radius=16, fill="#0B1324", outline=border, width=3 if r.can_be_shiny else 2)
            _paste_sprite(img, sprites, r.image_url, 698, ry + 38, 60)
            if r.can_be_shiny:
                _draw_shiny_dot(draw, W - 76, ry + 18, radius=10)
            draw.text((738, ry + 14), _wrap_text(draw, _clean_for_pillow(r.name_es), _load_font("bold", 17), 220, 1)[0], font=_load_font("bold", 17), fill="#FFFFFF")
            if r.cp_max:
                draw.text((738, ry + 42), f"PC 100% IV: {r.cp_max}", font=_load_font("bold", 15), fill="#38BDF8")
            ry += 84

    # Fila 2 Bento: 3 columnas modulares
    bw = (W - 72 - 32) // 3
    cols = [("#064E3B", "#34D399"), ("#3B0764", "#C084FC"), ("#451A03", "#F59E0B")]
    for bi, t in enumerate(tasks[2:5]):
        bx = 36 + bi * (bw + 16)
        bg_c, out_c = cols[bi % len(cols)]
        draw.rounded_rectangle((bx, 670, bx + bw, 1218), radius=26, fill=bg_c, outline=out_c, width=2)
        lines = _wrap_text(draw, _clean_for_pillow(t.text_es), _load_font("bold", 20), bw - 36, 2)
        for li, ln in enumerate(lines):
            draw.text((bx + 20, 692 + li * 26), ln, font=_load_font("bold", 20), fill="#FFFFFF")
        ry = 764
        for r in t.rewards[:3]:
            border = "#FACC15" if r.can_be_shiny else "#334155"
            draw.rounded_rectangle((bx + 16, ry, bx + bw - 16, ry + 132), radius=18, fill="#090D16", outline=border, width=3 if r.can_be_shiny else 2)
            _paste_sprite(img, sprites, r.image_url, bx + 64, ry + 66, 76)
            if r.can_be_shiny:
                _draw_shiny_dot(draw, bx + bw - 34, ry + 20, radius=10)
            draw.text((bx + 112, ry + 32), _wrap_text(draw, _clean_for_pillow(r.name_es), _load_font("bold", 16), bw - 148, 1)[0], font=_load_font("bold", 16), fill="#FFFFFF")
            if r.cp_max:
                draw.text((bx + 112, ry + 66), f"100% IV: {r.cp_max}", font=_load_font("bold", 15), fill="#38BDF8")
            ry += 144

    # Pie informativo
    draw.line((36, H - 64, W - 36, H - 64), fill="#334155", width=2)
    draw.text((40, H - 48), "Fuentes en vivo: ScrapedDuck + PoGoAPI Shinies • PC a Nivel 15", font=_load_font("regular", 18), fill="#94A3B8")
    rt = CK10_SIGNATURE
    rw = draw.textlength(rt, font=_load_font("bold", 18))
    draw.text((W - 40 - rw, H - 48), rt, font=_load_font("bold", 18), fill="#38BDF8")

    apply_ck10_watermark(img).save(output_path, format="PNG", optimize=True)
    return output_path


def build_field_research_caption(
    tasks: list[ResearchTask],
    *,
    duration_label: str = "Rotación activa actual (cambia al iniciar/terminar cada evento o mes)",
) -> tuple[str, dict[str, list[list[dict[str, str]]]]]:
    """Construye el mensaje HTML corto (<=1024) para Telegram con instrucciones de fotodiscos y duración."""
    lines = [
        "⚡ <b>Pokémon GO</b> • 🔎 <b>Misiones de Campo Activas</b>",
        f"🗓️ <b>Vigencia:</b> {html.escape(duration_label)}",
        "<blockquote>🧭 <b>Cómo activarlas:</b> Gira fotodiscos de Poképaradas (si ya tienes 3 misiones, borra una para recibir nuevas). El <b>borde y punto dorado</b> en la imagen indica que su versión <b>Shiny está liberada</b>.</blockquote>",
        "🎯 <b>Destacadas hoy:</b>",
    ]
    for t in tasks[:5]:
        mons = ", ".join(r.name_es for r in t.rewards[:3])
        lines.append(f"• <b>{html.escape(t.text_es)}:</b> {html.escape(mons)}")

    rows: list[list[dict[str, str]]] = []
    if DASHBOARD_FILTERS_URL:
        rows.append([{"text": "🛠️ Enciclopedia de Filtros GO", "url": DASHBOARD_FILTERS_URL}])
    if DASHBOARD_PUBLIC_URL:
        rows.append([{"text": "🌐 Ver eventos y Panel Web", "url": DASHBOARD_PUBLIC_URL}])
    return "\n".join(lines)[:TELEGRAM_CAPTION_LIMIT], {"inline_keyboard": rows}
