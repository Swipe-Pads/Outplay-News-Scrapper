"""
"Guide of the week" for the digest (decision 2026-12-21).

Hand-written guides are published on the same blog as the digest, tagged
`guide` (metafield content.source=manual). When one went live in the digest
window, the digest gets a short section linking to it. Never blocks the digest:
any failure (no Shopify credentials, API error, no guide) means no section.
"""

import html as html_lib
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

import requests

logger = logging.getLogger(__name__)

GUIDE_TAG = 'guide'
BLOG_URL = os.getenv('BLOG_PUBLIC_URL', 'https://swipepads.com/blogs/mobile-gaming-news')
GUIDE_HEADING = '📖 Guide of the week'


def fetch_latest_guide(since_days: int = 7, session=None) -> Optional[dict]:
    """Newest published article tagged `guide` from the last `since_days` days, or None."""
    from src.shopify_publisher import _get_domain, get_access_token, get_blog_id, _api_url, _headers

    domain = _get_domain()
    token = get_access_token(domain)
    blog_id = get_blog_id(domain, token)
    s = session or requests
    r = s.get(
        _api_url(domain, f'blogs/{blog_id}/articles.json'),
        headers=_headers(token),
        params={'tag': GUIDE_TAG, 'published_status': 'published', 'limit': 10,
                'fields': 'title,handle,published_at,summary_html,tags'},
        timeout=30,
    )
    r.raise_for_status()
    since = datetime.now(timezone.utc) - timedelta(days=since_days)
    guides = []
    for a in r.json().get('articles', []):
        tags = [t.strip().lower() for t in (a.get('tags') or '').split(',')]
        if GUIDE_TAG not in tags or not a.get('published_at'):
            continue
        published = datetime.fromisoformat(a['published_at'].replace('Z', '+00:00'))
        if published >= since:
            guides.append((published, a))
    if not guides:
        return None
    return max(guides, key=lambda g: g[0])[1]


def guide_section_html(article: dict) -> str:
    title = html_lib.escape(article['title'])
    url = f"{BLOG_URL}/{article['handle']}"
    summary = re.sub(r'<[^>]+>', '', article.get('summary_html') or '').strip()
    summary_html = f' {html_lib.escape(html_lib.unescape(summary))}' if summary else ''
    return (f'<h2>{GUIDE_HEADING}</h2>\n'
            f'<p><a href="{url}"><strong>{title}</strong></a>.{summary_html}</p>\n')


def add_guide_section(html: str, closing_line: str, since_days: int = 7, fetch=None) -> str:
    """Insert the guide section right before the closing line (or at the end)."""
    try:
        guide = (fetch or fetch_latest_guide)(since_days)
    except Exception as e:  # noqa: BLE001 — optional section
        logger.warning(f"Guide of the week skipped: {e}")
        return html
    if not guide:
        logger.info("No guide published in the digest window — no guide section")
        return html
    section = guide_section_html(guide)
    logger.info(f"Guide of the week: {guide['title']!r}")
    if closing_line in html:
        return html.replace(closing_line, section + closing_line, 1)
    return html.rstrip() + '\n' + section
