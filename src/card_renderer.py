"""Generador determinista de tarjetas gráficas e infografías PNG Pokémon con Pillow."""

from __future__ import annotations

from io import BytesIO
import logging
import os
from pathlib import Path
import requests
from PIL import Image, ImageDraw, ImageFont, ImageOps

from src.config import GAME_LABELS, HTTP_HEADERS, KIND_LABELS
from src.event_guide import build_event_action_guide, extract_event_milestones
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


def _render_pogo_infographic_card(
    item: AlertItem,
    output_path: Path,
    *,
    session: requests.Session | None = None,
) -> Path:
    """Renderiza una infografía moderna Pokémon GO con banner oficial, sprites y estado Shiny."""
    theme = _THEMES.get((item.game, item.kind), _THEMES[("pogo", "event")])
    bg_rgb = (11, 16, 32)  # #0B1020

    shown_mons: list[FeaturedPokemon] = list(item.featured_pokemon[:5])
    has_mons = len(shown_mons) > 0
    has_shiny_bar = item.shiny_status in ("active", "unavailable")

    hero_h = 336
    shiny_h = 62 if has_shiny_bar else 0
    showcase_h = 286 if has_mons else 0
    guide_h = 232
    footer_h = 62

    total_h = hero_h + (shiny_h + 14 if has_shiny_bar else 0) + (showcase_h + 14 if has_mons else 0) + guide_h + footer_h + 24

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
        # Degradado espacial elegante si el evento no tiene banner fotográfico
        draw.rectangle((0, 0, CARD_WIDTH, hero_h), fill="#121E3A")
        _draw_pokeball_watermark(draw, cx=CARD_WIDTH - 150, cy=165, radius=165, ring_color="#1D3058", panel_color="#121E3A")
        bot_scrim = _build_gradient_scrim(CARD_WIDTH, 140, top_alpha=0, bottom_alpha=255, rgb=bg_rgb)
        canvas.alpha_composite(bot_scrim, (0, hero_h - 140))

    draw = ImageDraw.Draw(canvas)
    # Barra superior de acento fino
    draw.rectangle((0, 0, CARD_WIDTH, 6), fill=theme["accent"])

    badge_font = _load_font("bold", 19)
    date_pill_font = _load_font("bold", 18)
    title_font = _load_font("bold", 40)
    shiny_font = _load_font("bold", 22)
    sec_font = _load_font("bold", 17)
    mon_name_font = _load_font("bold", 17)
    mon_cp_font = _load_font("bold", 16)
    mon_role_font = _load_font("bold", 13)
    body_font = _load_font("regular", 22)
    footer_font = _load_font("regular", 19)

    # Top-left: Poké Ball + badge de juego/tipo
    _draw_header_emblem(draw, "pogo", 34, 24, theme["highlight"])
    kind_badge = "¡YA ACTIVO HOY!" if item.is_launch_reminder else KIND_LABELS[item.kind]
    badge_text = _clean_for_pillow(f"POKÉMON GO • {kind_badge}")
    bx = 88
    bw = int(draw.textlength(badge_text, font=badge_font)) + 30
    draw.rounded_rectangle((bx, 27, bx + bw, 65), radius=18, fill=(11, 19, 36, 220), outline=theme["accent"], width=2)
    draw.text((bx + 15, 35), badge_text, font=badge_font, fill="#F8FAFC")

    # Top-right: Pill de fecha destacada
    pretty_dates = format_item_dates_es(item.starts_on, item.expires_at)
    if pretty_dates:
        d_txt = _clean_for_pillow(pretty_dates)
        dw = int(draw.textlength(d_txt, font=date_pill_font)) + 28
        dx0 = CARD_WIDTH - 34 - dw
        draw.rounded_rectangle((dx0, 27, CARD_WIDTH - 34, 65), radius=18, fill=(11, 19, 36, 225), outline="#FACC15", width=2)
        draw.text((dx0 + 14, 36), d_txt, font=date_pill_font, fill="#FDE047")

    # Título principal en la parte baja del Hero
    clean_title = _clean_for_pillow(item.title)
    t_lines = _wrap_text(draw, clean_title, title_font, CARD_WIDTH - 76, max_lines=2)
    ty = hero_h - (len(t_lines) * 48) - 18
    for line in t_lines:
        _draw_text_shadow(draw, (38, ty), line, title_font, "#FFFFFF")
        ty += 48

    cur_y = hero_h + 12

    # 2) BARRA DE ESTADO SHINY (INCONFUNDIBLE)
    if has_shiny_bar:
        bar_box = (36, cur_y, CARD_WIDTH - 36, cur_y + shiny_h)
        if item.shiny_status == "active":
            draw.rounded_rectangle(bar_box, radius=16, fill="#2A1F08", outline="#FACC15", width=3)
            _draw_shiny_sparkles(draw, 72, cur_y + shiny_h // 2, scale=1.15, fill="#FACC15")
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
        cur_y += shiny_h + 14

    # 3) VITRINA DE POKÉMON DEL EVENTO (SPRITES REALES + SHINY + PC 100%)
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

        grid_top = cur_y + 28
        grid_h = showcase_h - 28
        grid_w = CARD_WIDTH - 72

        if len(shown_mons) == 1:
            # Vista Héroe para evento de 1 Pokémon protagonista (ej. Ho-Oh, Mega Skarmory, Dinamax, Hora Destacada)
            fp = shown_mons[0]
            card_box = (36, grid_top, CARD_WIDTH - 36, grid_top + grid_h)
            border_c = "#FACC15" if fp.can_be_shiny is True else "#38BDF8"
            draw.rounded_rectangle(card_box, radius=20, fill="#131E38", outline=border_c, width=2)

            sp_main = _fetch_remote_image(fp.image_url, session=session)
            sp_shiny = _fetch_remote_image(fp.shiny_image_url, session=session) if fp.shiny_image_url else None

            if sp_shiny is not None:
                # Muestra Normal + Shiny lado a lado con etiquetas limpias debajo de cada círculo
                draw.ellipse((84, grid_top + 14, 274, grid_top + 204), fill="#1B2A4D")
                draw.ellipse((326, grid_top + 14, 516, grid_top + 204), fill="#2E2511", outline="#FACC15", width=2)
                if sp_main is not None:
                    _paste_sprite_centered(canvas, sp_main, (96, grid_top + 20, 262, grid_top + 194))
                _paste_sprite_centered(canvas, sp_shiny, (338, grid_top + 20, 504, grid_top + 194))
                draw = ImageDraw.Draw(canvas)
                _draw_shiny_sparkles(draw, 492, grid_top + 38, scale=1.0, fill="#FACC15")
                draw.rounded_rectangle((132, grid_top + 214, 226, grid_top + 240), radius=10, fill="#1E293B", outline="#475569", width=1)
                draw.text((150, grid_top + 219), "NORMAL", font=mon_role_font, fill="#CBD5E1")
                draw.rounded_rectangle((378, grid_top + 214, 464, grid_top + 240), radius=10, fill="#3A2807", outline="#FACC15", width=1)
                draw.text((399, grid_top + 219), "SHINY", font=mon_role_font, fill="#FEF08A")
                info_x = 556
            else:
                draw.ellipse((78, grid_top + 24, 294, grid_top + 240), fill="#1B2A4D")
                if sp_main is not None:
                    _paste_sprite_centered(canvas, sp_main, (86, grid_top + 22, 286, grid_top + 222))
                draw = ImageDraw.Draw(canvas)
                if fp.can_be_shiny is True:
                    _draw_shiny_sparkles(draw, 272, grid_top + 48, scale=1.1, fill="#FACC15")
                info_x = 336

            info_w = (CARD_WIDTH - 64) - info_x
            iy = grid_top + 26
            if fp.role:
                r_txt = _clean_for_pillow(fp.role.upper())
                rw = int(draw.textlength(r_txt, font=mon_role_font)) + 22
                draw.rounded_rectangle((info_x, iy, info_x + rw, iy + 26), radius=11, fill="#1E3A5F", outline="#38BDF8", width=1)
                draw.text((info_x + 11, iy + 5), r_txt, font=mon_role_font, fill="#E0F2FE")
                iy += 38

            big_mon_font = _load_font("bold", 34)
            for ln in _wrap_text(draw, _clean_for_pillow(fp.name), big_mon_font, info_w, max_lines=1):
                draw.text((info_x, iy), ln, font=big_mon_font, fill="#FFFFFF")
                iy += 46

            if fp.can_be_shiny is True:
                draw.rounded_rectangle((info_x, iy, info_x + 215, iy + 32), radius=12, fill="#3A2807", outline="#FACC15", width=2)
                _draw_shiny_sparkles(draw, info_x + 22, iy + 16, scale=0.72, fill="#FACC15")
                draw.text((info_x + 42, iy + 7), "SHINY ACTIVO", font=sec_font, fill="#FEF08A")
                iy += 44
            elif fp.can_be_shiny is False:
                draw.rounded_rectangle((info_x, iy, info_x + 230, iy + 32), radius=12, fill="#2B1220", outline="#FB7185", width=2)
                _draw_no_shiny_icon(draw, info_x + 22, iy + 16, radius=9)
                draw.text((info_x + 42, iy + 7), "SIN SHINY ACTIVO", font=sec_font, fill="#FECDD3")
                iy += 44

            if fp.cp_normal:
                cp_txt = (
                    f"PC 100% IV:  {fp.cp_normal} (Normal)  •  {fp.cp_boosted} (Clima)"
                    if fp.cp_boosted
                    else f"PC 100% IV:  {fp.cp_normal}"
                )
                for ln in _wrap_text(draw, cp_txt, body_font, info_w, max_lines=2):
                    draw.text((info_x, iy), ln, font=body_font, fill="#FDE047")
                    iy += 30
        else:
            # Cuadrícula equilibrada para 2 a 5 Pokémon destacados
            n = len(shown_mons)
            gap = 14
            cell_w = (grid_w - gap * (n - 1)) // n
            for idx, fp in enumerate(shown_mons):
                cx0 = 36 + idx * (cell_w + gap)
                cx1 = cx0 + cell_w
                cy0 = grid_top
                cy1 = grid_top + grid_h
                is_sh = fp.can_be_shiny is True
                border_c = "#FACC15" if is_sh else "#334155"
                fill_c = "#17213B" if is_sh else "#131D34"
                draw.rounded_rectangle((cx0, cy0, cx1, cy1), radius=16, fill=fill_c, outline=border_c, width=2)

                # Etiqueta de rol arriba-izquierda
                if fp.role:
                    r_txt = _clean_for_pillow(fp.role)
                    rw = min(cell_w - 50, int(draw.textlength(r_txt, font=mon_role_font)) + 16)
                    draw.rounded_rectangle((cx0 + 10, cy0 + 10, cx0 + 10 + rw, cy0 + 32), radius=9, fill="#0F172A", outline="#38BDF8", width=1)
                    r_fit = _wrap_text(draw, r_txt, mon_role_font, rw - 10, 1)[0]
                    draw.text((cx0 + 16, cy0 + 14), r_fit, font=mon_role_font, fill="#BAE6FD")

                # Destello Shiny arriba-derecha si aplica
                if is_sh:
                    draw.ellipse((cx1 - 38, cy0 + 8, cx1 - 8, cy0 + 38), fill="#3A2807", outline="#FACC15", width=2)
                    _draw_shiny_sparkles(draw, cx1 - 24, cy0 + 23, scale=0.68, fill="#FACC15")

                # Halo circular + Sprite centrado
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

                # Nombre del Pokémon (hasta 2 líneas centradas)
                nm_lines = _wrap_text(draw, _clean_for_pillow(fp.name), mon_name_font, cell_w - 18, max_lines=2)
                ny = cy0 + 174 if len(nm_lines) > 1 else cy0 + 184
                for ln in nm_lines:
                    lw = int(draw.textlength(ln, font=mon_name_font))
                    draw.text((hcx - lw // 2, ny), ln, font=mon_name_font, fill="#F8FAFC")
                    ny += 20

                # PC 100% IV en dorado
                if fp.cp_normal:
                    cp_str = f"100%: {fp.cp_normal} / {fp.cp_boosted}" if fp.cp_boosted else f"100%: {fp.cp_normal}"
                    cp_fit = _wrap_text(draw, cp_str, mon_cp_font, cell_w - 16, 1)[0]
                    cw = int(draw.textlength(cp_fit, font=mon_cp_font))
                    draw.text((hcx - cw // 2, cy1 - 30), cp_fit, font=mon_cp_font, fill="#FDE047")

        cur_y += showcase_h + 14

    # 4) CAJA DE QUÉ HACER + BONIFICACIONES / HITOS
    box_top = cur_y
    box_bottom = box_top + guide_h
    draw.rounded_rectangle(
        (36, box_top, CARD_WIDTH - 36, box_bottom),
        radius=18,
        fill="#0E172C",
        outline=theme["accent"],
        width=2,
    )
    draw.text((60, box_top + 16), "QUÉ TIENES QUE HACER Y CLAVES DEL EVENTO:", font=sec_font, fill=theme["highlight"])
    inner_y = box_top + 46
    content_w = CARD_WIDTH - 120

    milestones = extract_event_milestones(item)
    raw_tip = _clean_for_pillow(build_event_action_guide(item, milestones=milestones, compact=True))
    for dup_pref in ("Qué tienes que hacer:", "De qué trata:"):
        if raw_tip.lower().startswith(dup_pref.lower()):
            raw_tip = raw_tip[len(dup_pref) :].strip()
    for line in _wrap_text(draw, raw_tip or _clean_for_pillow(item.summary), body_font, content_w, max_lines=2):
        draw.text((60, inner_y), line, font=body_font, fill="#F8FAFC")
        inner_y += 29

    inner_y += 8
    extra_lines: list[str] = []
    if milestones:
        extra_lines = [_clean_for_pillow(m) for m in milestones[:3]]
    elif item.guide_bullets:
        extra_lines = [_clean_for_pillow(b.split(" | ")[0]) for b in item.guide_bullets[:3]]
    for bullet in extra_lines:
        if bullet and bullet[0].islower():
            bullet = bullet[0].upper() + bullet[1:]
        for line in _wrap_text(draw, f"• {bullet}", footer_font, content_w, max_lines=1):
            if inner_y <= box_bottom - 24:
                draw.text((60, inner_y), line, font=footer_font, fill="#CBD5E1")
                inner_y += 28

    # 5) PIE INFORMATIVO
    foot_y = box_bottom + 16
    draw.line((36, foot_y, CARD_WIDTH - 36, foot_y), fill="#334155", width=2)
    left_footer = f"Fechas: {pretty_dates}" if pretty_dates else "Estado: Activo ahora"
    right_footer = f"Fuente: {item.source_name}  •  Estado CK10"
    if draw.textlength(left_footer, font=footer_font) > content_w - 300:
        left_footer = _wrap_text(draw, left_footer, footer_font, content_w - 300, 1)[0]
    draw.text((38, foot_y + 14), _clean_for_pillow(left_footer), font=footer_font, fill="#94A3B8")
    right_w = int(draw.textlength(right_footer, font=footer_font))
    draw.text((CARD_WIDTH - 38 - right_w, foot_y + 14), _clean_for_pillow(right_footer), font=footer_font, fill="#94A3B8")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(output_path, format="PNG", optimize=True)
    return output_path


def render_alert_card(
    item: AlertItem,
    output_path: Path,
    *,
    session: requests.Session | None = None,
) -> Path:
    """Renderiza una tarjeta PNG temática Pokémon (infografía visual GO o tarjeta clásica)."""
    output_path.parent.mkdir(parents=True, exist_ok=True)

    # Eventos/noticias de Pokémon GO con sprites o banner oficial usan la nueva infografía visual
    if (
        item.game == "pogo"
        and item.kind != "code"
        and (item.featured_pokemon or item.banner_image_url or item.shiny_status != "unknown")
    ):
        return _render_pogo_infographic_card(item, output_path, session=session)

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
    right_footer = f"Fuente: {item.source_name}"

    if draw.textlength(left_footer, font=footer_font) > content_w - 260:
        left_footer = _wrap_text(draw, left_footer, footer_font, content_w - 260, 1)[0]

    draw.text((PADDING, 530), left_footer, font=footer_font, fill=theme["muted"])
    right_w = draw.textlength(right_footer, font=footer_font)
    draw.text((CARD_WIDTH - PADDING - right_w, 530), right_footer, font=footer_font, fill=theme["muted"])

    img.save(output_path, format="PNG", optimize=True)
    return output_path
