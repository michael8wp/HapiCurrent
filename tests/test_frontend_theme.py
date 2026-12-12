import re
import unittest
from pathlib import Path


PROJECT = Path(__file__).resolve().parents[1]
APP_CSS = (PROJECT / "frontend" / "css" / "app.css").read_text(encoding="utf-8")
MARKETS_CSS = (PROJECT / "frontend" / "css" / "markets.css").read_text(encoding="utf-8")
APP_JS = (PROJECT / "frontend" / "js" / "app.js").read_text(encoding="utf-8")
MARKETS_JS = (PROJECT / "frontend" / "js" / "pages" / "markets" / "index.js").read_text(encoding="utf-8")


class FrontendThemeTests(unittest.TestCase):
    def test_bots_page_hosts_strategy_preview_and_names_freshness_states(self):
        source = (PROJECT / "frontend" / "js" / "pages" / "bots" / "index.js").read_text(encoding="utf-8")
        self.assertIn("/api/v1/strategy/evaluate", source)
        self.assertIn("strategy preview", source.lower())
        for state in ("current", "stale", "incomplete", "no_signal"):
            self.assertIn(state, source)
        self.assertIn("does not simulate paper fills", source)
        self.assertIn("latest available public Coinbase candles", source)
        self.assertIn("not a continuous live strategy runner", source)
        self.assertNotRegex(source, r"<button|<form|/orders?")

    def test_trading_page_remains_an_informational_execution_boundary(self):
        source = (PROJECT / "frontend" / "js" / "pages" / "trading" / "index.js").read_text(encoding="utf-8")
        self.assertNotIn("/api/v1/strategy/evaluate", source)
        self.assertIn("No live or paper order controls", source)
        self.assertNotRegex(source, r"<button|<form|/orders?")

    def test_overview_loads_real_paper_portfolio_and_has_explicit_empty_state(self):
        source = (PROJECT / "frontend" / "js" / "pages" / "overview" / "index.js").read_text(encoding="utf-8")
        self.assertIn("/api/v1/portfolio/paper", source)
        self.assertIn("unconfigured", source)
        self.assertIn("AbortController", source)

    def test_analytics_does_not_invent_performance_or_risk_defaults(self):
        source = (PROJECT / "frontend" / "js" / "pages" / "analytics" / "index.js").read_text(encoding="utf-8")
        self.assertIn("/api/v1/portfolio/paper", source)
        self.assertIn("No verified trade history", source)
        self.assertIn("explicit", source)
        self.assertNotRegex(source, r"<button|<form|/orders?")

    def test_domain_ui_stylesheet_is_loaded_by_the_shell(self):
        shell = (PROJECT / "frontend" / "index.html").read_text(encoding="utf-8")
        self.assertIn("domain.css", shell)

    def test_positive_theme_token_is_soft_blue_and_drives_bullish_candles(self):
        match = re.search(r"--positive:\s*(#[0-9a-fA-F]{6})", APP_CSS)
        self.assertIsNotNone(match, "the shared positive token must exist")
        self.assertEqual(match.group(1).lower(), "#3a6cb3")
        self.assertIn('upColor: positiveColor', MARKETS_JS)
        self.assertIn('wickUpColor: positiveColor', MARKETS_JS)

    def test_negative_theme_token_is_white_scale_and_drives_bearish_candles(self):
        match = re.search(r"--negative:\s*(#[0-9a-fA-F]{6})", APP_CSS)
        self.assertIsNotNone(match, "the shared negative token must exist")
        self.assertEqual(match.group(1).lower(), "#d8dfe8")
        self.assertIn('downColor: negativeColor', MARKETS_JS)
        self.assertIn('wickDownColor: negativeColor', MARKETS_JS)

    def test_live_price_direction_uses_the_positive_and_negative_tokens(self):
        self.assertRegex(MARKETS_CSS, r"#market-live-price\.is-up\s*\{\s*color:\s*var\(--positive\)")
        self.assertRegex(MARKETS_CSS, r"#market-live-price\.is-down\s*\{\s*color:\s*var\(--negative\)")

    def test_market_chart_is_sized_on_mount_and_observes_container_changes(self):
        self.assertIn("autoSize: false", MARKETS_JS)
        self.assertIn("width: container.clientWidth", MARKETS_JS)
        self.assertIn("height: container.clientHeight", MARKETS_JS)
        self.assertIn("new ResizeObserver(resizeChart)", MARKETS_JS)
        self.assertIn("chart.resize(width, height, true)", MARKETS_JS)
        self.assertIn("chartResizeObserver?.disconnect()", MARKETS_JS)

    def test_market_history_resizes_chart_after_applying_candles(self):
        history = MARKETS_JS.split("async function loadHistory()", 1)[1].split("export async function mount()", 1)[0]
        set_data = history.index("candleSeries.setData(payload.candles);")
        fit_content = history.index("chart?.timeScale().fitContent();", set_data)
        resize = history.find("resizeChart();", fit_content)
        self.assertGreaterEqual(resize, 0, "resize the chart after the selected pair's candle data is applied")

    def test_brand_current_and_mark_share_the_bullish_blue(self):
        self.assertIn('<span class="brand-current">Current</span>', APP_JS)
        self.assertRegex(APP_CSS, r"\.brand-current\s*\{[^}]*color:\s*var\(--positive\)")
        self.assertRegex(APP_CSS, r"\.brand-mark\s*\{[^}]*background:\s*var\(--positive\)")
        self.assertRegex(APP_CSS, r"\.brand-mark\s*\{[^}]*color:\s*#ffffff")


if __name__ == "__main__":
    unittest.main()
