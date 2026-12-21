"""Tests for src/deals.py (verified deals + hard gate) and src/guides.py (guide of the week)."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from src.deals import (
    Deal, parse_9to5toys_post, parse_reddit_entry, clean_store_url, normalize_name,
    dedupe_and_rank, collect_deals, enforce_verified_deals, format_deals_for_prompt,
)
from src.guides import add_guide_section, guide_section_html, fetch_latest_guide

POST_HTML = '''<html><body><div class="container med post-content">
<p>Intro paragraph with a <a href="https://link.amazon/x">Fitbit</a> $450 price drop.</p>
<h2>Today's highlight Google Play deals:</h2>
<p class="wp-block-paragraph"><a href="https://play.google.com/store/apps/details?id=com.playdead.limbo.full&amp;hl=en">LIMBO</a> $0.50 (Reg. $5)</p>
<p class="wp-block-paragraph"><a href="https://play.google.com/store/apps/details?id=com.cushionkings.game">Cushion Kings: Sprint Cars</a> FREE (Reg. $5)</p>
<h2>More Apple deals:</h2>
<p><a href="https://apps.apple.com/us/app/id1517281887?at=1000l3dGh">Baba Is You</a> $5 (Reg. $7)</p>
<p><a href="https://example.com/not-a-store">Not A Store Game</a> $1 (Reg. $3)</p>
<p><a href="https://apps.apple.com/us/app/id1">No price paragraph</a> is great</p>
</div></body></html>'''


def _deal(game, sale, reg, store='Google Play', seen='2026-12-21', highlight=False):
    return Deal(game, sale, reg, store, 'https://play.google.com/store/apps/details?id=x',
                '9to5Toys', 'https://9to5toys.com/p', seen, highlight)


class TestParsing:
    def test_9to5toys_post(self):
        deals = parse_9to5toys_post(POST_HTML, 'https://9to5toys.com/p', '2026-12-21')
        assert [(d.game, d.sale_price, d.regular_price, d.store) for d in deals] == [
            ('LIMBO', '$0.50', '$5', 'Google Play'),
            ('Cushion Kings: Sprint Cars', 'Free', '$5', 'Google Play'),
            ('Baba Is You', '$5', '$7', 'App Store'),
        ]
        assert deals[0].highlight and deals[1].highlight and not deals[2].highlight
        assert deals[0].url == 'https://play.google.com/store/apps/details?id=com.playdead.limbo.full'
        assert deals[2].url == 'https://apps.apple.com/us/app/id1517281887'  # affiliate tag stripped

    def test_reddit_title_with_store_link(self):
        d = parse_reddit_entry(
            '[SALE] Titan Quest - ($10.99 -&gt; $0.10)',
            '<a href="https://play.google.com/store/apps/details?id=com.hg.titanquest">link</a>',
            'https://reddit.com/r/googleplaydeals/x', 'googleplaydeals', '2026-12-20')
        assert (d.game, d.regular_price, d.sale_price, d.store) == ('Titan Quest', '$10.99', '$0.10', 'Google Play')
        assert d.discount_pct == 99

    def test_reddit_title_without_store_link_is_skipped(self):
        assert parse_reddit_entry('[SALE] Game - ($5 -> $1)', 'no link here', 'u', 'AppHookup', 'd') is None

    def test_reddit_title_without_prices_is_skipped(self):
        assert parse_reddit_entry('Weekly discussion thread',
                                  'https://play.google.com/store/apps/details?id=a', 'u', 's', 'd') is None

    def test_clean_store_url(self):
        assert clean_store_url('https://play.google.com/store/apps/details?id=a.b&hl=en&referrer=z') == \
            'https://play.google.com/store/apps/details?id=a.b'

    def test_normalize_name(self):
        assert normalize_name('Aeon’s End – Deluxe 🙂') == normalize_name("Aeon's End - Deluxe")


class TestRanking:
    def test_discount(self):
        assert _deal('A', 'Free', '$4').discount_pct == 100
        assert _deal('A', '$1', '$4').discount_pct == 75
        assert _deal('A', '$4', '$4').discount_pct == 0

    def test_dedupe_keeps_newest_and_drops_non_discounts(self):
        old = _deal('Game', '$2', '$10', seen='2026-12-15')
        new = _deal('Game', '$3', '$10', seen='2026-12-20')
        flat = _deal('Flat', '$5', '$5')
        out = dedupe_and_rank([old, new, flat])
        assert out == [new]

    def test_editor_picks_first(self):
        pick = _deal('Pick', '$4', '$5', highlight=True)
        big = _deal('Big', 'Free', '$5')
        assert [d.game for d in dedupe_and_rank([big, pick])] == ['Pick', 'Big']

    def test_collect_survives_failing_source(self):
        def boom(since):
            raise RuntimeError('429')
        def ok(since):
            return [_deal('LIMBO', '$0.50', '$5')]
        assert [d.game for d in collect_deals(7, [boom, ok])] == ['LIMBO']

    def test_prompt_lines(self):
        assert 'OMIT' in format_deals_for_prompt([])
        line = format_deals_for_prompt([_deal('LIMBO', '$0.50', '$5', highlight=True)])
        assert line.startswith('- LIMBO | Google Play | $0.50 (regular $5, -90%)')
        assert 'EDITOR PICK' in line


DIGEST = ('<h2>🔥 Play this week</h2><ul><li>x</li></ul>'
          '<h2>💸 Deals worth grabbing</h2><ul>'
          '<li data-game="LIMBO"><strong>LIMBO for 50 cents</strong> $0.50 → $5 on Google Play</li>'
          '<li data-game="Cushion Kings: Sprint Cars"><strong>Free racer</strong> Free (was $5)</li>'
          '<li data-game="Silver Palace"><strong>Redeem codes</strong> free gems</li>'
          '<li data-game="LIMBO"><strong>Wrong price</strong> $1.99 → $5</li>'
          '</ul><h2>⚠️ Don\'t get burned</h2><ul><li>y</li></ul><p><em>bye</em></p>')


class TestGate:
    deals = [_deal('LIMBO', '$0.50', '$5'), _deal('Cushion Kings: Sprint Cars', 'Free', '$5')]

    def test_keeps_only_matching_items(self):
        out = enforce_verified_deals(DIGEST, self.deals)
        assert 'LIMBO for 50 cents' in out and 'Free racer' in out
        assert 'Redeem codes' not in out
        assert 'Wrong price' not in out
        assert 'Play this week' in out and "Don't get burned" in out

    def test_removes_section_when_nothing_verified(self):
        out = enforce_verified_deals(DIGEST, [])
        assert 'Deals worth grabbing' not in out
        assert 'LIMBO' not in out
        assert "Don't get burned" in out and '<em>bye</em>' in out

    def test_closing_line_survives_when_deals_is_last(self):
        html = '<h2>💸 Deals worth grabbing</h2><ul><li data-game="X">X $1</li></ul><p><em>bye</em></p>'
        out = enforce_verified_deals(html, [])
        assert '<em>bye</em>' in out and 'Deals' not in out

    def test_no_deals_section_untouched(self):
        html = '<h2>🔥 Play this week</h2><ul><li>x</li></ul>'
        assert enforce_verified_deals(html, []) == html


GUIDE = {'title': 'How to tell if a mobile game is pay-to-win', 'handle': 'p2w',
         'summary_html': '<p>Six checks &amp; real deals.</p>',
         'published_at': datetime.now(timezone.utc).isoformat()}


class TestGuide:
    def test_section_inserted_before_closing(self):
        out = add_guide_section('<p>a</p><p>END</p>', '<p>END</p>', 7, fetch=lambda d: GUIDE)
        assert out.index('Guide of the week') < out.index('END')
        assert 'https://swipepads.com/blogs/mobile-gaming-news/p2w' in out
        assert 'Six checks &amp; real deals.' in out

    def test_no_guide_or_error_leaves_html(self):
        assert add_guide_section('<p>a</p>', '<p>END</p>', 7, fetch=lambda d: None) == '<p>a</p>'
        def boom(d):
            raise RuntimeError('no creds')
        assert add_guide_section('<p>a</p>', '<p>END</p>', 7, fetch=boom) == '<p>a</p>'

    def test_fetch_filters_window_and_tag(self, monkeypatch):
        import src.shopify_publisher as sp
        monkeypatch.setattr(sp, '_get_domain', lambda: 'shop')
        monkeypatch.setattr(sp, 'get_access_token', lambda d: 't')
        monkeypatch.setattr(sp, 'get_blog_id', lambda d, t: 1)
        now = datetime.now(timezone.utc)
        articles = [
            {'title': 'old', 'handle': 'old', 'tags': 'guide', 'published_at': (now - timedelta(days=20)).isoformat()},
            {'title': 'new', 'handle': 'new', 'tags': 'guide, pay-to-win', 'published_at': (now - timedelta(days=1)).isoformat()},
            {'title': 'digest', 'handle': 'd', 'tags': 'weekly digest', 'published_at': now.isoformat()},
        ]
        session = MagicMock()
        session.get.return_value.json.return_value = {'articles': articles}
        assert fetch_latest_guide(7, session=session)['handle'] == 'new'
        assert session.get.call_args[1]['params']['tag'] == 'guide'

    def test_section_html_escapes(self):
        html = guide_section_html({'title': 'A <b>', 'handle': 'h', 'summary_html': ''})
        assert 'A &lt;b&gt;' in html
