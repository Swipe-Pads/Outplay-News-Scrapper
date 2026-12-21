"""
Verified mobile game deals for the digest's "💸 Deals worth grabbing" section.

Why this exists (2026-12-21): the old path fed deal candidates to the model as
AI summaries cut to 400 characters, so prices never reached it and the section
filled up with promo codes and vague roundups. Here prices are parsed
deterministically from sources that print them, and a hard gate removes any
deal item the model writes that does not match a parsed deal.

Sources:
  - 9to5Toys "app deals and freebies" posts (feed: /guides/apps/feed/). Each
    deal is one paragraph: "Game Name $1.50 (Reg. $5)" or "Game Name FREE (Reg. $3)",
    linked to play.google.com or apps.apple.com.
  - r/googleplaydeals and r/AppHookup hot feeds. Titles carry the prices, e.g.
    "[SALE] Titan Quest - ($10.99 -> $0.10)"; the store comes from the store link
    in the post body. Posts without a store link are skipped.

Every source is optional: a failure is logged and the others still count.
"""

import html as html_lib
import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Callable, Iterable, List, Optional
from urllib.parse import urlsplit, urlunsplit, parse_qs, urlencode

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

BROWSER_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36')
TIMEOUT = 20

NINE_TO_FIVE_FEED = 'https://9to5toys.com/guides/apps/feed/'
NINE_TO_FIVE_TITLE = re.compile(r'app deals', re.I)
DEAL_SUBREDDITS = ['googleplaydeals', 'AppHookup']

MAX_DEALS_IN_PROMPT = 30

PRICE = r'(?:FREE|Free|free|\$\s?\d+(?:[.,]\d{1,2})?)'
# "Game Name $1.50 (Reg. $5)"  /  "Game Name FREE (Reg. $3)"
NINE_TO_FIVE_ITEM = re.compile(
    rf'^(?P<name>.+?)\s+(?P<sale>{PRICE})\s*\(\s*Reg\.?\s*(?P<reg>{PRICE})\s*\)', re.S)
# "[SALE] Titan Quest - ($10.99 -> $0.10)"  (old price first, arrow, new price)
REDDIT_TITLE = re.compile(
    rf'^\s*(?:\[[^\]]*\]\s*)+(?P<name>.+?)\s*[-–—:]?\s*\(\s*(?P<reg>{PRICE})\s*'
    rf'(?:->|→|➔|=>|to)\s*(?P<sale>{PRICE})\s*\)', re.I)
STORE_LINK = re.compile(r'https?://(?:play\.google\.com/store/apps/details\?id=[\w.]+|apps\.apple\.com/[^\s"\'<>)]+)')


@dataclass
class Deal:
    game: str
    sale_price: str        # "$1.50" or "Free"
    regular_price: str     # "$5"
    store: str             # "Google Play" | "App Store"
    url: str               # store link, tracking parameters removed
    source: str            # "9to5Toys" | "r/googleplaydeals" | ...
    source_url: str
    seen: str              # YYYY-MM-DD the source posted it
    highlight: bool = False  # picked by the source's editors (9to5Toys "highlight" block)

    @property
    def discount_pct(self) -> int:
        reg = _amount(self.regular_price)
        sale = _amount(self.sale_price)
        if not reg or sale is None or sale >= reg:
            return 0
        return round(100 * (reg - sale) / reg)

    def prompt_line(self) -> str:
        pick = ' | EDITOR PICK' if self.highlight else ''
        return (f"- {self.game} | {self.store} | {self.sale_price} (regular {self.regular_price}, "
                f"-{self.discount_pct}%) | {self.url} | seen {self.seen} via {self.source}{pick}")

    def to_dict(self) -> dict:
        d = asdict(self)
        d['discount_pct'] = self.discount_pct
        return d


# --- helpers -----------------------------------------------------------------

def _amount(price: str) -> Optional[float]:
    if price is None:
        return None
    p = price.strip().lower()
    if p == 'free':
        return 0.0
    m = re.search(r'\d+(?:[.,]\d{1,2})?', p)
    return float(m.group(0).replace(',', '.')) if m else None


def _norm_price(price: str) -> str:
    p = price.strip()
    return 'Free' if p.lower() == 'free' else '$' + p.lstrip('$').strip()


def normalize_name(name: str) -> str:
    """Lowercase, unify quotes/dashes, drop punctuation and emoji: used to match names."""
    n = html_lib.unescape(name or '').lower()
    n = n.replace('’', "'").replace('‘', "'").replace('–', '-').replace('—', '-')
    n = re.sub(r"[^\w\s]", ' ', n)
    return re.sub(r'\s+', ' ', n).strip()


def clean_store_url(url: str) -> str:
    """Strip affiliate/tracking parameters; keep only the Play 'id' parameter."""
    parts = urlsplit(url)
    if 'play.google.com' in parts.netloc:
        q = parse_qs(parts.query)
        query = urlencode({'id': q['id'][0]}) if 'id' in q else ''
        return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ''))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, '', ''))


def store_of(url: str) -> Optional[str]:
    if 'play.google.com' in url:
        return 'Google Play'
    if 'apps.apple.com' in url:
        return 'App Store'
    return None


def _get(url: str, session=None) -> requests.Response:
    s = session or requests
    r = s.get(url, headers={'User-Agent': BROWSER_UA}, timeout=TIMEOUT)
    r.raise_for_status()
    return r


# --- 9to5Toys ----------------------------------------------------------------

def parse_9to5toys_post(page_html: str, source_url: str, seen: str) -> List[Deal]:
    """Parse one 9to5Toys app-deals post into deals (one per priced paragraph)."""
    soup = BeautifulSoup(page_html, 'lxml')
    body = soup.select_one('.post-content') or soup
    deals = []
    section = ''
    for p in body.find_all(['h2', 'h3', 'p', 'li']):
        if p.name in ('h2', 'h3'):
            section = p.get_text(' ', strip=True).lower()
            continue
        link = next((a.get('href', '') for a in p.find_all('a') if store_of(a.get('href', ''))), None)
        if not link:
            continue
        text = re.sub(r'\s+', ' ', p.get_text(' ', strip=True))
        m = NINE_TO_FIVE_ITEM.match(text)
        if not m:
            continue
        deals.append(Deal(
            game=m.group('name').strip(' :-–'),
            sale_price=_norm_price(m.group('sale')),
            regular_price=_norm_price(m.group('reg')),
            store=store_of(link),
            url=clean_store_url(link),
            source='9to5Toys',
            source_url=source_url,
            seen=seen,
            highlight='highlight' in section,
        ))
    return deals


def fetch_9to5toys_deals(since: datetime, session=None) -> List[Deal]:
    feed = ET.fromstring(_get(NINE_TO_FIVE_FEED, session).content)
    deals = []
    for item in feed.iter('item'):
        title = item.findtext('title') or ''
        if not NINE_TO_FIVE_TITLE.search(title):
            continue
        try:
            published = parsedate_to_datetime(item.findtext('pubDate'))
        except (TypeError, ValueError):
            continue
        if published < since:
            continue
        link = item.findtext('link')
        try:
            page = _get(link, session).text
        except requests.RequestException as e:
            logger.warning(f"[deals] 9to5Toys post failed {link}: {e}")
            continue
        found = parse_9to5toys_post(page, link, published.date().isoformat())
        logger.info(f"[deals] 9to5Toys {published.date()} '{title[:50]}': {len(found)} deals")
        deals.extend(found)
    return deals


# --- Reddit ------------------------------------------------------------------

def parse_reddit_entry(title: str, content_html: str, url: str, subreddit: str, seen: str) -> Optional[Deal]:
    m = REDDIT_TITLE.match(html_lib.unescape(title or ''))
    if not m:
        return None
    link = STORE_LINK.search(html_lib.unescape(content_html or ''))
    if not link:
        return None
    store_url = link.group(0)
    return Deal(
        game=m.group('name').strip(' :-–'),
        sale_price=_norm_price(m.group('sale')),
        regular_price=_norm_price(m.group('reg')),
        store=store_of(store_url),
        url=clean_store_url(store_url),
        source=f'r/{subreddit}',
        source_url=url,
        seen=seen,
    )


def fetch_reddit_deals(since: datetime, subreddits: Iterable[str] = DEAL_SUBREDDITS) -> List[Deal]:
    from src.sources.reddit import _fetch_feed, _ATOM_NS
    deals = []
    for sub in subreddits:
        try:
            root = ET.fromstring(_fetch_feed(f'https://www.reddit.com/r/{sub}/hot.rss', {'limit': 50}))
        except Exception as e:  # noqa: BLE001 — a blocked subreddit must not stop the digest
            logger.warning(f"[deals] r/{sub} feed failed: {e}")
            continue
        found = 0
        for entry in root.findall('a:entry', _ATOM_NS):
            updated = entry.findtext('a:updated', '', _ATOM_NS) or entry.findtext('a:published', '', _ATOM_NS)
            try:
                when = datetime.fromisoformat(updated.replace('Z', '+00:00'))
            except ValueError:
                continue
            if when < since:
                continue
            link_el = entry.find('a:link', _ATOM_NS)
            deal = parse_reddit_entry(
                entry.findtext('a:title', '', _ATOM_NS),
                entry.findtext('a:content', '', _ATOM_NS),
                link_el.get('href') if link_el is not None else '',
                sub, when.date().isoformat(),
            )
            if deal:
                deals.append(deal)
                found += 1
        logger.info(f"[deals] r/{sub}: {found} priced deals")
    return deals


# --- collect -----------------------------------------------------------------

def dedupe_and_rank(deals: List[Deal]) -> List[Deal]:
    """
    One deal per (store, game): the newest sighting wins, and an editor pick
    anywhere keeps the flag. Ranking: editor picks first, then newest, then
    biggest discount (old freebies are the most likely to have expired).
    """
    best = {}
    picked = set()
    for d in sorted(deals, key=lambda d: d.seen, reverse=True):
        if d.discount_pct <= 0:
            continue
        key = (d.store, normalize_name(d.game))
        if d.highlight:
            picked.add(key)
        best.setdefault(key, d)
    for key in picked:
        best[key].highlight = True
    return sorted(best.values(), key=lambda d: (d.highlight, d.seen, d.discount_pct), reverse=True)


def collect_deals(since_days: int = 7, fetchers: List[Callable] = None) -> List[Deal]:
    """All verified deals from the last `since_days` days, deduplicated and ranked."""
    since = datetime.now(timezone.utc) - timedelta(days=since_days)
    fetchers = fetchers if fetchers is not None else [fetch_9to5toys_deals, fetch_reddit_deals]
    deals = []
    for fetch in fetchers:
        try:
            deals.extend(fetch(since))
        except Exception as e:  # noqa: BLE001 — every source is optional
            logger.warning(f"[deals] source {getattr(fetch, '__name__', fetch)} failed: {e}")
    ranked = dedupe_and_rank(deals)
    logger.info(f"[deals] {len(ranked)} verified deals after dedupe ({len(deals)} raw)")
    return ranked


def format_deals_for_prompt(deals: List[Deal], limit: int = MAX_DEALS_IN_PROMPT) -> str:
    if not deals:
        return '(none this week: OMIT the Deals section)'
    return '\n'.join(d.prompt_line() for d in deals[:limit])


# --- hard gate ---------------------------------------------------------------

DEALS_HEADING_MATCH = 'deals worth grabbing'


def _price_in_text(price: str, text: str) -> bool:
    if price == 'Free':
        return re.search(r'\bfree\b', text, re.I) is not None
    amount = _amount(price)
    for m in re.finditer(r'\$\s?(\d+(?:[.,]\d{1,2})?)', text):
        if abs(float(m.group(1).replace(',', '.')) - amount) < 0.005:
            return True
    return False


def enforce_verified_deals(html: str, deals: List[Deal]) -> str:
    """
    Hard gate (exit-code style, no AI): keep a Deals <li> only if its data-game
    names a verified deal AND the item shows that deal's sale price. Drops the
    whole section when nothing survives. Returns html unchanged if there is no
    Deals section.
    """
    if not html or DEALS_HEADING_MATCH not in html.lower():
        return html
    soup = BeautifulSoup(html, 'html.parser')
    heading = next((h for h in soup.find_all('h2')
                    if DEALS_HEADING_MATCH in h.get_text(' ', strip=True).lower()), None)
    if heading is None:
        return html
    by_name = {}
    for d in deals:
        by_name.setdefault(normalize_name(d.game), []).append(d)

    lists = []
    node = heading.find_next_sibling()
    while node is not None and node.name != 'h2':
        if node.name == 'ul':
            lists.append(node)
        node = node.find_next_sibling()

    kept = dropped = 0
    for ul in lists:
        for li in ul.find_all('li', recursive=False):
            candidates = by_name.get(normalize_name(li.get('data-game', '')), [])
            text = li.get_text(' ', strip=True)
            if any(_price_in_text(d.sale_price, text) for d in candidates):
                kept += 1
            else:
                logger.warning(f"[deals] gate dropped unverified item: {text[:90]!r}")
                li.decompose()
                dropped += 1

    if kept == 0:
        # remove the heading and its lists; other siblings (e.g. the closing line
        # when Deals is the last section) stay
        for ul in lists:
            ul.decompose()
        heading.decompose()
        logger.warning("[deals] no verified deal items left — Deals section removed")
    logger.info(f"[deals] gate: kept {kept}, dropped {dropped}")
    return str(soup)
