"""
Weekly Discord posts cut from the published digest.

Two channels on the Swipe Pads Discord server get one post per digest edition:
  #new-releases  <- the "🕹️ Coming soon & worth your money" section
  #game-deals    <- the "💸 Deals worth grabbing" section

Flow (publish-gates-posting, same idea as the mailing): the digest is published
on the Shopify blog Monday morning; this module fetches the latest PUBLISHED
article, cuts the two sections out of its HTML, formats each as one Discord
embed and sends it through the channel's webhook.

Hard gate before anything is sent (exit code 1 blocks the run):
  * section missing or empty          -> no post for that channel (not an error)
  * item without a source link        -> post blocked
  * deal item without a price/percent -> item dropped; zero left -> no post
  * embed/content over Discord limits -> post blocked
  * edition already posted            -> skipped (data/discord_posted.json)
  * article older than 5 days         -> run blocked (unless --force)

Usage:
  python -m src.discord_post                  # dry run: print both posts + verdict
  python -m src.discord_post --send           # post to Discord
  python -m src.discord_post --channel game-deals --send
  python -m src.discord_post --article-id 687146074446 --force --send   # replay

Env (see .env.example): DISCORD_WEBHOOK_NEW_RELEASES, DISCORD_WEBHOOK_GAME_DEALS,
DIGEST_BLOG_URL_BASE, plus the Shopify credentials used by the mailing.

Discord webhook reference (docs read 2026-10-28):
  POST https://discord.com/api/webhooks/{id}/{token}?wait=true
  content <= 2000 chars, embed description <= 4096 chars, 10 embeds max,
  masked links [text](url) render inside embed descriptions.
"""

import argparse
import copy
import json
import logging
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup, NavigableString

from src.config import Config

logger = logging.getLogger(__name__)

PUBLISHED_WINDOW_DAYS = 5
POSTED_LOG_NAME = 'discord_posted.json'
MAX_ITEMS = 6
EMBED_DESCRIPTION_LIMIT = 4096
CONTENT_LIMIT = 2000
REQUEST_TIMEOUT = 30
MAX_SEND_RETRIES = 3
WEBHOOK_USERNAME = 'Swipe Pads Weekly'

# A deal item must carry a concrete price or discount to be posted.
PRICE_RE = re.compile(
    r'(?:[$€£]\s?\d|\d\s?(?:USD|EUR|GBP|PLN)\b|\d+\s?%|\bfree\b)', re.IGNORECASE
)


class DiscordPostError(Exception):
    pass


@dataclass(frozen=True)
class ChannelSpec:
    key: str
    section_match: str      # case-insensitive substring of the digest <h2>
    title: str              # post headline
    env_key: str            # env var holding the webhook URL
    color: int
    require_price: bool = False


CHANNELS: Dict[str, ChannelSpec] = {
    'new-releases': ChannelSpec(
        key='new-releases',
        section_match='coming soon',
        title='🕹️ New & upcoming mobile games',
        env_key='DISCORD_WEBHOOK_NEW_RELEASES',
        color=0x19E3FF,
    ),
    'game-deals': ChannelSpec(
        key='game-deals',
        section_match='deals worth grabbing',
        title='💸 Mobile game deals',
        env_key='DISCORD_WEBHOOK_GAME_DEALS',
        color=0x8B3FD9,
        require_price=True,
    ),
}


@dataclass
class Item:
    hook: str
    body: str               # Discord markdown: sentence(s) with masked links inline
    urls: List[str] = field(default_factory=list)
    status: str = ''        # 'out-now' | 'coming-soon' | '' (from data-status)
    game: str = ''          # from data-game (deals)

    @property
    def text_for_checks(self) -> str:
        return f'{self.hook} {self.body}'

    def markdown(self) -> str:
        hook = self.hook.strip().rstrip(':').strip()
        # the colon may sit outside <strong> ("<strong>Hook</strong>: body") -> drop it from the body
        body = re.sub(r'^\s*[:–—-]\s*', '', self.body)
        return f'**{hook}:** {body}'.strip()


@dataclass
class Section:
    heading: str
    items: List[Item]
    image_url: Optional[str] = None


# ---------------------------------------------------------------------------
# Parsing the digest HTML
# ---------------------------------------------------------------------------

_MD_SPECIAL = re.compile(r'([*_~`|>\\])')


def _escape_md(text: str) -> str:
    return _MD_SPECIAL.sub(r'\\\1', text)


def _li_to_item(li) -> Item:
    li = copy.copy(li)
    strong = li.find('strong')
    hook = strong.get_text(' ', strip=True) if strong else ''
    if strong:
        strong.decompose()

    urls = []
    for a in li.find_all('a'):
        href = (a.get('href') or '').strip()
        label = a.get_text(' ', strip=True) or 'source'
        if href.startswith('http'):
            urls.append(href)
            a.replace_with(NavigableString(f'\x00L{label}\x00U{href}\x00E'))
        else:
            a.replace_with(NavigableString(label))

    raw = li.get_text(' ', strip=True)
    raw = re.sub(r'\s+', ' ', raw).strip()
    # escape markdown in plain text only; link labels get escaped, URLs stay verbatim
    parts = []
    for chunk in re.split(r'(\x00L.*?\x00U.*?\x00E)', raw):
        m = re.fullmatch(r'\x00L(.*?)\x00U(.*?)\x00E', chunk)
        parts.append(f'[{_escape_md(m.group(1))}]({m.group(2)})' if m else _escape_md(chunk))
    body = re.sub(r'\s+([.,;:!?])', r'\1', ''.join(parts))

    return Item(
        hook=hook, body=body, urls=urls,
        status=(li.get('data-status') or '').strip().lower(),
        game=(li.get('data-game') or '').strip(),
    )


def parse_sections(body_html: str) -> Dict[str, Section]:
    """Split the digest fragment into {h2 heading: Section}."""
    soup = BeautifulSoup(body_html or '', 'html.parser')
    sections: Dict[str, Section] = {}
    for h2 in soup.find_all('h2'):
        heading = h2.get_text(' ', strip=True)
        items: List[Item] = []
        image_url = None
        for sib in h2.find_next_siblings():
            if sib.name == 'h2':
                break
            if sib.name == 'ul':
                items.extend(_li_to_item(li) for li in sib.find_all('li', recursive=False))
            img = sib if sib.name == 'img' else sib.find('img')
            if img is not None and not image_url and (img.get('src') or '').startswith('http'):
                image_url = img['src']
        sections[heading] = Section(heading=heading, items=items, image_url=image_url)
    return sections


def find_section(sections: Dict[str, Section], match: str) -> Optional[Section]:
    needle = match.lower()
    for heading, section in sections.items():
        if needle in heading.lower():
            return section
    return None


# ---------------------------------------------------------------------------
# Gate helpers
# ---------------------------------------------------------------------------

def split_deals(items: List[Item]) -> Tuple[List[Item], List[Item]]:
    """Keep deals that state a price/percent/free; return (kept, dropped)."""
    kept, dropped = [], []
    for item in items:
        (kept if PRICE_RE.search(item.text_for_checks) else dropped).append(item)
    return kept, dropped


def validate_payload(payload: dict, items: List[Item]) -> List[str]:
    problems = []
    if not items:
        problems.append('no items')
    for item in items:
        if not item.urls:
            problems.append(f'item without source link: {item.hook[:60]!r}')
    content = payload.get('content') or ''
    if len(content) > CONTENT_LIMIT:
        problems.append(f'content too long ({len(content)} > {CONTENT_LIMIT})')
    for embed in payload.get('embeds', []):
        desc = embed.get('description') or ''
        if len(desc) > EMBED_DESCRIPTION_LIMIT:
            problems.append(f'embed description too long ({len(desc)} > {EMBED_DESCRIPTION_LIMIT})')
        if not desc.strip():
            problems.append('embed description empty')
    return problems


# ---------------------------------------------------------------------------
# Building the post
# ---------------------------------------------------------------------------

def _edition_label(published_at: Optional[datetime]) -> str:
    if published_at is None:
        return ''
    return f'{published_at:%B} {published_at.day}, {published_at.year}'


def blog_url(article: dict) -> str:
    base = (Config.DIGEST_BLOG_URL_BASE or '').rstrip('/')
    handle = article.get('handle') or ''
    return f'{base}/{handle}' if base and handle else ''


def _describe(items: List[Item], grouped: bool) -> str:
    if grouped:
        out_now = [i for i in items if i.status == 'out-now']
        coming = [i for i in items if i.status != 'out-now']
        parts = []
        if out_now:
            parts.append('**Out now**\n' + '\n'.join(f'- {i.markdown()}' for i in out_now))
        if coming:
            parts.append('**Coming soon**\n' + '\n'.join(f'- {i.markdown()}' for i in coming))
        return '\n\n'.join(parts)
    return '\n'.join(f'- {i.markdown()}' for i in items)


def build_post(spec: ChannelSpec, section: Section, items: List[Item], article: dict,
               published_at: Optional[datetime]) -> dict:
    edition = _edition_label(published_at)
    headline = f'{spec.title} — week of {edition}' if edition else spec.title
    grouped = spec.key == 'new-releases' and any(i.status for i in items)
    description = _describe(items, grouped)
    url = blog_url(article)
    if url:
        description += f'\n\n[Read the full digest on swipepads.com]({url})'

    embed = {
        'title': (article.get('title') or 'This Week in Mobile Gaming')[:256],
        'description': description,
        'color': spec.color,
        'footer': {'text': 'Swipe Pads · This Week in Mobile Gaming · every Monday'},
    }
    if url:
        embed['url'] = url
    if published_at:
        embed['timestamp'] = published_at.astimezone(timezone.utc).isoformat()
    if section.image_url:
        embed['thumbnail'] = {'url': section.image_url}

    return {
        'username': WEBHOOK_USERNAME,
        'content': f'**{headline}**',
        'embeds': [embed],
        'allowed_mentions': {'parse': []},
    }


# ---------------------------------------------------------------------------
# Posted log (data/discord_posted.json, persisted on the scraper-data branch)
# ---------------------------------------------------------------------------

def get_posted_log_path() -> Path:
    return Config.DATABASE_FULL_PATH.parent / POSTED_LOG_NAME


def load_posted(path: Path = None) -> Dict[str, str]:
    path = path or get_posted_log_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (ValueError, OSError):
        return {}


def record_posted(article_id: int, channel: str, path: Path = None) -> None:
    path = path or get_posted_log_path()
    data = load_posted(path)
    data[f'{article_id}:{channel}'] = datetime.now(timezone.utc).isoformat()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding='utf-8')


# ---------------------------------------------------------------------------
# Shopify + Discord I/O
# ---------------------------------------------------------------------------

def fetch_article(article_id: Optional[int] = None) -> Optional[dict]:
    from src.mailer import get_latest_published_article, MailerError
    if article_id is None:
        try:
            return get_latest_published_article()
        except MailerError as e:
            raise DiscordPostError(str(e)) from e

    from src.shopify_publisher import (
        _get_domain, get_access_token, get_blog_id, SHOPIFY_API_VERSION, ShopifyPublishError,
    )
    try:
        domain = _get_domain()
        token = get_access_token(domain)
        blog_id = get_blog_id(domain, token)
        response = requests.get(
            f'https://{domain}/admin/api/{SHOPIFY_API_VERSION}/blogs/{blog_id}/articles/{article_id}.json',
            headers={'X-Shopify-Access-Token': token},
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
    except (ShopifyPublishError, requests.RequestException) as e:
        raise DiscordPostError(f'Shopify article fetch failed: {e}') from e
    return response.json().get('article')


def _parse_dt(value) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except (ValueError, TypeError):
        return None


def send_webhook(url: str, payload: dict) -> dict:
    last_error = None
    for attempt in range(MAX_SEND_RETRIES):
        try:
            response = requests.post(url, params={'wait': 'true'}, json=payload, timeout=REQUEST_TIMEOUT)
        except requests.RequestException as e:
            last_error = e
            time.sleep(2 ** attempt)
            continue
        if response.status_code == 429:
            retry = float(response.headers.get('Retry-After') or 2)
            time.sleep(retry + 0.2)
            continue
        if response.status_code >= 400:
            raise DiscordPostError(f'Discord webhook HTTP {response.status_code}: {response.text[:300]}')
        return response.json() if response.content else {}
    raise DiscordPostError(f'Discord webhook failed after {MAX_SEND_RETRIES} attempts: {last_error}')


def webhook_url_for(spec: ChannelSpec) -> str:
    return getattr(Config, spec.env_key, '') or ''


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------

def _print_preview(spec: ChannelSpec, payload: dict, dropped: List[Item]) -> None:
    embed = payload['embeds'][0]
    print(f'\n=== #{spec.key} ===')
    print(payload['content'])
    print(f'[embed] {embed["title"]}  ->  {embed.get("url", "")}')
    if embed.get('thumbnail'):
        print(f'[thumbnail] {embed["thumbnail"]["url"]}')
    print(embed['description'])
    print(f'[{len(embed["description"])} chars in embed, {len(payload["content"])} in content]')
    for item in dropped:
        print(f'[dropped — no price] {item.hook}')


def run(channels: List[str], dry_run: bool = True, force: bool = False,
        article_id: Optional[int] = None) -> int:
    """Returns a process exit code: 0 = all good / nothing to do, 1 = gate blocked something."""
    article = fetch_article(article_id)
    if not article:
        print('No published digest on the blog — nothing to post.')
        return 0

    published_at = _parse_dt(article.get('published_at'))
    title = article.get('title', '?')
    print(f'Digest: {title} (id {article.get("id")}, published {article.get("published_at")})')

    if not force and (published_at is None or
                      datetime.now(timezone.utc) - published_at > timedelta(days=PUBLISHED_WINDOW_DAYS)):
        print(f'BLOCKED: latest digest is older than {PUBLISHED_WINDOW_DAYS} days (use --force to replay).')
        return 1

    sections = parse_sections(article.get('body_html') or '')
    posted = load_posted()
    exit_code = 0

    for key in channels:
        spec = CHANNELS[key]
        section = find_section(sections, spec.section_match)
        if section is None or not section.items:
            print(f'\n=== #{spec.key} === no "{spec.section_match}" section in this digest -> no post')
            continue

        items, dropped = (split_deals(section.items) if spec.require_price else (section.items, []))
        items = items[:MAX_ITEMS]
        if not items:
            print(f'\n=== #{spec.key} === every deal lacked a price -> no post')
            for item in dropped:
                print(f'[dropped — no price] {item.hook}')
            continue

        payload = build_post(spec, section, items, article, published_at)
        problems = validate_payload(payload, items)
        _print_preview(spec, payload, dropped)

        if problems:
            print('BLOCKED: ' + '; '.join(problems))
            exit_code = 1
            continue

        log_key = f'{article.get("id")}:{spec.key}'
        if log_key in posted and not force:
            print(f'SKIP: already posted on {posted[log_key]}')
            continue

        if dry_run:
            print('DRY RUN: would post (gate PASS).')
            continue

        url = webhook_url_for(spec)
        if not url:
            print(f'BLOCKED: {spec.env_key} not configured')
            exit_code = 1
            continue
        result = send_webhook(url, payload)
        record_posted(article.get('id'), spec.key)
        print(f'POSTED: message id {result.get("id", "?")}')

    return exit_code


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description='Post the weekly digest sections to Discord.')
    parser.add_argument('--send', action='store_true', help='actually post (default: dry run)')
    parser.add_argument('--channel', choices=sorted(CHANNELS), action='append',
                        help='limit to one channel (repeatable); default: all')
    parser.add_argument('--article-id', type=int, help='post a specific blog article instead of the latest')
    parser.add_argument('--force', action='store_true',
                        help='ignore the 5-day freshness gate and the already-posted log')
    parser.add_argument('--verbose', action='store_true')
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format='%(levelname)s %(name)s: %(message)s')
    channels = args.channel or list(CHANNELS)
    try:
        return run(channels, dry_run=not args.send, force=args.force, article_id=args.article_id)
    except DiscordPostError as e:
        print(f'ERROR: {e}')
        return 2


if __name__ == '__main__':
    sys.exit(main())
