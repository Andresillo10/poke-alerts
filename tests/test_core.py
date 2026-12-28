"""Pruebas unitarias deterministas (sin red) para poke-alerts."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

from PIL import Image

from src.card_renderer import render_alert_card
from src.catalog_store import load_events_history, sync_events_catalog
from src.code_digest import (
    build_active_code_entries,
    build_weekly_codes_caption,
    build_weekly_codes_keyboard,
    render_weekly_codes_card,
)
from src.deck_qr import (
    TRAINER_ID_OFFSET,
    CardCatalog,
    EventDeckConstraints,
    build_qr_download_url,
    build_three_decks_for_event,
    decode_deck_payload,
    describe_deck_strategy,
    encode_deck_payload,
    extract_event_constraints,
    validate_deck,
)
from src.deck_sheet_renderer import render_single_deck_card
from src.enricher import (
    parse_ptcgpocket_detail_html,
    parse_scrapedduck_extra,
    parse_serebii_detail_html,
    select_best_deck_post,
)
from src.glossary import apply_post_translation_fixes
from src.main import _select_preview_sample
from src.models import AlertItem, build_topic_key
from src.pogo_intel import (
    PogoCatalog,
    build_feature_pogo_card,
    build_pogo_event_cards,
    build_pogo_weekly_meta_report,
    build_raid_card,
    calc_cp,
    compute_weaknesses,
)
from src.pogo_sheet_renderer import render_pogo_tactical_card
from src.scrapers import (
    parse_leekduck_promos_html,
    parse_ptcgpocket_codes_html,
    parse_ptcgpocket_wp_posts,
    parse_serebii_end_date,
    parse_serebii_start_date,
)
from src.state import (
    default_state,
    mark_items_processed,
    select_pending_alerts,
    should_send_one_time_ping,
    should_send_weekly_codes,
    should_send_weekly_meta,
    update_source_health_and_heartbeat,
)
from src.telegram_client import (
    build_inline_keyboard,
    build_pogo_tactical_caption,
    build_pogo_tactical_keyboard,
    build_single_deck_caption,
    build_single_deck_keyboard,
    build_telegram_caption,
)
from src.translator import localize_alert_item, translate_en_to_es
from src.weekly_meta import (
    WeeklyArchetypeSummary,
    WeeklyMetaReport,
    parse_completed_tournaments_html,
    parse_limitless_decklist_cards,
    parse_tournament_standings_rows,
    pick_champion_deck_for_slot,
)


class CorePipelineTests(unittest.TestCase):
    """Valida reglas de negocio, deduplicación, traducción, renderizado y Telegram."""

    def test_topic_dedup_across_sources_and_distinct_months(self) -> None:
        item_a = AlertItem(
            uid="serebii-tcgp:dual-fusion",
            game="tcgp",
            kind="event",
            title="Dual Fusion Emblem Event",
            summary="Win battles",
            url="https://www.serebii.net/tcgpocket/events.shtml",
            source_name="Serebii TCGP",
        )
        item_b = AlertItem(
            uid="ptcgpocket-gg:dual-fusion",
            game="tcgp",
            kind="event",
            title="Dual Fusion Emblem Event Guide",
            summary="Deck guide",
            url="https://ptcgpocket.gg/dual-fusion-emblem-event/",
            source_name="PTCGPocket.gg",
        )
        item_oct = AlertItem(
            uid="serebii-tcgp:oct",
            game="tcgp",
            kind="event",
            title="Community Week Missions October 2026",
            summary="Missions",
            url="https://www.serebii.net/tcgpocket/events.shtml",
            source_name="Serebii TCGP",
        )
        item_nov = AlertItem(
            uid="serebii-tcgp:nov",
            game="tcgp",
            kind="event",
            title="Community Week Missions November 2026",
            summary="Missions",
            url="https://www.serebii.net/tcgpocket/events.shtml",
            source_name="Serebii TCGP",
        )
        self.assertEqual(build_topic_key(item_a), build_topic_key(item_b))
        self.assertNotEqual(build_topic_key(item_oct), build_topic_key(item_nov))

    def test_promo_code_and_glossary_preserved_locally(self) -> None:
        text = "Wonder Pick Event with code ADIDASxPOKEMON, Max Mushroom and Pack Hourglasses!"
        translated = translate_en_to_es(
            text,
            protected_tokens=["ADIDASxPOKEMON"],
            enable_remote=False,
        )
        self.assertIn("Evento de Elección Mágica", translated)
        self.assertIn("Maxiseta", translated)
        self.assertIn("ADIDASxPOKEMON", translated)
        self.assertIn("Relojes de Arena de Sobres", translated)

    def test_leekduck_parser_skips_expired_cards(self) -> None:
        html = """
        <div class="promo-card">
          <h3 class="title">Active Shoe</h3>
          <div class="description"><p>Get item</p></div>
          <div class="code-display"><p class="text">LIVE123</p></div>
          <span class="expiry" data-expires="2027-01-15 23:59:59 -0800">Expires: Jan 15, 2027</span>
        </div>
        <div class="promo-card expired">
          <h3 class="title">Old Item</h3>
          <div class="code-display"><p class="text">OLD999</p></div>
          <span class="expiry" data-expires="2026-11-01 23:59:59 -0800">Expired</span>
        </div>
        <div class="promo-card">
          <h3 class="title">Past Date Without Class</h3>
          <div class="code-display"><p class="text">PAST001</p></div>
          <span class="expiry" data-expires="2026-09-30 23:59:59 -0700">Expires: Sep 30, 2026</span>
        </div>
        """
        now = datetime(2026, 11, 17, 16, 0, tzinfo=timezone.utc)
        res = parse_leekduck_promos_html(html, now_utc=now)
        self.assertTrue(res.ok)
        self.assertEqual([item.promo_code for item in res.items], ["LIVE123"])

    def test_spanish_item_skips_translation(self) -> None:
        item = AlertItem(
            uid="pogolive:es",
            game="pogo",
            kind="news",
            title="Día de la Comunidad",
            summary="Texto ya en español",
            url="https://pokemongolive.com/es-MX/news",
            source_name="Pokémon GO Live (ES)",
            language="es",
        )
        self.assertIs(localize_alert_item(item, enable_remote=False), item)

    def test_serebii_end_date_parsing(self) -> None:
        self.assertEqual(
            parse_serebii_end_date("November 18th - December 2nd 2026"),
            date(2026, 12, 2),
        )
        self.assertEqual(
            parse_serebii_end_date("November 24th - 30th 2026"),
            date(2026, 11, 30),
        )
        self.assertEqual(
            parse_serebii_end_date("September 5th 2021 11:00 - 17:00"),
            date(2021, 9, 5),
        )
        self.assertEqual(
            parse_serebii_end_date("December 28th 2019 11:00-19:00 local time"),
            date(2019, 12, 28),
        )
        self.assertIsNone(parse_serebii_end_date("Ongoing"))
        self.assertEqual(
            parse_serebii_start_date("November 18th - December 2nd 2026", date(2026, 12, 2)),
            date(2026, 11, 18),
        )
        self.assertEqual(
            parse_serebii_start_date("December 28th - January 4th 2027", date(2027, 1, 4)),
            date(2026, 12, 28),
        )

    def test_launch_day_reminder_fires_once_for_preannounced_event(self) -> None:
        state = default_state()
        ev = AlertItem(
            uid="serebii-tcgp:dual-fusion",
            game="tcgp",
            kind="event",
            title="Dual Fusion Limited Battles",
            summary="Desc",
            url="https://www.serebii.net/tcgpocket/events/dualfusionlimitedbattles.shtml",
            source_name="Serebii TCGP",
            starts_on="2026-11-18",
        )
        # Anunciado el 17 de nov -> inicia el 18 de nov
        mark_items_processed(state, [ev], now_utc=datetime(2026, 11, 17, 18, 5, tzinfo=timezone.utc))

        pending_day_of, _ = select_pending_alerts(
            state, [ev], now_utc=datetime(2026, 11, 18, 10, 30, tzinfo=timezone.utc)
        )
        self.assertEqual(len(pending_day_of), 1)
        self.assertTrue(pending_day_of[0].is_launch_reminder)
        self.assertIn("¡YA DISPONIBLE HOY!", build_telegram_caption(pending_day_of[0]))

        mark_items_processed(
            state, pending_day_of, now_utc=datetime(2026, 11, 18, 10, 30, tzinfo=timezone.utc)
        )
        pending_again, _ = select_pending_alerts(
            state, [ev], now_utc=datetime(2026, 11, 18, 11, 30, tzinfo=timezone.utc)
        )
        self.assertEqual(pending_again, [])

    def test_ptcgpocket_wp_posts_maps_events_and_news(self) -> None:
        posts = [
            {
                "date": "2026-11-18T01:00:00",
                "link": "https://ptcgpocket.gg/new-promo/",
                "title": {"rendered": "Promo Pack C &amp; Missions"},
                "categories": [7],
            },
            {
                "date": "2026-11-18T02:00:00",
                "link": "https://ptcgpocket.gg/new-expansion/",
                "title": {"rendered": "Dual Fusion Expansion"},
                "categories": [1, 8],
            },
        ]
        items = parse_ptcgpocket_wp_posts(posts)
        self.assertEqual([(it.kind, it.title) for it in items], [
            ("event", "Promo Pack C & Missions"),
            ("news", "Dual Fusion Expansion"),
        ])

    def test_bootstrap_limits_event_flood_and_keeps_codes(self) -> None:
        state = default_state()
        items = [
            AlertItem("c1", "pogo", "code", "Code 1", "S1", "https://a", "LeekDuck", promo_code="ABC123"),
            AlertItem("c2", "pogo", "code", "Code 2", "S2", "https://b", "LeekDuck", promo_code="XYZ789"),
            AlertItem("e1", "pogo", "event", "Event GO 1", "S3", "https://c", "ScrapedDuck"),
            AlertItem("e2", "pogo", "event", "Event GO 2", "S4", "https://d", "ScrapedDuck"),
            AlertItem("t1", "tcgp", "event", "Event TCG 1", "S5", "https://e", "Serebii TCGP"),
            AlertItem("t2", "tcgp", "event", "Event TCG 2", "S6", "https://f", "Serebii TCGP"),
        ]
        to_notify, to_seed = select_pending_alerts(state, items, max_alerts=8)
        self.assertEqual([x.uid for x in to_notify], ["c1", "c2", "e1", "t1"])
        self.assertEqual([x.uid for x in to_seed], ["e2", "t2"])

        mark_items_processed(state, to_notify + to_seed)
        next_notify, _ = select_pending_alerts(state, items)
        self.assertEqual(next_notify, [])

    def test_recurring_monthly_topic_not_blocked_after_ttl(self) -> None:
        state = default_state()
        first = AlertItem(
            "ptcgpocket-gg:community-week-7",
            "tcgp",
            "event",
            "Community Week Missions",
            "Missions",
            "https://ptcgpocket.gg/community-week-missions-7/",
            "PTCGPocket.gg",
        )
        t_nov = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
        mark_items_processed(state, [first], now_utc=t_nov)

        # Mismo tema 2 días después desde otra fuente -> se deduplica (no spam)
        dup_other = AlertItem(
            "serebii-tcgp:community-week",
            "tcgp",
            "event",
            "Community Week Missions",
            "Missions",
            "https://www.serebii.net/tcgpocket/events/cw.shtml",
            "Serebii TCGP",
        )
        pending_dup, _ = select_pending_alerts(
            state, [dup_other], now_utc=datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc)
        )
        self.assertEqual(pending_dup, [])

        # Mismo título genérico 30 días después con URL nueva -> sí debe notificar
        next_month = AlertItem(
            "ptcgpocket-gg:community-week-8",
            "tcgp",
            "event",
            "Community Week Missions",
            "Missions",
            "https://ptcgpocket.gg/community-week-missions-8/",
            "PTCGPocket.gg",
        )
        pending_next, _ = select_pending_alerts(
            state, [next_month], now_utc=datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
        )
        self.assertEqual([x.uid for x in pending_next], ["ptcgpocket-gg:community-week-8"])

    def test_heartbeat_only_triggers_after_interval(self) -> None:
        state = default_state()
        t0 = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
        self.assertTrue(update_source_health_and_heartbeat(state, [("Serebii GO", True)], had_state_change=False, now_utc=t0))

        t1 = datetime(2026, 11, 5, 12, 0, tzinfo=timezone.utc)
        self.assertFalse(update_source_health_and_heartbeat(state, [("Serebii GO", True)], had_state_change=False, now_utc=t1))

        t2 = datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc)
        self.assertTrue(update_source_health_and_heartbeat(state, [("Serebii GO", True)], had_state_change=False, now_utc=t2))

    def test_telegram_caption_escapes_html_and_respects_limit(self) -> None:
        long_summary = "Detalle <importante> & largo " * 60
        item = AlertItem(
            uid="pogo:long",
            game="pogo",
            kind="code",
            title="Recompensa <Special>",
            summary=long_summary,
            url="https://example.com",
            source_name="LeekDuck",
            promo_code="CODE&123",
            rewards="10x Poké Balls",
            expires_at="2027-01-15",
            language="es",
        )
        caption = build_telegram_caption(item)
        self.assertLessEqual(len(caption), 1024)
        self.assertIn("<b>Pokémon GO</b>", caption)
        self.assertIn("<code>CODE&amp;123</code>", caption)
        self.assertIn("Recompensa &lt;Special&gt;", caption)

    def test_tcgp_caption_and_preview_selection(self) -> None:
        code_item = AlertItem("c1", "pogo", "code", "Zapatos", "Desc", "https://a", "LeekDuck", promo_code="ABC")
        tcgp_item = AlertItem("t1", "tcgp", "event", "Dual Fusion", "Desc", "https://b", "Serebii TCGP", language="es")
        caption = build_telegram_caption(tcgp_item)
        self.assertIn("<b>Pokémon TCG Pocket</b>", caption)
        self.assertNotIn("Tcg", caption)
        picked = _select_preview_sample([code_item, tcgp_item])
        self.assertEqual([x.uid for x in picked], ["c1", "t1"])

    def test_v2_enricher_serebii_and_deck_guide_matching(self) -> None:
        serebii_html = """
        <main>
          <p>This event is a special Limited Battle event using Dual Fusion cards only.</p>
          <table class="dextable">
            <tr><th>Effect</th><th>Type</th></tr>
            <tr><td>Catch Candy</td><td>2x</td></tr>
          </table>
          <table class="dextable">
            <tr><th>No.</th><th>Pic</th><th>Name</th><th>Type</th></tr>
            <tr><td>#0035</td><td></td><td>Clefairy</td><td></td></tr>
            <tr><td>#0744</td><td></td><td>Rockruff</td><td></td></tr>
          </table>
          <table class="dextable">
            <tr><th>Task</th><th>Reward</th></tr>
            <tr><td>Catch 3 Grass Pokémon</td><td>Bulbasaur</td></tr>
          </table>
        </main>
        """
        intro, bullets = parse_serebii_detail_html(serebii_html)
        self.assertIn("Dual Fusion", intro or "")
        joined = "\n".join(bullets)
        self.assertIn("Bonuses:", joined)
        self.assertIn("Clefairy, Rockruff", joined)
        self.assertIn("Catch 3 Grass Pokémon", joined)

        ptcg_html = """
        <div class="entry-content">
          <p>Players battle to earn special Emblems and Pack Hourglasses in versus mode.</p>
          <table>
            <tr><td>Mission Type</td><td>Reward</td></tr>
            <tr><th>Mission</th><th>Rewards</th></tr>
            <tr><td>Participate in 3 versus battles</td><td>6 Pack Hourglass</td></tr>
            <tr><td>Day 1</td><td>Log in</td><td>12 Pack Hourglass</td></tr>
          </table>
        </div>
        """
        p_intro, p_bullets = parse_ptcgpocket_detail_html(ptcg_html)
        self.assertIn("Emblems", p_intro or "")
        joined_p = "\n".join(p_bullets)
        self.assertIn("Participate in 3 versus battles", joined_p)
        self.assertIn("Day 1 (Log in) → 12 Pack Hourglass", joined_p)
        self.assertNotIn("Mission Type → Reward", joined_p)

        posts = [
            {"link": "https://ptcgpocket.gg/guide-1/", "title": {"rendered": "Event Guide"}},
            {"link": "https://ptcgpocket.gg/best-decks/", "title": {"rendered": "Best Decks: Dual Fusion Tier List"}},
        ]
        deck = select_best_deck_post(posts, exclude_url="https://ptcgpocket.gg/guide-1/")
        self.assertEqual(deck, ("https://ptcgpocket.gg/best-decks/", "Best Decks: Dual Fusion Tier List"))

        item = AlertItem(
            uid="t1",
            game="tcgp",
            kind="event",
            title="Dual Fusion",
            summary="Regla especial.",
            url="https://www.serebii.net/tcgpocket/events/dualfusionlimitedbattles.shtml",
            source_name="Serebii TCGP",
            guide_bullets=("Misiones: Jugar 3 partidas",),
            deck_guide_url="https://ptcgpocket.gg/best-decks/",
            deck_guide_title="Mejores mazos: Dual Fusion",
            language="es",
        )
        kb = build_inline_keyboard(item)
        btn_texts = [b["text"] for b in kb["inline_keyboard"][0]]
        self.assertIn("🃏 Mazos recomendados", btn_texts)

    def test_render_alert_card_creates_valid_png(self) -> None:
        code_item = AlertItem(
            uid="pogo:card",
            game="pogo",
            kind="code",
            title="Zapatillas adidas para tu Avatar",
            summary="Canjea este código promocional en la Tienda Web de Pokémon GO.",
            url="https://leekduck.com/promo-codes/",
            source_name="LeekDuck Promo",
            promo_code="POKEMONGOxCROCSxELECTRIFYING",
            rewards="Zapatillas adidas",
            expires_at="15 de enero de 2027",
            language="es",
        )
        event_item = AlertItem(
            uid="tcgp:card",
            game="tcgp",
            kind="event",
            title="Combates Limitados: Dual Fusion",
            summary="¡Evento activo en Pokémon TCG Pocket! Revisa misiones y sobres promo.",
            url="https://www.serebii.net/tcgpocket/events.shtml",
            source_name="Serebii TCGP",
            expires_at="18 de nov - 2 de dic de 2026",
            language="es",
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            for idx, sample in enumerate((code_item, event_item)):
                out_file = Path(tmpdir) / f"card_{idx}.png"
                render_alert_card(sample, out_file)
                self.assertTrue(out_file.exists())
                with Image.open(out_file) as img:
                    self.assertEqual(img.size, (1080, 600))

    @staticmethod
    def _sample_catalog() -> CardCatalog:
        expansions = [
            {"id": "pa", "name": "Promo-A"},
            {"id": "b2", "name": "Space-Time Smackdown"},
            {"id": "c1", "name": "Dual Fusion"},
        ]
        raw_cards = [
            # Dragon non-ex Stage 1 line in C1 + Dragon Mega ex line in C1
            {"id": "c1-050", "name": "Dratini", "set_code": "c1", "type": "Pokémon", "subtype": "Dragon", "stage": "Basic", "rarity": "◊", "ex": False, "mega": False, "health": 70, "retreat": 1, "attacks": {"1": {"cost": "W", "damage": "20"}}, "deckBuilderNr": 1001},
            {"id": "c1-051", "name": "Dragonair", "set_code": "c1", "type": "Pokémon", "subtype": "Dragon", "stage": "Stage 1", "evolves_from": "Dratini", "rarity": "◊◊", "ex": False, "mega": False, "health": 100, "retreat": 1, "attacks": {"1": {"cost": "WL", "damage": "70"}}, "deckBuilderNr": 1002},
            {"id": "c1-052", "name": "Mega Garchomp ex", "set_code": "c1", "type": "Pokémon", "subtype": "Dragon", "stage": "Basic", "rarity": "◊◊◊◊", "ex": True, "mega": True, "health": 210, "retreat": 2, "attacks": {"1": {"cost": "FF", "damage": "160"}}, "deckBuilderNr": 1003},
            # Psychics / Lightning / Water lines in C1 for variety
            {"id": "c1-020", "name": "Inkay", "set_code": "c1", "type": "Pokémon", "subtype": "Psychic", "stage": "Basic", "rarity": "◊", "ex": False, "mega": False, "health": 60, "retreat": 1, "attacks": {"1": {"cost": "P", "damage": "20"}}, "deckBuilderNr": 1004},
            {"id": "c1-021", "name": "Malamar", "set_code": "c1", "type": "Pokémon", "subtype": "Psychic", "stage": "Stage 1", "evolves_from": "Inkay", "rarity": "◊◊", "ex": False, "mega": False, "health": 100, "retreat": 1, "attacks": {"1": {"cost": "PP", "damage": "90"}}, "deckBuilderNr": 1005},
            {"id": "c1-030", "name": "Mega Mewtwo Y ex", "set_code": "c1", "type": "Pokémon", "subtype": "Psychic", "stage": "Basic", "rarity": "◊◊◊◊", "ex": True, "mega": True, "health": 170, "retreat": 2, "attacks": {"1": {"cost": "PP", "damage": "150"}}, "deckBuilderNr": 1006},
            {"id": "c1-010", "name": "Pikachu", "set_code": "c1", "type": "Pokémon", "subtype": "Lightning", "stage": "Basic", "rarity": "◊", "ex": False, "mega": False, "health": 60, "retreat": 1, "attacks": {"1": {"cost": "L", "damage": "30"}}, "deckBuilderNr": 1007},
            {"id": "c1-011", "name": "Raichu", "set_code": "c1", "type": "Pokémon", "subtype": "Lightning", "stage": "Stage 1", "evolves_from": "Pikachu", "rarity": "◊◊◊", "ex": False, "mega": False, "health": 110, "retreat": 1, "attacks": {"1": {"cost": "LL", "damage": "120"}}, "deckBuilderNr": 1008},
            {"id": "c1-040", "name": "Froakie", "set_code": "c1", "type": "Pokémon", "subtype": "Water", "stage": "Basic", "rarity": "◊", "ex": False, "mega": False, "health": 60, "retreat": 1, "attacks": {"1": {"cost": "W", "damage": "20"}}, "deckBuilderNr": 1009},
            {"id": "c1-041", "name": "Greninja", "set_code": "c1", "type": "Pokémon", "subtype": "Water", "stage": "Stage 1", "evolves_from": "Froakie", "rarity": "◊◊◊", "ex": False, "mega": False, "health": 120, "retreat": 1, "attacks": {"1": {"cost": "WW", "damage": "100"}}, "deckBuilderNr": 1010},
            {"id": "c1-060", "name": "Eevee", "set_code": "c1", "type": "Pokémon", "subtype": "Colorless", "stage": "Basic", "rarity": "◊", "ex": False, "mega": False, "health": 60, "retreat": 1, "attacks": {"1": {"cost": "C", "damage": "20"}}, "deckBuilderNr": 1011},
            # Trainers (Promo-A staples + B2 + C1)
            {"id": "pa-001", "name": "Potion", "set_code": "pa", "type": "Trainer", "subtype": "Item", "rarity": "Promo", "deckBuilderNr": 1_000_001},
            {"id": "pa-002", "name": "X Speed", "set_code": "pa", "type": "Trainer", "subtype": "Item", "rarity": "Promo", "deckBuilderNr": 1_000_002},
            {"id": "pa-005", "name": "Poké Ball", "set_code": "pa", "type": "Trainer", "subtype": "Item", "rarity": "Promo", "deckBuilderNr": 1_000_005},
            {"id": "pa-007", "name": "Professor's Research", "set_code": "pa", "type": "Trainer", "subtype": "Supporter", "rarity": "Promo", "deckBuilderNr": 1_000_007},
            {"id": "b2-090", "name": "Cyrus", "set_code": "b2", "type": "Trainer", "subtype": "Supporter", "rarity": "◊◊", "deckBuilderNr": 1_000_090},
            {"id": "c1-090", "name": "Serena's Choice", "set_code": "c1", "type": "Trainer", "subtype": "Supporter", "rarity": "◊◊", "deckBuilderNr": 1_000_101},
            {"id": "c1-091", "name": "Genome Converter Y", "set_code": "c1", "type": "Trainer", "subtype": "Item", "rarity": "◊◊", "card_text": "Move Psychic Energy to Mega Mewtwo Y ex.", "deckBuilderNr": 1_000_102},
            {"id": "c1-092", "name": "Eviolite", "set_code": "c1", "type": "Trainer", "subtype": "Pokemon Tool", "rarity": "◊◊", "deckBuilderNr": 1_000_103},
            {"id": "c1-093", "name": "Giant Cape", "set_code": "c1", "type": "Trainer", "subtype": "Pokemon Tool", "rarity": "◊◊", "deckBuilderNr": 1_000_104},
            {"id": "c1-094", "name": "Sabrina", "set_code": "c1", "type": "Trainer", "subtype": "Supporter", "rarity": "◊◊", "deckBuilderNr": 1_000_105},
            {"id": "c1-095", "name": "Rocky Helmet", "set_code": "c1", "type": "Trainer", "subtype": "Pokemon Tool", "rarity": "◊◊", "deckBuilderNr": 1_000_106},
            {"id": "c1-096", "name": "Super Potion", "set_code": "c1", "type": "Trainer", "subtype": "Item", "rarity": "◊", "deckBuilderNr": 1_000_107},
        ]
        return CardCatalog(raw_cards, expansions)

    def test_v3_qr_payload_encode_decode_roundtrip(self) -> None:
        import base64

        tr_ids = [70, 70, 50, 50]
        pk_ids = [10010, 10010, 10020, 10020]
        energies = [3, 4]
        payload = encode_deck_payload(tr_ids, pk_ids, energies)
        raw = base64.b64decode(payload)
        self.assertEqual(raw[0], 4)
        self.assertEqual(int.from_bytes(raw[1:4], "big"), 70 + TRAINER_ID_OFFSET)
        dec_tr, dec_pk, dec_en = decode_deck_payload(payload)
        self.assertEqual(dec_tr, tr_ids)
        self.assertEqual(dec_pk, pk_ids)
        self.assertEqual(dec_en, energies)

    def test_v3_extract_constraints_and_validate_deck(self) -> None:
        catalog = self._sample_catalog()
        limited_html = """
        <main>
          <p>Limited Battle event: You can only use cards from Dual Fusion in this event.</p>
          <table class="dextable">
            <tr><th>Card</th></tr>
            <tr><td><a>Deoxys</a></td><td><a>Mega Mewtwo Y ex</a></td></tr>
          </table>
        </main>
        """
        c_lim = extract_event_constraints(
            title="Dual Fusion Limited Battles",
            detail_html=limited_html,
            catalog=catalog,
        )
        self.assertTrue(c_lim.is_combat_event)
        self.assertEqual(c_lim.allowed_sets, ("c1",))
        self.assertIn("Mega Mewtwo Y ex", c_lim.allowed_promo_names)

        drop_html = """
        <main>
          <p>Mega Garchomp ex Drop Event Solo Battles.</p>
          <ul>
            <li>Win this battle without any Pokémon ex in your deck.</li>
            <li>Put 1 or more Mega Evolution Pokémon ex into play.</li>
            <li>Knock Out an opponent's Pokémon with damage from a Dragon-type Pokémon.</li>
            <li>Win this battle using a deck with 12 or more Dual Fusion cards.</li>
          </ul>
        </main>
        """
        c_drop = extract_event_constraints(
            title="Mega Garchomp ex Drop Event",
            detail_html=drop_html,
            catalog=catalog,
        )
        self.assertTrue(c_drop.is_combat_event)
        self.assertTrue(c_drop.no_ex)
        self.assertTrue(c_drop.require_mega_ex)
        self.assertIn("Dragon", c_drop.required_types)
        self.assertEqual(c_drop.min_set_cards, ("c1", 12))

        by_name = {c.name: c for c in catalog.cards}
        eighteen_trainers = [
            by_name[n]
            for n in (
                "Potion", "X Speed", "Poké Ball", "Professor's Research",
                "Cyrus", "Serena's Choice", "Sabrina", "Giant Cape", "Rocky Helmet",
            )
            for _ in range(2)
        ]

        # Baraja inválida: Stage 1 sin Básico (2 copias x 9 entrenadores = 18 + 2 Dragonair)
        bad_evo = [by_name["Dragonair"]] * 2 + eighteen_trainers
        ok_evo, msg_evo = validate_deck(bad_evo, [3], c_drop)
        self.assertFalse(ok_evo)
        self.assertIn("Básico", msg_evo)

        # Baraja con básico + 3 copias de Potion (>2) -> inválida
        bad_dup = [by_name["Dratini"]] * 2 + [by_name["Potion"]] * 3 + eighteen_trainers[:15]
        ok_dup, msg_dup = validate_deck(bad_dup, [3], c_drop)
        self.assertFalse(ok_dup)
        self.assertIn("2 copias", msg_dup)

        # Baraja con ex prohibido cuando require_no_ex=True -> inválida
        bad_ex = [by_name["Mega Garchomp ex"]] * 2 + eighteen_trainers
        ok_ex, msg_ex = validate_deck(bad_ex, [2], c_drop, require_no_ex=True)
        self.assertFalse(ok_ex)
        self.assertIn("ex", msg_ex)

        # Baraja con < 12 cartas C1 cuando min_set=("c1", 12) -> inválida
        not_enough_c1 = [by_name["Inkay"]] * 2 + eighteen_trainers
        ok_set, msg_set = validate_deck(not_enough_c1, [5], c_drop, min_set=("c1", 12))
        self.assertFalse(ok_set)
        self.assertIn("12", msg_set)

    def test_v3_build_three_decks_render_sheet_and_caption(self) -> None:
        catalog = self._sample_catalog()
        constraints = EventDeckConstraints(
            is_combat_event=True,
            no_ex=True,
            require_mega_ex=True,
            required_types=("Dragon",),
            min_set_cards=("c1", 12),
            target_expansion="c1",
        )
        decks = build_three_decks_for_event(
            event_title="Mega Garchomp ex Drop Event",
            event_summary="Evento de combate con restricciones.",
            constraints=constraints,
            catalog=catalog,
        )
        self.assertEqual(len(decks), 3)
        for deck in decks:
            self.assertEqual(len(deck.cards), 20)
            dec_tr, dec_pk, dec_en = decode_deck_payload(deck.qr_payload)
            self.assertEqual(len(dec_tr) + len(dec_pk), 20)
            self.assertTrue(1 <= len(dec_en) <= 3)

        # Opción 1 cumple Sin ex, Opción 2 incluye Mega ex, Opción 3 alcanza >=12 cartas C1
        self.assertFalse(any(c.is_ex or c.is_mega for c in decks[0].cards))
        self.assertTrue(any(c.is_mega for c in decks[1].cards))
        self.assertGreaterEqual(sum(1 for c in decks[2].cards if c.set_code == "c1"), 12)

        with tempfile.TemporaryDirectory() as tmpdir:
            card_path = Path(tmpdir) / "deck_single.png"
            render_single_deck_card(
                decks[0],
                card_path,
                context_label="Evento: Mega Garchomp ex Drop Event",
                badge_label="EVENTO TCG POCKET",
            )
            self.assertTrue(card_path.exists())
            with Image.open(card_path) as img:
                self.assertEqual(img.size, (1080, 720))

        dl_url = build_qr_download_url(decks[0].qr_payload)
        self.assertIn("download=1", dl_url)
        self.assertIn("api.qrserver.com", dl_url)
        strat = describe_deck_strategy(decks[0])
        self.assertIn("Atacante clave", strat)
        self.assertIn("Motor:", strat)

        caption = build_single_deck_caption(
            decks[0],
            context_title="Mega Garchomp ex Drop Event",
            header_tag="🃏 <b>Mazo recomendado</b>",
        )
        self.assertLessEqual(len(caption), 1024)
        self.assertIn("Opción 1", caption)
        self.assertIn("Explicación", caption)
        kb = build_single_deck_keyboard(
            decks[0],
            info_label="🔎 Ver evento",
            info_url="https://www.serebii.net/tcgpocket/events/megagarchompexdropevent.shtml",
        )
        self.assertEqual(len(kb["inline_keyboard"][0]), 2)
        self.assertEqual(kb["inline_keyboard"][0][0]["text"], "📥 Descargar QR")

    def test_weekly_meta_parsers_schedule_and_caption(self) -> None:
        cutoff = datetime(2026, 11, 16, 0, 0, tzinfo=timezone.utc)
        tourn_html = """
        <table>
          <tr data-date="2026-11-22T05:00:00.000Z" data-format="1" data-players="160" data-name="Pocket Clash">
            <td><a href="/tournament/t1/standings">Pocket Clash</a></td>
          </tr>
          <tr data-date="2026-11-21T12:00:00.000Z" data-format="0" data-players="150" data-name="No-Ex Special">
            <td><a href="/tournament/t2/standings">No-Ex Special</a></td>
          </tr>
          <tr data-date="2026-11-20T12:00:00.000Z" data-format="1" data-players="12" data-name="Mini Lobby">
            <td><a href="/tournament/t3/standings">Mini Lobby</a></td>
          </tr>
          <tr data-date="2026-11-10T12:00:00.000Z" data-format="1" data-players="200" data-name="Old Tourney">
            <td><a href="/tournament/t4/standings">Old Tourney</a></td>
          </tr>
        </table>
        """
        tourns, reached = parse_completed_tournaments_html(tourn_html, cutoff_utc=cutoff, min_players=24)
        self.assertTrue(reached)
        self.assertEqual([t.tournament_id for t in tourns], ["t1"])

        standings_html = """
        <table>
          <tr data-placing="1">
            <td>1</td><td>Campeon</td><td></td><td>30</td><td>10 - 1 - 0</td>
            <td><a href="/tournament/t1/metagame/pikachu-ex"><span data-tooltip="Pikachu ex"></span></a></td>
            <td><a href="/tournament/t1/player/campeon/decklist">List</a></td>
          </tr>
        </table>
        """
        rows = parse_tournament_standings_rows(standings_html)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["placing"], rows[0]["wins"], rows[0]["name"]), (1, 10, "Pikachu ex"))

        catalog = self._sample_catalog()
        dual_dl_html = """
        <div class="decklist">
          <a href="https://pocket.limitlesstcg.com/cards/C1/40">2 Froakie</a>
          <a href="https://pocket.limitlesstcg.com/cards/C1/41">2 Greninja</a>
          <a href="https://pocket.limitlesstcg.com/cards/P-A/7">2 Professor's Research</a>
          <a href="https://pocket.limitlesstcg.com/cards/P-A/5">2 Poké Ball</a>
          <a href="https://pocket.limitlesstcg.com/cards/P-A/1">2 Potion</a>
          <a href="https://pocket.limitlesstcg.com/cards/P-A/2">2 X Speed</a>
          <a href="https://pocket.limitlesstcg.com/cards/B2/90">2 Cyrus</a>
          <a href="https://pocket.limitlesstcg.com/cards/C1/90">2 Serena's Choice</a>
          <a href="https://pocket.limitlesstcg.com/cards/C1/94">2 Sabrina</a>
          <a href="https://pocket.limitlesstcg.com/cards/C1/93">2 Giant Cape</a>
        </div>
        <div class="decklist">
          <a href="https://pocket.limitlesstcg.com/cards/C1/10">2 Pikachu</a>
          <a href="https://pocket.limitlesstcg.com/cards/C1/11">2 Raichu</a>
          <a href="https://pocket.limitlesstcg.com/cards/P-A/7">2 Professor's Research</a>
          <a href="https://pocket.limitlesstcg.com/cards/P-A/5">2 Poké Ball</a>
          <a href="https://pocket.limitlesstcg.com/cards/P-A/1">2 Potion</a>
          <a href="https://pocket.limitlesstcg.com/cards/P-A/2">2 X Speed</a>
          <a href="https://pocket.limitlesstcg.com/cards/B2/90">2 Cyrus</a>
          <a href="https://pocket.limitlesstcg.com/cards/C1/90">2 Serena's Choice</a>
          <a href="https://pocket.limitlesstcg.com/cards/C1/94">2 Sabrina</a>
          <a href="https://pocket.limitlesstcg.com/cards/C1/93">2 Giant Cape</a>
        </div>
        """
        picked_cards = parse_limitless_decklist_cards(
            dual_dl_html,
            target_archetype_name="Pikachu Raichu",
            catalog=catalog,
        )
        self.assertEqual(len(picked_cards), 20)
        self.assertTrue(any(c.name == "Pikachu" for c in picked_cards))

        # Ventana de envío solo los domingos >=19:00 COT y máximo 1 vez por semana ISO
        st = default_state()
        wed_dt = datetime(2026, 11, 18, 13, 23, tzinfo=timezone.utc)
        sun_early = datetime(2026, 11, 22, 23, 23, tzinfo=timezone.utc)   # Domingo 18:23 COT
        sun_ok = datetime(2026, 11, 23, 0, 23, tzinfo=timezone.utc)       # Domingo 19:23 COT
        self.assertFalse(should_send_weekly_meta(st, now_utc=wed_dt)[0])
        self.assertFalse(should_send_weekly_meta(st, now_utc=sun_early)[0])
        fire_sun, wkey = should_send_weekly_meta(st, now_utc=sun_ok)
        self.assertTrue(fire_sun)
        st["last_weekly_meta_week"] = wkey
        self.assertFalse(should_send_weekly_meta(st, now_utc=sun_ok)[0])

        decks = build_three_decks_for_event(
            event_title="Ranked",
            event_summary="Top 3",
            constraints=EventDeckConstraints(is_combat_event=True),
            catalog=catalog,
        )
        report = WeeklyMetaReport(
            window_label="16/11 – 23/11/2026 (10 torneos Estándar)",
            analyzed_tournaments=10,
            analyzed_entries=420,
            archetypes=(
                WeeklyArchetypeSummary(
                    "pika",
                    "Pikachu ex",
                    40,
                    120,
                    80,
                    60.0,
                    "#1/160p en Clash",
                    decks[0],
                    "https://play.limitlesstcg.com/tournament/t1/player/campeon/decklist",
                ),
            ),
        )
        wcap = build_single_deck_caption(
            report.archetypes[0].deck,
            context_title="Top 3 Semanal Ranked",
            header_tag="🏆 <b>Mazo Ranked Semanal</b>",
            extra_note=report.archetypes[0].best_note,
        )
        wkb = build_single_deck_keyboard(
            report.archetypes[0].deck,
            info_label="🏆 Ver lista campeón",
            info_url=report.archetypes[0].best_url,
        )
        self.assertIn("Mazo Ranked Semanal", wcap)
        self.assertLessEqual(len(wcap), 1024)
        self.assertEqual(len(wkb["inline_keyboard"][0]), 2)

        # Ping único de prueba hoy 18/11 09:00-09:59 COT (nunca fuera ni repetido)
        st_ping = default_state()
        t_0838 = datetime(2026, 11, 18, 13, 38, tzinfo=timezone.utc)  # 08:38 COT
        t_0923 = datetime(2026, 11, 18, 14, 23, tzinfo=timezone.utc)  # 09:23 COT
        t_1023 = datetime(2026, 11, 18, 15, 23, tzinfo=timezone.utc)  # 10:23 COT
        t_next = datetime(2026, 11, 19, 14, 23, tzinfo=timezone.utc)  # 19/11 09:23 COT
        self.assertFalse(should_send_one_time_ping(st_ping, now_utc=t_0838)[0])
        ok_ping, ptag = should_send_one_time_ping(st_ping, now_utc=t_0923)
        self.assertTrue(ok_ping)
        self.assertEqual(ptag, "2026-11-18-09")
        st_ping["one_time_ping_sent"] = ptag
        self.assertFalse(should_send_one_time_ping(st_ping, now_utc=t_0923)[0])
        self.assertFalse(should_send_one_time_ping(default_state(), now_utc=t_1023)[0])
        self.assertFalse(should_send_one_time_ping(default_state(), now_utc=t_next)[0])

        # Envío programado de actualización de mazos en el corte de hoy 18/11 >=20:00 COT
        from src.state import should_send_scheduled_deck_update
        st_upd = default_state()
        t_1923_cot = datetime(2026, 11, 19, 0, 23, tzinfo=timezone.utc)   # 18/11 19:23 COT
        t_2000_cot = datetime(2026, 11, 19, 1, 0, tzinfo=timezone.utc)    # 18/11 20:00 COT
        t_2023_cot = datetime(2026, 11, 19, 1, 23, tzinfo=timezone.utc)   # 18/11 20:23 COT
        t_next_20 = datetime(2026, 11, 20, 1, 0, tzinfo=timezone.utc)     # 19/11 20:00 COT
        self.assertFalse(should_send_scheduled_deck_update(st_upd, now_utc=t_1923_cot)[0])
        ok_upd, utag = should_send_scheduled_deck_update(st_upd, now_utc=t_2000_cot)
        self.assertTrue(ok_upd)
        self.assertEqual(utag, "2026-11-18-20")
        st_upd["deck_update_sent"] = utag
        self.assertFalse(should_send_scheduled_deck_update(st_upd, now_utc=t_2023_cot)[0])
        self.assertFalse(should_send_scheduled_deck_update(default_state(), now_utc=t_next_20)[0])

        # Regresión 10:23 AM: "(C1)" en título PTCGPocket.gg deduplica con Serebii y bloquea Cyrus B2
        ev_serebii = AlertItem("s1", "tcgp", "event", "Dual Fusion Limited Battles", "Desc", "https://s", "Serebii")
        ev_ptcg = AlertItem("p1", "tcgp", "event", "Dual Fusion (C1) Limited Battles", "Desc", "https://p", "PTCGPocket.gg")
        self.assertEqual(build_topic_key(ev_serebii), build_topic_key(ev_ptcg))

        ptcg_only_html = "<div class='entry-content'><p>Only cards from Dual Fusion can be used.</p></div>"
        c_ptcg = extract_event_constraints(title="Dual Fusion (C1) Limited Battles", detail_html=ptcg_only_html, catalog=catalog)
        self.assertEqual(c_ptcg.allowed_sets, ("c1",))

        # Deduplicación sin importar orden de palabras ni sufijo "Missions" / inicio ya notificado
        ev_m1 = AlertItem("m1", "tcgp", "event", "Second Anniversary Celebration Campaign Missions", "D", "https://m1", "Serebii")
        ev_m2 = AlertItem("m2", "tcgp", "event", "Second Anniversary Celebration Campaign", "D", "https://m2", "PTCGPocket.gg")
        self.assertEqual(build_topic_key(ev_m1), build_topic_key(ev_m2))

        st_dup = default_state()
        st_dup["initialized"] = True
        st_dup["seen_topics"]["tcgp:dual-fusion-limited-battles"] = "2026-11-18T12:00:00Z"
        st_dup["started_notified"]["tcgp:dual-fusion-limited-battles"] = "2026-11-18T12:00:00Z"
        ev_reordered = AlertItem(
            "p2",
            "tcgp",
            "event",
            "Limited Battles: Dual Fusion",
            "D",
            "https://p2",
            "PTCGPocket.gg",
            starts_on="2026-11-18",
        )
        pending_dup, _ = select_pending_alerts(
            st_dup, [ev_reordered], now_utc=datetime(2026, 11, 18, 16, 0, tzinfo=timezone.utc)
        )
        self.assertEqual(pending_dup, [])

    def test_v4_pro_enrichment_glossary_and_tournament_matching(self) -> None:
        ev_cday = {
            "extraData": {
                "communityday": {
                    "spawns": [{"name": "Pawniard"}],
                    "bonuses": [{"text": "1/4 Egg Hatch Distance"}, {"text": "2× Catch Candy"}],
                    "shinies": [{"name": "Pawniard"}, {"name": "Bisharp"}],
                },
                "raidbattles": {
                    "bosses": [{"name": "Darkrai"}],
                    "shinies": [{"name": "Darkrai"}],
                },
            }
        }
        bullets = parse_scrapedduck_extra(ev_cday)
        joined = "\n".join(bullets)
        self.assertIn("Pawniard", joined)
        self.assertIn("Shinies available: Pawniard, Bisharp, Darkrai", joined)

        es_title = translate_en_to_es("Best Decks & Meta Tier List", enable_remote=False)
        self.assertIn("Mejores Mazos", es_title)
        self.assertIn("Tier List del Meta", es_title)

        catalog = self._sample_catalog()
        constraints = EventDeckConstraints(is_combat_event=True, require_mega_ex=True, no_ex=False)
        noex_deck = build_three_decks_for_event(
            event_title="Drop Event No Ex",
            event_summary="",
            constraints=EventDeckConstraints(is_combat_event=True, no_ex=True),
            catalog=catalog,
        )[0]
        mega_deck = build_three_decks_for_event(
            event_title="Drop Event Mega",
            event_summary="",
            constraints=constraints,
            catalog=catalog,
        )[1]
        report = WeeklyMetaReport(
            window_label="11/11 – 18/11/2026",
            analyzed_tournaments=5,
            analyzed_entries=200,
            archetypes=(
                WeeklyArchetypeSummary("noex", "NoEx Fast", 20, 40, 20, 66.0, "#1/64p en Cup", noex_deck, "https://l/1"),
                WeeklyArchetypeSummary("mega", "Mega Boss", 30, 80, 30, 72.7, "#1/128p en Open", mega_deck, "https://l/2"),
            ),
        )
        picked_mega = pick_champion_deck_for_slot(
            report,
            constraints,
            slot_prefix="Opción 2",
            require_mega=True,
        )
        self.assertIsNotNone(picked_mega)
        self.assertIn("Mega Boss", picked_mega[0].title)
        self.assertEqual(picked_mega[1], "https://l/2")

        picked_no_ex = pick_champion_deck_for_slot(
            report,
            EventDeckConstraints(is_combat_event=True, no_ex=True),
            slot_prefix="Opción 1",
            require_no_ex=True,
        )
        self.assertIsNotNone(picked_no_ex)
        self.assertIn("NoEx Fast", picked_no_ex[0].title)

    def test_v4_open_drop_event_constraints_and_no_useless_rare_candy(self) -> None:
        expansions = [
            {"id": "a1", "name": "Genetic Apex"},
            {"id": "pa", "name": "Promo-A"},
            {"id": "c1", "name": "Dual Fusion"},
        ]
        raw_cards = [
            {"id": "c1-001", "name": "Eevee", "set_code": "c1", "type": "Pokémon", "subtype": "Colorless", "stage": "Basic", "rarity": "◊", "ex": False, "mega": False, "health": 60, "retreat": 1, "attacks": {"1": {"cost": "C", "damage": "20"}}, "deckBuilderNr": 2001},
            {"id": "c1-010", "name": "Pikachu", "set_code": "c1", "type": "Pokémon", "subtype": "Lightning", "stage": "Basic", "rarity": "◊", "ex": False, "mega": False, "health": 60, "retreat": 1, "attacks": {"1": {"cost": "L", "damage": "30"}}, "deckBuilderNr": 2002},
            {"id": "c1-011", "name": "Raichu", "set_code": "c1", "type": "Pokémon", "subtype": "Lightning", "stage": "Stage 1", "evolves_from": "Pikachu", "rarity": "◊◊◊", "ex": False, "mega": False, "health": 110, "retreat": 1, "attacks": {"1": {"cost": "LL", "damage": "120"}}, "deckBuilderNr": 2003},
            {"id": "c1-030", "name": "Inkay", "set_code": "c1", "type": "Pokémon", "subtype": "Psychic", "stage": "Basic", "rarity": "◊", "ex": False, "mega": False, "health": 60, "retreat": 1, "attacks": {"1": {"cost": "P", "damage": "20"}}, "deckBuilderNr": 2004},
            {"id": "c1-031", "name": "Malamar", "set_code": "c1", "type": "Pokémon", "subtype": "Psychic", "stage": "Stage 1", "evolves_from": "Inkay", "rarity": "◊◊", "ex": False, "mega": False, "health": 100, "retreat": 1, "attacks": {"1": {"cost": "PP", "damage": "90"}}, "deckBuilderNr": 2005},
            {"id": "c1-040", "name": "Froakie", "set_code": "c1", "type": "Pokémon", "subtype": "Water", "stage": "Basic", "rarity": "◊", "ex": False, "mega": False, "health": 60, "retreat": 1, "attacks": {"1": {"cost": "W", "damage": "20"}}, "deckBuilderNr": 2006},
            {"id": "c1-041", "name": "Starmie", "set_code": "c1", "type": "Pokémon", "subtype": "Water", "stage": "Stage 1", "evolves_from": "Froakie", "rarity": "◊◊◊", "ex": False, "mega": False, "health": 100, "retreat": 1, "attacks": {"1": {"cost": "WW", "damage": "90"}}, "deckBuilderNr": 2007},
            {"id": "a1-200", "name": "Rare Candy", "set_code": "a1", "type": "Trainer", "subtype": "Item", "rarity": "◊◊", "card_text": "Choose 1 Basic Pokémon to evolve into Stage 2.", "deckBuilderNr": 1_000_200},
            {"id": "pa-005", "name": "Poké Ball", "set_code": "pa", "type": "Trainer", "subtype": "Item", "rarity": "Promo", "deckBuilderNr": 1_000_005},
            {"id": "pa-007", "name": "Professor's Research", "set_code": "pa", "type": "Trainer", "subtype": "Supporter", "rarity": "Promo", "deckBuilderNr": 1_000_007},
            {"id": "c1-090", "name": "Cyrus", "set_code": "c1", "type": "Trainer", "subtype": "Supporter", "rarity": "◊◊", "deckBuilderNr": 1_000_090},
            {"id": "c1-091", "name": "Sabrina", "set_code": "c1", "type": "Trainer", "subtype": "Supporter", "rarity": "◊◊", "deckBuilderNr": 1_000_091},
            {"id": "c1-092", "name": "Potion", "set_code": "pa", "type": "Trainer", "subtype": "Item", "rarity": "Promo", "deckBuilderNr": 1_000_092},
            {"id": "c1-093", "name": "X Speed", "set_code": "pa", "type": "Trainer", "subtype": "Item", "rarity": "Promo", "deckBuilderNr": 1_000_093},
            {"id": "c1-094", "name": "Giant Cape", "set_code": "c1", "type": "Trainer", "subtype": "Pokemon Tool", "rarity": "◊◊", "deckBuilderNr": 1_000_094},
            {"id": "c1-095", "name": "Rocky Helmet", "set_code": "c1", "type": "Trainer", "subtype": "Pokemon Tool", "rarity": "◊◊", "deckBuilderNr": 1_000_095},
        ]
        cat = CardCatalog(raw_cards, expansions)

        serebii_open_html = """
        <main>
          <h1>Mega Garchomp ex Drop Event</h1>
          <p>Win solo Step-Up Battles to earn Promo-B packs. Previous cards like Genetic Apex Mewtwo were featured. Archive: Limited Battle.</p>
        </main>
        """
        c_open = extract_event_constraints(
            title="Mega Garchomp ex Drop Event",
            detail_html=serebii_open_html,
            catalog=cat,
        )
        self.assertTrue(c_open.is_combat_event)
        self.assertIsNone(c_open.allowed_sets)
        self.assertEqual(c_open.target_expansion, "c1")

        decks = build_three_decks_for_event(
            event_title="Mega Garchomp ex Drop Event",
            event_summary="Evento abierto",
            constraints=c_open,
            catalog=cat,
        )
        self.assertEqual(len(decks), 3)
        for deck in decks:
            self.assertNotIn("Rare Candy", [c.name for c in deck.cards])

    def test_v5_pogo_intel_raid_hundo_gbl_and_render(self) -> None:
        # Fórmulas oficiales exactas de PC 100% IV (verificadas contra ScrapedDuck raids)
        self.assertEqual(calc_cp(285, 198, 172, 15, 15, 15, 20), 2136)
        self.assertEqual(calc_cp(285, 198, 172, 15, 15, 15, 25), 2671)
        self.assertEqual(calc_cp(152, 258, 260, 15, 15, 15, 20), 1633)
        self.assertEqual(calc_cp(152, 258, 260, 15, 15, 15, 25), 2041)

        weaks = dict(compute_weaknesses(("rock", "ground")))
        self.assertEqual(weaks["water"], 2.56)
        self.assertEqual(weaks["grass"], 2.56)
        self.assertEqual(weaks["fighting"], 1.6)

        raw_pokemon = [
            {"dex": 491, "speciesId": "darkrai", "speciesName": "Darkrai", "types": ["dark"], "baseStats": {"atk": 285, "def": 198, "hp": 172}, "fastMoves": ["SNARL"], "chargedMoves": ["DARK_PULSE"], "tags": ["mythical"], "defaultIVs": {"cp2500": [24, 10, 11, 13]}, "released": True, "family": {}},
            {"dex": 448, "speciesId": "lucario_mega", "speciesName": "Lucario (Mega)", "types": ["fighting", "steel"], "baseStats": {"atk": 310, "def": 175, "hp": 172}, "fastMoves": ["FORCE_PALM"], "chargedMoves": ["AURA_SPHERE"], "tags": ["mega"], "defaultIVs": {}, "released": True, "family": {}},
            {"dex": 448, "speciesId": "lucario", "speciesName": "Lucario", "types": ["fighting", "steel"], "baseStats": {"atk": 236, "def": 144, "hp": 172}, "fastMoves": ["COUNTER"], "chargedMoves": ["AURA_SPHERE"], "tags": [], "defaultIVs": {"cp1500": [19.5, 4, 15, 15]}, "released": True, "family": {}},
            {"dex": 639, "speciesId": "terrakion", "speciesName": "Terrakion", "types": ["rock", "fighting"], "baseStats": {"atk": 260, "def": 192, "hp": 209}, "fastMoves": ["DOUBLE_KICK"], "chargedMoves": ["SACRED_SWORD"], "tags": ["legendary"], "defaultIVs": {}, "released": True, "family": {}},
            {"dex": 68, "speciesId": "machamp_shadow", "speciesName": "Machamp (Shadow)", "types": ["fighting"], "baseStats": {"atk": 234, "def": 159, "hp": 207}, "fastMoves": ["COUNTER"], "chargedMoves": ["DYNAMIC_PUNCH"], "tags": ["shadow"], "defaultIVs": {"cp1500": [18, 4, 15, 15]}, "released": True, "family": {}},
            {"dex": 624, "speciesId": "pawniard", "speciesName": "Pawniard", "types": ["dark", "steel"], "baseStats": {"atk": 154, "def": 114, "hp": 128}, "fastMoves": ["FURY_CUTTER"], "chargedMoves": ["IRON_HEAD"], "tags": [], "defaultIVs": {"cp1500": [49, 4, 15, 15]}, "released": True, "family": {"evolutions": ["bisharp"]}},
            {"dex": 625, "speciesId": "bisharp", "speciesName": "Bisharp", "types": ["dark", "steel"], "baseStats": {"atk": 232, "def": 176, "hp": 163}, "fastMoves": ["SNARL"], "chargedMoves": ["DARK_PULSE"], "tags": [], "defaultIVs": {"cp2500": [38, 4, 15, 15]}, "released": True, "family": {"parent": "pawniard", "evolutions": ["kingambit"]}},
            {"dex": 983, "speciesId": "kingambit", "speciesName": "Kingambit", "types": ["dark", "steel"], "baseStats": {"atk": 238, "def": 203, "hp": 225}, "fastMoves": ["SNARL"], "chargedMoves": ["FOUL_PLAY", "IRON_HEAD"], "tags": [], "defaultIVs": {"cp2500": [25, 7, 15, 15]}, "released": True, "family": {"parent": "bisharp"}},
            {"dex": 809, "speciesId": "melmetal", "speciesName": "Melmetal", "types": ["steel"], "baseStats": {"atk": 226, "def": 190, "hp": 264}, "fastMoves": ["THUNDER_SHOCK"], "chargedMoves": ["DOUBLE_IRON_BASH", "SUPER_POWER"], "tags": ["mythical"], "defaultIVs": {"cp1500": [15, 4, 14, 15]}, "released": True, "family": {}},
        ]
        raw_moves = [
            {"moveId": "SNARL", "name": "Snarl", "type": "dark", "power": 5, "energy": 0, "energyGain": 13, "turns": 3},
            {"moveId": "DARK_PULSE", "name": "Dark Pulse", "type": "dark", "power": 80, "energy": 50, "energyGain": 0, "turns": 1},
            {"moveId": "FOUL_PLAY", "name": "Foul Play", "type": "dark", "power": 60, "energy": 40, "energyGain": 0, "turns": 1},
            {"moveId": "COUNTER", "name": "Counter", "type": "fighting", "power": 8, "energy": 0, "energyGain": 6, "turns": 2},
            {"moveId": "FORCE_PALM", "name": "Force Palm", "type": "fighting", "power": 13, "energy": 0, "energyGain": 10, "turns": 3},
            {"moveId": "DOUBLE_KICK", "name": "Double Kick", "type": "fighting", "power": 8, "energy": 0, "energyGain": 12, "turns": 3},
            {"moveId": "AURA_SPHERE", "name": "Aura Sphere", "type": "fighting", "power": 100, "energy": 55, "energyGain": 0, "turns": 1},
            {"moveId": "SACRED_SWORD", "name": "Sacred Sword", "type": "fighting", "power": 60, "energy": 35, "energyGain": 0, "turns": 1},
            {"moveId": "DYNAMIC_PUNCH", "name": "Dynamic Punch", "type": "fighting", "power": 90, "energy": 50, "energyGain": 0, "turns": 1},
            {"moveId": "FURY_CUTTER", "name": "Fury Cutter", "type": "bug", "power": 3, "energy": 0, "energyGain": 4, "turns": 1},
            {"moveId": "IRON_HEAD", "name": "Iron Head", "type": "steel", "power": 70, "energy": 50, "energyGain": 0, "turns": 1},
            {"moveId": "THUNDER_SHOCK", "name": "Thunder Shock", "type": "electric", "power": 3, "energy": 0, "energyGain": 9, "turns": 2},
            {"moveId": "DOUBLE_IRON_BASH", "name": "Double Iron Bash", "type": "steel", "power": 55, "energy": 35, "energyGain": 0, "turns": 1},
            {"moveId": "SUPER_POWER", "name": "Super Power", "type": "fighting", "power": 85, "energy": 40, "energyGain": 0, "turns": 1},
        ]
        rankings = {
            "great": [{"speciesId": "melmetal", "speciesName": "Melmetal", "score": 93.9, "moveset": ["THUNDER_SHOCK", "DOUBLE_IRON_BASH", "SUPER_POWER"], "counters": [{"opponent": "machamp_shadow"}]}],
            "ultra": [{"speciesId": "kingambit", "speciesName": "Kingambit", "score": 88.2, "moveset": ["SNARL", "FOUL_PLAY", "IRON_HEAD"], "counters": [{"opponent": "lucario"}]}],
            "master": [{"speciesId": "kingambit", "speciesName": "Kingambit", "score": 86.0, "moveset": ["SNARL", "FOUL_PLAY", "IRON_HEAD"], "counters": []}],
        }
        raids = [
            {"name": "Darkrai", "tier": "5-Star Raids", "canBeShiny": True, "types": [{"name": "dark"}], "boostedWeather": [{"name": "fog"}], "combatPower": {"normal": {"max": 2136}, "boosted": {"max": 2671}}},
        ]
        pogo_cat = PogoCatalog(raw_pokemon, raw_moves, rankings, raids)

        raid_card = build_raid_card("Darkrai", pogo_cat, context_title="Hora de Incursiones Darkrai")
        self.assertIsNotNone(raid_card)
        assert raid_card is not None
        self.assertIn("2136", raid_card.subtitle)
        self.assertIn("2671", raid_card.subtitle)
        # No duplica Lucario Mega + Lucario normal en la misma lista Top
        self.assertEqual(sum(1 for r in raid_card.right_rows if "Lucario" in r), 1)
        self.assertIn("Lucario", raid_card.search_string)

        cday_card = build_feature_pogo_card("Pawniard", pogo_cat, context_title="Día de la Comunidad Pawniard")
        self.assertIsNotNone(cday_card)
        assert cday_card is not None
        self.assertIn("Kingambit", cday_card.title)
        self.assertEqual(cday_card.search_string, "+Pawniard&4*,3*")

        weekly_cards = build_pogo_weekly_meta_report(pogo_cat)
        self.assertEqual(len(weekly_cards), 3)

        go_ev = AlertItem("scrapedduck:darkrai-hr", "pogo", "event", "Darkrai Raid Hour", "Desc", "https://ld", "ScrapedDuck")
        built_ev_cards = build_pogo_event_cards(go_ev, None, pogo_cat, context_title="Hora Legendaria Darkrai")
        self.assertEqual(len(built_ev_cards), 1)

        # Eventos genéricos sin jefe específico y noticias GO obtienen playbook accionable cuando include_playbook=True
        cd_future = AlertItem("scrapedduck:cd-dec", "pogo", "event", "December Community Day", "Desc", "https://ld", "ScrapedDuck")
        self.assertEqual(build_pogo_event_cards(cd_future, None, pogo_cat, context_title="Día de la Comunidad diciembre"), [])
        cd_playbook = build_pogo_event_cards(cd_future, None, pogo_cat, context_title="Día de la Comunidad diciembre", include_playbook=True)
        self.assertEqual(len(cd_playbook), 1)
        self.assertEqual(cd_playbook[0].title, "Plan Día de la Comunidad")

        # Eventos con especie en viñetas estructuradas pero resumen mencionando Community Day NO se clasifican como CD
        kecleon_ev = AlertItem(
            "serebii-go:kecleon",
            "pogo",
            "event",
            "Kecleon Appears",
            "Occurs during Community Day.",
            "https://sb",
            "Serebii GO",
            guide_bullets=("Featured Pokémon: Pawniard",),
        )
        kecleon_cards = build_pogo_event_cards(kecleon_ev, None, pogo_cat, context_title="Kecleon Appears", include_playbook=True)
        self.assertTrue(any("Pawniard" in c.title for c in kecleon_cards))
        self.assertFalse(any(c.title == "Plan Día de la Comunidad" for c in kecleon_cards))
        self.assertEqual(apply_post_translation_fixes("Max Particles from Pok&émon"), "Max Particles from Pokémon")

        with tempfile.TemporaryDirectory() as tmp:
            png = render_pogo_tactical_card(raid_card, Path(tmp) / "pogo_raid.png")
            self.assertTrue(png.exists())
            with Image.open(png) as im:
                self.assertEqual(im.size, (1080, 720))

        cap = build_pogo_tactical_caption(raid_card)
        self.assertIn("<code>", cap)
        self.assertLessEqual(len(cap), 1024)
        kb = build_pogo_tactical_keyboard(raid_card, fallback_url="https://leekduck.com/boss/")
        self.assertEqual(kb["inline_keyboard"][0][0]["url"], "https://leekduck.com/boss/")

    def test_v6_weekly_codes_digest_and_unified_catalog(self) -> None:
        # 1. Ventana horaria de consolidado de códigos: Domingos >= 20:00 COT (08:23 PM COT)
        st = default_state()
        sun_1923_cot = datetime(2026, 11, 23, 0, 23, tzinfo=timezone.utc)  # Domingo 19:23 COT
        sun_2023_cot = datetime(2026, 11, 23, 1, 23, tzinfo=timezone.utc)  # Domingo 20:23 COT
        self.assertFalse(should_send_weekly_codes(st, now_utc=sun_1923_cot)[0])
        due, wkey = should_send_weekly_codes(st, now_utc=sun_2023_cot)
        self.assertTrue(due)
        st["last_weekly_codes_week"] = wkey
        self.assertFalse(should_send_weekly_codes(st, now_utc=sun_2023_cot)[0])

        # 2. Parser de códigos TCG Pocket descarta expirados y conserva vigentes
        tcgp_codes_html = """
        <table>
          <tr><th>Code</th><th>Release Date</th><th>Rewards</th><th>Expiry Date</th></tr>
          <tr><td>NEWGIFT2027</td><td>Nov 18, 2026</td><td>24 Pack Hourglass</td><td>Jan 31, 2027</td></tr>
          <tr><td>33V33S5MM3R</td><td>Jul 5, 2025</td><td>24 Pack Hourglass</td><td>Aug 31, 2025</td></tr>
        </table>
        """
        res_codes = parse_ptcgpocket_codes_html(tcgp_codes_html, now_utc=datetime(2026, 11, 18, 16, 0, tzinfo=timezone.utc))
        self.assertEqual([x.promo_code for x in res_codes.items], ["NEWGIFT2027"])

        # 3. Consolidado cruza fechas desde ScrapedDuck + LeekDuck + TCGP y renderiza tarjeta
        go_code = AlertItem(
            "leekduck-promo:ADIDASxPOKEMON",
            "pogo",
            "code",
            "adidas Shoes",
            "Canje",
            "https://ld",
            "LeekDuck Promo",
            promo_code="ADIDASxPOKEMON",
            redeem_url="https://store.pokemongo.com/offer-redemption?passcode=ADIDASxPOKEMON",
            rewards="adidas shoes",
            expires_at="January 15, 2027 at 11:59 PM",
            language="en",
        )
        events_cache = {
            "adidas-ev": {
                "eventID": "adidas-ev",
                "start": "2026-09-25T00:00:00Z",
                "end": "2027-01-15T23:59:00Z",
                "extraData": {"promocodes": ["ADIDASxPOKEMON"]},
            }
        }
        entries = build_active_code_entries(
            [go_code, res_codes.items[0]],
            events_cache,
            st,
            now_utc=datetime(2026, 11, 18, 16, 0, tzinfo=timezone.utc),
            enable_remote=False,
        )
        self.assertEqual(len(entries), 2)
        adidas = next(e for e in entries if e.code == "ADIDASxPOKEMON")
        self.assertEqual(adidas.start_date, "2026-09-25")
        self.assertEqual(adidas.end_date, "2027-01-15")
        self.assertIn("25 sep 2026", adidas.window_label)
        cap = build_weekly_codes_caption(entries, week_label=wkey)
        self.assertIn("<code>ADIDASxPOKEMON</code>", cap)
        self.assertIn("<code>NEWGIFT2027</code>", cap)
        kb = build_weekly_codes_keyboard(entries)
        self.assertEqual(len(kb["inline_keyboard"][0]), 2)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            png_codes = render_weekly_codes_card(entries, tmp_dir / "codes.png", week_label=wkey)
            self.assertTrue(png_codes.exists())
            with Image.open(png_codes) as im:
                self.assertEqual(im.size, (1080, 720))

            # 4. Catálogo JSON unificado fusiona portales repetidos y es idempotente sin falsos cambios
            serebii_ev = AlertItem(
                "serebii-tcgp:df",
                "tcgp",
                "event",
                "Doble fusión Combates Limitados",
                "Desc",
                "https://serebii",
                "Serebii TCGP",
                language="es",
                guide_bullets=("Misiones: Abrir 1 sobre -> Sobre Promo C",),
                starts_on="2026-11-18",
                expires_at="2026-12-02",
            )
            ptcg_ev = AlertItem(
                "ptcgpocket-gg:df",
                "tcgp",
                "event",
                "Doble fusión (C1) Combates Limitados",
                "Desc 2",
                "https://ptcg",
                "PTCGPocket.gg",
                language="es",
                starts_on="2026-11-18",
            )
            hist_path = tmp_dir / "data" / "events_history.json"
            js_path = tmp_dir / "docs" / "events_data.js"
            sample_decks = [
                {
                    "title": "Opción 1: Primarina",
                    "mission_tag": "Solo Agua",
                    "energy_label": "Agua",
                    "strategy": "Presión rápida con Primarina.",
                    "cards": ["2× Popplio", "2× Primarina"],
                    "qr_url": "https://api.qrserver.com/v1/create-qr-code/?data=abc",
                    "champion_url": "",
                }
            ]
            sample_pogo = [
                {
                    "title": "Darkrai",
                    "subtitle": "Incursión 5★",
                    "badge_label": "RAID 5★",
                    "left_heading": "Top Counters",
                    "left_rows": ["Lucario (Contraataque)"],
                    "right_heading": "PC 100% IV",
                    "right_rows": ["2136 normal · 2671 clima"],
                    "explanation": "Débil a Lucha, Bicho y Hada.",
                    "search_string": "fighting,bug,fairy",
                    "info_url": "https://www.pokebattler.com/raids",
                }
            ]
            records = [
                {"raw": AlertItem("leekduck-promo:ADIDASxPOKEMON", "pogo", "code", "Zapatos adidas", "Desc", "https://ld", "LeekDuck", promo_code="ADIDASxPOKEMON", rewards="Zapatos adidas", language="es"), "localized": AlertItem("leekduck-promo:ADIDASxPOKEMON", "pogo", "code", "Zapatos adidas", "Desc", "https://ld", "LeekDuck", promo_code="ADIDASxPOKEMON", rewards="Zapatos adidas", language="es"), "extra_ev": None, "events_cache": events_cache, "tactical_cards": sample_pogo},
                {"raw": serebii_ev, "localized": serebii_ev, "extra_ev": None, "events_cache": events_cache, "tactical_summary": "3 mazos QR", "recommended_decks": sample_decks},
                {"raw": ptcg_ev, "localized": ptcg_ev, "extra_ev": None, "events_cache": events_cache, "recommended_decks": []},
            ]
            doc1, ch1 = sync_events_catalog(history_path=hist_path, dashboard_js_path=js_path, records_input=records, now_utc=datetime(2026, 11, 18, 16, 0, tzinfo=timezone.utc))
            self.assertTrue(ch1)
            self.assertEqual(doc1["stats"]["total"], 2)  # Dual Fusion se fusionó en 1 evento único
            self.assertTrue(js_path.exists())
            self.assertIn("window.POKE_ALERTS_DB", js_path.read_text(encoding="utf-8"))
            loaded = load_events_history(hist_path)
            self.assertEqual(loaded["stats"]["codes_active"], 1)
            df_ev = next(e for e in loaded["events"] if e["game"] == "tcgp")
            self.assertEqual(len(df_ev["recommended_decks"]), 1)  # ptcg_ev vacío no sobrescribió los mazos de serebii
            go_ev = next(e for e in loaded["events"] if e["game"] == "pogo")
            self.assertEqual(len(go_ev["tactical_cards"]), 1)

            # Segunda ejecución idéntica NO marca cambio falso (evita commits vacíos cada hora)
            _, ch2 = sync_events_catalog(history_path=hist_path, dashboard_js_path=js_path, records_input=records, now_utc=datetime(2026, 11, 18, 17, 0, tzinfo=timezone.utc))
            self.assertFalse(ch2)

            # Verifica que el dashboard CK10 inicia en "all", es adaptable y renderiza mazos/counters
            dash_html = Path(__file__).resolve().parents[1].joinpath("docs", "index.html").read_text(encoding="utf-8")
            self.assertIn('let selectedGame = "all"', dash_html)
            self.assertIn("openEventModal", dash_html)
            self.assertIn("evModal", dash_html)
            self.assertIn("btnThisWeek", dash_html)
            self.assertIn("selectWeekBand", dash_html)
            self.assertIn("getThisWeekRange", dash_html)
            self.assertIn("matchesCalendarWindow", dash_html)
            self.assertIn("matchesEventSearch", dash_html)
            self.assertIn("editDistanceMax", dash_html)
            self.assertIn("renderDecksDrawer", dash_html)

            # Verifica guía accionable y limpieza EN->ES offline para Telegram y Modal
            from src.event_guide import build_event_action_guide
            from src.telegram_client import build_telegram_caption
            g_df = build_event_action_guide(serebii_ev, decks_count=3)
            self.assertIn("Versus", g_df)
            self.assertIn("Encuentro de evento", g_df)
            wp_ev = AlertItem("serebii-tcgp:wp", "tcgp", "event", "Wonder Pick Event", "Bonus picks", "https://sb", "Serebii", language="es")
            self.assertIn("30 min", build_event_action_guide(wp_ev))
            cap_df = build_telegram_caption(serebii_ev)
            self.assertIn("Qué tienes que hacer:", cap_df)
            self.assertEqual(apply_post_translation_fixes("Win 9 battles & Open 2 booster packs"), "Gana 9 batallas & Abre 2 sobres")
            from src.models import format_item_dates_es
            self.assertEqual(format_item_dates_es(None, "January 15, 2027 at 11:59 PM"), "15 ene 2027")
            self.assertEqual(format_item_dates_es("2026-11-19", "2026-11-19 al 2026-11-19"), "19 nov 2026")
            self.assertIn("renderPogoDrawer", dash_html)
            self.assertIn("Diseñado y Desarrollado por Andres Camelo 3165364723 — Estado CK10", dash_html)

    def test_v7_deck_synergy_no_energy_self_sabotage_and_dotgg_filter(self) -> None:
        from unittest.mock import MagicMock
        from src.deck_qr import extract_ptcgpocket_event_decks

        exps = [{"id": "pa", "name": "Promo-A"}, {"id": "c1", "name": "Dual Fusion"}, {"id": "pc", "name": "Promo-C"}]
        raw_cards = [
            # Self-discarding Pikachu ex (sin ramp Eléctrico)
            {"id": "c1-043", "name": "Pikachu ex", "set_code": "c1", "type": "Pokémon", "subtype": "Lightning", "stage": "Basic", "rarity": "◊◊◊◊", "ex": True, "mega": False, "health": 120, "retreat": 1, "attacks": {"1": {"cost": "LLC", "damage": "130", "effect": "Discard 2 [L] Energy from this Pokémon."}}, "deckBuilderNr": 2001},
            # Raboot + Azumarill + Lopunny (Rabbit Jumping)
            {"id": "c1-022", "name": "Scorbunny", "set_code": "c1", "type": "Pokémon", "subtype": "Fire", "stage": "Basic", "rarity": "◊", "ex": False, "mega": False, "health": 50, "retreat": 1, "attacks": {"1": {"cost": "C", "name": "Rabbit Jumping", "damage": "20", "effect": "Flip 2 coins."}}, "deckBuilderNr": 2002},
            {"id": "c1-023", "name": "Raboot", "set_code": "c1", "type": "Pokémon", "subtype": "Fire", "stage": "Stage 1", "evolves_from": "Scorbunny", "rarity": "◊◊", "ex": False, "mega": False, "health": 70, "retreat": 1, "ability": {"exists": True, "name": "Jumping Coach", "effect": "As long as this Pokémon is in play, flip 3 more coins for the Rabbit Jumping attack used by your Pokémon."}, "attacks": {"1": {"cost": "C", "name": "Headbutt", "damage": "30"}}, "deckBuilderNr": 2003},
            {"id": "c1-058", "name": "Marill", "set_code": "c1", "type": "Pokémon", "subtype": "Psychic", "stage": "Basic", "rarity": "◊", "ex": False, "mega": False, "health": 60, "retreat": 1, "attacks": {"1": {"cost": "P", "name": "Rollout", "damage": "20"}}, "deckBuilderNr": 2004},
            {"id": "c1-059", "name": "Azumarill", "set_code": "c1", "type": "Pokémon", "subtype": "Psychic", "stage": "Stage 1", "evolves_from": "Marill", "rarity": "◊◊", "ex": False, "mega": False, "health": 120, "retreat": 3, "attacks": {"1": {"cost": "PC", "name": "Rabbit Jumping", "damage": "60", "effect": "Flip 2 coins. This attack does 60 damage for each heads."}}, "deckBuilderNr": 2005},
            {"id": "c1-115", "name": "Buneary", "set_code": "c1", "type": "Pokémon", "subtype": "Colorless", "stage": "Basic", "rarity": "◊", "ex": False, "mega": False, "health": 50, "retreat": 1, "attacks": {"1": {"cost": "C", "name": "Rabbit Jumping", "damage": "20", "effect": "Flip 2 coins. This attack does 20 damage for each heads."}}, "deckBuilderNr": 2006},
            {"id": "c1-116", "name": "Lopunny", "set_code": "c1", "type": "Pokémon", "subtype": "Colorless", "stage": "Stage 1", "evolves_from": "Buneary", "rarity": "◊◊", "ex": False, "mega": False, "health": 100, "retreat": 1, "attacks": {"1": {"cost": "C", "name": "Rabbit Jumping", "damage": "40", "effect": "Flip 2 coins. This attack does 40 damage for each heads."}}, "deckBuilderNr": 2007},
            # Paldean Clodsire + Whiscash + Rika
            {"id": "c1-073", "name": "Paldean Wooper", "set_code": "c1", "type": "Pokémon", "subtype": "Fighting", "stage": "Basic", "rarity": "◊", "ex": False, "mega": False, "health": 60, "retreat": 1, "attacks": {"1": {"cost": "F", "name": "Mud-Slap", "damage": "20"}}, "deckBuilderNr": 2008},
            {"id": "c1-074", "name": "Paldean Clodsire", "set_code": "c1", "type": "Pokémon", "subtype": "Fighting", "stage": "Stage 1", "evolves_from": "Paldean Wooper", "rarity": "◊◊◊", "ex": False, "mega": False, "health": 130, "retreat": 3, "attacks": {"1": {"cost": "FFF", "name": "Earthquake", "damage": "130", "effect": "This attack also does 20 damage to each of your Benched Pokémon."}}, "deckBuilderNr": 2009},
            {"id": "c1-077", "name": "Barboach", "set_code": "c1", "type": "Pokémon", "subtype": "Fighting", "stage": "Basic", "rarity": "◊", "ex": False, "mega": False, "health": 60, "retreat": 1, "attacks": {"1": {"cost": "F", "name": "Vibration", "damage": "20"}}, "deckBuilderNr": 2010},
            {"id": "c1-078", "name": "Whiscash", "set_code": "c1", "type": "Pokémon", "subtype": "Fighting", "stage": "Stage 1", "evolves_from": "Barboach", "rarity": "◊◊", "ex": False, "mega": False, "health": 120, "retreat": 3, "attacks": {"1": {"cost": "F", "name": "Power Press", "damage": "40", "effect": "If this Pokémon has at least 3 extra [F] Energy attached, this attack does 60 more damage."}}, "deckBuilderNr": 2011},
            # Umbreon + Pidgeot + Blue's Provocation
            {"id": "c1-107", "name": "Eevee", "set_code": "c1", "type": "Pokémon", "subtype": "Colorless", "stage": "Basic", "rarity": "◊", "ex": False, "mega": False, "health": 60, "retreat": 1, "attacks": {"1": {"cost": "C", "name": "Find a Friend", "damage": "0"}}, "deckBuilderNr": 2012},
            {"id": "c1-084", "name": "Umbreon", "set_code": "c1", "type": "Pokémon", "subtype": "Darkness", "stage": "Stage 1", "evolves_from": "Eevee", "rarity": "◊◊◊", "ex": False, "mega": False, "health": 90, "retreat": 1, "attacks": {"1": {"cost": "D", "name": "Moonlit Raid", "damage": "30", "effect": "If your opponent's Active Pokémon is a Basic Pokémon, this attack does 50 more damage."}}, "deckBuilderNr": 2013},
            {"id": "c1-102", "name": "Pidgey", "set_code": "c1", "type": "Pokémon", "subtype": "Colorless", "stage": "Basic", "rarity": "◊", "ex": False, "mega": False, "health": 60, "retreat": 1, "attacks": {"1": {"cost": "C", "name": "Gust", "damage": "20"}}, "deckBuilderNr": 2014},
            {"id": "c1-103", "name": "Pidgeotto", "set_code": "c1", "type": "Pokémon", "subtype": "Colorless", "stage": "Stage 1", "evolves_from": "Pidgey", "rarity": "◊◊", "ex": False, "mega": False, "health": 80, "retreat": 1, "attacks": {"1": {"cost": "C", "name": "Gust", "damage": "30"}}, "deckBuilderNr": 2015},
            {"id": "c1-104", "name": "Pidgeot", "set_code": "c1", "type": "Pokémon", "subtype": "Colorless", "stage": "Stage 2", "evolves_from": "Pidgeotto", "rarity": "◊◊◊", "ex": False, "mega": False, "health": 130, "retreat": 1, "attacks": {"1": {"cost": "C", "name": "Wing Attack", "damage": "40", "effect": "If your opponent's Active Pokémon is an Evolution Pokémon, this attack does 80 more damage."}}, "deckBuilderNr": 2016},
            # Future unreleased Promo-C that must NOT leak into C1 Limited Battles
            {"id": "pc-013", "name": "Mega Dragonite ex", "set_code": "pc", "type": "Pokémon", "subtype": "Dragon", "stage": "Stage 2", "rarity": "◊◊◊◊", "ex": True, "mega": True, "health": 240, "retreat": 4, "attacks": {"1": {"cost": "WLCCC", "damage": "250"}}, "deckBuilderNr": 2099},
            # Trainers C1 & Promo-A
            {"id": "pa-001", "name": "Potion", "set_code": "pa", "type": "Trainer", "subtype": "Item", "rarity": "Promo", "card_text": "Heal 20 damage.", "deckBuilderNr": 1_000_001},
            {"id": "pa-002", "name": "X Speed", "set_code": "pa", "type": "Trainer", "subtype": "Item", "rarity": "Promo", "card_text": "Retreat cost is 1 less.", "deckBuilderNr": 1_000_002},
            {"id": "pa-005", "name": "Poké Ball", "set_code": "pa", "type": "Trainer", "subtype": "Item", "rarity": "Promo", "card_text": "Put 1 random Basic Pokémon into your hand.", "deckBuilderNr": 1_000_003},
            {"id": "pa-006", "name": "Red Card", "set_code": "pa", "type": "Trainer", "subtype": "Item", "rarity": "Promo", "card_text": "Opponent shuffles hand and draws 3.", "deckBuilderNr": 1_000_007},
            {"id": "pa-007", "name": "Professor's Research", "set_code": "pa", "type": "Trainer", "subtype": "Supporter", "rarity": "Promo", "card_text": "Draw 2 cards.", "deckBuilderNr": 1_000_004},
            {"id": "c1-120", "name": "Super Potion", "set_code": "c1", "type": "Trainer", "subtype": "Item", "rarity": "◊", "card_text": "Heal 40 damage from 1 of your Pokémon that has any Energy attached. If you healed any damage in this way, discard a random Energy from that Pokémon.", "deckBuilderNr": 1_000_167},
            {"id": "c1-121", "name": "Max Repel", "set_code": "c1", "type": "Trainer", "subtype": "Item", "rarity": "◊", "card_text": "Switch out your opponent's Active Stage 2 Pokémon to the Bench.", "deckBuilderNr": 1_000_168},
            {"id": "c1-123", "name": "Eviolite", "set_code": "c1", "type": "Trainer", "subtype": "Tool", "rarity": "◊◊", "card_text": "The Basic Pokémon this card is attached to takes -20 damage.", "deckBuilderNr": 1_000_170},
            {"id": "c1-126", "name": "Blue's Provocation", "set_code": "c1", "type": "Trainer", "subtype": "Supporter", "rarity": "◊◊", "card_text": "You can use this card only if you have Venusaur, Charizard, Blastoise, or Pidgeot in play. Switch in 1 of your opponent's Benched Pokémon to the Active Spot.", "deckBuilderNr": 1_000_173},
            {"id": "c1-127", "name": "Serena's Choice", "set_code": "c1", "type": "Trainer", "subtype": "Supporter", "rarity": "◊◊", "card_text": "Look at the top 3 cards of your deck and put 1 of them into your hand.", "deckBuilderNr": 1_000_174},
            {"id": "c1-128", "name": "Rika", "set_code": "c1", "type": "Trainer", "subtype": "Supporter", "rarity": "◊◊", "card_text": "Produce 2 [F] Energy from your Energy Zone, and attach it to 1 of your Whiscash or Paldean Clodsire.", "deckBuilderNr": 1_000_175},
            {"id": "c1-131", "name": "Abandoned Station", "set_code": "c1", "type": "Trainer", "subtype": "Stadium", "rarity": "◊◊", "card_text": "Flip a coin. If heads, draw a card.", "deckBuilderNr": 1_000_178},
        ]
        cat = CardCatalog(raw_cards, exps)
        serebii_like_html = """
        <main>
          <p>Limited Battle: You can only use cards from Dual Fusion, and promo cards Promo-C Vol. 1 exceptions below</p>
        </main>
        """
        c_lim = extract_event_constraints(title="Dual Fusion Limited Battles", detail_html=serebii_like_html, catalog=cat)
        self.assertEqual(c_lim.allowed_sets, ("c1",))  # Nunca filtra Promo-C completo ni Mega Dragonite ex

        decks = build_three_decks_for_event(
            event_title="Fusión Dual Partidas limitadas",
            event_summary="Evento C1",
            constraints=c_lim,
            catalog=cat,
        )
        self.assertEqual(len(decks), 3)
        # El generador autónomo por sí solo deduce Raboot + Lopunny + Azumarill como Opción 1
        d1_pks = {c.name for c in decks[0].cards if c.is_pokemon}
        d1_trs = {c.name for c in decks[0].cards if not c.is_pokemon}
        self.assertEqual(d1_pks, {"Scorbunny", "Raboot", "Buneary", "Lopunny", "Marill", "Azumarill"})
        self.assertEqual(d1_trs, {"Poké Ball", "Professor's Research", "Serena's Choice", "X Speed"})
        self.assertEqual(decks[0].energy_types, (5,))
        # Opción 3 autónoma deduce Umbreon + Pidgeot + Blue's Provocation
        d3_pks = {c.name for c in decks[2].cards if c.is_pokemon}
        d3_trs = {c.name for c in decks[2].cards if not c.is_pokemon}
        self.assertEqual(d3_pks, {"Eevee", "Umbreon", "Pidgey", "Pidgeotto", "Pidgeot"})
        self.assertIn("Blue's Provocation", d3_trs)
        for d in decks:
            tr_names = {c.name for c in d.cards if not c.is_pokemon}
            pk_names = {c.name for c in d.cards if c.is_pokemon}
            self.assertNotIn("Super Potion", tr_names)
            if "Pikachu ex" not in pk_names:
                self.assertNotIn("Eviolite", tr_names)
            if "Paldean Clodsire" in pk_names:
                self.assertIn("Rika", tr_names)
                self.assertIn("Rika", describe_deck_strategy(d))

        # DotGG Extractor: incluye evento player deck y descarta CPU Drop Event
        ptcg_html = """
        <h3>Umbreon Pidgeot</h3>
        <div class="RootOfEmbeddedDeck" data-deck="umbreon-pidgeot-event-deck" data-atts='{"esig":"abc"}'></div>
        <h3>Rayquaza ex Drop event (Advanced)</h3>
        <div class="RootOfEmbeddedDeck" data-deck="rayquaza-promo-drop" data-atts='{"esig":"xyz"}'></div>
        """
        fake_sess = MagicMock()
        fake_resp = MagicMock(ok=True, text="{}")
        fake_resp.json.return_value = {
            "deck": {
                "C1-084": "2", "C1-102": "2", "C1-103": "2", "C1-104": "2", "C1-107": "2",
                "C1-126": "2", "C1-127": "2", "PROMO-002": "2", "PROMO-005": "2", "PROMO-007": "2",
            }
        }
        fake_sess.get.return_value = fake_resp
        dotgg_decks = extract_ptcgpocket_event_decks(fake_sess, detail_html=ptcg_html, constraints=c_lim, catalog=cat)
        self.assertEqual(len(dotgg_decks), 1)
        self.assertEqual(fake_sess.get.call_count, 1)  # Saltó el mazo CPU sin llamar a la API
        self.assertIn("junto a Umbreon", describe_deck_strategy(dotgg_decks[0]))

    def test_v8_telegram_retry_on_network_and_5xx(self) -> None:
        from unittest.mock import MagicMock, patch
        import requests
        from src.telegram_client import send_telegram_text

        resp_502 = MagicMock(ok=False, status_code=502, text="Bad Gateway")
        resp_ok = MagicMock(ok=True, status_code=200, text='{"ok":true}')
        with (
            patch("src.telegram_client.time.sleep", return_value=None),
            patch(
                "src.telegram_client.requests.post",
                side_effect=[requests.ConnectionError("transient reset"), resp_502, resp_ok],
            ) as mock_post,
        ):
            send_telegram_text(bot_token="tok", chat_id="123", text="Prueba")
            self.assertEqual(mock_post.call_count, 3)

    def test_v9_cross_source_launch_reminder_and_authoritative_start_date(self) -> None:
        # Regresión real: PTCGPocket.gg vio el preview el 17/11 bajo topic_key viejo con '-missions',
        # y luego Serebii publica el evento activo con starts_on='2026-11-20' y topic_key sin '-missions'.
        st = default_state()
        st["initialized"] = True
        st["seen_uids"]["ptcgpocket-gg:https://ptcgpocket.gg/vee-vee-eevee-missions/"] = "2026-11-17T18:05:14Z"
        st["seen_topics"]["tcgp:vee-vee-eevee-missions"] = "2026-11-17T18:05:14Z"

        ptcg_preview = AlertItem(
            uid="ptcgpocket-gg:https://ptcgpocket.gg/vee-vee-eevee-missions/",
            game="tcgp",
            kind="event",
            title="Vee Vee! Eevee Missions",
            summary="Preview",
            url="https://ptcgpocket.gg/vee-vee-eevee-missions/",
            source_name="PTCGPocket.gg",
            expires_at="2026-11-05",
            starts_on=None,
        )
        serebii_live = AlertItem(
            uid="serebii-tcgp:https://www.serebii.net/tcgpocket/events/veeveeeeveemissions.shtml",
            game="tcgp",
            kind="event",
            title="Vee Vee Eevee Missions",
            summary="Active event",
            url="https://www.serebii.net/tcgpocket/events/veeveeeeveemissions.shtml",
            source_name="Serebii TCGP",
            expires_at="November 20th - December 15th 2026",
            starts_on="2026-11-20",
        )
        # Incluso si el preview sin starts_on llega primero en la lista, el recordatorio de Serebii se dispara
        pending, _ = select_pending_alerts(
            st,
            [ptcg_preview, serebii_live],
            now_utc=datetime(2026, 11, 21, 11, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].uid, serebii_live.uid)
        self.assertTrue(pending[0].is_launch_reminder)

        # En el catálogo, la fecha autoritativa de Serebii (2026-11-20) reemplaza la publicación previa (2026-11-05)
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_dir = Path(tmpdir)
            hist_path = tmp_dir / "data" / "events_history.json"
            js_path = tmp_dir / "docs" / "events_data.js"
            doc1, _ = sync_events_catalog(
                history_path=hist_path,
                dashboard_js_path=js_path,
                records_input=[{"raw": ptcg_preview, "localized": ptcg_preview.with_spanish_copy(title="Vee Vee! Eevee Misiones", summary="Desc")}],
                now_utc=datetime(2026, 11, 18, 16, 0, tzinfo=timezone.utc),
            )
            self.assertEqual(doc1["events"][0]["start_date"], "2026-11-05")
            doc2, _ = sync_events_catalog(
                history_path=hist_path,
                dashboard_js_path=js_path,
                records_input=[
                    {"raw": ptcg_preview, "localized": ptcg_preview.with_spanish_copy(title="Vee Vee! Eevee Misiones", summary="Desc")},
                    {"raw": serebii_live, "localized": serebii_live.with_spanish_copy(title="Misiones Eevee vii vii", summary="Evento activo")},
                ],
                now_utc=datetime(2026, 11, 21, 11, 0, tzinfo=timezone.utc),
            )
            ev = doc2["events"][0]
            self.assertEqual(ev["start_date"], "2026-11-20")
            self.assertEqual(ev["end_date"], "2026-12-15")
            self.assertEqual(ev["title"], "Misiones Eevee vii vii")

    def test_v10_weekly_meta_parses_drops_ties_and_dual_deck_weight(self) -> None:
        html = """
        <table>
          <tr data-placing="1">
            <td>1</td><td>Champ</td><td>8 - 1 - 1</td>
            <td><a href="/tournament/t1/player/p1/decklist">list</a></td>
            <td><a href="/tournament/t1/metagame/hoopa-absol"><span data-tooltip="Hoopa ex Mega Absol ex"></span></a></td>
          </tr>
          <tr data-placing="151">
            <td>151</td><td>Dropped</td><td>1 - 3 - 0 drop</td>
            <td><a href="/tournament/t1/player/p2/decklist">list</a></td>
            <td><a href="/tournament/t1/metagame/hoopa-absol"><span data-tooltip="Hoopa ex Mega Absol ex"></span></a></td>
          </tr>
          <tr data-placing="2">
            <td>2</td><td>DualPlayer</td><td>7 - 2 - 0</td>
            <td><a href="/tournament/t1/player/p3/decklist">list</a></td>
            <td>
              <a href="/tournament/t1/metagame/hoopa-absol"><span data-tooltip="Hoopa ex Mega Absol ex"></span></a>
              <a href="/tournament/t1/metagame/charizard-entei"><span data-tooltip="Mega Charizard Y ex Entei ex"></span></a>
            </td>
          </tr>
        </table>
        """
        rows = parse_tournament_standings_rows(html)
        self.assertEqual(len(rows), 4)
        # Normal finish con empate
        self.assertEqual((rows[0]["wins"], rows[0]["losses"], rows[0]["ties"], rows[0]["weight"], rows[0]["is_dual_deck"]), (8, 1, 1, 1.0, False))
        # Jugador eliminado ("drop"): sus derrotas DEBEN contarse (sin sesgo de supervivencia)
        self.assertEqual((rows[1]["wins"], rows[1]["losses"], rows[1]["ties"]), (1, 3, 0))
        # Torneo Dual-Deck: cada mazo pesa 0.5 y queda marcado is_dual_deck=True
        self.assertEqual((rows[2]["weight"], rows[2]["is_dual_deck"]), (0.5, True))
        self.assertEqual((rows[3]["weight"], rows[3]["is_dual_deck"]), (0.5, True))

    def test_v11_catalog_published_at_and_undated_old_event_expiry(self) -> None:
        # Regresión: eventos sin fecha de fin de un mes anterior (>21 días) vencen a 'finalizado'
        # sin borrarse nunca de la base, y `published_at` registra día y hora exacta de notificación.
        old_undated = AlertItem(
            uid="ptcgpocket-gg:https://ptcgpocket.gg/old-oct-event/",
            game="tcgp",
            kind="event",
            title="October Undated Blog Event",
            summary="Old",
            url="https://ptcgpocket.gg/old-oct-event/",
            source_name="PTCGPocket.gg",
            expires_at="2026-10-30",
        )
        fresh_live = AlertItem(
            uid="serebii-tcgp:https://www.serebii.net/tcgpocket/events/new-nov.shtml",
            game="tcgp",
            kind="event",
            title="November Live Event",
            summary="Active",
            url="https://www.serebii.net/tcgpocket/events/new-nov.shtml",
            source_name="Serebii TCGP",
            expires_at="November 20th - December 15th 2026",
            starts_on="2026-11-20",
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_dir = Path(tmpdir)
            hist_path = tmp_dir / "data" / "events_history.json"
            js_path = tmp_dir / "docs" / "events_data.js"
            t1 = datetime(2026, 11, 23, 14, 23, 0, tzinfo=timezone.utc)
            doc, _ = sync_events_catalog(
                history_path=hist_path,
                dashboard_js_path=js_path,
                records_input=[
                    {"raw": old_undated, "localized": old_undated.with_spanish_copy(title="Evento Octubre", summary="Viejo")},
                    {"raw": fresh_live, "localized": fresh_live.with_spanish_copy(title="Evento Noviembre", summary="Activo"), "was_notified": True},
                ],
                now_utc=t1,
            )
            by_title = {e["title"]: e for e in doc["events"]}
            # El evento de octubre sin end_date (>21 días, mes previo) queda 'finalizado' pero sigue en la base
            self.assertEqual(by_title["Evento Octubre"]["status"], "finalizado")
            # El evento notificado guarda published_at exacto
            self.assertEqual(by_title["Evento Noviembre"]["status"], "activo")
            self.assertEqual(by_title["Evento Noviembre"]["published_at"], "2026-11-23T14:23:00Z")

            # 3 meses después (2027-02-23): ambos siguen en la base histórica (nada se borra) y ambos son 'finalizado'
            t_3m = datetime(2027, 2, 23, 15, 0, 0, tzinfo=timezone.utc)
            doc_3m, _ = sync_events_catalog(
                history_path=hist_path,
                dashboard_js_path=js_path,
                records_input=[],
                now_utc=t_3m,
            )
            self.assertEqual(len(doc_3m["events"]), 2)
            self.assertTrue(all(e["status"] == "finalizado" for e in doc_3m["events"]))

    def test_v12_full_milestones_non_combat_login_and_deck_upgrade_monitor(self) -> None:
        from src.event_guide import (
            build_event_action_guide,
            classify_event_activities,
            extract_event_milestones,
        )
        from src.main import _is_strictly_better_deck_set

        # 1. Serebii con >10 misiones: NO se trunca a 3 filas y pone "Gana 1/3/5/9 batallas" primero
        serebii_limited = """
        <main>
          <p>This event is a Limited Battle event. You can only use cards from Dual Fusion. Event Shop Exchange Ticket.</p>
          <table class="dextable">
            <tr><td>Task</td><td>Pic</td><td>Reward</td><td>Quantity</td></tr>
            <tr><td>Log in</td><td><img src="/tcgpocket/items/.png"></td><td></td><td></td></tr>
            <tr><td>Use pack stamina to open 1 booster pack</td><td></td><td>Promo Pack C Series Vol. 1</td><td>1</td></tr>
            <tr><td>Participate in 1 battle</td><td></td><td>Promo Pack C Series Vol. 1</td><td>1</td></tr>
            <tr><td>Win 1 battle</td><td></td><td>Mega Mewtwo X (Coin)</td><td>1</td></tr>
            <tr><td>Win 3 battles</td><td></td><td>Promo Pack C Series Vol. 1</td><td>1</td></tr>
            <tr><td>Win 5 battles</td><td></td><td>Mega Mewtwo X (Sleeves)</td><td>1</td></tr>
            <tr><td>Win 9 battles</td><td></td><td>Mega Mewtwo X (Playmat)</td><td>1</td></tr>
          </table>
        </main>
        """
        _, bullets = parse_serebii_detail_html(serebii_limited)
        ev_lim = AlertItem(
            uid="serebii-tcgp:dual-fusion",
            game="tcgp",
            kind="event",
            title="Fusión Dual Partidas limitadas",
            summary="Limited Battle",
            url="https://www.serebii.net/tcgpocket/events/dualfusionlimitedbattles.shtml",
            source_name="Serebii TCGP",
            guide_bullets=tuple(bullets),
        )
        ms = extract_event_milestones(ev_lim)
        self.assertGreaterEqual(len(ms), 7)
        self.assertTrue(ms[0].startswith("Gana 1 batalla → 1× Mega Mewtwo X (Moneda)"))
        self.assertTrue(any("Gana 9 batallas → 1× Mega Mewtwo X (Tapete)" in m for m in ms))
        req_b, acts = classify_event_activities(ev_lim, milestones=ms)
        self.assertTrue(req_b)
        self.assertTrue(any("Combates" in a for a in acts))
        self.assertTrue(any("Abrir sobres" in a for a in acts))

        # 2. Evento solo login (Vee Vee Eevee) con enlace "Ranked" en navbar NO debe marcarse combate
        cat = CardCatalog([], [{"code": "C1", "name": "Dual Fusion"}])
        eevee_html = """
        <header><nav><a href="/ranked">Ranked Match</a><a href="/drop-event">Drop Event</a></nav></header>
        <div class="entry-content">
          <p>Log in daily to claim Eevee Grove packs.</p>
          <table><tr><th>Task</th><th>Reward</th></tr><tr><td>Log in 1 Day</td><td>Eevee Grove Booster</td></tr></table>
        </div>
        """
        c_eevee = extract_event_constraints(title="Misiones Eevee vii vii", detail_html=eevee_html, catalog=cat)
        self.assertFalse(c_eevee.is_combat_event)
        ev_eevee = AlertItem(
            uid="serebii-tcgp:eevee",
            game="tcgp",
            kind="event",
            title="Misiones Eevee vii vii",
            summary="Inicia sesión cada día para sobres de Eevee.",
            url="https://www.serebii.net/tcgpocket/events/veeveeeeveemissions.shtml",
            source_name="Serebii TCGP",
            guide_bullets=("Misiones: Inicia sesión 1 día → 1× Sobre Arboleda de Eevee",),
        )
        req_e, acts_e = classify_event_activities(ev_eevee, milestones=extract_event_milestones(ev_eevee))
        self.assertFalse(req_e)
        self.assertIn("✅ Sin combates", acts_e)
        self.assertIn("NO toca", build_event_action_guide(ev_eevee, requires_battles=False))

        # 3. Monitor de mejora de mazos detecta mejora real (motor -> guía/torneo) y rechaza idénticos
        d_algo = [{"cards": ["2× Scorbunny", "2× Raboot"], "source_url": "https://serebii.net/x", "champion_url": "", "mission_tag": "Motor sinergia"}]
        d_champ = [{"cards": ["2× Hoopa ex", "1× Mega Absol ex"], "source_url": "https://play.limitlesstcg.com/t/1", "champion_url": "https://play.limitlesstcg.com/t/1", "mission_tag": "53.2% WR"}]
        self.assertTrue(_is_strictly_better_deck_set(d_algo, d_champ))
        self.assertFalse(_is_strictly_better_deck_set(d_champ, d_champ))
        self.assertFalse(_is_strictly_better_deck_set(d_champ, d_algo))

    def test_v13_anti_spam_future_seed_cross_lang_dedup_and_fingerprint(self) -> None:
        # 1. Eventos futuros (>1 día) y placeholders 'Unannounced' van a to_seed_only (0 spam en Telegram)
        #    y solo se notifican 1 sola vez el día que realmente inician.
        st = default_state()
        st["initialized"] = True
        now_nov24 = datetime(2026, 11, 24, 21, 25, tzinfo=timezone.utc)
        future_ev = AlertItem(
            uid="scrapedduck:mega-slowbro-in-mega-raids-december-2026",
            game="pogo",
            kind="event",
            title="Mega Slowbro in Mega Raids",
            summary="Desc",
            url="https://leekduck.com/events/mega-slowbro/",
            source_name="ScrapedDuck JSON",
            starts_on="2026-12-08",
        )
        placeholder_ev = AlertItem(
            uid="scrapedduck:unannounced-event-december-2026",
            game="pogo",
            kind="event",
            title="Unannounced Event",
            summary="TBA",
            url="https://leekduck.com/events/unannounced/",
            source_name="ScrapedDuck JSON",
            starts_on="2026-11-25",
        )
        today_deoxys_5 = AlertItem(
            uid="scrapedduck:deoxys-5star",
            game="pogo",
            kind="event",
            title="Deoxys (Normal, Defense, Attack, and Speed Formes) in 5-star Raid Battles",
            summary="5-star",
            url="https://leekduck.com/events/deoxys-5/",
            source_name="ScrapedDuck JSON",
            starts_on="2026-11-24",
        )
        today_deoxys_rh = AlertItem(
            uid="scrapedduck:deoxys-rh",
            game="pogo",
            kind="event",
            title="Deoxys (Normal, Defense, Attack, and Speed Formes) Raid Hour",
            summary="Raid hour",
            url="https://leekduck.com/events/deoxys-rh/",
            source_name="ScrapedDuck JSON",
            starts_on="2026-11-24",
        )
        to_notify, to_seed = select_pending_alerts(
            st,
            [future_ev, placeholder_ev, today_deoxys_5, today_deoxys_rh],
            now_utc=now_nov24,
        )
        # Solo sale 1 alerta de Deoxys (dedup Raid Hour + 5-star); futuro y Unannounced van en silencio
        self.assertEqual([x.uid for x in to_notify], ["scrapedduck:deoxys-5star"])
        self.assertEqual([x.uid for x in to_seed], [future_ev.uid, placeholder_ev.uid])

        mark_items_processed(
            st,
            to_notify + to_seed,
            now_utc=now_nov24,
            sent_uids={x.uid for x in to_notify},
        )
        # Re-ejecución inmediata: 0 duplicados (bloqueado por seen + sent_fingerprints)
        again_notify, _ = select_pending_alerts(
            st,
            [future_ev, placeholder_ev, today_deoxys_5, today_deoxys_rh],
            now_utc=datetime(2026, 11, 25, 1, 23, tzinfo=timezone.utc),
        )
        self.assertEqual(again_notify, [])

        # El 8 de diciembre (día real de inicio de Mega Slowbro), dispara 1 solo aviso de inicio
        on_launch, _ = select_pending_alerts(
            st,
            [future_ev],
            now_utc=datetime(2026, 12, 8, 12, 23, tzinfo=timezone.utc),
        )
        self.assertEqual([x.uid for x in on_launch], [future_ev.uid])
        self.assertTrue(on_launch[0].is_launch_reminder)

        # 2. Deduplicación bilingüe EN <-> ES: 'GO Pass: December' y 'El Pase de GO Diciembre' son el mismo tema
        st2 = default_state()
        st2["initialized"] = True
        pass_en = AlertItem("sd:go-pass-dec", "pogo", "event", "GO Pass: December", "EN", "https://ld/1", "ScrapedDuck JSON", starts_on="2026-11-25")
        pass_es = AlertItem("pogo:pase-go-dic", "pogo", "news", "El Pase de GO de Diciembre", "ES", "https://pg/1", "Pokémon GO Live (ES)")
        mark_items_processed(st2, [pass_en], now_utc=now_nov24, sent_uids={pass_en.uid})
        dup_es, _ = select_pending_alerts(st2, [pass_es], now_utc=datetime(2026, 11, 24, 22, 23, tzinfo=timezone.utc))
        self.assertEqual(dup_es, [])

    def test_v14_catalog_dedup_short_captions_ai_fallback_and_cd_dec_2026(self) -> None:
        import json
        import os
        from unittest.mock import MagicMock, patch
        from src.ai_helper import call_gemini_text, polish_short_tip_es, reset_gemini_model_cache
        from src.catalog_store import catalog_has_real_changes, sync_events_catalog
        from src.event_guide import build_event_action_guide, extract_event_milestones
        from src.pogo_intel import CD_DEC_2026_EVO_FILTER, PogoCatalog, build_pogo_event_cards
        from src.state import should_send_dec_cd_reminder
        from src.telegram_client import build_dec_cd_2026_reminder_message, build_inline_keyboard

        # 1. Deduplicación histórica + purga de placeholders + 0 commits vacíos en 2a pasada
        with tempfile.TemporaryDirectory() as tmp:
            hist_path = Path(tmp) / "events_history.json"
            js_path = Path(tmp) / "events_data.js"
            seed = {
                "schema_version": 1,
                "generated_at": "2026-12-07 11:23 COT",
                "stats": {},
                "events": [
                    {
                        "id": "pogo:deino-during-dynamax-max-monday",
                        "game": "pogo", "kind": "event", "title": "Dynamax Deino durante Lunes Max",
                        "title_original": "Dynamax Deino during Max Monday",
                        "summary": "Lunes Max", "rewards": "Bonificaciones: 2x PX", "highlights": [],
                        "start_date": "2026-12-07", "end_date": "2026-12-07",
                        "sources": ["ScrapedDuck JSON"], "urls": ["https://ld/1"],
                        "first_seen_at": "2026-11-24T21:25:16Z", "last_updated_at": "2026-12-07T16:23:31Z",
                    },
                    {
                        "id": "pogo:deino-dynamax-max-monday",
                        "game": "pogo", "kind": "event", "title": "Dynamax Deino durante Lunes Max",
                        "title_original": "Dynamax Deino during Max Monday",
                        "summary": "Lunes Max", "rewards": "Bonificaciones: 2x PX", "highlights": [],
                        "start_date": "2026-12-07", "end_date": "2026-12-07",
                        "sources": ["ScrapedDuck JSON"], "urls": ["https://ld/1"],
                        "first_seen_at": "2026-12-07T00:23:28Z", "last_updated_at": "2026-12-07T16:23:31Z",
                    },
                    {
                        "id": "pogo:unannounced",
                        "game": "pogo", "kind": "event", "title": "Evento no anunciado",
                        "title_original": "Unannounced Event",
                        "summary": "", "rewards": "", "highlights": [],
                        "start_date": "2026-12-08", "end_date": "2026-12-14",
                        "sources": ["ScrapedDuck JSON"], "urls": ["https://ld/2"],
                        "first_seen_at": "2026-11-24T22:24:12Z", "last_updated_at": "2026-12-07T16:23:31Z",
                    },
                ],
            }
            hist_path.write_text(json.dumps(seed), encoding="utf-8")
            doc1, changed1 = sync_events_catalog(
                history_path=hist_path,
                dashboard_js_path=js_path,
                records_input=[],
                now_utc=datetime(2026, 12, 7, 18, 23, tzinfo=timezone.utc),
            )
            self.assertTrue(changed1)
            self.assertEqual(len(doc1["events"]), 1)
            self.assertEqual(doc1["events"][0]["id"], "pogo:deino-dynamax-max-monday")

            # Segunda ejecución 1 hora después sin cambios reales -> changed2 debe ser False
            doc2, changed2 = sync_events_catalog(
                history_path=hist_path,
                dashboard_js_path=js_path,
                records_input=[],
                now_utc=datetime(2026, 12, 7, 19, 23, tzinfo=timezone.utc),
            )
            self.assertFalse(changed2)
            self.assertFalse(catalog_has_real_changes(doc1, doc2))

        # 2. Milestones sin viñeta gigante concatenada con ' | ' y guía exacta de CD Diciembre 2026
        cd_item = AlertItem(
            uid="scrapedduck:dec-cd-2026",
            game="pogo",
            kind="event",
            title="December Día de la Comunidad 2026",
            summary="Regresan los Pokémon de 2026.",
            url="https://leekduck.com/events/dec-cd-2026",
            source_name="ScrapedDuck JSON",
            starts_on="2026-12-12",
            expires_at="2026-12-12 al 2026-12-13",
            rewards="Bonificaciones: 2x Polvo Estelar | Pokémon destacados: Vulpix, Grookey | Variocolor disponibles: Vulpix",
            guide_bullets=("Bonificaciones: 2x Polvo Estelar", "Pokémon destacados: Vulpix, Grookey"),
            language="es",
        )
        ms = extract_event_milestones(cd_item)
        self.assertFalse(any(" | " in m for m in ms))
        guide_full = build_event_action_guide(cd_item, compact=False)
        self.assertIn("NO evoluciones los de 2025", guide_full)
        self.assertIn("Bisharp", guide_full)
        self.assertIn("Frustración", guide_full)

        # Tarjeta táctica dedicada CD Dic 2026 y recordatorio corto Telegram
        pogo_cards = build_pogo_event_cards(cd_item, None, PogoCatalog([], []), context_title="Día de la Comunidad de Diciembre 2026", include_playbook=True)
        self.assertEqual(pogo_cards[0].badge_label, "RECAP CD 2026")
        self.assertEqual(pogo_cards[0].search_string, CD_DEC_2026_EVO_FILTER)

        cap = build_telegram_caption(cd_item)
        self.assertLessEqual(len(cap), 680)
        kb = build_inline_keyboard(cd_item)
        self.assertTrue(any("poke-alerts" in b["url"] for row in kb["inline_keyboard"] for b in row))

        rem_txt, rem_kb = build_dec_cd_2026_reminder_message(CD_DEC_2026_EVO_FILTER)
        self.assertIn("SOLO 2026", rem_txt)
        self.assertIn("Bisharp", rem_txt)
        self.assertIn("!hisui", rem_txt)
        self.assertIn("#cd2026", rem_kb["inline_keyboard"][0][0]["url"])

        # Ventana exacta de disparo del recordatorio CD (vie 11 >=17:00 COT)
        st_cd = default_state()
        ok_early, _ = should_send_dec_cd_reminder(st_cd, now_utc=datetime(2026, 12, 11, 20, 0, tzinfo=timezone.utc))  # 15:00 COT
        ok_slot, tag = should_send_dec_cd_reminder(st_cd, now_utc=datetime(2026, 12, 11, 22, 23, tzinfo=timezone.utc))  # 17:23 COT
        self.assertFalse(ok_early)
        self.assertTrue(ok_slot)
        st_cd["cd_dec_2026_reminder_sent"] = tag
        self.assertFalse(should_send_dec_cd_reminder(st_cd, now_utc=datetime(2026, 12, 12, 14, 23, tzinfo=timezone.utc))[0])

        # 3. Rotación automática de modelos Gemini ante 404 y protección de advertencias críticas
        reset_gemini_model_cache()
        resp_404 = MagicMock(status_code=404, ok=False, text="deprecated")
        resp_200 = MagicMock(status_code=200, ok=True)
        resp_200.json.return_value = {"candidates": [{"content": {"parts": [{"text": "Solo 2026 (NO 2025): pon a Bisharp de compañero para 1 incursión."}]}}]}
        with patch.dict(os.environ, {"GEMINI_API_KEY": "fake-key"}, clear=False):
            with patch("src.ai_helper.requests.post", side_effect=[resp_404, resp_200]) as mock_post:
                out = call_gemini_text("Hola")
                self.assertIn("Bisharp", out or "")
                self.assertEqual(mock_post.call_count, 2)
        reset_gemini_model_cache()
        # Sin clave -> fallback determinista inmediato
        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False):
            tip = polish_short_tip_es(game_label="Pokémon GO", title="CD", base_tip="Solo 2026 (NO 2025): evoluciona con GPS firme.")
            self.assertIn("NO 2025", tip)

        # 4. Dashboard web incluye Manual de Filtros GO + Panel Community Day Dic 2026
        dash_html = (Path(__file__).resolve().parent.parent / "docs" / "index.html").read_text(encoding="utf-8")
        for token in ("CD_2026_EVOLUTIONS", "FILTER_MANUAL_CARDS", "openGuideModal", "cdSpotlight", "Bisharp", "0-1ataque&3-4defensa&3-4ps"):
            self.assertIn(token, dash_html)

    def test_v15_weekly_filters_digest_sunday_schedule_and_tool_page(self) -> None:
        from src.config import DASHBOARD_FILTERS_URL
        from src.filters_digest import build_weekly_filters_message
        from src.pogo_intel import CD_DEC_2026_EVO_FILTER
        from src.state import should_send_weekly_filters

        # 1. Ventanas dominicales escalonadas COT (weekday=6):
        #    18:23 Filtros GO -> 19:23 Top 3 Meta -> 20:23 Códigos
        st = default_state()
        sat_night = datetime(2026, 12, 12, 23, 23, tzinfo=timezone.utc)       # Sáb 18:23 COT
        sun_early = datetime(2026, 12, 13, 22, 23, tzinfo=timezone.utc)       # Dom 17:23 COT
        sun_1823 = datetime(2026, 12, 13, 23, 23, tzinfo=timezone.utc)        # Dom 18:23 COT
        sun_1923 = datetime(2026, 12, 14, 0, 23, tzinfo=timezone.utc)         # Dom 19:23 COT
        sun_2023 = datetime(2026, 12, 14, 1, 23, tzinfo=timezone.utc)         # Dom 20:23 COT
        mon_slot = datetime(2026, 12, 14, 6, 23, tzinfo=timezone.utc)         # Lun 01:23 COT
        next_sun = datetime(2026, 12, 20, 23, 23, tzinfo=timezone.utc)        # Dom siguiente 18:23 COT

        self.assertFalse(should_send_weekly_filters(st, now_utc=sat_night)[0])
        self.assertFalse(should_send_weekly_filters(st, now_utc=sun_early)[0])

        # Dom 18:23 COT -> solo Filtros
        ok_sun, wk_sun = should_send_weekly_filters(st, now_utc=sun_1823)
        self.assertTrue(ok_sun)
        self.assertEqual(wk_sun, "2026-W50")
        self.assertFalse(should_send_weekly_meta(st, now_utc=sun_1823)[0])
        self.assertFalse(should_send_weekly_codes(st, now_utc=sun_1823)[0])
        st["last_weekly_filters_week"] = wk_sun

        # Dom 19:23 COT -> Meta (Filtros ya enviado, Códigos aún espera a las 20:00)
        self.assertFalse(should_send_weekly_filters(st, now_utc=sun_1923)[0])
        ok_meta, wk_meta = should_send_weekly_meta(st, now_utc=sun_1923)
        self.assertTrue(ok_meta)
        self.assertEqual(wk_meta, "2026-W50")
        self.assertFalse(should_send_weekly_codes(st, now_utc=sun_1923)[0])
        st["last_weekly_meta_week"] = wk_meta

        # Dom 20:23 COT -> Códigos (Filtros y Meta ya enviados)
        ok_codes, wk_codes = should_send_weekly_codes(st, now_utc=sun_2023)
        self.assertTrue(ok_codes)
        self.assertEqual(wk_codes, "2026-W50")
        st["last_weekly_codes_week"] = wk_codes

        # En lunes 01:23 COT ya NO dispara ningún semanal; el domingo siguiente arranca W51
        self.assertFalse(should_send_weekly_filters(st, now_utc=mon_slot)[0])
        self.assertFalse(should_send_weekly_meta(st, now_utc=mon_slot)[0])
        self.assertFalse(should_send_weekly_codes(st, now_utc=mon_slot)[0])
        ok_next, wk_next = should_send_weekly_filters(st, now_utc=next_sun)
        self.assertTrue(ok_next)
        self.assertEqual(wk_next, "2026-W51")
        # Force=True permite disparo manual en cualquier día
        self.assertTrue(should_send_weekly_filters(st, now_utc=mon_slot, force=True)[0])

        # 2. Mensaje corto, copiable con <code> y bloque CD Dic 2026 dinámico
        msg_cd, kb_cd = build_weekly_filters_message(week_label="2026-W50", today_cot=date(2026, 12, 13))
        self.assertLessEqual(len(msg_cd), 1200)
        self.assertIn("<code>0-1ataque&amp;3-4defensa&amp;3-4ps</code>", msg_cd)
        self.assertIn("CD Dic 2026", msg_cd)
        self.assertIn(CD_DEC_2026_EVO_FILTER.replace("&", "&amp;"), msg_cd)
        self.assertEqual(kb_cd["inline_keyboard"][0][0]["url"], DASHBOARD_FILTERS_URL)
        self.assertIn("#cd2026", kb_cd["inline_keyboard"][1][0]["url"])

        msg_post, kb_post = build_weekly_filters_message(week_label="2026-W51", today_cot=date(2026, 12, 20))
        self.assertLessEqual(len(msg_post), 1000)
        self.assertNotIn("CD Dic 2026", msg_post)
        self.assertIn("<code>evolucionar</code>", msg_post)
        self.assertIn("<code>dinamax,gigamax</code>", msg_post)
        self.assertEqual(kb_post["inline_keyboard"][0][0]["url"], DASHBOARD_FILTERS_URL)

        # 3. Página dedicada docs/filtros.html y enlace desde docs/index.html
        docs_dir = Path(__file__).resolve().parent.parent / "docs"
        tool_html = (docs_dir / "filtros.html").read_text(encoding="utf-8")
        dash_html = (docs_dir / "index.html").read_text(encoding="utf-8")
        self.assertEqual(tool_html.count("`") % 2, 0)
        cd_base = CD_DEC_2026_EVO_FILTER.removesuffix("&!@frustración")
        for token in (
            "FILTERS_CATALOG",
            "BUILDER_GROUPS",
            "downloadCheatSheet",
            "localStorage",
            "0-1ataque&3-4defensa&3-4ps",
            cd_base,
            "`${CD_2026_BASE}&!@frustración`",
        ):
            self.assertIn(token, tool_html)
        self.assertIn("./filtros.html", dash_html)

    def test_v16_polished_messages_glossary_and_modern_ui(self) -> None:
        from src.code_digest import format_validity_window
        from src.filters_digest import build_weekly_filters_message

        # 1. Limpieza de traducciones crudas detectadas en producción
        self.assertEqual(apply_post_translation_fixes("Explorar (escotilla) — 2× Evolution XP"), "Explorar (Eclosión) — 2× PX al evolucionar")
        self.assertIn("Buenos Lanzamientos", apply_post_translation_fixes("Catch (Candy): dulces adicionales con Nice Throws"))
        self.assertIn("caramelos extra", apply_post_translation_fixes("Catch (Candy): dulces adicionales con Nice Throws"))
        self.assertIn("Reclutas del Team GO Rocket", apply_post_translation_fixes("Team GO Rocket Grunts"))
        self.assertEqual(apply_post_translation_fixes("Finished 12 mission from above table"), "Completa 12 misiones del evento")
        self.assertIn("→", format_validity_window("2026-09-25", "2027-01-15"))

        # 2. Mensajes de Telegram con emojis de juego/energía y bloques <blockquote> bien cerrados
        tcgp_ev = AlertItem(
            uid="serebii-tcgp:winter",
            game="tcgp",
            kind="event",
            title="Fiestas de Invierno",
            summary="Evento de prueba",
            url="https://serebii.net/x",
            source_name="Serebii TCGP",
            starts_on="2026-12-17",
            expires_at="2026-12-26",
            guide_bullets=("Misiones: Completa 5 Misiones → 1× Carta Promo | Inicia sesión (Día 1) → 1× Sobre Promo",),
            language="es",
        )
        cap = build_telegram_caption(tcgp_ev)
        self.assertIn("🃏", cap)
        self.assertIn("<blockquote>", cap)
        self.assertIn("</blockquote>", cap)
        self.assertEqual(cap.count("<blockquote>"), cap.count("</blockquote>"))
        self.assertNotIn("Qué tienes que hacer: Qué tienes que hacer:", cap)

        flt_msg, _ = build_weekly_filters_message(week_label="2026-W51", today_cot=date(2026, 12, 20))
        self.assertIn("<blockquote>", flt_msg)
        self.assertEqual(flt_msg.count("<blockquote>"), flt_msg.count("</blockquote>"))

        # 3. Rediseño web: balance de backticks, helpers de limpieza y conmutador ES/EN en filtros.html
        docs_dir = Path(__file__).resolve().parent.parent / "docs"
        dash_html = (docs_dir / "index.html").read_text(encoding="utf-8")
        tool_html = (docs_dir / "filtros.html").read_text(encoding="utf-8")
        self.assertEqual(dash_html.count("`") % 2, 0)
        self.assertEqual(tool_html.count("`") % 2, 0)
        for token in ("polishText", "cleanGuideText", "eventTitleEmoji", "showToast", "scrollTopBtn", "Plus Jakarta Sans"):
            self.assertIn(token, dash_html)
        for token in ("toggleLang", "localizeFilterCode", "ES_TO_EN_TOKENS", "Plus Jakarta Sans"):
            self.assertIn(token, tool_html)

    def test_v17_pogo_pokemon_images_and_shiny_status(self) -> None:
        from PIL import Image
        from src.enricher import extract_scrapedduck_visuals, parse_leekduck_visuals_html
        from src.models import FeaturedPokemon
        from src.pogo_intel import PogoCatalog, build_fallback_featured_pokemon, enrich_featured_pokemon_cp

        # 1. LeekDuck HTML con Shiny explícitamente NO disponible (ej. Clone Special Raid Day)
        clone_html = """
        <html><head><meta property="og:image" content="https://cdn.leekduck.com/banner-clone.jpg" /></head>
        <body>
          <h3>Appearing in 1-Star Raids</h3>
          <ul class="pkmn-list-flex">
            <li class="pkmn-list-item"><div class="pkmn-list-img"><img src="https://cdn.leekduck.com/pokemon_icon_pm0025_00_pgo_copy2019.png"/></div><div class="pkmn-name">Pikachu</div></li>
          </ul>
          <h3>Appearing in 5-Star Raids</h3>
          <ul class="pkmn-list-flex">
            <li class="pkmn-list-item"><div class="pkmn-list-img"><img src="https://cdn.leekduck.com/pokemon_icon_pm0150_00_pgo_a.png"/></div><div class="pkmn-name">Armored Mewtwo</div></li>
          </ul>
          <h2>Shiny</h2>
          <p>Shiny Armored Mewtwo and Shiny Clone Pokémon will not be available during this event.</p>
        </body></html>
        """
        banner, mons, sh_status, sh_note = parse_leekduck_visuals_html(clone_html)
        self.assertEqual(banner, "https://cdn.leekduck.com/banner-clone.jpg")
        self.assertEqual(sh_status, "unavailable")
        self.assertIn("NO disponible", sh_note or "")
        self.assertEqual(len(mons), 2)
        self.assertEqual(mons[0].name, "Armored Mewtwo")
        self.assertEqual(mons[0].role, "Raid 5★")
        self.assertFalse(mons[0].can_be_shiny)
        self.assertEqual(mons[1].name, "Clone Pikachu")

        # 2. LeekDuck HTML con Shiny ACTIVO + galería Shiny sin duplicar el Pokémon
        hooh_html = """
        <html><head><meta property="og:image" content="https://cdn.leekduck.com/hooh.jpg" /></head>
        <body>
          <h2>Raids</h2>
          <ul class="pkmn-list-flex">
            <li class="pkmn-list-item">
              <div class="pkmn-list-img"><img src="https://cdn.leekduck.com/pokemon_icon_250_00.png"/></div>
              <img class="shiny-icon" src="/shiny.svg"/>
              <div class="pkmn-name">Ho-Oh</div>
            </li>
          </ul>
          <h2>Shiny</h2>
          <p>If you're lucky, you may encounter a Shiny Ho-Oh.</p>
          <ul class="pkmn-list-flex">
            <li class="pkmn-list-item">
              <div class="pkmn-list-img"><img src="https://cdn.leekduck.com/pokemon_icon_250_00_shiny.png"/></div>
              <div class="pkmn-name">Ho-Oh</div>
            </li>
          </ul>
        </body></html>
        """
        _, h_mons, h_status, h_note = parse_leekduck_visuals_html(hooh_html)
        self.assertEqual(h_status, "active")
        self.assertIn("Ho-Oh", h_note or "")
        self.assertEqual(len(h_mons), 1)
        self.assertTrue(h_mons[0].can_be_shiny)
        self.assertEqual(h_mons[0].shiny_image_url, "https://cdn.leekduck.com/pokemon_icon_250_00_shiny.png")

        # 3. ScrapedDuck Spotlight visual + resolución de formas regionales/disfraz y PC 100%
        sd_banner, sd_mons, sd_status, sd_note = extract_scrapedduck_visuals(
            {
                "image": "https://cdn.leekduck.com/spotlight.jpg",
                "extraData": {
                    "spotlight": {
                        "name": "Bergmite",
                        "canBeShiny": True,
                        "image": "https://cdn.leekduck.com/pm712.icon.png",
                    }
                },
            }
        )
        self.assertEqual(sd_banner, "https://cdn.leekduck.com/spotlight.jpg")
        self.assertEqual(sd_status, "active")
        self.assertEqual(sd_mons[0].name, "Bergmite")

        mini_cat = PogoCatalog(
            raw_pokemon=[
                {
                    "dex": 150,
                    "speciesId": "mewtwo_armored",
                    "speciesName": "Mewtwo (Armored)",
                    "baseStats": {"atk": 182, "def": 278, "hp": 214},
                    "types": ["psychic", "none"],
                    "fastMoves": [],
                    "chargedMoves": [],
                    "released": True,
                },
                {
                    "dex": 27,
                    "speciesId": "sandshrew_alolan",
                    "speciesName": "Sandshrew (Alolan)",
                    "baseStats": {"atk": 125, "def": 129, "hp": 137},
                    "types": ["ice", "steel"],
                    "fastMoves": [],
                    "chargedMoves": [],
                    "released": True,
                },
            ],
            raw_moves=[],
        )
        self.assertEqual(mini_cat.resolve_pokemon("Armored Mewtwo").species_id, "mewtwo_armored")
        self.assertEqual(mini_cat.resolve_pokemon("Alolan Sandshrew").species_id, "sandshrew_alolan")
        self.assertEqual(mini_cat.resolve_pokemon("Winter Attire Alolan Sandshrew").species_id, "sandshrew_alolan")
        enriched_cp = enrich_featured_pokemon_cp(mons[:1], mini_cat)
        self.assertEqual(enriched_cp[0].cp_normal, 1821)
        self.assertEqual(enriched_cp[0].cp_boosted, 2276)

        fb_news = AlertItem(
            uid="pogolive:/es_MX/news/alolan-sandshrew",
            game="pogo",
            kind="news",
            title="Día de Incursiones: Sandshrew",
            summary="Anuncio oficial",
            url="https://pokemongolive.com/es_MX/news/x",
            source_name="Pokémon GO Live (ES)",
        )
        fb_res = build_fallback_featured_pokemon(fb_news, mini_cat)
        self.assertEqual(len(fb_res), 1)
        self.assertIn("official-artwork/27.png", fb_res[0].image_url)
        self.assertIsNone(fb_res[0].can_be_shiny)

        # 4. Captions de Telegram y renderizado PNG infográfico offline (sin fallar sin red)
        no_shiny_ev = AlertItem(
            uid="scrapedduck:clone-test",
            game="pogo",
            kind="event",
            title="Clone Special Día de Incursiones",
            summary="Incursiones especiales de Pokémon Clon.",
            url="https://leekduck.com/events/clone-special-raid-day-2026/",
            source_name="ScrapedDuck JSON",
            starts_on="2026-12-19",
            expires_at="2026-12-19",
            language="es",
            featured_pokemon=enriched_cp,
            shiny_status="unavailable",
            shiny_note="Shiny NO disponible en este evento (confirmado)",
        )
        cap_no = build_telegram_caption(no_shiny_ev)
        self.assertIn("🚫 <b>Shiny:</b> NO disponible", cap_no)
        self.assertNotIn("100% IV / Shiny", cap_no)

        yes_shiny_ev = AlertItem(
            uid="scrapedduck:hooh-test",
            game="pogo",
            kind="event",
            title="Ho-Oh en Incursiones de 5 estrellas",
            summary="Ho-Oh en incursiones.",
            url="https://leekduck.com/events/ho-oh/",
            source_name="ScrapedDuck JSON",
            starts_on="2026-12-16",
            expires_at="2026-12-22",
            language="es",
            featured_pokemon=(
                FeaturedPokemon(
                    name="Ho-Oh",
                    image_url="",
                    can_be_shiny=True,
                    role="Raid 5★",
                    cp_normal=2207,
                    cp_boosted=2759,
                ),
            ),
            shiny_status="active",
            shiny_note="Shiny ACTIVO: Ho-Oh",
        )
        cap_yes = build_telegram_caption(yes_shiny_ev)
        self.assertIn("✨ <b>Shiny ACTIVO:</b> Ho-Oh", cap_yes)

        with tempfile.TemporaryDirectory() as tmp:
            out_png = Path(tmp) / "infographic.png"
            render_alert_card(yes_shiny_ev, out_png)
            self.assertTrue(out_png.exists())
            with Image.open(out_png) as im:
                self.assertEqual(im.width, 1080)
                self.assertGreater(im.height, 750)

            # 5. Persistencia en catálogo JSON + verificación de hooks en docs/index.html
            hist_p = Path(tmp) / "events_history.json"
            js_p = Path(tmp) / "events_data.js"
            doc, changed = sync_events_catalog(
                history_path=hist_p,
                dashboard_js_path=js_p,
                records_input=[{"raw": yes_shiny_ev, "localized": yes_shiny_ev}],
            )
            self.assertTrue(changed)
            saved = doc["events"][0]
            self.assertEqual(saved["shiny_status"], "active")
            self.assertEqual(saved["shiny_note"], "Shiny ACTIVO: Ho-Oh")
            self.assertEqual(len(saved["featured_pokemon"]), 1)
            self.assertEqual(saved["featured_pokemon"][0]["cp_normal"], 2207)

        dash_html = (Path(__file__).resolve().parent.parent / "docs" / "index.html").read_text(encoding="utf-8")
        self.assertEqual(dash_html.count("`") % 2, 0)
        for token in ("renderShinyPill", "renderShinyBar", "renderPokemonShowcase", "renderBannerHtml", "pkmn-chip"):
            self.assertIn(token, dash_html)

    def test_v18_normal_shiny_schedule_bonuses_attack_and_megas(self) -> None:
        from bs4 import BeautifulSoup
        from PIL import Image
        from src.enricher import derive_leekduck_shiny_url, extract_leekduck_bonuses_and_attack
        from src.models import FeaturedPokemon
        from src.pogo_intel import PogoCatalog, compute_recommended_megas
        from src.scrapers import format_scrapedduck_schedule_es

        # 1. Derivación automática de sprites Shiny en LeekDuck (Dinamax + Spotlight)
        self.assertEqual(
            derive_leekduck_shiny_url("https://cdn.leekduck.com/assets/img/pokemon_icons_crop_dmax/pokemon_icon_027_61.png"),
            "https://cdn.leekduck.com/assets/img/pokemon_icons_crop_dmax/pokemon_icon_027_61_shiny.png",
        )
        self.assertEqual(
            derive_leekduck_shiny_url("https://cdn.leekduck.com/assets/img/pokemon_icons/pm712.icon.png"),
            "https://cdn.leekduck.com/assets/img/pokemon_icons/pm712.s.icon.png",
        )

        # 2. Horarios locales exactos
        self.assertIn("2:00 p. m. – 5:00 p. m.", format_scrapedduck_schedule_es("2027-01-16T14:00:00.000", "2027-01-16T17:00:00.000", "community-day") or "")
        self.assertIn("6:00 p. m. – 7:00 p. m.", format_scrapedduck_schedule_es("2026-12-21T06:00:00.000", "2026-12-21T21:00:00.000", "max-mondays") or "")
        self.assertIn("Todo el día", format_scrapedduck_schedule_es("2026-12-19T00:00:00.000", "2026-12-19T23:59:00.000", "raid-day") or "")

        # 3. Extracción de bonos + ataque exclusivo desde [H2] Moves -> sub-H2 Psystrike
        html_moves = """
        <div class="bonus-list">
          <div class="bonus-text">3x Catch Stardust</div>
          <div class="bonus-text">2x Catch Candy</div>
        </div>
        <h2>Moves</h2>
        <h2>Psystrike</h2>
        <p>Armored Mewtwo caught from five-star raids will know the Charged Attack Psystrike.</p>
        <h2>Shiny</h2>
        """
        bonuses, atk = extract_leekduck_bonuses_and_attack(BeautifulSoup(html_moves, "html.parser"))
        self.assertEqual(bonuses, ["3x Catch Stardust", "2x Catch Candy"])
        self.assertEqual(atk, "Armored Mewtwo: Psystrike")

        # 4. Megas recomendadas +XL por tipo + renderizado con fichas de bonos y metadata en Telegram/Web
        cat = PogoCatalog(
            raw_pokemon=[
                {"dex": 935, "speciesId": "charcadet", "speciesName": "Charcadet", "baseStats": {"atk": 92, "def": 74, "hp": 120}, "types": ["fire", "none"], "fastMoves": [], "chargedMoves": [], "released": True},
                {"dex": 257, "speciesId": "blaziken_mega", "speciesName": "Blaziken (Mega)", "baseStats": {"atk": 329, "def": 168, "hp": 190}, "types": ["fire", "fighting"], "tags": ["mega"], "fastMoves": [], "chargedMoves": [], "released": True},
            ],
            raw_moves=[],
        )
        megas = compute_recommended_megas([FeaturedPokemon(name="Charcadet", image_url="", can_be_shiny=True)], cat)
        self.assertEqual(megas, ("Mega Blaziken",))

        cd_ev = AlertItem(
            uid="scrapedduck:cd-test",
            game="pogo",
            kind="event",
            title="Charcadet Día de la Comunidad",
            summary="Evento CD",
            url="https://leekduck.com/events/cd/",
            source_name="ScrapedDuck JSON",
            starts_on="2027-01-16",
            expires_at="2027-01-16",
            language="es",
            featured_pokemon=(FeaturedPokemon(name="Charcadet", image_url="", can_be_shiny=True, role="Salvaje", cp_normal=627, cp_boosted=680),),
            shiny_status="active",
            shiny_note="Shiny ACTIVO (prob. aumentada): Charcadet",
            schedule_label="Sáb 16 ene • 2:00 p. m. – 5:00 p. m.",
            event_bonuses=("3× Polvo Estelar por captura", "2× Caramelos por captura", "Incienso de 3 horas"),
            featured_attack="Armarouge: Cañón Armadura",
            recommended_megas=megas,
        )
        cap = build_telegram_caption(cd_ev)
        self.assertIn("⏰ <b>Horario:</b>", cap)
        self.assertIn("💥 <b>Ataque exclusivo:</b>", cap)
        self.assertIn("🧬 <b>Megas (+XL):</b> Mega Blaziken", cap)

        with tempfile.TemporaryDirectory() as tmp:
            out_png = Path(tmp) / "cd_v18.png"
            render_alert_card(cd_ev, out_png)
            with Image.open(out_png) as im:
                self.assertEqual(im.width, 1080)
                self.assertGreater(im.height, 880)

        dash_html = (Path(__file__).resolve().parent.parent / "docs" / "index.html").read_text(encoding="utf-8")
        for token in ("renderEventBonuses", "pk-noshiny-tag", "pkmn-pair", "bonuses-strip"):
            self.assertIn(token, dash_html)

    def test_v19_tcgp_visuals_deck_art_and_modern_dashboard(self) -> None:
        import re
        from PIL import Image
        from src.deck_qr import BuiltDeck, CardRecord, limitless_card_image_url, select_deck_cover_cards
        from src.deck_sheet_renderer import render_single_deck_card
        from src.enricher import extract_ptcgpocket_visuals_html, extract_serebii_tcgp_visuals_html
        from src.event_guide import build_event_action_guide, classify_event_activities
        from src.models import FeaturedPokemon

        # 1. URLs verificadas Limitless CDN (respetando mayúsculas/minúsculas de expansiones) + cover_cards
        self.assertEqual(
            limitless_card_image_url("b4a-019", "B4a"),
            "https://limitlesstcg.nyc3.cdn.digitaloceanspaces.com/pocket/B4a/B4a_019_EN_SM.webp",
        )
        self.assertEqual(
            limitless_card_image_url("pc-010", "P-C"),
            "https://limitlesstcg.nyc3.cdn.digitaloceanspaces.com/pocket/P-C/P-C_010_EN_SM.webp",
        )
        self.assertEqual(
            limitless_card_image_url("sp1-002", "SP1"),
            "https://limitlesstcg.nyc3.cdn.digitaloceanspaces.com/pocket/SP1/SP1_002_EN_SM.webp",
        )

        c_ace = CardRecord(
            card_id="c1-050", name="Mega Gyarados ex", set_code="c1", card_type="Pokémon", subtype="Water",
            stage="Stage 1", evolves_from="Magikarp", rarity="4d", is_ex=True, is_mega=True, hp=210, retreat=3,
            ability_name=None, card_text="", attacks=(("WWW", 140),), qr_id=101,
        )
        c_sup = CardRecord(
            card_id="a1-089", name="Greninja", set_code="a1", card_type="Pokémon", subtype="Water",
            stage="Stage 2", evolves_from="Frogadier", rarity="3d", is_ex=False, is_mega=False, hp=120, retreat=1,
            ability_name="Water Shuriken", card_text="", attacks=(("WW", 60),), qr_id=102,
        )
        c_tr = CardRecord(
            card_id="pa-007", name="Professor's Research", set_code="pa", card_type="Trainer", subtype="Supporter",
            stage=None, evolves_from=None, rarity="Promo", is_ex=False, is_mega=False, hp=0, retreat=0,
            ability_name=None, card_text="", attacks=(), qr_id=7,
        )
        sample_deck = BuiltDeck(
            title="Opción 1: Mega Gyarados ex",
            mission_tag="Meta",
            cards=(c_ace, c_ace, c_sup, c_sup, c_tr, c_tr),
            energy_types=(3,),
            qr_payload="AQAA",
        )
        covers = select_deck_cover_cards(sample_deck, limit=2)
        self.assertEqual([c["name"] for c in covers], ["Mega Gyarados ex", "Greninja"])
        self.assertTrue(covers[0]["image_url"].endswith("/C1/C1_050_EN_SM.webp"))

        # 2. Extracción visual PTCGPocket.gg (mapeo romaji japonés + emblemas) y Serebii TCGP (sin 'Promo-C')
        ptcg_html = """
        <html><head><meta property="og:image" content="https://ptcgpocket.gg/wp-content/uploads/banner-c2.webp"></head>
        <body><div class="entry-content">
          <img src="https://ptcgpocket.gg/wp-content/uploads/imgi_3_cPK_90_023010_00_MADATSUBOMI_C.57fe3024.webp" alt="imgi_3_cPK_90_023010_00_MADATSUBOMI_C.57fe3024">
          <img src="https://ptcgpocket.gg/wp-content/uploads/imgi_26_cPK_90_011640_01_MERRIEP_AR.webp" alt="">
          <img src="https://ptcgpocket.gg/wp-content/uploads/imgi_23_EMBLEM_101500_EVENT17_GOL.webp" alt="">
          <img src="https://ptcgpocket.gg/wp-content/uploads/Pokemon-TCG-Pocket-Pack-Hourglass.webp" alt="">
        </div></body></html>
        """
        banner, assets = extract_ptcgpocket_visuals_html(ptcg_html)
        self.assertEqual(banner, "https://ptcgpocket.gg/wp-content/uploads/banner-c2.webp")
        self.assertEqual([(a.role, a.name) for a in assets], [
            ("Carta Promo", "Bellsprout"),
            ("Carta Promo", "Mareep"),
            ("Emblema", "Emblema Oro"),
            ("Premio", "Relojes de Sobres"),
        ])

        serebii_html = """
        <html><head><meta property="og:image" content="https://www.serebii.net/tcgpocket/events/holidays.jpg"></head>
        <body><main>
          <table><tr>
            <td><img src="/tcgpocket/th/promo-c/12.jpg" alt="Promo-C"></td>
            <td><a href="/tcgpocket/promo-c/">Promo-C</a><a href="/tcgpocket/promo-c/012.shtml">Delibird</a></td>
          </tr></table>
          <img src="/tcgpocket/promo/pikapika!pikachupack.png" alt="Pika Pika! Pikachu Pack">
        </main></body></html>
        """
        s_banner, s_assets = extract_serebii_tcgp_visuals_html(serebii_html)
        self.assertEqual(s_banner, "https://www.serebii.net/tcgpocket/events/holidays.jpg")
        self.assertEqual([(a.role, a.name) for a in s_assets], [
            ("Carta Promo", "Delibird"),
            ("Sobre", "Pika Pika! Pikachu Pack"),
        ])

        # 3. Coherencia combate vs Elección Mágica: evento con combates + Elección Mágica NO debe decir "NO toca combatir"
        mixed_ev = AlertItem(
            uid="ptcgpocket-gg:promo-c-vol-2",
            game="tcgp",
            kind="event",
            title="Serie Sobre Promo C vol. 2",
            summary="Misiones con combates y Elección Mágica.",
            url="https://ptcgpocket.gg/promo-pack-c-series-vol-2/",
            source_name="PTCGPocket.gg",
            language="es",
            guide_bullets=("Misiones: Participa en 1 combate → 1× Sobre Promo | Elección Mágica 1 vez → 1× Cupón",),
            featured_pokemon=tuple(assets[:3]),
            banner_image_url="https://ptcgpocket.gg/wp-content/uploads/banner-c2.webp",
        )
        req_b, _ = classify_event_activities(mixed_ev, milestones=["Participa en 1 combate → 1× Sobre Promo", "Elección Mágica 1 vez"])
        self.assertTrue(req_b)
        guide_txt = build_event_action_guide(mixed_ev, requires_battles=True, compact=True)
        self.assertIn("SÍ", guide_txt)
        self.assertNotIn("NO toca combatir", guide_txt)

        # 4. Captions de Telegram con modo explícito + renderizado de infografía TCGP y tarjeta Deck QR offline
        cap_combat = build_telegram_caption(mixed_ev)
        self.assertIn("⚔️ <b>Modo:</b> Requiere combates", cap_combat)
        nocombat_ev = AlertItem(
            uid="ptcgpocket-gg:new-year-2027",
            game="tcgp",
            kind="event",
            title="Año nuevo 2027 Misiones",
            summary="Inicia sesión cada día.",
            url="https://ptcgpocket.gg/new-year-2027/",
            source_name="PTCGPocket.gg",
            language="es",
            guide_bullets=("Misiones: Inicia sesión (Día 1) → 1× Moneda",),
            featured_pokemon=(FeaturedPokemon(name="Sobre Promo", image_url="", role="Sobre"),),
        )
        cap_nocombat = build_telegram_caption(nocombat_ev)
        self.assertIn("✅ <b>Modo:</b> Sin combates", cap_nocombat)

        with tempfile.TemporaryDirectory() as tmp:
            tcgp_png = Path(tmp) / "tcgp_infographic.png"
            render_alert_card(mixed_ev, tcgp_png)
            with Image.open(tcgp_png) as im:
                self.assertEqual(im.width, 1080)
                self.assertGreater(im.height, 750)

            deck_png = Path(tmp) / "deck_qr_art.png"
            render_single_deck_card(sample_deck, deck_png, context_label="Test TCGP", session=None)
            with Image.open(deck_png) as im:
                self.assertEqual((im.width, im.height), (1080, 720))

        # 5. Rediseño visual-first del dashboard web (balance de tags y hooks TCGP)
        dash_html = (Path(__file__).resolve().parent.parent / "docs" / "index.html").read_text(encoding="utf-8")
        self.assertEqual(dash_html.count("`") % 2, 0)
        self.assertEqual(len(re.findall(r"<details\b", dash_html)), len(re.findall(r"</details>", dash_html)))
        for token in (
            "activeCodesRibbon",
            "advancedFilters",
            "renderActiveCodesRibbon",
            "renderTcgpModeBar",
            "deck-cover-img",
            "tcgp-card-chip",
            "archiveBanner",
        ):
            self.assertIn(token, dash_html)

    def test_v20_next_level_pwa_meta_deeplinks_and_reminders(self) -> None:
        import json
        import re
        from src.catalog_store import is_weekly_meta_stale, save_weekly_meta_snapshot
        from src.deck_qr import BuiltDeck, CardRecord
        from src.pogo_intel import PogoTacticalCard
        from src.state import (
            default_state,
            parse_schedule_start_time_cot,
            select_last_chance_events,
            select_pre_event_reminders,
        )
        from src.telegram_client import (
            build_event_deep_link,
            build_inline_keyboard,
            build_last_chance_message,
            build_pre_event_reminder_message,
        )
        from src.weekly_meta import WeeklyArchetypeSummary, WeeklyMetaReport

        # 1. Deep-links de Telegram hacia la ficha exacta (?ev=...)
        ev_item = AlertItem(
            uid="ptcgpocket-gg:https://ptcgpocket.gg/legend-of-the-silver-ocean-emblem-event/",
            game="tcgp",
            kind="event",
            title="Legend of the Silver Ocean Emblem Event",
            summary="Emblem Event",
            url="https://ptcgpocket.gg/legend-of-the-silver-ocean-emblem-event/",
            source_name="PTCGPocket.gg",
        )
        kb = build_inline_keyboard(ev_item)
        all_urls = [btn["url"] for row in kb["inline_keyboard"] for btn in row]
        self.assertTrue(any("?ev=" in u for u in all_urls), f"Falta deep-link ?ev= en {all_urls}")
        self.assertIn("?ev=tcgp%3Atest", build_event_deep_link("tcgp:test"))

        # 2. Recordatorio 1 hora antes para eventos puntuales de Pokémon GO (ventana 25–95 min COT)
        self.assertEqual(parse_schedule_start_time_cot("Lun 21 dic • 6:00 p. m. – 7:00 p. m."), (18, 0))
        self.assertEqual(parse_schedule_start_time_cot("Sáb 16 ene • 2:00 p. m. – 5:00 p. m."), (14, 0))
        self.assertIsNone(parse_schedule_start_time_cot("Sáb 19 dic • Todo el día"))

        st = default_state()
        cat_evs = [
            {
                "id": "pogo:max-monday-sandshrew",
                "game": "pogo",
                "kind": "event",
                "status": "activo",
                "category": "Combates Max",
                "title": "Lunes Max: Sandshrew de Alola Dinamax",
                "start_date": "2026-12-21",
                "end_date": "2026-12-21",
                "schedule_label": "Lun 21 dic • 6:00 p. m. – 7:00 p. m.",
                "shiny_status": "active",
                "shiny_note": "Shiny ACTIVO: Sandshrew de Alola",
                "recommended_megas": ["Mega Lucario"],
                "event_bonuses": ["Partículas Max gratis"],
                "search_filter": "dinamax",
            },
            {
                "id": "pogo:code-promo-today",
                "game": "pogo",
                "kind": "code",
                "status": "activo",
                "category": "Código Promo",
                "title": "Código Duolingo",
                "promo_code": "TESTCODE2026",
                "redeem_url": "https://store.pokemongo.com/offer-redemption?passcode=TESTCODE2026",
                "rewards": "Investigación Temporal",
                "start_date": "2026-12-10",
                "end_date": "2026-12-21",
            },
            {
                "id": "tcgp:emblem-ending",
                "game": "tcgp",
                "kind": "event",
                "status": "activo",
                "category": "Combate TCG Pocket",
                "title": "Evento de Emblemas",
                "start_date": "2026-12-15",
                "end_date": "2026-12-21",
                "recommended_decks": [{"title": "Opción 1"}],
            },
        ]
        # 17:23 COT = 22:23 UTC -> 37 minutos antes de las 18:00 COT
        now_1723_cot = datetime(2026, 12, 21, 22, 23, tzinfo=timezone.utc)
        pre = select_pre_event_reminders(st, cat_evs, now_utc=now_1723_cot)
        self.assertEqual(len(pre), 1)
        self.assertEqual(pre[0][1], 37)
        pre_txt, pre_kb = build_pre_event_reminder_message(pre[0][0], mins_left=pre[0][1])
        self.assertIn("EMPIEZA EN ~37 MIN", pre_txt)
        self.assertIn("Mega Lucario", pre_txt)
        self.assertTrue(any("?ev=pogo%3Amax-monday-sandshrew" in b["url"] for r in pre_kb["inline_keyboard"] for b in r))

        # Deduplicación estricta: ya notificado hoy -> 0
        st["pre_event_notified"]["pogo:max-monday-sandshrew@2026-12-21"] = "2026-12-21T22:23:00Z"
        self.assertEqual(select_pre_event_reminders(st, cat_evs, now_utc=now_1723_cot), [])

        # 3. Recordatorio Último Día (solo horario diurno 09–20 COT, excluye eventos de 1 día)
        now_0300_cot = datetime(2026, 12, 21, 8, 0, tzinfo=timezone.utc)
        self.assertEqual(select_last_chance_events(st, cat_evs, now_utc=now_0300_cot), [])
        lc = select_last_chance_events(st, cat_evs, now_utc=now_1723_cot)
        self.assertEqual([e["id"] for e in lc], ["pogo:code-promo-today", "tcgp:emblem-ending"])
        lc_txt, _ = build_last_chance_message(lc)
        self.assertIn("ÚLTIMO DÍA HOY", lc_txt)
        self.assertIn("TESTCODE2026", lc_txt)

        # 4. Snapshot de Meta Semanal (JSON + meta_data.js minificado)
        c_ace = CardRecord(
            card_id="c1-050", name="Mega Gyarados ex", set_code="c1", card_type="Pokémon", subtype="Water",
            stage="Stage 1", evolves_from="Magikarp", rarity="4d", is_ex=True, is_mega=True, hp=210, retreat=3,
            ability_name=None, card_text="", attacks=(("WWW", 140),), qr_id=101,
        )
        deck = BuiltDeck(title="Top 1: Mega Gyarados ex", mission_tag="Meta", cards=(c_ace,) * 2, energy_types=(3,), qr_payload="AQAA")
        rep = WeeklyMetaReport(
            window_label="12–19 dic",
            analyzed_tournaments=5,
            analyzed_entries=240,
            archetypes=(
                WeeklyArchetypeSummary(
                    slug="mega-gyarados", name="Mega Gyarados ex", entries=30, wins=120, losses=80,
                    win_rate=60.0, best_note="1° lugar", deck=deck, best_url="https://play.limitlesstcg.com/t/1",
                    ties=2, share_pct=12.5,
                ),
            ),
        )
        p_card = PogoTacticalCard(
            title="Liga Súper", subtitle="Top 5", primary_type="water", badge_label="META PvP",
            left_heading="TOP", left_rows=("1. Azumarill",), right_heading="ATAQUES", right_rows=("Burbuja",),
            explanation="Meta estable", search_string="pc-1500", search_label="Filtro Liga Súper",
            context_label="Meta Semanal", info_label="PvPoke", info_url="https://pvpoke.com/",
        )
        with tempfile.TemporaryDirectory() as tmp:
            mp = Path(tmp) / "weekly_meta.json"
            mjs = Path(tmp) / "meta_data.js"
            self.assertTrue(is_weekly_meta_stale(mp))
            doc = save_weekly_meta_snapshot(meta_path=mp, meta_js_path=mjs, tcgp_report=rep, pogo_cards=[p_card])
            self.assertFalse(is_weekly_meta_stale(mp))
            self.assertEqual(doc["tcgp"]["decks"][0]["win_rate"], 60.0)
            self.assertEqual(doc["tcgp"]["decks"][0]["cover_cards"][0]["name"], "Mega Gyarados ex")
            self.assertIn("window.POKE_META_DB=", mjs.read_text(encoding="utf-8"))

        # 5. Verificación PWA, Iconos y DOM de index.html + filtros.html
        docs_dir = Path(__file__).resolve().parent.parent / "docs"
        manifest = json.loads((docs_dir / "manifest.webmanifest").read_text(encoding="utf-8"))
        self.assertEqual(manifest["display"], "standalone")
        self.assertTrue((docs_dir / "sw.js").exists())
        for ic in ("icon-192.png", "icon-512.png", "apple-touch-icon.png", "favicon-64.png"):
            self.assertTrue((docs_dir / "icons" / ic).exists(), f"Falta icono PWA {ic}")

        idx_html = (docs_dir / "index.html").read_text(encoding="utf-8")
        self.assertEqual(idx_html.count("`") % 2, 0)
        self.assertEqual(len(re.findall(r"<details\b", idx_html)), len(re.findall(r"</details>", idx_html)))
        idx_script = idx_html.split("<script>", 1)[1]
        idx_ids = set(re.findall(r'id="([^"]+)"', idx_html))
        missing_idx = sorted(set(re.findall(r'getElementById\("([^"]+)"\)', idx_script)) - idx_ids)
        self.assertEqual(missing_idx, [], f"IDs faltantes en index.html: {missing_idx}")
        for tok in ("todayRadarSection", "qrModal", "renderMetaView", "downloadEventIcs", "shareEvent", "mobileBottomNav", "serviceWorker"):
            self.assertIn(tok, idx_html)

        flt_html = (docs_dir / "filtros.html").read_text(encoding="utf-8")
        self.assertEqual(flt_html.count("`") % 2, 0)
        for tok in ("liveEventFilters", "renderLiveEventFilters", "manifest.webmanifest", "mobile-bottom-nav", "serviceWorker"):
            self.assertIn(tok, flt_html)

    def test_v21_latam_spanish_moves_cards_forms_and_cleanups(self) -> None:
        from src.deck_qr import BuiltDeck, CardRecord, describe_deck_strategy
        from src.glossary import (
            apply_post_translation_fixes,
            format_pokemon_name_es,
            translate_pogo_move_es,
            translate_tcgp_ability_es,
            translate_tcgp_card_es,
        )

        # 1. Movimientos oficiales Pokémon GO en español LATAM
        self.assertEqual(translate_pogo_move_es("Thunder Shock"), "Impactrueno")
        self.assertEqual(translate_pogo_move_es("Double Iron Bash"), "Ferropuño Doble")
        self.assertEqual(translate_pogo_move_es("Gigaton Hammer"), "Martillo Colosal")
        self.assertEqual(translate_pogo_move_es("Weather Ball (Ice)"), "Meteorobola (Hielo)")

        # 2. Formas regionales y legendarias en español LATAM
        self.assertEqual(format_pokemon_name_es("Armored Mewtwo"), "Mewtwo Acorazado")
        self.assertEqual(format_pokemon_name_es("Clone Pikachu"), "Pikachu Clon")
        self.assertEqual(format_pokemon_name_es("Alolan Sandshrew"), "Sandshrew de Alola")
        self.assertEqual(format_pokemon_name_es("Palkia (Origin)"), "Palkia (Origen)")
        self.assertEqual(format_pokemon_name_es("Zacian (Crowned Sword)"), "Zacian (Espada Suprema)")
        self.assertEqual(format_pokemon_name_es("Kyurem (White)"), "Kyurem Blanco")
        self.assertEqual(format_pokemon_name_es("Shadow Dialga"), "Dialga Oscuro")

        # 3. Cartas Entrenador/Objeto/Estadio y habilidades de TCG Pocket + PS (en vez de HP)
        self.assertEqual(translate_tcgp_card_es("Professor's Research"), "Investigación de Profesores")
        self.assertEqual(translate_tcgp_card_es("Copycat"), "Copiona")
        self.assertEqual(translate_tcgp_card_es("Flame Patch"), "Parche Llama")
        self.assertEqual(translate_tcgp_card_es("Blue's Provocation"), "Provocación de Azul")
        self.assertEqual(translate_tcgp_ability_es("Legendary Drive"), "Impulso Legendario")

        c_mon = CardRecord(
            card_id="b3a-019", name="Miraidon ex", set_code="b3a", card_type="Pokémon", subtype="Lightning",
            stage="Basic", evolves_from=None, rarity="4d", is_ex=True, is_mega=False, hp=140, retreat=1,
            ability_name="Legendary Drive", card_text="", attacks=(("LL", 20),), qr_id=201,
        )
        c_tr = CardRecord(
            card_id="pa-007", name="Professor's Research", set_code="pa", card_type="Trainer", subtype="Supporter",
            stage=None, evolves_from=None, rarity="Promo", is_ex=False, is_mega=False, hp=0, retreat=0,
            ability_name=None, card_text="", attacks=(), qr_id=7,
        )
        d = BuiltDeck(title="Top 1", mission_tag="Meta", cards=(c_mon, c_tr, c_tr), energy_types=(4,), qr_payload="AQAA")
        self.assertIn("2× Investigación de Profesores", d.summary_lines())
        strat = describe_deck_strategy(d)
        self.assertIn("140 PS", strat)
        self.assertIn("Impulso Legendario", strat)

        # 4. Limpieza de Spanglish y modismos de España -> español latinoamericano
        self.assertEqual(
            apply_post_translation_fixes("50% more XP from Incursiones"),
            "+50% PX en Incursiones",
        )
        self.assertEqual(
            apply_post_translation_fixes("Battle (Team GO Rocket) — Extra"),
            "Combate (Team GO Rocket) — Extra",
        )
        self.assertEqual(
            apply_post_translation_fixes("Úsalo en tu teléfono móvil u ordenador"),
            "Úsalo en tu celular u computador",
        )

        # 5. Regresión: noticia TCGP "por tiempo limitado" nunca debe clasificarse como Partida Limitada de combate
        from src.event_guide import build_event_action_guide
        news_lim = AlertItem(
            uid="ptcgpocket-gg:deluxe-rerun",
            game="tcgp",
            kind="news",
            title="Sobre Deluxe: Mega (B4b) enero de 2027 Regreso",
            summary="Regresa por tiempo limitado el Sobre Deluxe.",
            url="https://ptcgpocket.gg/deluxe-pack/",
            source_name="PTCGPocket.gg",
            language="es",
        )
        g_news = build_event_action_guide(news_lim, compact=True)
        self.assertIn("sin combates", g_news.lower())
        self.assertNotIn("SÍ toca combatir", g_news)

    def test_v22_free_vs_paid_ticket_bonuses_and_exact_date_ranges(self) -> None:
        from bs4 import BeautifulSoup
        from PIL import Image
        from src.enricher import (
            extract_leekduck_bonuses_and_attack,
            extract_leekduck_ticket_bonuses,
            extract_ptcgpocket_event_period_html,
        )
        from src.models import FeaturedPokemon, format_item_dates_es
        from src.scrapers import format_scrapedduck_schedule_es

        # 1. Fechas siempre dicen desde cuándo hasta cuándo
        self.assertEqual(format_item_dates_es("2026-12-16", "2026-12-22"), "Del 16 dic 2026 al 22 dic 2026")
        self.assertIn("Del 16 dic 2026 (6:00 a. m.) al 22 dic 2026 (10:00 p. m.)", format_scrapedduck_schedule_es("2026-12-16T06:00:00.000", "2026-12-22T22:00:00.000") or "")
        self.assertIn("12:00 a. m. – 11:59 p. m.", format_scrapedduck_schedule_es("2026-12-19T00:00:00.000", "2026-12-19T23:59:00.000", "raid-day") or "")

        # 2. Extracción exacta de Event Period en PTCGPocket.gg (UTC -> COT)
        ptcg_html = """
        <div class="entry-content">
          <p>Event Period Start: Dec 25, 2026 at 6:00 AM UTC End: Jan 14, 2027 at 6:00 AM UTC</p>
        </div>
        """
        ps, pe, psched = extract_ptcgpocket_event_period_html(ptcg_html)
        self.assertEqual((ps, pe), ("2026-12-25", "2027-01-14"))
        self.assertEqual(psched, "Del 25 dic 2026 al 14 ene 2027")

        # 3. Separación estricta Bonos GRATIS vs Boleto de Pago en tienda (LeekDuck)
        ld_html = """
        <h2>Bonuses</h2>
        <div class="bonus-list">
          <div class="bonus-text">Remote Raid limit increased to 20</div>
          <div class="bonus-text">Receive up to six free Raid Passes from spinning Gym Photo Discs</div>
        </div>
        <h2>Event Ticket</h2>
        <p>An optional US$4.99 ticket (or local equivalent) grants these bonuses.</p>
        <div class="bonus-list">
          <div class="bonus-text">Receive up to 14 Raid Passes from spinning Gym Photo Discs</div>
          <div class="bonus-text">50% more XP from Raid Battles</div>
        </div>
        """
        soup = BeautifulSoup(ld_html, "html.parser")
        free_b, _ = extract_leekduck_bonuses_and_attack(soup)
        price, paid_b = extract_leekduck_ticket_bonuses(soup)
        self.assertEqual(len(free_b), 2)
        self.assertFalse(any("14 Raid Passes" in b for b in free_b))
        self.assertEqual(price, "US$4.99")
        self.assertEqual(len(paid_b), 2)
        self.assertTrue(any("14 Raid Passes" in b for b in paid_b))

        # 4. Telegram y PNG muestran claramente gratis vs pago y rango de fechas
        ev_paid = AlertItem(
            uid="scrapedduck:clone-test",
            game="pogo",
            kind="event",
            title="Día de Incursiones Especial: Clones",
            summary="Incursiones especiales.",
            url="https://leekduck.com/events/clone/",
            source_name="ScrapedDuck JSON",
            starts_on="2026-12-19",
            expires_at="2026-12-19",
            language="es",
            featured_pokemon=(FeaturedPokemon(name="Mewtwo Acorazado", image_url="", can_be_shiny=False, role="Raid 5★"),),
            shiny_status="unavailable",
            shiny_note="Shiny NO disponible en este evento (confirmado)",
            schedule_label="Sáb 19 dic 2026 • Todo el día (12:00 a. m. – 11:59 p. m.)",
            event_bonuses=("Hasta 6 pases de incursión gratis en Gimnasios",),
            paid_ticket_price="US$4.99",
            paid_ticket_bonuses=("Hasta 14 pases de incursión en Gimnasios", "+50% PX en Incursiones"),
        )
        cap = build_telegram_caption(ev_paid)
        self.assertIn("🆓 <b>Gratis para todos:</b>", cap)
        self.assertIn("~$19.000 COP aprox.", cap)
        self.assertIn("Solo con boleto de pago", cap)
        self.assertIn("Qué tienes que hacer:", cap)
        self.assertIn("🐾 <b>Pokémon:</b> Mewtwo Acorazado", cap)
        self.assertIn("12:00 a. m. – 11:59 p. m.", cap)
        self.assertIn("store.pokemongo.com", cap)

        from src.glossary import format_usd_to_cop_colombia
        self.assertEqual(format_usd_to_cop_colombia("US$4.99", include_usd_ref=False), "~$19.000 COP aprox.")
        self.assertEqual(format_usd_to_cop_colombia("$14.99 USD", include_usd_ref=False), "~$56.000 COP aprox.")
        self.assertEqual(format_usd_to_cop_colombia("US$1.99", include_usd_ref=False), "~$7.900 COP aprox.")

        with tempfile.TemporaryDirectory() as tmp:
            out_png = Path(tmp) / "clones_paid.png"
            render_alert_card(ev_paid, out_png)
            with Image.open(out_png) as im:
                self.assertEqual(im.width, 1080)
                self.assertGreater(im.height, 980)

        dash_html = (Path(__file__).resolve().parent.parent / "docs" / "index.html").read_text(encoding="utf-8")
        self.assertIn("paid-ticket-box", dash_html)
        self.assertIn("NO es gratis", dash_html)

    def test_v24_all_telegram_alerts_have_images(self) -> None:
        """Valida que Filtros Semanales, Recordatorio ~1h y Último Día generen PNG y caption <= 1024."""
        from src.card_renderer import (
            render_last_chance_card,
            render_pre_event_card,
            render_weekly_filters_card,
        )
        from src.filters_digest import build_weekly_filters_message
        from src.telegram_client import build_last_chance_message, build_pre_event_reminder_message

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)

            # 1. Filtros semanales con PNG y caption <= 1024
            flt_txt, flt_kb = build_weekly_filters_message(week_label="2026-W51")
            self.assertLessEqual(len(flt_txt), 1024)
            self.assertTrue(flt_kb["inline_keyboard"])
            flt_png = render_weekly_filters_card(tmp_dir / "filters.png", week_label="2026-W51")
            self.assertTrue(flt_png.exists())
            with Image.open(flt_png) as im:
                self.assertEqual(im.size, (1080, 760))

            # 2. Recordatorio ~1h antes con infografía del Pokémon y caption <= 1024
            ev_row = {
                "id": "pogo:ho-oh-raid",
                "game": "pogo",
                "kind": "event",
                "title": "Ho-Oh en Incursiones de 5 estrellas",
                "schedule_label": "Hoy • 6:00 a. m. – 9:00 p. m.",
                "shiny_status": "active",
                "shiny_note": "Shiny ACTIVO (1 en 20 en Raids 5★)",
                "event_bonuses": ["Hasta 2 pases gratis"],
                "recommended_megas": ["Mega Charizard Y"],
                "featured_pokemon": [
                    {
                        "name": "Ho-Oh",
                        "image_url": "",
                        "can_be_shiny": True,
                        "role": "Jefe Raid 5★",
                        "cp_normal_100": 2207,
                        "cp_boosted_100": 2759,
                    }
                ],
            }
            pre_txt, pre_kb = build_pre_event_reminder_message(ev_row, mins_left=35)
            self.assertLessEqual(len(pre_txt), 1024)
            self.assertIn("Ho-Oh", pre_txt)
            self.assertTrue(pre_kb["inline_keyboard"])
            pre_png = render_pre_event_card(ev_row, tmp_dir / "pre.png", mins_left=35)
            self.assertTrue(pre_png.exists())
            with Image.open(pre_png) as im:
                self.assertEqual(im.width, 1080)
                self.assertGreaterEqual(im.height, 600)

            # 3. Recordatorio Último Día con PNG y caption <= 1024
            lc_events = [
                ev_row,
                {
                    "id": "code:test",
                    "game": "pogo",
                    "kind": "code",
                    "title": "Código Especial",
                    "promo_code": "POKE2026",
                    "rewards": "10 Poké Balls",
                },
            ]
            lc_txt, lc_kb = build_last_chance_message(lc_events)
            self.assertLessEqual(len(lc_txt), 1024)
            self.assertIn("POKE2026", lc_txt)
            self.assertTrue(lc_kb["inline_keyboard"])
            lc_png = render_last_chance_card(lc_events, tmp_dir / "lc.png")
            self.assertTrue(lc_png.exists())
            with Image.open(lc_png) as im:
                self.assertEqual(im.width, 1080)
                self.assertGreaterEqual(im.height, 560)

    def test_v25_field_research_ae1_and_shiny_cross_check(self) -> None:
        """Valida selección, cruce PoGoAPI Shinies, hash, caption <= 1024 y PNG AE-1 de Misiones de Campo."""
        from src.field_research import (
            build_field_research_caption,
            compute_field_research_hash,
            render_field_research_card_ae1,
            select_featured_research_tasks,
            should_send_monday_field_research,
        )

        # Valida recordatorio automático los lunes >= 08:00 COT
        st_fr: dict = {}
        mon_0723_cot = datetime(2026, 12, 28, 12, 23, tzinfo=timezone.utc)  # Lunes 07:23 COT
        mon_0823_cot = datetime(2026, 12, 28, 13, 23, tzinfo=timezone.utc)  # Lunes 08:23 COT
        self.assertFalse(should_send_monday_field_research(st_fr, now_utc=mon_0723_cot)[0])
        due_mon, mon_wk = should_send_monday_field_research(st_fr, now_utc=mon_0823_cot)
        self.assertTrue(due_mon)
        st_fr["last_field_research_monday_week"] = mon_wk
        self.assertFalse(should_send_monday_field_research(st_fr, now_utc=mon_0823_cot)[0])

        raw_tasks = [
            {
                "text": "<span>Send 5 Gifts to friends</span>",
                "rewards": [
                    {"name": "Delibird", "image": "", "canBeShiny": False, "combatPower": {"min": 430, "max": 469}},
                    {"name": "Delibird wearing a holiday ribbon", "image": "", "canBeShiny": False, "combatPower": {"min": 430, "max": 469}},
                ],
            },
            {
                "text": "<span>Win a raid</span>",
                "rewards": [
                    {"name": "Galarian Mr. Mime", "image": "", "canBeShiny": False, "combatPower": {"min": 830, "max": 886}},
                    {"name": "Lapras", "image": "", "canBeShiny": False, "combatPower": {"min": 1070, "max": 1131}},
                ],
            },
            {
                "text": "<span>Catch 10 Ice-type Pokémon</span>",
                "rewards": [
                    {"name": "Swinub", "image": "", "canBeShiny": False, "combatPower": {"min": 288, "max": 317}},
                ],
            },
        ]
        shiny_set = {"delibird", "mr. mime", "lapras"}
        tasks = select_featured_research_tasks(raw_tasks, shiny_names=shiny_set, limit=5)
        self.assertEqual(len(tasks), 3)
        self.assertEqual(tasks[0].text_es, "Envía 5 regalos a amigos")
        self.assertTrue(tasks[0].rewards[0].can_be_shiny)
        self.assertTrue(tasks[0].rewards[1].can_be_shiny)
        self.assertEqual(tasks[0].rewards[1].name_es, "Delibird (Festivo)")
        self.assertFalse(tasks[2].rewards[0].can_be_shiny)  # swinub no estaba en shiny_set de prueba

        h1 = compute_field_research_hash(tasks)
        self.assertEqual(len(h1), 16)

        cap, kb = build_field_research_caption(tasks)
        self.assertLessEqual(len(cap), 1024)
        self.assertIn("fotodiscos de Poképaradas", cap)
        self.assertIn("borde y punto dorado", cap)
        self.assertTrue(kb["inline_keyboard"])

        with tempfile.TemporaryDirectory() as tmp:
            out_png = render_field_research_card_ae1(tasks, Path(tmp) / "fr_ae1.png")
            self.assertTrue(out_png.exists())
            with Image.open(out_png) as im:
                self.assertEqual(im.size, (1080, 1300))

    def test_v26_tcgp_secret_missions_with_real_card_images(self) -> None:
        """Valida detección de Misiones Secretas TCGP, URLs reales de cartas, caption <= 1024 y PNG."""
        from src.enricher import extract_serebii_tcgp_visuals_html
        from src.tcgp_secrets import (
            build_tcgp_secret_mission_caption,
            parse_serebii_secret_missions,
            render_tcgp_secret_mission_card,
        )

        sample_html = """
        <table><tr><td>Header</td></tr></table>
        <table><tbody>
          <tr><td colspan="3"><h2>Legend of the Silver Ocean</h2></td></tr>
          <tr>
            <td>C2 Special Mission 1 Collect 5 Legend of the Silver Ocean cards</td>
            <td>Any card</td>
            <td>Wonder Hourglass * 12<br/>Shop Ticket * 2</td>
          </tr>
          <tr>
            <td>Dazzling Flames</td>
            <td>
              <a href="/tcgpocket/legendofthesilverocean/090.shtml">90 - Fennekin</a>
              <a href="/tcgpocket/legendofthesilverocean/091.shtml">91 - Braixen</a>
              <a href="/tcgpocket/legendofthesilverocean/109.shtml">109 Mega - Delphox ex</a>
            </td>
            <td><img src="/tcgpocket/displayboards/th/twinklingnightsky.jpg"/>Twinkling Night Sky (Backdrop)</td>
          </tr>
          <tr>
            <td>Legend of the Silver Ocean Museum 2</td>
            <td>
              <a href="/tcgpocket/legendofthesilverocean/109.shtml">109 Mega - Delphox ex</a>
              <a href="/tcgpocket/legendofthesilverocean/110.shtml">110 Mega - Starmie ex</a>
              <a href="/tcgpocket/legendofthesilverocean/111.shtml">111 - Piplup ex</a>
              <a href="/tcgpocket/legendofthesilverocean/112.shtml">112 Mega - Eelektross ex</a>
              <a href="/tcgpocket/legendofthesilverocean/113.shtml">113 Galarian - Perrserker ex</a>
              <a href="/tcgpocket/legendofthesilverocean/114.shtml">114 - Lugia ex</a>
            </td>
            <td>
              <img src="/tcgpocket/items/wonderhourglass.png"/>Wonder Hourglass * 36<br/>
              <img src="/tcgpocket/items/packhourglass.png"/>Pack Hourglass * 12<br/>
              <img src="/tcgpocket/items/shopticket.png"/>Shop Ticket * 10
            </td>
          </tr>
          <tr>
            <td>Piplup's Big Adventure</td>
            <td>
              <a href="/tcgpocket/legendofthesilverocean/025.shtml">25 - Piplup ex</a>
              <a href="/tcgpocket/legendofthesilverocean/102.shtml">102 - Piplup ex</a>
              <a href="/tcgpocket/legendofthesilverocean/111.shtml">111 - Piplup ex</a>
              <a href="/tcgpocket/legendofthesilverocean/050.shtml">50 - Machop</a>
              <a href="/tcgpocket/legendofthesilverocean/032.shtml">32 - Lanturn</a>
              <a href="/tcgpocket/legendofthesilverocean/023.shtml">23 - Wailmer</a>
              <a href="/tcgpocket/legendofthesilverocean/049.shtml">49 - Polteageist</a>
              <a href="/tcgpocket/legendofthesilverocean/082.shtml">82 - Grafaiai</a>
            </td>
            <td><img src="/tcgpocket/emblems/piplupemblem.png"/>Piplup Emblem</td>
          </tr>
          <tr>
            <td>Collect 2 Liepard cards</td>
            <td><a href="/tcgpocket/legendofthesilverocean/096.shtml">96 - Liepard</a></td>
            <td><img src="/tcgpocket/icon/th/liepard.png"/>Liepard (Icon)</td>
          </tr>
        </tbody></table>
        """

        missions = parse_serebii_secret_missions(sample_html, max_sets=1, enable_remote=False)
        self.assertEqual(len(missions), 3)
        # Prioridad: Emblema primero, luego Vitrina, luego Museo
        self.assertEqual(missions[0].category, "emblem")
        self.assertEqual(missions[0].badge_label, "EMBLEMA SECRETO")
        self.assertTrue(missions[0].has_variant_choices)
        self.assertEqual(missions[0].cards[0].image_url, "https://www.serebii.net/tcgpocket/legendofthesilverocean/25.jpg")
        self.assertEqual(missions[0].reward_image_url, "https://www.serebii.net/tcgpocket/emblems/piplupemblem.png")

        self.assertEqual(missions[1].category, "backdrop")
        self.assertFalse(missions[1].has_variant_choices)
        self.assertEqual(missions[1].cards[2].name, "Mega Delphox ex")

        self.assertEqual(missions[2].category, "museum")
        self.assertEqual(missions[2].cards[4].name, "Galarian Perrserker ex")
        self.assertIn("12× Relojes de Sobres", missions[2].reward_text_es)

        with tempfile.TemporaryDirectory() as tmp:
            for idx, m in enumerate(missions):
                cap, kb = build_tcgp_secret_mission_caption(m)
                self.assertLessEqual(len(cap), 1024)
                self.assertIn("Cómo desbloquearla", cap)
                self.assertTrue(kb["inline_keyboard"])
                out_png = render_tcgp_secret_mission_card(m, Path(tmp) / f"sm_{idx}.png")
                self.assertTrue(out_png.exists())
                with Image.open(out_png) as im:
                    self.assertEqual(im.width, 1080)
                    self.assertGreaterEqual(im.height, 680)

        # Verifica también respaldo de cartas reales en eventos regulares de Serebii TCGP
        ev_html = '<main><a href="/tcgpocket/legendofthesilverocean/021.shtml">21 Mega - Starmie ex</a></main>'
        _, assets = extract_serebii_tcgp_visuals_html(ev_html)
        self.assertEqual(len(assets), 1)
        self.assertEqual(assets[0].name, "Mega Starmie ex")
        self.assertEqual(assets[0].image_url, "https://www.serebii.net/tcgpocket/legendofthesilverocean/21.jpg")

    def test_v27_verified_odds_boost_and_claim_locations(self) -> None:
        from src.telegram_client import (
            build_claim_location_es,
            build_last_chance_message,
            build_pre_event_reminder_message,
            detect_verified_odds_boost_es,
        )

        # 1. Tasas oficiales comprobadas (0 mitos) y bloqueo cuando shiny_status='unavailable'
        self.assertEqual(
            detect_verified_odds_boost_es(game="pogo", title="Día de Incursiones: Lucario", shiny_status="active")[0],
            "Shiny ~1/10",
        )
        self.assertIsNone(
            detect_verified_odds_boost_es(game="pogo", title="Día de Incursiones Clon", shiny_status="unavailable")
        )
        self.assertEqual(
            detect_verified_odds_boost_es(game="pogo", title="Community Day: Charcadet", shiny_status="active")[0],
            "Shiny ~1/25",
        )
        self.assertEqual(
            detect_verified_odds_boost_es(game="tcgp", title="Evento Botín Lapras ex")[0],
            "Sobre Promo 100% Experto",
        )
        self.assertIsNone(
            detect_verified_odds_boost_es(game="tcgp", title="Sobres con esquina doblada truco viral")
        )

        # 2. Rutas exactas de reclamo + nombre completo del juego en Último Día y ~1h antes
        self.assertIn("offer-redemption", build_claim_location_es("pogo", "code"))
        self.assertIn("gift.pokemontcgpocket.com", build_claim_location_es("tcgp", "code"))

        lc_txt, _ = build_last_chance_message([
            {"game": "pogo", "kind": "event", "title": "Día de Incursiones: Mega Lucario", "shiny_status": "active"},
            {"game": "tcgp", "kind": "code", "promo_code": "GIFT2026", "rewards": "12 Relojes"},
        ])
        self.assertIn("Pokémon GO", lc_txt)
        self.assertIn("Pokémon TCG Pocket", lc_txt)
        self.assertIn("Shiny ~1/10", lc_txt)
        self.assertIn("Dónde reclamar:", lc_txt)
        self.assertLessEqual(len(lc_txt), 1024)

        pre_txt, _ = build_pre_event_reminder_message(
            {"id": "pogo:cd", "game": "pogo", "title": "Día de la Comunidad: Charcadet", "shiny_status": "active"},
            mins_left=45,
        )
        self.assertIn("Shiny ~1/25", pre_txt)
        self.assertLessEqual(len(pre_txt), 1024)


if __name__ == "__main__":
    unittest.main()
