"""Misiones Secretas y Emblemas Ocultos de Pokémon TCG Pocket con imágenes reales de cada carta."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import html
import io
import logging
from pathlib import Path
import re

from bs4 import BeautifulSoup
from PIL import Image, ImageDraw
import requests

from src.card_renderer import _clean_for_pillow, _draw_pill, _load_font, _wrap_text, apply_ck10_watermark
from src.config import CK10_SIGNATURE, DASHBOARD_PUBLIC_URL, REQUEST_TIMEOUT_SEC, TELEGRAM_CAPTION_LIMIT
from src.translator import translate_en_to_es

LOGGER = logging.getLogger(__name__)

SEREBII_THEMED_COLLECTIONS_URL = "https://www.serebii.net/tcgpocket/themedcollections.shtml"
SEREBII_BASE = "https://www.serebii.net"
_CARD_HREF_RE = re.compile(r"^(/tcgpocket/([a-z0-9_-]+)/0*(\d+)\.shtml)$", re.I)

_SET_NAME_ES: dict[str, str] = {
    "Legend of the Silver Ocean": "Leyenda del Océano Plateado (C2)",
    "Dual Fusion": "Fusión Dual (C1)",
    "Deluxe Pack Mega": "Sobre Deluxe Mega",
    "Team Rocket's Ambition": "Ambición del Team Rocket",
    "Ruler of the Skies": "Señor de los Cielos",
    "Everyday Wonders": "Maravillas Cotidianas",
    "Paradox Drive": "Impulso Paradoja",
    "Pulsing Aura": "Aura Pulsante",
    "Mega Shine": "Mega Brillo",
    "Paldean Wonders": "Maravillas de Paldea",
    "Fantastical Parade": "Desfile Fantástico",
    "Crimson Blaze": "Llamarada Carmesí",
    "Mega Rising": "Mega Ascenso",
}


@dataclass(frozen=True)
class SecretMissionCard:
    """Carta requerida para desbloquear una Misión Secreta, con URL real de su arte."""

    card_num: str
    name: str
    image_url: str


@dataclass(frozen=True)
class SecretMission:
    """Misión Secreta de Pokémon TCG Pocket (premio oculto + cartas exactas con imagen real)."""

    uid: str
    set_name: str
    set_name_es: str
    category: str  # "emblem" | "backdrop" | "museum"
    badge_label: str
    title: str
    title_es: str
    reward_text: str
    reward_text_es: str
    reward_image_url: str
    cards: tuple[SecretMissionCard, ...]
    total_cards_count: int = 0
    has_variant_choices: bool = False
    url: str = SEREBII_THEMED_COLLECTIONS_URL


def _card_href_to_image_url(href: str) -> tuple[str, str]:
    """Convierte '/tcgpocket/legendofthesilverocean/025.shtml' en ('25', 'https://www.serebii.net/.../25.jpg')."""
    m = _CARD_HREF_RE.match((href or "").strip())
    if not m:
        return "", ""
    set_slug = m.group(2)
    num_int = int(m.group(3))
    if num_int <= 0:
        return "", ""
    num_str = str(num_int)
    return num_str, f"{SEREBII_BASE}/tcgpocket/{set_slug}/{num_str}.jpg"


def _clean_card_label(raw_text: str) -> str:
    txt = " ".join((raw_text or "").split())
    txt = re.sub(r"^\d+\s*[-–]?\s*", "", txt).strip()
    txt = re.sub(r"\s*[-–]\s*", " ", txt).strip()
    return txt or "Carta"


def _slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:60]


def _translate_set_name(set_name: str, *, enable_remote: bool) -> str:
    if set_name in _SET_NAME_ES:
        return _SET_NAME_ES[set_name]
    return translate_en_to_es(set_name, enable_remote=enable_remote) or set_name


def _translate_reward_text(rew_txt: str, *, enable_remote: bool) -> str:
    """Formatea y traduce limpiamente recompensas de misiones secretas de Serebii."""
    parts = [p.strip() for p in rew_txt.split("•") if p.strip()]
    out: list[str] = []
    for p in parts:
        m_wh = re.match(r"^Wonder Hourglass\s*\*\s*(\d+)$", p, re.I)
        m_ph = re.match(r"^Pack Hourglass\s*\*\s*(\d+)$", p, re.I)
        m_st = re.match(r"^Shop Ticket\s*\*\s*(\d+)$", p, re.I)
        m_emb = re.match(r"^(.+?)\s+Emblem$", p, re.I)
        m_bd = re.match(r"^(.+?)\s*\(Backdrop\)$", p, re.I)
        if m_wh:
            out.append(f"{m_wh.group(1)}× Relojes Mágicos")
        elif m_ph:
            out.append(f"{m_ph.group(1)}× Relojes de Sobres")
        elif m_st:
            out.append(f"{m_st.group(1)}× Cupones de Tienda")
        elif m_emb:
            out.append(f"Emblema {m_emb.group(1).strip()}")
        elif m_bd:
            bg_es = translate_en_to_es(m_bd.group(1).strip(), enable_remote=enable_remote) or m_bd.group(1).strip()
            out.append(f"Fondo/Vitrina: {bg_es}")
        else:
            out.append(translate_en_to_es(p, enable_remote=enable_remote) or p)
    return " • ".join(out) if out else rew_txt


def _classify_secret_mission(
    title: str,
    rew_txt: str,
    rew_imgs: list[str],
    total_cards: int,
) -> tuple[str, str, int] | None:
    """Identifica las Misiones Secretas de alto valor (Emblemas, Vitrinas y Museos de Relojes)."""
    low_t = title.lower()
    low_r = rew_txt.lower()
    low_imgs = [u.lower() for u in rew_imgs]

    # Descarta misiones paso-a-paso de historia o recolectores de íconos simples
    if low_t.startswith(("collect ", "c2 special mission ", "c1 special mission ")) or "step " in low_t:
        return None

    if "emblem" in low_r or any("/emblems/" in u for u in low_imgs):
        return ("emblem", "EMBLEMA SECRETO", 0)
    if "(backdrop)" in low_r or any("/displayboards/" in u for u in low_imgs):
        return ("backdrop", "VITRINA SECRETA", 1)
    if "pack hourglass" in low_r and "wonder hourglass" in low_r and total_cards <= 12:
        return ("museum", "MISIÓN SECRETA", 2)
    return None


def _pick_best_reward_image(rew_imgs: list[str], category: str) -> str:
    if not rew_imgs:
        return ""
    chosen = rew_imgs[0]
    if category == "museum":
        for u in rew_imgs:
            if "packhourglass" in u.lower():
                chosen = u
                break
    return f"{SEREBII_BASE}{chosen}" if chosen.startswith("/") else chosen


def parse_serebii_secret_missions(
    page_html: str,
    *,
    max_sets: int = 1,
    only_emblems: bool = False,
    enable_remote: bool = False,
) -> list[SecretMission]:
    """Extrae Misiones Secretas (Emblemas, Vitrinas y Museos) con URLs reales de cada carta."""
    soup = BeautifulSoup(page_html or "", "html.parser")
    tables = soup.find_all("table")
    main_tb = None
    for tb in tables:
        if tb.find(["h2", "h3"]) and len(tb.find_all("tr")) >= 3:
            main_tb = tb
            break
    if main_tb is None and len(tables) >= 2:
        main_tb = tables[1]
    if main_tb is None:
        return []

    container = main_tb.find("tbody", recursive=False) or main_tb
    ranked: list[tuple[int, int, SecretMission]] = []
    seen_sets: list[str] = []
    cur_set = ""

    for order_idx, tr in enumerate(container.find_all("tr", recursive=False)):
        heading = tr.find(["h2", "h3"])
        if heading:
            cur_set = heading.get_text(" ", strip=True)
            if cur_set and cur_set not in seen_sets:
                seen_sets.append(cur_set)
            if len(seen_sets) > max_sets:
                break
            continue

        if not cur_set:
            continue

        tds = tr.find_all("td", recursive=False)
        if len(tds) < 3:
            continue

        title = " ".join(tds[0].get_text(" ", strip=True).split())
        rew_txt = " • ".join(p.strip() for p in tds[2].get_text("\n", strip=True).splitlines() if p.strip())
        rew_imgs = [str(im.get("src") or "").strip() for im in tds[2].find_all("img") if im.get("src")]

        all_cards: list[SecretMissionCard] = []
        seen_card_urls: set[str] = set()
        for a in tds[1].find_all("a"):
            href = str(a.get("href") or "").strip()
            c_num, c_img = _card_href_to_image_url(href)
            if not c_img or c_img in seen_card_urls:
                continue
            seen_card_urls.add(c_img)
            c_name = _clean_card_label(a.get_text(" ", strip=True))
            all_cards.append(SecretMissionCard(card_num=c_num, name=c_name, image_url=c_img))

        if not all_cards:
            continue

        cls = _classify_secret_mission(title, rew_txt, rew_imgs, len(all_cards))
        if cls is None:
            continue
        category, badge_label, prio = cls
        if only_emblems and category != "emblem":
            continue

        shown_cards = tuple(all_cards[:10])
        name_counts = Counter(c.name.lower() for c in shown_cards)
        has_variants = any(cnt >= 2 for cnt in name_counts.values())

        rew_img_url = _pick_best_reward_image(rew_imgs, category)
        uid = f"tcgp-secret:{_slugify(cur_set)}:{_slugify(title)}"
        set_es = _translate_set_name(cur_set, enable_remote=enable_remote)
        if "museum" in title.lower():
            m_num = re.search(r"museum\s*(\d+)", title, re.I)
            title_es = f"Museo {set_es} {m_num.group(1)}" if m_num else f"Museo {set_es}"
        else:
            title_es = translate_en_to_es(title, enable_remote=enable_remote) or title
        rew_es = _translate_reward_text(rew_txt, enable_remote=enable_remote)

        ranked.append(
            (
                prio,
                order_idx,
                SecretMission(
                    uid=uid,
                    set_name=cur_set,
                    set_name_es=set_es,
                    category=category,
                    badge_label=badge_label,
                    title=title,
                    title_es=title_es,
                    reward_text=rew_txt,
                    reward_text_es=rew_es,
                    reward_image_url=rew_img_url,
                    cards=shown_cards,
                    total_cards_count=len(all_cards),
                    has_variant_choices=has_variants,
                ),
            )
        )

    ranked.sort(key=lambda row: (row[0], row[1]))
    return [row[2] for row in ranked]


def fetch_latest_secret_missions(
    session: requests.Session,
    *,
    max_sets: int = 1,
    only_emblems: bool = False,
    enable_remote: bool = True,
) -> list[SecretMission]:
    """Descarga themedcollections.shtml de Serebii y extrae las Misiones Secretas actuales."""
    resp = session.get(SEREBII_THEMED_COLLECTIONS_URL, timeout=REQUEST_TIMEOUT_SEC)
    resp.raise_for_status()
    return parse_serebii_secret_missions(
        resp.text,
        max_sets=max_sets,
        only_emblems=only_emblems,
        enable_remote=enable_remote,
    )


def _download_image(session: requests.Session | None, url: str) -> Image.Image | None:
    if session is None or not url:
        return None
    try:
        r = session.get(url, timeout=12)
        if r.ok and len(r.content) > 150:
            return Image.open(io.BytesIO(r.content)).convert("RGBA")
    except Exception:
        pass
    return None


def _grid_cols_for_count(n: int) -> int:
    if n <= 3:
        return max(2, n)
    if n == 4:
        return 4
    if n <= 6:
        return 3
    if n <= 8:
        return 4
    return 5


def render_tcgp_secret_mission_card(
    mission: SecretMission,
    output_path: Path,
    *,
    session: requests.Session | None = None,
) -> Path:
    """Genera una infografía PNG (1080px) con las IMÁGENES REALES de cada carta + premio secreto."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    cards = list(mission.cards[:10])
    cols = _grid_cols_for_count(len(cards))
    rows_n = (len(cards) + cols - 1) // cols

    W = 1080
    PAD = 40
    HEADER_H = 264
    if cols <= 3:
        CARD_H = 385
    elif cols == 4:
        CARD_H = 325
    else:
        CARD_H = 285
    ROW_GAP = 16
    NOTE_H = 34 if (mission.has_variant_choices or mission.total_cards_count > len(cards)) else 0
    FOOTER_H = 74
    H = HEADER_H + rows_n * CARD_H + max(0, rows_n - 1) * ROW_GAP + NOTE_H + FOOTER_H + 28

    img = Image.new("RGB", (W, H), "#0F0A1E")
    draw = ImageDraw.Draw(img)

    # Fondo degradado cósmico en cabecera
    for y in range(HEADER_H):
        t = y / max(1, HEADER_H - 1)
        col = (int(46 + (15 - 46) * t), int(22 + (10 - 22) * t), int(94 + (30 - 94) * t))
        draw.line((0, y, W, y), fill=col)

    # Marco exterior con brillo dorado/púrpura
    draw.rounded_rectangle((18, 18, W - 18, H - 18), radius=26, outline="#A855F7", width=3)

    badge_f = _load_font("bold", 16)
    title_f = _load_font("bold", 33)
    sub_f = _load_font("regular", 19)
    rew_f = _load_font("bold", 19)
    sec_f = _load_font("bold", 16)
    card_name_f = _load_font("bold", 15 if cols >= 5 else 17)
    card_num_f = _load_font("mono", 13 if cols >= 5 else 15)
    note_f = _load_font("regular", 16)
    footer_f = _load_font("regular", 17)

    p1_w = _draw_pill(draw, PAD, 38, "POKÉMON TCG POCKET", "#A855F7", "#FFFFFF", badge_f)
    _draw_pill(draw, PAD + p1_w + 12, 38, _clean_for_pillow(mission.badge_label), "#FACC15", "#422006", badge_f)

    # Premio secreto en grande a la derecha de la cabecera
    emblem_box = (W - PAD - 178, 36, W - PAD, 214)
    draw.rounded_rectangle(emblem_box, radius=22, fill="#1E1438", outline="#FACC15", width=3)
    emb_im = _download_image(session, mission.reward_image_url)
    if emb_im is not None:
        emb_im.thumbnail((138, 134), Image.Resampling.LANCZOS)
        ex = emblem_box[0] + (178 - emb_im.width) // 2
        ey = emblem_box[1] + (146 - emb_im.height) // 2
        img.paste(emb_im, (ex, ey), emb_im)
    lbl_emb = "PREMIO SECRETO"
    ew = draw.textlength(lbl_emb, font=_load_font("bold", 13))
    draw.text((emblem_box[0] + (178 - ew) / 2, emblem_box[3] - 24), lbl_emb, font=_load_font("bold", 13), fill="#FDE047")

    max_title_w = W - 2 * PAD - 200
    t_lines = _wrap_text(draw, _clean_for_pillow(mission.title_es), title_f, max_title_w, max_lines=2)
    ty = 86
    for ln in t_lines:
        draw.text((PAD, ty), ln, font=title_f, fill="#FAF5FF")
        ty += 39

    set_y = ty + 4
    set_ln = _wrap_text(draw, f"Expansión: {_clean_for_pillow(mission.set_name_es)}", sub_f, max_title_w, 1)[0]
    draw.text((PAD, set_y), set_ln, font=sub_f, fill="#C4B5FD")

    rew_y = set_y + 28
    rew_ln = _wrap_text(draw, f"Desbloquea: {_clean_for_pillow(mission.reward_text_es)}", rew_f, max_title_w, 1)[0]
    draw.text((PAD, rew_y), rew_ln, font=rew_f, fill="#FACC15")

    draw.text(
        (PAD, HEADER_H - 30),
        f"CARTAS NECESARIAS PARA DESBLOQUEAR ESTA MISIÓN ({len(cards)} CARTAS MOSTRADAS):",
        font=sec_f,
        fill="#38BDF8",
    )

    # Cuadrícula de cartas con sus IMÁGENES REALES
    col_gap = 14 if cols >= 5 else 16
    avail_w = W - 2 * PAD
    card_w = (avail_w - col_gap * (cols - 1)) // cols
    art_h = CARD_H - 64

    for idx, card in enumerate(cards):
        r_idx = idx // cols
        c_idx = idx % cols
        # Centra la última fila si tiene menos cartas que cols
        row_items = min(cols, len(cards) - r_idx * cols)
        row_w = row_items * card_w + max(0, row_items - 1) * col_gap
        row_x0 = PAD + (avail_w - row_w) // 2

        bx = row_x0 + c_idx * (card_w + col_gap)
        by = HEADER_H + 6 + r_idx * (CARD_H + ROW_GAP)

        draw.rounded_rectangle((bx, by, bx + card_w, by + CARD_H), radius=16, fill="#191130", outline="#7C3AED", width=2)
        c_im = _download_image(session, card.image_url)
        if c_im is not None:
            c_im.thumbnail((card_w - 18, art_h - 10), Image.Resampling.LANCZOS)
            cx = bx + (card_w - c_im.width) // 2
            cy = by + 9 + (art_h - 10 - c_im.height) // 2
            img.paste(c_im, (cx, cy), c_im)
        else:
            draw.rounded_rectangle((bx + 12, by + 12, bx + card_w - 12, by + art_h - 4), radius=10, fill="#241944", outline="#4C1D95", width=1)

        n_line = _wrap_text(draw, _clean_for_pillow(card.name), card_name_f, card_w - 16, 1)[0]
        nw = draw.textlength(n_line, font=card_name_f)
        draw.text((bx + (card_w - nw) / 2, by + CARD_H - 52), n_line, font=card_name_f, fill="#FAF5FF")

        num_txt = f"Carta #{card.card_num}"
        num_w = draw.textlength(num_txt, font=card_num_f)
        draw.text((bx + (card_w - num_w) / 2, by + CARD_H - 28), num_txt, font=card_num_f, fill="#38BDF8")

    # Nota de variantes / cartas extra si aplica
    if NOTE_H > 0:
        note_parts: list[str] = []
        if mission.has_variant_choices:
            note_parts.append("Nota: Si ves varias versiones del mismo Pokémon, sirve cualquiera de ellas.")
        if mission.total_cards_count > len(cards):
            note_parts.append(f"(+{mission.total_cards_count - len(cards)} cartas adicionales en Serebii)")
        note_txt = _clean_for_pillow(" ".join(note_parts))
        ny = H - FOOTER_H - NOTE_H + 6
        draw.text((PAD, ny), _wrap_text(draw, note_txt, note_f, W - 2 * PAD, 1)[0], font=note_f, fill="#FDE047")

    # Pie oficial Estado CK10 + Marca de agua diagonal CK10
    draw.line((PAD, H - 64, W - PAD, H - 64), fill="#3B2B63", width=2)
    draw.text((PAD, H - 46), "Fuente en vivo: Serebii TCG Pocket • Misiones Secretas", font=footer_f, fill="#A78BFA")
    sig_f = _load_font("bold", 17)
    rw = draw.textlength(CK10_SIGNATURE, font=sig_f)
    draw.text((W - PAD - rw, H - 46), CK10_SIGNATURE, font=sig_f, fill="#38BDF8")

    apply_ck10_watermark(img).save(output_path, format="PNG", optimize=True)
    return output_path


def build_tcgp_secret_mission_caption(mission: SecretMission) -> tuple[str, dict[str, list[list[dict[str, str]]]]]:
    """Construye caption HTML corto (<= 1024) explicando cómo desbloquear la Misión Secreta."""
    card_list = ", ".join(f"{c.name} (#{c.card_num})" for c in mission.cards[:6])
    extra_n = max(mission.total_cards_count, len(mission.cards)) - min(6, len(mission.cards))
    extra = f" (+{extra_n} más en la imagen)" if extra_n > 0 else ""
    variant_hint = (
        " Si ves varias versiones del mismo Pokémon en la imagen, cuenta cualquiera de ellas."
        if mission.has_variant_choices
        else ""
    )
    lines = [
        f"🃏 <b>Pokémon TCG Pocket</b> • 🔒 <b>¡{html.escape(mission.badge_label.title())}!</b>",
        f"✨ <b>{html.escape(mission.title_es)}</b>",
        f"📦 <b>Expansión:</b> {html.escape(mission.set_name_es)}",
        f"🏅 <b>Premio oculto:</b> {html.escape(mission.reward_text_es)}",
        (
            "<blockquote>🧭 <b>Cómo desbloquearla:</b> Reúne las cartas que ves en la imagen "
            "(en sobres, Elección Mágica o Intercambio). Esta misión está oculta y solo aparece al completarla."
            f"{html.escape(variant_hint)}</blockquote>"
        ),
        f"🃏 <b>Cartas clave:</b> {html.escape(card_list + extra)}",
    ]
    rows: list[list[dict[str, str]]] = [
        [{"text": "🔎 Ver detalle oficial en Serebii", "url": mission.url}],
    ]
    if DASHBOARD_PUBLIC_URL:
        rows.append([{"text": "🌐 Abrir Panel Web CK10", "url": DASHBOARD_PUBLIC_URL}])
    return "\n".join(lines)[:TELEGRAM_CAPTION_LIMIT], {"inline_keyboard": rows}
