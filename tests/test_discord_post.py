"""Tests for the weekly Discord posts (src/discord_post.py) and deal artwork (src/artwork.py)."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from src import discord_post as dp
from src.artwork import add_deal_artwork


# Shape of a real digest (edition of 2026-10-26) plus the data-* tags the prompt now asks for.
SAMPLE_HTML = """
<p><em>Your weekly briefing.</em></p>
<h2>🔥 Play this week</h2>
<ul><li><strong>Something live:</strong> text <a href="https://example.com/live">src</a></li></ul>
<h2>🕹️ Coming soon &amp; worth your money</h2>
<ul>
  <li data-status="out-now"><strong>Sanji fires up the stove in ONE PIECE: Grand Gourmet:</strong> Bandai Namco just launched it on iOS and Android. Build your spot via <a href="https://www.youtube.com/watch?v=O3JRe4udzHA">GamingMobileGM</a>.</li>
  <li data-status="coming-soon"><strong>REPLACED hits pre-registration:</strong> Thunderful's 2.5D platformer is coming to mobile. Pre-register via <a href="https://play.google.com/x">Google Play</a>.</li>
</ul>
<h2>💸 Deals worth grabbing</h2>
<p class="deal-artwork"><a href="https://apps.apple.com/x"><img src="https://is1-ssl.mzstatic.com/art/512x512bb.jpg" alt="Drova"></a></p>
<ul>
  <li data-game="Drova: Forsaken Kin"><strong>Drova: Forsaken Kin gets its first price drop:</strong> $4.99 → $9.99 (50% off) on the App Store. Buy from the main menu, an NPC charges $6.99. <a href="https://www.reddit.com/r/iosgaming/x">Reddit</a></li>
  <li><strong>Blockbuster premium games heavily discounted on iOS:</strong> Several ports are on sale, including Death Stranding and Wreckfest. Browse on <a href="https://www.reddit.com/r/iosgaming/y">r/iOSGaming</a>.</li>
  <li><strong>Free daily Halloween loot in COD Mobile:</strong> a free daily gift box via <a href="https://www.youtube.com/watch?v=F">Call of Duty: Mobile</a>.</li>
</ul>
<p><em>See you next week.</em></p>
"""

ARTICLE = {
    'id': 687146074446,
    'title': 'This Week in Mobile Gaming — October 26, 2026',
    'handle': 'this-week-in-mobile-gaming-october-26-2026',
    'published_at': '2026-10-26T15:08:09+01:00',
    'body_html': SAMPLE_HTML,
}


def test_parse_sections_finds_items_links_and_tags():
    sections = dp.parse_sections(SAMPLE_HTML)
    releases = dp.find_section(sections, 'coming soon')
    deals = dp.find_section(sections, 'deals worth grabbing')

    assert releases is not None and len(releases.items) == 2
    assert releases.items[0].status == 'out-now'
    assert releases.items[1].status == 'coming-soon'
    assert releases.items[0].urls == ['https://www.youtube.com/watch?v=O3JRe4udzHA']
    assert '[GamingMobileGM](https://www.youtube.com/watch?v=O3JRe4udzHA)' in releases.items[0].body

    assert deals is not None and len(deals.items) == 3
    assert deals.items[0].game == 'Drova: Forsaken Kin'
    assert deals.image_url == 'https://is1-ssl.mzstatic.com/art/512x512bb.jpg'


def test_missing_section_returns_none():
    assert dp.find_section(dp.parse_sections('<p>nothing</p>'), 'deals worth grabbing') is None


def test_markdown_escapes_special_chars_in_text_but_not_links():
    html = '<ul><li><strong>A_b *c*:</strong> under_score <a href="https://e.com/a_b">src_1</a></li></ul>'
    item = dp._li_to_item(dp.BeautifulSoup(html, 'html.parser').li)
    assert item.hook == 'A_b *c*:'
    assert 'under\\_score' in item.body
    assert '[src\\_1](https://e.com/a_b)' in item.body  # URL untouched, label escaped


def test_split_deals_drops_items_without_price():
    deals = dp.find_section(dp.parse_sections(SAMPLE_HTML), 'deals worth grabbing')
    kept, dropped = dp.split_deals(deals.items)
    assert [i.hook for i in kept] == [
        'Drova: Forsaken Kin gets its first price drop:',
        'Free daily Halloween loot in COD Mobile:',  # "free" counts
    ]
    assert [i.hook for i in dropped] == ['Blockbuster premium games heavily discounted on iOS:']


def test_build_post_groups_releases_and_links_blog():
    published = datetime(2026, 10, 26, 14, 8, tzinfo=timezone.utc)
    spec = dp.CHANNELS['new-releases']
    section = dp.find_section(dp.parse_sections(SAMPLE_HTML), spec.section_match)
    payload = dp.build_post(spec, section, section.items, ARTICLE, published)

    assert payload['content'] == '**🕹️ New & upcoming mobile games — week of October 26, 2026**'
    desc = payload['embeds'][0]['description']
    assert desc.index('**Out now**') < desc.index('**Coming soon**')
    assert desc.startswith('**Out now**\n- **Sanji fires up the stove in ONE PIECE: Grand Gourmet:**')
    assert payload['embeds'][0]['url'] == (
        'https://swipepads.com/blogs/mobile-gaming-news/this-week-in-mobile-gaming-october-26-2026'
    )
    assert '[Read the full digest on swipepads.com]' in desc
    assert payload['allowed_mentions'] == {'parse': []}
    assert 'thumbnail' not in payload['embeds'][0]
    assert dp.validate_payload(payload, section.items) == []


def test_build_post_deals_uses_artwork_thumbnail():
    spec = dp.CHANNELS['game-deals']
    section = dp.find_section(dp.parse_sections(SAMPLE_HTML), spec.section_match)
    kept, _ = dp.split_deals(section.items)
    payload = dp.build_post(spec, section, kept, ARTICLE, None)
    assert payload['embeds'][0]['thumbnail'] == {'url': 'https://is1-ssl.mzstatic.com/art/512x512bb.jpg'}
    assert payload['content'] == '**💸 Mobile game deals**'


def test_validate_blocks_missing_link_and_oversize():
    item = dp.Item(hook='No link:', body='text', urls=[])
    payload = {'content': 'x' * (dp.CONTENT_LIMIT + 1),
               'embeds': [{'description': 'y' * (dp.EMBED_DESCRIPTION_LIMIT + 1)}]}
    problems = dp.validate_payload(payload, [item])
    assert any('without source link' in p for p in problems)
    assert any('content too long' in p for p in problems)
    assert any('embed description too long' in p for p in problems)
    assert dp.validate_payload({'content': '', 'embeds': [{'description': ''}]}, []) == [
        'no items', 'embed description empty']


def test_posted_log_roundtrip(tmp_path):
    path = tmp_path / 'discord_posted.json'
    assert dp.load_posted(path) == {}
    dp.record_posted(123, 'game-deals', path)
    data = json.loads(path.read_text())
    assert list(data) == ['123:game-deals']


def _patch_run(monkeypatch, tmp_path, article):
    monkeypatch.setattr(dp, 'fetch_article', lambda article_id=None: article)
    monkeypatch.setattr(dp, 'get_posted_log_path', lambda: tmp_path / 'discord_posted.json')
    monkeypatch.setattr(dp, 'webhook_url_for', lambda spec: 'https://discord.com/api/webhooks/1/x')


def test_run_dry_run_posts_nothing_and_passes(monkeypatch, tmp_path, capsys):
    fresh = dict(ARTICLE, published_at=datetime.now(timezone.utc).isoformat())
    _patch_run(monkeypatch, tmp_path, fresh)
    sent = []
    monkeypatch.setattr(dp, 'send_webhook', lambda url, payload: sent.append(payload) or {'id': '1'})

    code = dp.run(['new-releases', 'game-deals'], dry_run=True)
    out = capsys.readouterr().out
    assert code == 0 and sent == []
    assert out.count('DRY RUN: would post (gate PASS).') == 2
    assert '[dropped — no price] Blockbuster premium games heavily discounted on iOS:' in out


def test_run_send_records_and_then_skips(monkeypatch, tmp_path):
    fresh = dict(ARTICLE, published_at=datetime.now(timezone.utc).isoformat())
    _patch_run(monkeypatch, tmp_path, fresh)
    sent = []
    monkeypatch.setattr(dp, 'send_webhook', lambda url, payload: sent.append(payload) or {'id': '42'})

    assert dp.run(['game-deals'], dry_run=False) == 0
    assert len(sent) == 1 and sent[0]['username'] == 'Swipe Pads Weekly'
    assert dp.run(['game-deals'], dry_run=False) == 0   # second run: already posted
    assert len(sent) == 1
    assert dp.run(['game-deals'], dry_run=False, force=True) == 0
    assert len(sent) == 2


def test_run_blocks_stale_digest(monkeypatch, tmp_path):
    stale = dict(ARTICLE, published_at=(datetime.now(timezone.utc) - timedelta(days=9)).isoformat())
    _patch_run(monkeypatch, tmp_path, stale)
    assert dp.run(['game-deals'], dry_run=True) == 1
    assert dp.run(['game-deals'], dry_run=True, force=True) == 0


def test_run_no_section_means_no_post(monkeypatch, tmp_path, capsys):
    article = dict(ARTICLE, published_at=datetime.now(timezone.utc).isoformat(),
                   body_html='<h2>🔥 Play this week</h2><ul><li><strong>x:</strong> <a href="https://a">a</a></li></ul>')
    _patch_run(monkeypatch, tmp_path, article)
    assert dp.run(['new-releases', 'game-deals'], dry_run=False) == 0
    assert capsys.readouterr().out.count('-> no post') == 2


def test_run_blocks_when_webhook_missing(monkeypatch, tmp_path):
    fresh = dict(ARTICLE, published_at=datetime.now(timezone.utc).isoformat())
    _patch_run(monkeypatch, tmp_path, fresh)
    monkeypatch.setattr(dp, 'webhook_url_for', lambda spec: '')
    assert dp.run(['game-deals'], dry_run=False) == 1


# --- artwork -------------------------------------------------------------

DIGEST_NO_ART = """<h2>💸 Deals worth grabbing</h2>
<ul><li data-game="Drova: Forsaken Kin"><strong>Drova:</strong> $4.99 → $9.99 <a href="https://r">r</a></li></ul>"""


def test_add_deal_artwork_inserts_figure_after_heading():
    def fake_lookup(name):
        assert name == 'Drova: Forsaken Kin'
        return {'artwork_url': 'https://art/512x512bb.jpg', 'track_url': 'https://apps.apple.com/d',
                'track_name': 'Drova - Forsaken Kin'}

    out = add_deal_artwork(DIGEST_NO_ART, lookup=fake_lookup)
    assert '<p class="deal-artwork"><a href="https://apps.apple.com/d"><img' in out
    assert out.index('deal-artwork') < out.index('<ul>')
    assert dp.find_section(dp.parse_sections(out), 'deals').image_url == 'https://art/512x512bb.jpg'


def test_add_deal_artwork_leaves_html_untouched_on_miss():
    assert add_deal_artwork(DIGEST_NO_ART, lookup=lambda name: None) == DIGEST_NO_ART
    untagged = DIGEST_NO_ART.replace(' data-game="Drova: Forsaken Kin"', '')
    assert add_deal_artwork(untagged, lookup=lambda name: pytest.fail('must not look up')) == untagged
    assert add_deal_artwork('<h2>🔥 Play this week</h2>', lookup=lambda n: pytest.fail('no')) == '<h2>🔥 Play this week</h2>'


def test_lookup_app_artwork_prefers_name_match_and_upsizes():
    from src import artwork

    class FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {'results': [
                {'trackName': 'Other Game', 'artworkUrl100': 'https://a/100x100bb.jpg', 'trackViewUrl': 'u1'},
                {'trackName': 'Drova - Forsaken Kin', 'artworkUrl100': 'https://b/100x100bb.jpg', 'trackViewUrl': 'u2'},
            ]}

    class FakeSession:
        def get(self, url, params, timeout):
            assert params['term'] == 'Drova: Forsaken Kin'
            return FakeResp()

    art = artwork.lookup_app_artwork('Drova: Forsaken Kin', session=FakeSession())
    assert art == {'artwork_url': 'https://b/512x512bb.jpg', 'track_url': 'u2', 'track_name': 'Drova - Forsaken Kin'}
