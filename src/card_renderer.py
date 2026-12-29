"""Generador determinista de tarjetas gráficas e infografías PNG Pokémon con Pillow."""

from __future__ import annotations

from io import BytesIO
import logging
import os
from pathlib import Path
import requests
from PIL import Image, ImageDraw, ImageFont, ImageOps

from src.config import CK10_SIGNATURE, GAME_LABELS, HTTP_HEADERS, KIND_LABELS
from src.event_guide import (
    build_event_action_guide,
    classify_event_activities,
    extract_event_milestones,
)
from src.glossary import format_usd_to_cop_colombia
from src.models import AlertItem, FeaturedPokemon, format_item_dates_es

LOGGER = logging.getLogger(__name__)
_IMG_CACHE: dict[str, bytes | None] = {}


def _clean_for_pillow(text: str) -> str:
    """Limpia emojis y glifos no soportados por Segoe UI / DejaVuSans, preservando acentos y →."""
    raw = (text or "").replace("➔", "→").replace("★", "*").replace("☆", "*")
    out_chars: list[str] = []
    for ch in raw:
        cp = ord(ch)
        if cp > 0xFFFF or cp in (0xFE0F, 0x200D):
            continue
        if (0x2300 <= cp <= 0x23FF) or (0x2600 <= cp <= 0x27BF) or (0x2B00 <= cp <= 0x2BFF):
            continue
        out_chars.append(ch)
    return " ".join("".join(out_chars).split())


CARD_WIDTH = 1080
CARD_HEIGHT = 600
PADDING = 52

_THEMES: dict[tuple[str, str], dict[str, str]] = {
    ("pogo", "code"): {
        "bg": "#0B1324",
        "panel": "#131F38",
        "panel_inner": "#0C1527",
        "watermark": "#1B2C4D",
        "accent": "#22C55E",
        "highlight": "#FACC15",
        "text": "#F8FAFC",
        "muted": "#CBD5E1",
        "badge_text": "#052E16",
    },
    ("pogo", "event"): {
        "bg": "#0B1324",
        "panel": "#131F38",
        "panel_inner": "#0C1527",
        "watermark": "#1B2C4D",
        "accent": "#38BDF8",
        "highlight": "#FACC15",
        "text": "#F8FAFC",
        "muted": "#CBD5E1",
        "badge_text": "#082F49",
    },
    ("pogo", "news"): {
        "bg": "#0B1324",
        "panel": "#131F38",
        "panel_inner": "#0C1527",
        "watermark": "#1B2C4D",
        "accent": "#818CF8",
        "highlight": "#FDE047",
        "text": "#F8FAFC",
        "muted": "#CBD5E1",
        "badge_text": "#1E1B4B",
    },
    ("tcgp", "code"): {
        "bg": "#150E2E",
        "panel": "#201744",
        "panel_inner": "#160F31",
        "watermark": "#2D215C",
        "accent": "#FBBF24",
        "highlight": "#FDE047",
        "text": "#FAF5FF",
        "muted": "#DDD6FE",
        "badge_text": "#451A03",
    },
    ("tcgp", "event"): {
        "bg": "#150E2E",
        "panel": "#201744",
        "panel_inner": "#160F31",
        "watermark": "#2D215C",
        "accent": "#A78BFA",
        "highlight": "#FBBF24",
        "text": "#FAF5FF",
        "muted": "#DDD6FE",
        "badge_text": "#2E1065",
    },
}

_FONT_CANDIDATES = {
    "bold": [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        os.path.join(os.environ.get("WINDIR", "C:\\Windows"), "Fonts", "segoeuib.ttf"),
        os.path.join(os.environ.get("WINDIR", "C:\\Windows"), "Fonts", "arialbd.ttf"),
    ],
    "regular": [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        os.path.join(os.environ.get("WINDIR", "C:\\Windows"), "Fonts", "segoeui.ttf"),
        os.path.join(os.environ.get("WINDIR", "C:\\Windows"), "Fonts", "arial.ttf"),
    ],
    "mono": [
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationMono-Bold.ttf",
        os.path.join(os.environ.get("WINDIR", "C:\\Windows"), "Fonts", "consolab.ttf"),
        os.path.join(os.environ.get("WINDIR", "C:\\Windows"), "Fonts", "arialbd.ttf"),
    ],
}


def _load_font(weight: str, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Carga una fuente TTF multiplataforma (Linux/Windows) con fallback seguro."""
    for path in _FONT_CANDIDATES.get(weight, []):
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default(size=size)


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
    max_width: int,
    max_lines: int,
) -> list[str]:
    """Ajusta texto al ancho máximo en píxeles truncando con puntos suspensivos."""
    words = text.split()
    if not words:
        return []

    lines: list[str] = []
    current = words[0]
    for word in words[1:]:
        candidate = f"{current} {word}"
        if draw.textlength(candidate, font=font) <= max_width:
            current = candidate
        else:
            lines.append(current)
            current = word
            if len(lines) == max_lines:
                break

    if len(lines) < max_lines:
        lines.append(current)

    if len(lines) == max_lines and " ".join(lines).split() != words:
        last = lines[-1]
        while last and draw.textlength(last + "...", font=font) > max_width:
            last = last[:-1].rstrip()
        lines[-1] = (last + "...") if last else "..."
    return lines


def _fit_single_line_font(
    draw: ImageDraw.ImageDraw,
    text: str,
    weight: str,
    max_width: int,
    start_size: int = 38,
    min_size: int = 20,
) -> ImageFont.ImageFont:
    """Reduce progresivamente la fuente para que un código largo nunca se desborde."""
    for size in range(start_size, min_size - 1, -2):
        font = _load_font(weight, size)
        if draw.textlength(text, font=font) <= max_width:
            return font
    return _load_font(weight, min_size)


def _fetch_remote_image(url: str | None, *, session: requests.Session | None = None, timeout: float = 6.0) -> Image.Image | None:
    """Descarga una imagen remota con caché en memoria y fallback silencioso si no hay red."""
    if not url or not url.startswith(("http://", "https://")):
        return None
    if url in _IMG_CACHE:
        cached = _IMG_CACHE[url]
        if not cached:
            return None
        try:
            return Image.open(BytesIO(cached)).convert("RGBA")
        except Exception:
            return None

    try:
        requester = session or requests
        resp = requester.get(url, headers=HTTP_HEADERS, timeout=timeout)
        if resp.ok and resp.content and len(resp.content) > 150:
            img = Image.open(BytesIO(resp.content)).convert("RGBA")
            if len(_IMG_CACHE) < 120:
                _IMG_CACHE[url] = resp.content
            return img
    except Exception as exc:
        LOGGER.debug("[CardImg] Sin imagen remota %s (%s).", url, exc)
    _IMG_CACHE[url] = None
    return None


def _draw_four_point_star(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    outer_r: float,
    inner_r: float,
    fill: str,
) -> None:
    """Dibuja un destello de 4 puntas nítido (ícono oficial Shiny de Pokémon GO)."""
    pts = [
        (cx, cy - outer_r),
        (cx + inner_r, cy - inner_r),
        (cx + outer_r, cy),
        (cx + inner_r, cy + inner_r),
        (cx, cy + outer_r),
        (cx - inner_r, cy + inner_r),
        (cx - outer_r, cy),
        (cx - inner_r, cy - inner_r),
    ]
    draw.polygon(pts, fill=fill)


def _draw_shiny_sparkles(draw: ImageDraw.ImageDraw, cx: int, cy: int, scale: float = 1.0, fill: str = "#FACC15") -> None:
    """Dibuja el trío clásico de destellos Shiny (1 estrella grande + 2 pequeñas)."""
    _draw_four_point_star(draw, cx - 3 * scale, cy + 2 * scale, 11 * scale, 3.0 * scale, fill)
    _draw_four_point_star(draw, cx + 9 * scale, cy - 8 * scale, 6.5 * scale, 1.9 * scale, "#FEF08A")
    _draw_four_point_star(draw, cx + 10 * scale, cy + 8 * scale, 4.8 * scale, 1.5 * scale, "#FDE047")


def _draw_no_shiny_icon(draw: ImageDraw.ImageDraw, cx: int, cy: int, radius: int = 13) -> None:
    """Dibuja un ícono claro de 'Shiny NO disponible' (destello tachado en rosa/rojo)."""
    _draw_four_point_star(draw, cx, cy, radius * 0.68, radius * 0.2, "#94A3B8")
    draw.ellipse((cx - radius, cy - radius, cx + radius, cy + radius), outline="#FB7185", width=3)
    d = int(radius * 0.7)
    draw.line((cx - d, cy - d, cx + d, cy + d), fill="#FB7185", width=3)


def _draw_pokeball_watermark(
    draw: ImageDraw.ImageDraw,
    cx: int,
    cy: int,
    radius: int,
    ring_color: str,
    panel_color: str,
) -> None:
    """Dibuja una Poké Ball sutil de fondo como sello visual sin restar legibilidad."""
    draw.ellipse(
        (cx - radius, cy - radius, cx + radius, cy + radius),
        outline=ring_color,
        width=12,
    )
    draw.rectangle(
        (cx - radius + 4, cy - 8, cx + radius - 4, cy + 8),
        fill=ring_color,
    )
    inner_r = int(radius * 0.30)
    draw.ellipse(
        (cx - inner_r, cy - inner_r, cx + inner_r, cy + inner_r),
        fill=panel_color,
        outline=ring_color,
        width=10,
    )
    dot_r = int(radius * 0.13)
    draw.ellipse(
        (cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r),
        fill=ring_color,
    )


def _draw_header_emblem(draw: ImageDraw.ImageDraw, game: str, x: int, y: int, accent: str) -> None:
    """Dibuja un ícono nítido de Poké Ball (GO) o Carta Dorada (TCG Pocket)."""
    if game == "pogo":
        r = 22
        cx, cy = x + r, y + r
        draw.pieslice((cx - r, cy - r, cx + r, cy + r), 180, 360, fill="#EF4444")
        draw.pieslice((cx - r, cy - r, cx + r, cy + r), 0, 180, fill="#F8FAFC")
        draw.rectangle((cx - r, cy - 3, cx + r, cy + 3), fill="#0F172A")
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline="#0F172A", width=3)
        draw.ellipse((cx - 7, cy - 7, cx + 7, cy + 7), fill="#F8FAFC", outline="#0F172A", width=3)
        return

    # Carta estilizada TCG Pocket
    draw.rounded_rectangle((x + 4, y + 2, x + 34, y + 44), radius=5, fill=accent, outline="#FDE047", width=2)
    draw.rounded_rectangle((x + 9, y + 8, x + 29, y + 25), radius=3, fill="#1E1B4B")
    draw.line((x + 10, y + 32, x + 28, y + 32), fill="#FEF08A", width=3)


def _draw_text_shadow(
    draw: ImageDraw.ImageDraw,
    pos: tuple[int, int],
    text: str,
    font: ImageFont.ImageFont,
    fill: str,
    shadow: str = "#020617",
) -> None:
    """Dibuja texto con sombra suave para máxima legibilidad sobre banners fotográficos."""
    x, y = pos
    draw.text((x + 2, y + 2), text, font=font, fill=shadow)
    draw.text((x, y), text, font=font, fill=fill)


def _paste_sprite_centered(
    canvas: Image.Image,
    sprite: Image.Image,
    box: tuple[int, int, int, int],
) -> None:
    """Escala proporcionalmente un sprite RGBA y lo centra con alpha limpio dentro de box."""
    x0, y0, x1, y1 = box
    bw, bh = max(1, x1 - x0), max(1, y1 - y0)
    # Recorta márgenes transparentes vacíos para aprovechar mejor el espacio
    bbox = sprite.getbbox()
    if bbox:
        sprite = sprite.crop(bbox)
    fitted = ImageOps.contain(sprite, (bw, bh), method=Image.Resampling.LANCZOS)
    px = x0 + (bw - fitted.width) // 2
    py = y0 + (bh - fitted.height) // 2
    canvas.paste(fitted, (px, py), fitted)


def _build_gradient_scrim(width: int, height: int, *, top_alpha: int, bottom_alpha: int, rgb: tuple[int, int, int]) -> Image.Image:
    """Crea una capa de degradado vertical suave para fundir banners en el fondo oscuro."""
    scrim = Image.new("RGBA", (width, height), (rgb[0], rgb[1], rgb[2], 0))
    px = scrim.load()
    if px is None:
        return scrim
    for y in range(height):
        t = y / max(1, height - 1)
        alpha = int(top_alpha + (bottom_alpha - top_alpha) * (t ** 1.35))
        for x in range(width):
            px[x, y] = (rgb[0], rgb[1], rgb[2], alpha)
    return scrim


def _fetch_shiny_sprite_with_fallback(
    fp: FeaturedPokemon,
    *,
    session: requests.Session | None = None,
) -> Image.Image | None:
    """Descarga el sprite Shiny probando rutas alternas de LeekDuck antes de rendirse."""
    cand_urls: list[str] = []
    if fp.shiny_image_url:
        cand_urls.append(fp.shiny_image_url)
        if "/pokemon_icons_crop_dmax/" in fp.shiny_image_url:
            cand_urls.append(fp.shiny_image_url.replace("/pokemon_icons_crop_dmax/", "/pokemon_icons/"))
        if "/pokemon_icons_crop/" in fp.shiny_image_url:
            cand_urls.append(fp.shiny_image_url.replace("/pokemon_icons_crop/", "/pokemon_icons/"))
    for u in cand_urls:
        img = _fetch_remote_image(u, session=session)
        if img is not None:
            return img
    return None


def _pogo_event_badge_label(item: AlertItem) -> str:
    """Etiqueta visual clara del tipo de evento Pokémon GO (Comunidad, Incursiones, Nodos, etc.)."""
    if item.is_launch_reminder:
        return "¡YA ACTIVO HOY!"
    low = item.title.lower()
    if "comunidad" in low or "community day" in low:
        return "DÍA DE LA COMUNIDAD"
    if any(k in low for k in ("dinamax", "dynamax", "gigamax", "gigantamax", "lunes max", "combates max", "max battle", "max monday")):
        return "COMBATES MAX • NODOS"
    if any(k in low for k in ("incurs", "raid", "megaincurs")):
        return "INCURSIONES GO"
    if any(k in low for k in ("destacad", "spotlight")):
        return "HORA DESTACADA"
    if any(k in low for k in ("eclosi", "hatch")):
        return "DÍA DE ECLOSIONES"
    return KIND_LABELS[item.kind]


def _render_pogo_infographic_card(
    item: AlertItem,
    output_path: Path,
    *,
    session: requests.Session | None = None,
) -> Path:
    """Renderiza una infografía moderna Pokémon GO con banner, Normal+Shiny, bonos, ataque y Megas."""
    theme = _THEMES.get((item.game, item.kind), _THEMES[("pogo", "event")])
    bg_rgb = (11, 16, 32)  # #0B1020

    shown_mons: list[FeaturedPokemon] = list(item.featured_pokemon[:5])
    has_mons = len(shown_mons) > 0
    has_shiny_bar = item.shiny_status in ("active", "unavailable")
    shown_bonuses = [_clean_for_pillow(b) for b in item.event_bonuses[:4] if _clean_for_pillow(b)]
    has_bonuses_grid = len(shown_bonuses) > 0
    shown_paid = [_clean_for_pillow(b) for b in item.paid_ticket_bonuses[:4] if _clean_for_pillow(b)]
    has_paid_box = len(shown_paid) > 0
    has_meta_strip = bool(item.featured_attack or item.recommended_megas) and len(shown_mons) != 1

    hero_h = 326
    shiny_h = 60 if has_shiny_bar else 0
    showcase_h = 286 if has_mons else 0
    bonus_rows = (len(shown_bonuses) + 1) // 2 if has_bonuses_grid else 0
    bonuses_h = (32 + bonus_rows * 74) if has_bonuses_grid else 0
    paid_rows = (len(shown_paid) + 1) // 2 if has_paid_box else 0
    paid_h = (44 + paid_rows * 66) if has_paid_box else 0
    meta_strip_h = 56 if has_meta_strip else 0
    guide_h = 136 if (has_bonuses_grid or has_paid_box) else 222
    footer_h = 58

    total_h = (
        hero_h
        + (shiny_h + 12 if has_shiny_bar else 0)
        + (showcase_h + 12 if has_mons else 0)
        + (bonuses_h + 12 if has_bonuses_grid else 0)
        + (paid_h + 12 if has_paid_box else 0)
        + (meta_strip_h + 12 if has_meta_strip else 0)
        + guide_h
        + footer_h
        + 22
    )

    canvas = Image.new("RGBA", (CARD_WIDTH, total_h), (*bg_rgb, 255))
    draw = ImageDraw.Draw(canvas)

    # 1) HERO BANNER (full width)
    banner_img = _fetch_remote_image(item.banner_image_url, session=session)
    if banner_img is not None:
        hero_fit = ImageOps.fit(banner_img, (CARD_WIDTH, hero_h), method=Image.Resampling.LANCZOS).convert("RGBA")
        canvas.paste(hero_fit, (0, 0))
        top_scrim = _build_gradient_scrim(CARD_WIDTH, 110, top_alpha=185, bottom_alpha=0, rgb=bg_rgb)
        bot_scrim = _build_gradient_scrim(CARD_WIDTH, 200, top_alpha=0, bottom_alpha=255, rgb=bg_rgb)
        canvas.alpha_composite(top_scrim, (0, 0))
        canvas.alpha_composite(bot_scrim, (0, hero_h - 200))
    else:
        draw.rectangle((0, 0, CARD_WIDTH, hero_h), fill="#121E3A")
        _draw_pokeball_watermark(draw, cx=CARD_WIDTH - 150, cy=165, radius=165, ring_color="#1D3058", panel_color="#121E3A")
        bot_scrim = _build_gradient_scrim(CARD_WIDTH, 140, top_alpha=0, bottom_alpha=255, rgb=bg_rgb)
        canvas.alpha_composite(bot_scrim, (0, hero_h - 140))

    draw = ImageDraw.Draw(canvas)
    draw.rectangle((0, 0, CARD_WIDTH, 6), fill=theme["accent"])

    badge_font = _load_font("bold", 18)
    date_pill_font = _load_font("bold", 17)
    title_font = _load_font("bold", 39)
    shiny_font = _load_font("bold", 21)
    sec_font = _load_font("bold", 16)
    mon_name_font = _load_font("bold", 17)
    mon_cp_font = _load_font("bold", 16)
    mon_role_font = _load_font("bold", 13)
    bonus_font = _load_font("bold", 17)
    body_font = _load_font("regular", 21)
    footer_font = _load_font("regular", 18)

    # Top-left: Poké Ball + badge contextual del evento
    _draw_header_emblem(draw, "pogo", 34, 24, theme["highlight"])
    badge_text = _clean_for_pillow(f"POKÉMON GO • {_pogo_event_badge_label(item)}")
    bx = 88
    bw = int(draw.textlength(badge_text, font=badge_font)) + 28
    draw.rounded_rectangle((bx, 27, bx + bw, 65), radius=18, fill=(11, 19, 36, 225), outline=theme["accent"], width=2)
    draw.text((bx + 14, 36), badge_text, font=badge_font, fill="#F8FAFC")

    # Top-right: Pill de horario real (fecha + horas locales)
    pretty_dates = format_item_dates_es(item.starts_on, item.expires_at)
    sched_text = _clean_for_pillow(item.schedule_label or pretty_dates)
    if sched_text:
        max_sched_w = max(210, CARD_WIDTH - (bx + bw) - 52)
        sched_fit = _wrap_text(draw, sched_text, date_pill_font, max_sched_w - 26, 1)[0]
        dw = int(draw.textlength(sched_fit, font=date_pill_font)) + 26
        dx0 = CARD_WIDTH - 34 - dw
        draw.rounded_rectangle((dx0, 27, CARD_WIDTH - 34, 65), radius=18, fill=(11, 19, 36, 230), outline="#FACC15", width=2)
        draw.text((dx0 + 13, 36), sched_fit, font=date_pill_font, fill="#FDE047")

    # Título principal en la parte baja del Hero
    clean_title = _clean_for_pillow(item.title)
    t_lines = _wrap_text(draw, clean_title, title_font, CARD_WIDTH - 76, max_lines=2)
    ty = hero_h - (len(t_lines) * 46) - 16
    for line in t_lines:
        _draw_text_shadow(draw, (38, ty), line, title_font, "#FFFFFF")
        ty += 46

    cur_y = hero_h + 12

    # 2) BARRA DE ESTADO SHINY (INCONFUNDIBLE)
    if has_shiny_bar:
        bar_box = (36, cur_y, CARD_WIDTH - 36, cur_y + shiny_h)
        if item.shiny_status == "active":
            draw.rounded_rectangle(bar_box, radius=16, fill="#2A1F08", outline="#FACC15", width=3)
            _draw_shiny_sparkles(draw, 72, cur_y + shiny_h // 2, scale=1.12, fill="#FACC15")
            sh_label = _clean_for_pillow(item.shiny_note or "SHINY ACTIVO EN ESTE EVENTO")
            sh_lines = _wrap_text(draw, sh_label, shiny_font, CARD_WIDTH - 165, max_lines=1)
            if sh_lines:
                draw.text((104, cur_y + 18), sh_lines[0], font=shiny_font, fill="#FEF08A")
        else:
            draw.rounded_rectangle(bar_box, radius=16, fill="#2B1220", outline="#FB7185", width=2)
            _draw_no_shiny_icon(draw, 72, cur_y + shiny_h // 2, radius=14)
            sh_label = _clean_for_pillow(item.shiny_note or "SHINY NO DISPONIBLE EN ESTE EVENTO (CONFIRMADO)")
            sh_lines = _wrap_text(draw, sh_label, shiny_font, CARD_WIDTH - 165, max_lines=1)
            if sh_lines:
                draw.text((104, cur_y + 18), sh_lines[0], font=shiny_font, fill="#FECDD3")
        cur_y += shiny_h + 12

    # 3) VITRINA DE POKÉMON DEL EVENTO (NORMAL + SHINY + PC 100% + ATAQUE + MEGAS)
    if has_mons:
        draw.text((40, cur_y), "POKÉMON DESTACADOS DEL EVENTO", font=sec_font, fill="#7DD3FC")
        extra_cnt = max(0, len(item.featured_pokemon) - len(shown_mons))
        right_hint = (
            f"+{extra_cnt} Pokémon más en el Panel Web  •  PC 100% IV"
            if extra_cnt > 0
            else "PC 100% IV (Normal / Potenciado clima)"
        )
        rh_w = int(draw.textlength(right_hint, font=mon_role_font))
        draw.text((CARD_WIDTH - 40 - rh_w, cur_y + 2), right_hint, font=mon_role_font, fill="#FDE047")

        grid_top = cur_y + 26
        grid_h = showcase_h - 26
        grid_w = CARD_WIDTH - 72

        if len(shown_mons) == 1:
            # Vista Héroe: SIEMPRE muestra Normal + Shiny lado a lado si Shiny está activo
            fp = shown_mons[0]
            card_box = (36, grid_top, CARD_WIDTH - 36, grid_top + grid_h)
            border_c = "#FACC15" if fp.can_be_shiny is True else "#38BDF8"
            draw.rounded_rectangle(card_box, radius=20, fill="#131E38", outline=border_c, width=2)

            sp_main = _fetch_remote_image(fp.image_url, session=session)
            sp_shiny = _fetch_shiny_sprite_with_fallback(fp, session=session) if fp.can_be_shiny is True else None

            if sp_shiny is not None:
                draw.ellipse((78, grid_top + 14, 268, grid_top + 204), fill="#1B2A4D")
                draw.ellipse((312, grid_top + 14, 502, grid_top + 204), fill="#2E2511", outline="#FACC15", width=2)
                if sp_main is not None:
                    _paste_sprite_centered(canvas, sp_main, (90, grid_top + 20, 256, grid_top + 194))
                _paste_sprite_centered(canvas, sp_shiny, (324, grid_top + 20, 490, grid_top + 194))
                draw = ImageDraw.Draw(canvas)
                _draw_shiny_sparkles(draw, 478, grid_top + 38, scale=1.0, fill="#FACC15")
                draw.rounded_rectangle((126, grid_top + 214, 220, grid_top + 240), radius=10, fill="#1E293B", outline="#475569", width=1)
                draw.text((144, grid_top + 219), "NORMAL", font=mon_role_font, fill="#CBD5E1")
                draw.rounded_rectangle((364, grid_top + 214, 450, grid_top + 240), radius=10, fill="#3A2807", outline="#FACC15", width=1)
                draw.text((385, grid_top + 219), "SHINY", font=mon_role_font, fill="#FEF08A")
                info_x = 538
            else:
                draw.ellipse((78, grid_top + 22, 290, grid_top + 234), fill="#1B2A4D")
                if sp_main is not None:
                    _paste_sprite_centered(canvas, sp_main, (88, grid_top + 22, 280, grid_top + 224))
                draw = ImageDraw.Draw(canvas)
                if fp.can_be_shiny is True:
                    _draw_shiny_sparkles(draw, 268, grid_top + 46, scale=1.08, fill="#FACC15")
                elif fp.can_be_shiny is False:
                    _draw_no_shiny_icon(draw, 268, grid_top + 46, radius=13)
                info_x = 328

            info_w = (CARD_WIDTH - 58) - info_x
            iy = grid_top + 18
            # Fila superior de badges: Rol + Shiny
            rx = info_x
            if fp.role:
                r_txt = _clean_for_pillow(fp.role.upper())
                rw = int(draw.textlength(r_txt, font=mon_role_font)) + 20
                draw.rounded_rectangle((rx, iy, rx + rw, iy + 26), radius=10, fill="#1E3A5F", outline="#38BDF8", width=1)
                draw.text((rx + 10, iy + 5), r_txt, font=mon_role_font, fill="#E0F2FE")
                rx += rw + 10
            if fp.can_be_shiny is True:
                draw.rounded_rectangle((rx, iy, rx + 154, iy + 26), radius=10, fill="#3A2807", outline="#FACC15", width=1)
                _draw_shiny_sparkles(draw, rx + 16, iy + 13, scale=0.56, fill="#FACC15")
                draw.text((rx + 31, iy + 5), "SHINY ACTIVO", font=mon_role_font, fill="#FEF08A")
            elif fp.can_be_shiny is False:
                draw.rounded_rectangle((rx, iy, rx + 148, iy + 26), radius=10, fill="#2B1220", outline="#FB7185", width=1)
                _draw_no_shiny_icon(draw, rx + 16, iy + 13, radius=8)
                draw.text((rx + 30, iy + 5), "SIN SHINY", font=mon_role_font, fill="#FECDD3")
            iy += 36

            big_mon_font = _load_font("bold", 33)
            for ln in _wrap_text(draw, _clean_for_pillow(fp.name), big_mon_font, info_w, max_lines=1):
                draw.text((info_x, iy), ln, font=big_mon_font, fill="#FFFFFF")
                iy += 42

            if fp.cp_normal:
                cp_txt = (
                    f"PC 100% IV: {fp.cp_normal} (Normal)  •  {fp.cp_boosted} (Clima)"
                    if fp.cp_boosted
                    else f"PC 100% IV: {fp.cp_normal}"
                )
                for ln in _wrap_text(draw, cp_txt, bonus_font, info_w, max_lines=1):
                    draw.text((info_x, iy), ln, font=bonus_font, fill="#FDE047")
                    iy += 30

            if item.featured_attack:
                atk_txt = _clean_for_pillow(f"Ataque exclusivo: {item.featured_attack}")
                for ln in _wrap_text(draw, atk_txt, footer_font, info_w, max_lines=2):
                    draw.text((info_x, iy), ln, font=footer_font, fill="#7DD3FC")
                    iy += 25

            if item.recommended_megas and iy <= grid_top + grid_h - 26:
                mega_txt = _clean_for_pillow(f"Megas +XL: {', '.join(item.recommended_megas[:3])}")
                for ln in _wrap_text(draw, mega_txt, footer_font, info_w, max_lines=2):
                    if iy <= grid_top + grid_h - 22:
                        draw.text((info_x, iy), ln, font=footer_font, fill="#C4B5FD")
                        iy += 24
        else:
            # Cuadrícula equilibrada para 2 a 5 Pokémon destacados (con ícono Shiny o No-Shiny en cada ficha)
            n = len(shown_mons)
            gap = 14
            cell_w = (grid_w - gap * (n - 1)) // n
            for idx, fp in enumerate(shown_mons):
                cx0 = 36 + idx * (cell_w + gap)
                cx1 = cx0 + cell_w
                cy0 = grid_top
                cy1 = grid_top + grid_h
                is_sh = fp.can_be_shiny is True
                is_no_sh = fp.can_be_shiny is False
                border_c = "#FACC15" if is_sh else ("#643448" if is_no_sh else "#334155")
                fill_c = "#17213B" if is_sh else "#131D34"
                draw.rounded_rectangle((cx0, cy0, cx1, cy1), radius=16, fill=fill_c, outline=border_c, width=2)

                if fp.role:
                    r_txt = _clean_for_pillow(fp.role)
                    rw = min(cell_w - 50, int(draw.textlength(r_txt, font=mon_role_font)) + 16)
                    draw.rounded_rectangle((cx0 + 10, cy0 + 10, cx0 + 10 + rw, cy0 + 32), radius=9, fill="#0F172A", outline="#38BDF8", width=1)
                    r_fit = _wrap_text(draw, r_txt, mon_role_font, rw - 10, 1)[0]
                    draw.text((cx0 + 16, cy0 + 14), r_fit, font=mon_role_font, fill="#BAE6FD")

                # Esquina superior derecha: destello Shiny o círculo tachado No-Shiny (estilo LEGENDS)
                if is_sh:
                    draw.ellipse((cx1 - 38, cy0 + 8, cx1 - 8, cy0 + 38), fill="#3A2807", outline="#FACC15", width=2)
                    _draw_shiny_sparkles(draw, cx1 - 24, cy0 + 23, scale=0.68, fill="#FACC15")
                elif is_no_sh:
                    draw.ellipse((cx1 - 36, cy0 + 8, cx1 - 8, cy0 + 36), fill="#2B1220")
                    _draw_no_shiny_icon(draw, cx1 - 22, cy0 + 22, radius=11)

                halo_r = min(56, (cell_w - 34) // 2)
                hcx = (cx0 + cx1) // 2
                hcy = cy0 + 104
                draw.ellipse(
                    (hcx - halo_r, hcy - halo_r, hcx + halo_r, hcy + halo_r),
                    fill="#262218" if is_sh else "#1C2A4A",
                )
                sp = _fetch_remote_image(fp.image_url, session=session)
                if sp is not None:
                    _paste_sprite_centered(canvas, sp, (cx0 + 14, cy0 + 38, cx1 - 14, cy0 + 168))
                    draw = ImageDraw.Draw(canvas)

                nm_lines = _wrap_text(draw, _clean_for_pillow(fp.name), mon_name_font, cell_w - 18, max_lines=2)
                ny = cy0 + 174 if len(nm_lines) > 1 else cy0 + 184
                for ln in nm_lines:
                    lw = int(draw.textlength(ln, font=mon_name_font))
                    draw.text((hcx - lw // 2, ny), ln, font=mon_name_font, fill="#F8FAFC")
                    ny += 20

                if fp.cp_normal:
                    cp_str = f"100%: {fp.cp_normal} / {fp.cp_boosted}" if fp.cp_boosted else f"100%: {fp.cp_normal}"
                    cp_fit = _wrap_text(draw, cp_str, mon_cp_font, cell_w - 16, 1)[0]
                    cw = int(draw.textlength(cp_fit, font=mon_cp_font))
                    draw.text((hcx - cw // 2, cy1 - 30), cp_fit, font=mon_cp_font, fill="#FDE047")

        cur_y += showcase_h + 12

    # 4) FICHAS VISUALES DE BONIFICACIONES GRATIS (PARA TODOS)
    if has_bonuses_grid:
        draw.text((40, cur_y), "BONIFICACIONES GRATIS (PARA TODOS)", font=sec_font, fill="#4ADE80")
        b_top = cur_y + 26
        col_gap = 14
        row_gap = 10
        col_w = (CARD_WIDTH - 72 - col_gap) // 2
        chip_h = 64
        for idx, b_txt in enumerate(shown_bonuses):
            if b_txt and b_txt[0].islower():
                b_txt = b_txt[0].upper() + b_txt[1:]
            col = idx % 2
            row = idx // 2
            bx0 = 36 + col * (col_w + col_gap)
            # Si es el último y quedó impar en su fila, se expande al ancho completo
            is_last_odd = (idx == len(shown_bonuses) - 1) and (len(shown_bonuses) % 2 == 1)
            bx1 = (CARD_WIDTH - 36) if is_last_odd else (bx0 + col_w)
            by0 = b_top + row * (chip_h + row_gap)
            by1 = by0 + chip_h
            draw.rounded_rectangle((bx0, by0, bx1, by1), radius=13, fill="#131E38", outline="#2E426B", width=2)
            draw.rounded_rectangle((bx0, by0 + 10, bx0 + 6, by1 - 10), radius=3, fill="#4ADE80")
            b_lines = _wrap_text(draw, b_txt, bonus_font, (bx1 - bx0) - 34, max_lines=2)
            text_y = by0 + (11 if len(b_lines) > 1 else 21)
            for ln in b_lines:
                draw.text((bx0 + 20, text_y), ln, font=bonus_font, fill="#F8FAFC")
                text_y += 22
        cur_y += bonuses_h + 12

    # 4a) BLOQUE SEPARADO: BOLETO DE PAGO OPCIONAL EN TIENDA (NUNCA MEZCLADO CON LO GRATIS)
    if has_paid_box:
        paid_box = (36, cur_y, CARD_WIDTH - 36, cur_y + paid_h)
        draw.rounded_rectangle(paid_box, radius=16, fill="#241335", outline="#E879F9", width=2)
        price_cop = format_usd_to_cop_colombia(item.paid_ticket_price, include_usd_ref=False) if item.paid_ticket_price else ""
        price_lbl = f" ({_clean_for_pillow(price_cop)} Bogotá)" if price_cop else ""
        hdr_paid = f"BOLETO DE PAGO OPCIONAL{price_lbl} — NO ES GRATIS • EXTRA EN STORE.POKEMONGO.COM"
        hdr_fit = _wrap_text(draw, hdr_paid, sec_font, CARD_WIDTH - 108, max_lines=1)[0]
        draw.text((54, cur_y + 12), hdr_fit, font=sec_font, fill="#F5D0FE")
        p_top = cur_y + 38
        col_gap = 12
        row_gap = 8
        col_w = (CARD_WIDTH - 104 - col_gap) // 2
        p_chip_h = 58
        for idx, p_txt in enumerate(shown_paid):
            if p_txt and p_txt[0].islower():
                p_txt = p_txt[0].upper() + p_txt[1:]
            col = idx % 2
            row = idx // 2
            px0 = 52 + col * (col_w + col_gap)
            is_last_odd = (idx == len(shown_paid) - 1) and (len(shown_paid) % 2 == 1)
            px1 = (CARD_WIDTH - 52) if is_last_odd else (px0 + col_w)
            py0 = p_top + row * (p_chip_h + row_gap)
            py1 = py0 + p_chip_h
            draw.rounded_rectangle((px0, py0, px1, py1), radius=11, fill="#190E27", outline="#A855F7", width=1)
            draw.rounded_rectangle((px0, py0 + 8, px0 + 5, py1 - 8), radius=3, fill="#E879F9")
            p_lines = _wrap_text(draw, p_txt, bonus_font, (px1 - px0) - 28, max_lines=2)
            ty_p = py0 + (9 if len(p_lines) > 1 else 18)
            for ln in p_lines:
                draw.text((px0 + 16, ty_p), ln, font=bonus_font, fill="#FAF5FF")
                ty_p += 21
        cur_y += paid_h + 12

    # 4b) FRANJA DE ATAQUE EXCLUSIVO Y MEGAS +XL (para eventos multi-Pokémon)
    if has_meta_strip:
        parts: list[tuple[str, str]] = []
        if item.featured_attack:
            parts.append(("ATAQUE EXCLUSIVO: ", _clean_for_pillow(item.featured_attack)))
        if item.recommended_megas:
            parts.append(("MEGAS +XL: ", _clean_for_pillow(", ".join(item.recommended_megas[:3]))))
        if len(parts) == 2:
            half_w = (CARD_WIDTH - 72 - 14) // 2
            for idx, (lbl, val) in enumerate(parts):
                mx0 = 36 + idx * (half_w + 14)
                mx1 = mx0 + half_w
                col_out = "#38BDF8" if idx == 0 else "#A78BFA"
                draw.rounded_rectangle((mx0, cur_y, mx1, cur_y + meta_strip_h), radius=13, fill="#111A30", outline=col_out, width=2)
                full_t = _wrap_text(draw, f"{lbl}{val}", footer_font, half_w - 28, max_lines=1)[0]
                draw.text((mx0 + 14, cur_y + 17), full_t, font=footer_font, fill="#E0F2FE" if idx == 0 else "#DDD6FE")
        elif parts:
            lbl, val = parts[0]
            col_out = "#38BDF8" if "ATAQUE" in lbl else "#A78BFA"
            draw.rounded_rectangle((36, cur_y, CARD_WIDTH - 36, cur_y + meta_strip_h), radius=13, fill="#111A30", outline=col_out, width=2)
            full_t = _wrap_text(draw, f"{lbl}{val}", footer_font, CARD_WIDTH - 100, max_lines=1)[0]
            draw.text((52, cur_y + 17), full_t, font=footer_font, fill="#E0F2FE")
        cur_y += meta_strip_h + 12

    # 5) CAJA DE QUÉ HACER (COMPACTA SI YA HAY BONOS VISUALES)
    box_top = cur_y
    box_bottom = box_top + guide_h
    draw.rounded_rectangle(
        (36, box_top, CARD_WIDTH - 36, box_bottom),
        radius=16,
        fill="#0E172C",
        outline=theme["accent"],
        width=2,
    )
    draw.text(
        (56, box_top + 14),
        "QUÉ TIENES QUE HACER:" if has_bonuses_grid else "QUÉ TIENES QUE HACER Y CLAVES DEL EVENTO:",
        font=sec_font,
        fill=theme["highlight"],
    )
    inner_y = box_top + 42
    content_w = CARD_WIDTH - 112

    milestones = extract_event_milestones(item)
    raw_tip = _clean_for_pillow(build_event_action_guide(item, milestones=milestones, compact=True))
    for dup_pref in ("Qué tienes que hacer:", "De qué trata:"):
        if raw_tip.lower().startswith(dup_pref.lower()):
            raw_tip = raw_tip[len(dup_pref) :].strip()
    max_tip_lines = 3 if has_bonuses_grid else 2
    for line in _wrap_text(draw, raw_tip or _clean_for_pillow(item.summary), body_font, content_w, max_lines=max_tip_lines):
        draw.text((56, inner_y), line, font=body_font, fill="#F8FAFC")
        inner_y += 28

    if not has_bonuses_grid:
        inner_y += 6
        extra_lines: list[str] = []
        if milestones:
            extra_lines = [_clean_for_pillow(m) for m in milestones[:3]]
        elif item.guide_bullets:
            extra_lines = [_clean_for_pillow(b.split(" | ")[0]) for b in item.guide_bullets[:3]]
        for bullet in extra_lines:
            if bullet and bullet[0].islower():
                bullet = bullet[0].upper() + bullet[1:]
            for line in _wrap_text(draw, f"• {bullet}", footer_font, content_w, max_lines=1):
                if inner_y <= box_bottom - 22:
                    draw.text((56, inner_y), line, font=footer_font, fill="#CBD5E1")
                    inner_y += 27

    # 6) PIE INFORMATIVO
    foot_y = box_bottom + 14
    draw.line((36, foot_y, CARD_WIDTH - 36, foot_y), fill="#334155", width=2)
    left_footer = f"Horario: {sched_text}" if sched_text else "Estado: Activo ahora"
    right_footer = CK10_SIGNATURE
    if draw.textlength(left_footer, font=footer_font) > content_w - 300:
        left_footer = _wrap_text(draw, left_footer, footer_font, content_w - 300, 1)[0]
    draw.text((38, foot_y + 13), _clean_for_pillow(left_footer), font=footer_font, fill="#94A3B8")
    right_w = int(draw.textlength(right_footer, font=footer_font))
    draw.text((CARD_WIDTH - 38 - right_w, foot_y + 13), _clean_for_pillow(right_footer), font=footer_font, fill="#94A3B8")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    apply_ck10_watermark(canvas).save(output_path, format="PNG", optimize=True)
    return output_path


def _tcgp_event_badge_label(item: AlertItem) -> str:
    """Etiqueta visual contextual para eventos y novedades de Pokémon TCG Pocket."""
    if item.is_launch_reminder:
        return "¡YA ACTIVO HOY!"
    if item.kind == "news":
        return "NOVEDAD / EXPANSIÓN"
    low = item.title.lower()
    if any(k in low for k in ("emblema", "emblem")):
        return "EVENTO DE EMBLEMAS"
    if any(k in low for k in ("botín", "drop event", "combate individual", "solo battle")):
        return "EVENTO DE BOTÍN"
    if any(k in low for k in ("elección mágica", "wonder pick", "aparición masiva", "mass outbreak")):
        return "ELECCIÓN MÁGICA"
    if any(k in low for k in ("limitad", "limited battle")):
        return "COMBATES LIMITADOS"
    if any(k in low for k in ("promo", "sobre promo")):
        return "CARTAS PROMO"
    if any(k in low for k in ("mision", "mission")):
        return "MISIONES DE EVENTO"
    return KIND_LABELS[item.kind]


def _render_tcgp_infographic_card(
    item: AlertItem,
    output_path: Path,
    *,
    session: requests.Session | None = None,
) -> Path:
    """Renderiza una infografía moderna de Pokémon TCG Pocket con banner, cartas/emblemas y premios."""
    bg_rgb = (18, 11, 38)  # #120B26
    accent = "#A78BFA"
    highlight = "#FBBF24"

    milestones = extract_event_milestones(item)
    requires_battles, _ = classify_event_activities(item, milestones=milestones)
    shown_assets: list[FeaturedPokemon] = list(item.featured_pokemon[:5])
    has_assets = len(shown_assets) > 0
    shown_chips = [_clean_for_pillow(m) for m in milestones[:4] if _clean_for_pillow(m)]
    has_chips = len(shown_chips) > 0

    hero_h = 318
    mode_h = 56
    showcase_h = 276 if has_assets else 0
    chip_rows = (len(shown_chips) + 1) // 2 if has_chips else 0
    chips_h = (32 + chip_rows * 74) if has_chips else 0
    guide_h = 136 if has_chips else 210
    footer_h = 58

    total_h = (
        hero_h
        + (mode_h + 12)
        + (showcase_h + 12 if has_assets else 0)
        + (chips_h + 12 if has_chips else 0)
        + guide_h
        + footer_h
        + 22
    )

    canvas = Image.new("RGBA", (CARD_WIDTH, total_h), (*bg_rgb, 255))
    draw = ImageDraw.Draw(canvas)

    # 1) HERO BANNER OFICIAL TCG POCKET
    banner_img = _fetch_remote_image(item.banner_image_url, session=session)
    if banner_img is not None:
        hero_fit = ImageOps.fit(banner_img, (CARD_WIDTH, hero_h), method=Image.Resampling.LANCZOS).convert("RGBA")
        canvas.paste(hero_fit, (0, 0))
        top_scrim = _build_gradient_scrim(CARD_WIDTH, 110, top_alpha=185, bottom_alpha=0, rgb=bg_rgb)
        bot_scrim = _build_gradient_scrim(CARD_WIDTH, 195, top_alpha=0, bottom_alpha=255, rgb=bg_rgb)
        canvas.alpha_composite(top_scrim, (0, 0))
        canvas.alpha_composite(bot_scrim, (0, hero_h - 195))
    else:
        draw.rectangle((0, 0, CARD_WIDTH, hero_h), fill="#1E1442")
        _draw_pokeball_watermark(draw, cx=CARD_WIDTH - 150, cy=160, radius=165, ring_color="#2E1F63", panel_color="#1E1442")
        bot_scrim = _build_gradient_scrim(CARD_WIDTH, 140, top_alpha=0, bottom_alpha=255, rgb=bg_rgb)
        canvas.alpha_composite(bot_scrim, (0, hero_h - 140))

    draw = ImageDraw.Draw(canvas)
    draw.rectangle((0, 0, CARD_WIDTH, 6), fill=accent)

    badge_font = _load_font("bold", 18)
    date_pill_font = _load_font("bold", 17)
    title_font = _load_font("bold", 38)
    mode_font = _load_font("bold", 20)
    sec_font = _load_font("bold", 16)
    asset_name_font = _load_font("bold", 16)
    asset_role_font = _load_font("bold", 13)
    chip_font = _load_font("bold", 17)
    body_font = _load_font("regular", 21)
    footer_font = _load_font("regular", 18)

    # Cabecera superior izquierda: Carta Dorada + tipo evento
    _draw_header_emblem(draw, "tcgp", 34, 24, highlight)
    badge_text = _clean_for_pillow(f"TCG POCKET • {_tcgp_event_badge_label(item)}")
    bx = 84
    bw = int(draw.textlength(badge_text, font=badge_font)) + 28
    draw.rounded_rectangle((bx, 27, bx + bw, 65), radius=18, fill=(18, 11, 38, 228), outline=accent, width=2)
    draw.text((bx + 14, 36), badge_text, font=badge_font, fill="#FAF5FF")

    # Cabecera superior derecha: Vigencia
    pretty_dates = format_item_dates_es(item.starts_on, item.expires_at)
    sched_text = _clean_for_pillow(item.schedule_label or pretty_dates)
    if sched_text:
        max_sched_w = max(200, CARD_WIDTH - (bx + bw) - 52)
        sched_fit = _wrap_text(draw, sched_text, date_pill_font, max_sched_w - 26, 1)[0]
        dw = int(draw.textlength(sched_fit, font=date_pill_font)) + 26
        dx0 = CARD_WIDTH - 34 - dw
        draw.rounded_rectangle((dx0, 27, CARD_WIDTH - 34, 65), radius=18, fill=(18, 11, 38, 232), outline=highlight, width=2)
        draw.text((dx0 + 13, 36), sched_fit, font=date_pill_font, fill="#FDE047")

    # Título en parte baja del Hero
    clean_title = _clean_for_pillow(item.title)
    t_lines = _wrap_text(draw, clean_title, title_font, CARD_WIDTH - 76, max_lines=2)
    ty = hero_h - (len(t_lines) * 46) - 16
    for line in t_lines:
        _draw_text_shadow(draw, (38, ty), line, title_font, "#FFFFFF")
        ty += 46

    cur_y = hero_h + 12

    # 2) BARRA DE MODO DE JUEGO (SIN COMBATES vs REQUIERE COMBATES)
    mode_box = (36, cur_y, CARD_WIDTH - 36, cur_y + mode_h)
    if requires_battles:
        draw.rounded_rectangle(mode_box, radius=15, fill="#2E2009", outline="#FBBF24", width=3)
        _draw_shiny_sparkles(draw, 70, cur_y + mode_h // 2, scale=0.95, fill="#FBBF24")
        mode_txt = "REQUIERE COMBATES — REVISA LOS MAZOS CON QR LISTOS PARA IMPORTAR"
        m_lines = _wrap_text(draw, mode_txt, mode_font, CARD_WIDTH - 155, max_lines=1)
        if m_lines:
            draw.text((100, cur_y + 17), m_lines[0], font=mode_font, fill="#FEF08A")
    else:
        draw.rounded_rectangle(mode_box, radius=15, fill="#0D2B1D", outline="#4ADE80", width=2)
        draw.ellipse((57, cur_y + 15, 83, cur_y + 41), fill="#16A34A", outline="#86EFAC", width=2)
        draw.line((64, cur_y + 28, 69, cur_y + 33, 77, cur_y + 22), fill="#FFFFFF", width=3)
        mode_txt = (
            "NOVEDAD OFICIAL — REVISA CARTAS Y PLANIFICA TUS RELOJES DE ARENA"
            if item.kind == "news"
            else "SIN COMBATES — SOLO MISIONES, INICIAR SESIÓN, SOBRES O ELECCIÓN MÁGICA"
        )
        m_lines = _wrap_text(draw, mode_txt, mode_font, CARD_WIDTH - 155, max_lines=1)
        if m_lines:
            draw.text((100, cur_y + 17), m_lines[0], font=mode_font, fill="#BBF7D0")
    cur_y += mode_h + 12

    # 3) VITRINA DE CARTAS PROMO, EMBLEMAS, SOBRES Y RECOMPENSAS VISUALES
    if has_assets:
        draw.text((40, cur_y), "CARTAS, EMBLEMAS Y PREMIOS DESTACADOS", font=sec_font, fill="#C4B5FD")
        grid_top = cur_y + 26
        grid_h = showcase_h - 26
        grid_w = CARD_WIDTH - 72
        n = len(shown_assets)
        gap = 14
        cell_w = min(280, (grid_w - gap * (n - 1)) // max(1, n))
        total_row_w = n * cell_w + gap * (n - 1)
        start_x = 36 + (grid_w - total_row_w) // 2

        for idx, asset in enumerate(shown_assets):
            cx0 = start_x + idx * (cell_w + gap)
            cx1 = cx0 + cell_w
            cy0 = grid_top
            cy1 = grid_top + grid_h
            is_card = asset.role in ("Carta Promo", "Emblema")
            border_c = "#FBBF24" if is_card else "#5B4394"
            draw.rounded_rectangle((cx0, cy0, cx1, cy1), radius=16, fill="#1E153E", outline=border_c, width=2)

            if asset.role:
                r_txt = _clean_for_pillow(asset.role.upper())
                rw = min(cell_w - 24, int(draw.textlength(r_txt, font=asset_role_font)) + 16)
                draw.rounded_rectangle((cx0 + 10, cy0 + 10, cx0 + 10 + rw, cy0 + 31), radius=9, fill="#120B26", outline=accent, width=1)
                r_fit = _wrap_text(draw, r_txt, asset_role_font, rw - 10, 1)[0]
                draw.text((cx0 + 16, cy0 + 14), r_fit, font=asset_role_font, fill="#DDD6FE")

            sp = _fetch_remote_image(asset.image_url, session=session)
            if sp is not None:
                _paste_sprite_centered(canvas, sp, (cx0 + 14, cy0 + 38, cx1 - 14, cy1 - 52))
                draw = ImageDraw.Draw(canvas)

            hcx = (cx0 + cx1) // 2
            nm_lines = _wrap_text(draw, _clean_for_pillow(asset.name), asset_name_font, cell_w - 18, max_lines=2)
            ny = cy1 - (len(nm_lines) * 20) - 8
            for ln in nm_lines:
                lw = int(draw.textlength(ln, font=asset_name_font))
                draw.text((hcx - lw // 2, ny), ln, font=asset_name_font, fill="#FAF5FF")
                ny += 20
        cur_y += showcase_h + 12

    # 4) FICHAS VISUALES DE PREMIOS Y MISIONES PASO A PASO
    if has_chips:
        draw.text((40, cur_y), "MISIONES Y PREMIOS CLAVE", font=sec_font, fill=highlight)
        b_top = cur_y + 26
        col_gap = 14
        row_gap = 10
        col_w = (CARD_WIDTH - 72 - col_gap) // 2
        chip_h = 64
        for idx, c_txt in enumerate(shown_chips):
            if c_txt and c_txt[0].islower():
                c_txt = c_txt[0].upper() + c_txt[1:]
            col = idx % 2
            row = idx // 2
            bx0 = 36 + col * (col_w + col_gap)
            is_last_odd = (idx == len(shown_chips) - 1) and (len(shown_chips) % 2 == 1)
            bx1 = (CARD_WIDTH - 36) if is_last_odd else (bx0 + col_w)
            by0 = b_top + row * (chip_h + row_gap)
            by1 = by0 + chip_h
            draw.rounded_rectangle((bx0, by0, bx1, by1), radius=13, fill="#1E153E", outline="#4C3580", width=2)
            draw.rounded_rectangle((bx0, by0 + 10, bx0 + 6, by1 - 10), radius=3, fill=highlight)
            b_lines = _wrap_text(draw, c_txt, chip_font, (bx1 - bx0) - 34, max_lines=2)
            text_y = by0 + (11 if len(b_lines) > 1 else 21)
            for ln in b_lines:
                draw.text((bx0 + 20, text_y), ln, font=chip_font, fill="#FAF5FF")
                text_y += 22
        cur_y += chips_h + 12

    # 5) CAJA DE QUÉ HACER
    box_top = cur_y
    box_bottom = box_top + guide_h
    draw.rounded_rectangle(
        (36, box_top, CARD_WIDTH - 36, box_bottom),
        radius=16,
        fill="#160F31",
        outline=accent,
        width=2,
    )
    draw.text((56, box_top + 14), "QUÉ TIENES QUE HACER:", font=sec_font, fill=highlight)
    inner_y = box_top + 42
    content_w = CARD_WIDTH - 112
    raw_tip = _clean_for_pillow(build_event_action_guide(item, milestones=milestones, requires_battles=requires_battles, compact=True))
    for dup_pref in ("Qué tienes que hacer:", "De qué trata:"):
        if raw_tip.lower().startswith(dup_pref.lower()):
            raw_tip = raw_tip[len(dup_pref) :].strip()
    for line in _wrap_text(draw, raw_tip or _clean_for_pillow(item.summary), body_font, content_w, max_lines=3):
        draw.text((56, inner_y), line, font=body_font, fill="#FAF5FF")
        inner_y += 28

    # 6) PIE INFORMATIVO
    foot_y = box_bottom + 14
    draw.line((36, foot_y, CARD_WIDTH - 36, foot_y), fill="#3B2A66", width=2)
    left_footer = f"Vigencia: {sched_text}" if sched_text else "Estado: Activo ahora"
    right_footer = CK10_SIGNATURE
    if draw.textlength(left_footer, font=footer_font) > content_w - 300:
        left_footer = _wrap_text(draw, left_footer, footer_font, content_w - 300, 1)[0]
    draw.text((38, foot_y + 13), _clean_for_pillow(left_footer), font=footer_font, fill="#C4B5FD")
    right_w = int(draw.textlength(right_footer, font=footer_font))
    draw.text((CARD_WIDTH - 38 - right_w, foot_y + 13), _clean_for_pillow(right_footer), font=footer_font, fill="#C4B5FD")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    apply_ck10_watermark(canvas).save(output_path, format="PNG", optimize=True)
    return output_path


def render_alert_card(
    item: AlertItem,
    output_path: Path,
    *,
    session: requests.Session | None = None,
) -> Path:
    """Renderiza una tarjeta PNG temática Pokémon (infografía visual GO/TCGP o tarjeta clásica)."""
    output_path.parent.mkdir(parents=True, exist_ok=True)

    # Eventos/noticias de Pokémon GO con sprites o banner oficial usan la infografía visual GO
    if (
        item.game == "pogo"
        and item.kind != "code"
        and (item.featured_pokemon or item.banner_image_url or item.shiny_status != "unknown")
    ):
        return _render_pogo_infographic_card(item, output_path, session=session)

    # Eventos/noticias de Pokémon TCG Pocket con banner o cartas/emblemas usan la infografía visual TCGP
    if (
        item.game == "tcgp"
        and item.kind != "code"
        and (item.featured_pokemon or item.banner_image_url)
    ):
        return _render_tcgp_infographic_card(item, output_path, session=session)

    theme = _THEMES.get((item.game, item.kind), _THEMES[("tcgp", "event")])

    img = Image.new("RGB", (CARD_WIDTH, CARD_HEIGHT), theme["bg"])
    draw = ImageDraw.Draw(img)

    # Marco principal de la tarjeta
    draw.rounded_rectangle(
        (20, 20, CARD_WIDTH - 20, CARD_HEIGHT - 20),
        radius=28,
        fill=theme["panel"],
        outline=theme["accent"],
        width=3,
    )
    _draw_pokeball_watermark(
        draw,
        cx=CARD_WIDTH - 145,
        cy=235,
        radius=175,
        ring_color=theme["watermark"],
        panel_color=theme["panel"],
    )

    # Barra superior de acento
    draw.rounded_rectangle((20, 20, CARD_WIDTH - 20, 36), radius=10, fill=theme["accent"])

    badge_font = _load_font("bold", 20)
    title_font = _load_font("bold", 38)
    body_font = _load_font("regular", 24)
    label_font = _load_font("bold", 20)
    footer_font = _load_font("regular", 20)

    _draw_header_emblem(draw, item.game, PADDING, 58, theme["highlight"])
    kind_badge = "¡YA ACTIVO HOY!" if item.is_launch_reminder else KIND_LABELS[item.kind]
    badge_text = f"{GAME_LABELS[item.game]}  •  {kind_badge}"
    badge_x = PADDING + 56
    badge_w = int(draw.textlength(badge_text, font=badge_font)) + 34
    draw.rounded_rectangle((badge_x, 60, badge_x + badge_w, 102), radius=18, fill=theme["accent"])
    draw.text((badge_x + 17, 70), badge_text, font=badge_font, fill=theme["badge_text"])

    content_w = CARD_WIDTH - (PADDING * 2)
    y = 128
    for line in _wrap_text(draw, item.title, title_font, content_w, max_lines=2):
        draw.text((PADDING, y), line, font=title_font, fill=theme["text"])
        y += 48

    y += 12
    if item.rewards:
        reward_line = f"Recompensa: {item.rewards}"
        for line in _wrap_text(draw, reward_line, label_font, content_w, max_lines=1):
            draw.text((PADDING, y), line, font=label_font, fill=theme["highlight"])
            y += 32

    if item.promo_code:
        max_body_lines = 3 if item.rewards else 4
        for line in _wrap_text(draw, item.summary, body_font, content_w, max_lines=max_body_lines):
            draw.text((PADDING, y), line, font=body_font, fill=theme["muted"])
            y += 32

        box_top = 374
        box_bottom = 482
        draw.rounded_rectangle(
            (PADDING, box_top, CARD_WIDTH - PADDING, box_bottom),
            radius=18,
            fill=theme["panel_inner"],
            outline=theme["highlight"],
            width=3,
        )
        draw.text(
            (PADDING + 24, box_top + 14),
            "CÓDIGO DE REGALO (TOCA EL CÓDIGO EN EL MENSAJE PARA COPIAR):",
            font=label_font,
            fill=theme["highlight"],
        )
        code_font = _fit_single_line_font(draw, item.promo_code, "mono", content_w - 48)
        draw.text((PADDING + 24, box_top + 46), item.promo_code, font=code_font, fill="#FFFFFF")
    else:
        # Tarjeta de evento/noticia con guía clara en español humano + hitos limpios (sin '|')
        box_top = max(y + 10, 250)
        box_bottom = 486
        draw.rounded_rectangle(
            (PADDING, box_top, CARD_WIDTH - PADDING, box_bottom),
            radius=18,
            fill=theme["panel_inner"],
            outline=theme["accent"],
            width=2,
        )
        draw.text(
            (PADDING + 24, box_top + 16),
            "QUÉ TIENES QUE HACER Y CLAVES DEL EVENTO:",
            font=label_font,
            fill=theme["highlight"],
        )
        inner_y = box_top + 48
        milestones = extract_event_milestones(item)
        raw_tip = _clean_for_pillow(build_event_action_guide(item, milestones=milestones, compact=True))
        for dup_pref in ("Qué tienes que hacer:", "De qué trata:"):
            if raw_tip.lower().startswith(dup_pref.lower()):
                raw_tip = raw_tip[len(dup_pref):].strip()
        max_tip_lines = 2 if milestones else 3
        for line in _wrap_text(draw, raw_tip or _clean_for_pillow(item.summary), body_font, content_w - 48, max_lines=max_tip_lines):
            draw.text((PADDING + 24, inner_y), line, font=body_font, fill=theme["text"])
            inner_y += 30

        if milestones:
            inner_y += 8
            for ms in milestones[:3]:
                ms_clean = _clean_for_pillow(ms)
                for line in _wrap_text(draw, f"• {ms_clean}", footer_font, content_w - 48, max_lines=1):
                    if inner_y <= box_bottom - 24:
                        draw.text((PADDING + 24, inner_y), line, font=footer_font, fill=theme["muted"])
                        inner_y += 28
        elif item.guide_bullets:
            inner_y += 8
            for bullet in item.guide_bullets[:3]:
                b_clean = _clean_for_pillow(bullet.split(" | ")[0])
                for line in _wrap_text(draw, f"• {b_clean}", footer_font, content_w - 48, max_lines=1):
                    if inner_y <= box_bottom - 24:
                        draw.text((PADDING + 24, inner_y), line, font=footer_font, fill=theme["muted"])
                        inner_y += 28

    # Pie informativo
    draw.line((PADDING, 512, CARD_WIDTH - PADDING, 512), fill="#334155", width=2)
    date_prefix = "Válido hasta:" if item.kind == "code" else "Fechas:"
    pretty_dates = format_item_dates_es(item.starts_on, item.expires_at)
    left_footer = f"{date_prefix} {pretty_dates}" if pretty_dates else "Estado: Activo ahora"
    right_footer = CK10_SIGNATURE

    if draw.textlength(left_footer, font=footer_font) > content_w - 260:
        left_footer = _wrap_text(draw, left_footer, footer_font, content_w - 260, 1)[0]

    draw.text((PADDING, 530), left_footer, font=footer_font, fill=theme["muted"])
    right_w = draw.textlength(right_footer, font=footer_font)
    draw.text((CARD_WIDTH - PADDING - right_w, 530), right_footer, font=footer_font, fill=theme["muted"])

    apply_ck10_watermark(img).save(output_path, format="PNG", optimize=True)
    return output_path


def apply_ck10_watermark(img: Image.Image) -> Image.Image:
    """Estampa una marca de agua tipográfica diagonal sutil 'CK10' (azul #89B4FA) sobre cualquier tarjeta PNG."""
    base = img.convert("RGBA")
    w, h = base.size
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))

    # Crea un sello tipográfico diagonal limpio 'CK10'
    stamp_w, stamp_h = 340, 120
    stamp = Image.new("RGBA", (stamp_w, stamp_h), (0, 0, 0, 0))
    sd = ImageDraw.Draw(stamp)
    wm_font = _load_font("mono", 64)
    sub_font = _load_font("bold", 16)
    sd.text((28, 12), "CK10", font=wm_font, fill=(137, 180, 250, 26))
    sd.text((34, 82), "ESTADO CK10", font=sub_font, fill=(137, 180, 250, 22))
    rot = stamp.rotate(24, expand=True, resample=Image.Resampling.BICUBIC)

    # Distribuye 3 marcas de agua discretas en diagonal (imposible de recortar sin afectar lectura)
    positions = [
        (int(w * 0.08), int(h * 0.22)),
        (int(w * 0.56), int(h * 0.46)),
        (int(w * 0.14), int(h * 0.72)),
    ]
    for px, py in positions:
        if py + rot.height < h + 40:
            overlay.alpha_composite(rot, (px, py))

    return Image.alpha_composite(base, overlay).convert("RGB")


def _draw_pill(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    bg_color: str,
    fg_color: str,
    font: ImageFont.ImageFont,
    *,
    pad_x: int = 16,
    pad_y: int = 8,
) -> int:
    """Dibuja una píldora redondeada con texto centrado y devuelve su ancho."""
    clean = _clean_for_pillow(text)
    tw = int(draw.textlength(clean, font=font))
    box_w = tw + pad_x * 2
    box_h = 34 if pad_y == 8 else pad_y * 2 + 18
    draw.rounded_rectangle((x, y, x + box_w, y + box_h), radius=14, fill=bg_color)
    draw.text((x + pad_x, y + 6), clean, font=font, fill=fg_color)
    return box_w


def render_weekly_filters_card(output_path: Path, *, week_label: str) -> Path:
    """Genera una infografía PNG (1080×760) con la guía visual de Filtros Rápidos Pokémon GO."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    width, height = 1080, 760
    img = Image.new("RGB", (width, height), "#0B1324")
    draw = ImageDraw.Draw(img)

    # Panel principal
    draw.rounded_rectangle(
        (28, 28, width - 28, height - 28),
        radius=26,
        fill="#131F38",
        outline="#38BDF8",
        width=3,
    )
    # Banda superior de acento
    draw.rounded_rectangle((28, 28, width - 28, 44), radius=10, fill="#38BDF8")

    badge_font = _load_font("bold", 20)
    title_font = _load_font("bold", 38)
    sub_font = _load_font("regular", 21)
    sec_font = _load_font("bold", 20)
    op_font = _load_font("mono", 22)
    op_lbl_font = _load_font("regular", 17)
    card_title_font = _load_font("bold", 20)
    code_font = _load_font("mono", 18)
    footer_font = _load_font("regular", 19)

    # Badges superiores
    _draw_pill(draw, PADDING, 68, "POKÉMON GO", "#38BDF8", "#082F49", badge_font)
    _draw_pill(draw, PADDING + 190, 68, f"FILTROS SEMANA {_clean_for_pillow(week_label)}", "#FACC15", "#422006", badge_font)

    draw.text((PADDING, 118), "Filtros Rápidos de Pokémon GO", font=title_font, fill="#F8FAFC")
    draw.text(
        (PADDING, 166),
        "Toca cualquier filtro en el mensaje de Telegram para copiarlo en 1 segundo",
        font=sub_font,
        fill="#CBD5E1",
    )

    # Franja de 6 operadores clave
    op_y = 212
    draw.text((PADDING, op_y), "OPERADORES CLAVE:", font=sec_font, fill="#FACC15")
    ops = [
        (",", "O (uno u otro)"),
        ("&", "Y (cumple ambos)"),
        ("!", "NO (excluir)"),
        ("-", "Rango (ej. 0-1)"),
        ("+", "Toda la familia"),
        ("@", "Por ataque"),
    ]
    chip_w = (width - 2 * PADDING - 5 * 10) // 6
    chip_y = op_y + 32
    for idx, (sym, desc) in enumerate(ops):
        cx = PADDING + idx * (chip_w + 10)
        draw.rounded_rectangle((cx, chip_y, cx + chip_w, chip_y + 74), radius=14, fill="#0C1527", outline="#334155", width=2)
        sw = draw.textlength(sym, font=op_font)
        draw.text((cx + (chip_w - sw) / 2, chip_y + 10), sym, font=op_font, fill="#38BDF8")
        dw = draw.textlength(desc, font=op_lbl_font)
        draw.text((cx + max(6, (chip_w - dw) / 2), chip_y + 42), desc, font=op_lbl_font, fill="#CBD5E1")

    # Cuadrícula 2x3 de filtros esenciales
    grid_y = 342
    draw.text((PADDING, grid_y), "FILTROS ESENCIALES LISTOS PARA PEGAR:", font=sec_font, fill="#FACC15")
    cards = [
        ("100% Perfectos (Hundos)", "4*", "#22C55E"),
        ("Raids y Liga Máster", "3*,4*", "#38BDF8"),
        ("PvP (Súper / Ultra)", "0-1ataque&3-4defensa&3-4ps", "#A78BFA"),
        ("Limpieza Segura (Protegida)", "0*,1*,2*&!variocolor&!oscuro&!favorito&!4*...", "#F59E0B"),
        ("Limpiar Capturas de Hoy", "antigüedad0&0*,1*,2*&!variocolor&!favorito", "#FB7185"),
        ("Oscuros con Frustración", "oscuro&@frustración", "#C084FC"),
    ]
    col_gap = 18
    row_gap = 14
    card_w = (width - 2 * PADDING - col_gap) // 2
    card_h = 92
    start_y = grid_y + 34
    for idx, (label, flt, accent) in enumerate(cards):
        col = idx % 2
        row = idx // 2
        bx = PADDING + col * (card_w + col_gap)
        by = start_y + row * (card_h + row_gap)
        draw.rounded_rectangle((bx, by, bx + card_w, by + card_h), radius=16, fill="#0C1527", outline=accent, width=2)
        draw.text((bx + 18, by + 14), _clean_for_pillow(label), font=card_title_font, fill="#F8FAFC")
        flt_line = _wrap_text(draw, _clean_for_pillow(flt), code_font, card_w - 36, max_lines=1)[0]
        draw.text((bx + 18, by + 50), flt_line, font=code_font, fill=accent)

    # Pie
    draw.line((PADDING, height - 80, width - PADDING, height - 80), fill="#334155", width=2)
    draw.text((PADDING, height - 64), "Más de 20 filtros y constructor en el Panel Web", font=footer_font, fill="#CBD5E1")
    right_txt = CK10_SIGNATURE
    rw = draw.textlength(right_txt, font=footer_font)
    draw.text((width - PADDING - rw, height - 64), right_txt, font=footer_font, fill="#38BDF8")

    apply_ck10_watermark(img).save(output_path, format="PNG", optimize=True)
    return output_path


def render_pre_event_card(
    ev_row: dict,
    output_path: Path,
    *,
    mins_left: int,
    session: requests.Session | None = None,
) -> Path:
    """Reconstruye un AlertItem desde el catálogo y renderiza la infografía PNG de recordatorio."""
    raw_mons = ev_row.get("featured_pokemon") or []
    mons: list[FeaturedPokemon] = []
    for fp in raw_mons:
        if not isinstance(fp, dict):
            continue
        mons.append(FeaturedPokemon.from_dict(fp))

    item = AlertItem(
        uid=str(ev_row.get("id") or "pre_event"),
        game=str(ev_row.get("game") or "pogo"),
        kind=str(ev_row.get("kind") or "event"),
        title=f"¡EMPIEZA EN ~{mins_left} MIN! • {ev_row.get('title') or 'Evento Pokémon GO'}",
        summary=str(ev_row.get("summary") or ev_row.get("tactical_summary") or "Prepárate para este evento de Pokémon GO."),
        source_name=str(ev_row.get("source_name") or "Centro Pokémon CK10"),
        url=str(ev_row.get("url") or ""),
        starts_on=ev_row.get("starts_on"),
        expires_at=ev_row.get("expires_at"),
        schedule_label=str(ev_row.get("schedule_label") or ""),
        banner_image_url=str(ev_row.get("banner_image_url") or ""),
        featured_pokemon=tuple(mons),
        shiny_status=str(ev_row.get("shiny_status") or "unknown"),
        shiny_note=str(ev_row.get("shiny_note") or ""),
        featured_attack=str(ev_row.get("featured_attack") or ""),
        event_bonuses=tuple(str(b) for b in (ev_row.get("event_bonuses") or []) if b),
        paid_ticket_price=str(ev_row.get("paid_ticket_price") or ""),
        paid_ticket_bonuses=tuple(str(b) for b in (ev_row.get("paid_ticket_bonuses") or []) if b),
        recommended_megas=tuple(str(m) for m in (ev_row.get("recommended_megas") or []) if m),
        is_launch_reminder=True,
    )
    return render_alert_card(item, output_path, session=session)


def render_last_chance_card(
    events: list[dict],
    output_path: Path,
    *,
    session: requests.Session | None = None,
) -> Path:
    """Genera una tarjeta PNG urgente (1080×720) de '¡ÚLTIMO DÍA HOY!' para códigos y eventos que vencen."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    shown = events[:5]
    width = 1080
    row_h = 116
    height = max(580, 240 + len(shown) * (row_h + 14) + 86)
    img = Image.new("RGB", (width, height), "#1A0F14")
    draw = ImageDraw.Draw(img)

    draw.rounded_rectangle(
        (28, 28, width - 28, height - 28),
        radius=26,
        fill="#27141D",
        outline="#F59E0B",
        width=3,
    )
    draw.rounded_rectangle((28, 28, width - 28, 44), radius=10, fill="#EF4444")

    badge_font = _load_font("bold", 20)
    title_font = _load_font("bold", 38)
    sub_font = _load_font("regular", 21)
    row_title_font = _load_font("bold", 22)
    row_sub_font = _load_font("regular", 18)
    footer_font = _load_font("regular", 19)

    _draw_pill(draw, PADDING, 68, "ALERTA ANTI-OLVIDO", "#EF4444", "#FFFFFF", badge_font)
    _draw_pill(draw, PADDING + 260, 68, "VENCE HOY", "#FACC15", "#422006", badge_font)

    draw.text((PADDING, 118), "¡Último día para reclamar!", font=title_font, fill="#FFFBEB")
    draw.text(
        (PADDING, 166),
        "No dejes vencer estas recompensas, códigos o eventos antes de medianoche",
        font=sub_font,
        fill="#FDE68A",
    )

    y = 222
    for ev in shown:
        game = str(ev.get("game") or "pogo")
        g_label = "POKÉMON GO" if game == "pogo" else "TCG POCKET"
        g_bg = "#38BDF8" if game == "pogo" else "#A78BFA"
        g_fg = "#082F49" if game == "pogo" else "#2E1065"

        draw.rounded_rectangle(
            (PADDING, y, width - PADDING, y + row_h),
            radius=16,
            fill="#160B10",
            outline="#F59E0B",
            width=2,
        )
        pill_w = _draw_pill(draw, PADDING + 14, y + 26, g_label, g_bg, g_fg, badge_font)

        ev_title = _clean_for_pillow(str(ev.get("title") or "Evento"))
        if ev.get("kind") == "code" and ev.get("promo_code"):
            main_txt = f"Código: {_clean_for_pillow(str(ev['promo_code']))}"
            where_short = "store.pokemongolive.com/offer-redemption" if game == "pogo" else "gift.pokemontcgpocket.com/es/"
            sub_txt = f"{_clean_for_pillow(str(ev.get('rewards') or 'Recompensa gratis'))} • {where_short}"
        else:
            main_txt = ev_title
            parts = []
            if ev.get("shiny_status") == "active":
                parts.append("Shiny ACTIVO")
            if game == "pogo":
                parts.append("Binoculares -> Hoy/Eventos")
            else:
                parts.append("Inicio -> Misiones/Regalos")
            sub_txt = " • ".join(parts) or "Termina hoy antes de medianoche"

        thumb_reserved = 0
        cand_urls: list[str] = []
        for fp in (ev.get("featured_pokemon") or []):
            if isinstance(fp, dict) and fp.get("image_url"):
                cand_urls.append(str(fp["image_url"]).strip())
        if ev.get("banner_image_url"):
            cand_urls.append(str(ev["banner_image_url"]).strip())
        if ev.get("image_url"):
            cand_urls.append(str(ev["image_url"]).strip())
        for dk in (ev.get("recommended_decks") or []):
            if isinstance(dk, dict):
                for cc in (dk.get("cover_cards") or []):
                    if isinstance(cc, dict) and cc.get("image_url"):
                        cand_urls.append(str(cc["image_url"]).strip())
                        break
        # Respaldo oficial del juego si es un código sin banner
        if not cand_urls:
            if game == "pogo":
                cand_urls.append("https://raw.githubusercontent.com/PokeAPI/sprites/master/sprites/items/poke-ball.png")
            else:
                cand_urls.append("https://raw.githubusercontent.com/PokeAPI/sprites/master/sprites/pokemon/other/official-artwork/25.png")

        if session is not None:
            for img_url in cand_urls:
                if not img_url:
                    continue
                thumb = _fetch_image(img_url, session)
                if thumb is not None:
                    try:
                        t_img = thumb.convert("RGBA")
                        t_img.thumbnail((156, row_h - 14), Image.Resampling.LANCZOS)
                        box_w = max(96, t_img.width + 12)
                        box_h = row_h - 12
                        bx0 = width - PADDING - box_w - 10
                        by0 = y + 6
                        draw.rounded_rectangle(
                            (bx0, by0, bx0 + box_w, by0 + box_h),
                            radius=12,
                            fill="#26131C",
                            outline="#F59E0B",
                            width=1,
                        )
                        tx_img = bx0 + (box_w - t_img.width) // 2
                        ty_img = by0 + (box_h - t_img.height) // 2
                        img.paste(t_img, (tx_img, ty_img), t_img)
                        thumb_reserved = box_w + 22
                        break
                    except Exception:
                        pass

        tx = PADDING + 14 + pill_w + 14
        max_tw = max(220, width - PADDING - tx - 24 - thumb_reserved)
        draw.text((tx, y + 22), _wrap_text(draw, main_txt, row_title_font, max_tw, 1)[0], font=row_title_font, fill="#F8FAFC")
        draw.text((tx, y + 60), _wrap_text(draw, sub_txt, row_sub_font, max_tw, 1)[0], font=row_sub_font, fill="#FDE68A")
        y += row_h + 14

    draw.line((PADDING, height - 76, width - PADDING, height - 76), fill="#78350F", width=2)
    draw.text((PADDING, height - 60), "Toca el botón para abrir guías, códigos o mazos", font=footer_font, fill="#FDE68A")
    right_txt = CK10_SIGNATURE
    rw = draw.textlength(right_txt, font=footer_font)
    draw.text((width - PADDING - rw, height - 60), right_txt, font=footer_font, fill="#FACC15")

    apply_ck10_watermark(img).save(output_path, format="PNG", optimize=True)
    return output_path
