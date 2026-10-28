"""
Game artwork for the featured deal.

Editorial rule (2026-10-09): the strongest deal of the week is pulled to the top
of the "💸 Deals worth grabbing" section as a highlighted item with the game's
artwork. The digest prompt tags every deal <li> with data-game="Exact Name";
this module looks the first one up in the iTunes Search API (no key needed) and
inserts the artwork right under the section heading. Any failure is logged and
the digest is left untouched — artwork is a nice-to-have, never a blocker.

iTunes Search API (docs read 2026-10-28):
  GET https://itunes.apple.com/search?term=<name>&entity=software&limit=5&country=us
  result fields used: trackName, trackViewUrl, artworkUrl100 / artworkUrl512
"""

import logging
import re
from typing import Optional

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

ITUNES_SEARCH_URL = 'https://itunes.apple.com/search'
REQUEST_TIMEOUT = 10
ARTWORK_SIZE = 512
DEALS_HEADING_MATCH = 'deals worth grabbing'


def _normalize(name: str) -> str:
    return re.sub(r'[^a-z0-9]+', ' ', (name or '').lower()).strip()


def lookup_app_artwork(game_name: str, session: requests.Session = None) -> Optional[dict]:
    """Return {'artwork_url', 'track_url', 'track_name'} for the best iTunes match, or None."""
    if not game_name or not game_name.strip():
        return None
    http = session or requests
    try:
        response = http.get(
            ITUNES_SEARCH_URL,
            params={'term': game_name, 'entity': 'software', 'limit': 5, 'country': 'us'},
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        results = response.json().get('results', [])
    except (requests.RequestException, ValueError) as e:
        logger.warning(f'iTunes lookup failed for {game_name!r}: {e}')
        return None

    if not results:
        return None

    wanted = _normalize(game_name)
    best = next(
        (r for r in results if wanted and wanted in _normalize(r.get('trackName', ''))),
        results[0],
    )
    artwork = best.get('artworkUrl512') or best.get('artworkUrl100') or ''
    artwork = re.sub(r'/\d+x\d+bb', f'/{ARTWORK_SIZE}x{ARTWORK_SIZE}bb', artwork)
    if not artwork:
        return None
    return {
        'artwork_url': artwork,
        'track_url': best.get('trackViewUrl') or '',
        'track_name': best.get('trackName') or game_name,
    }


def add_deal_artwork(html: str, lookup=lookup_app_artwork) -> str:
    """Insert the featured deal's artwork under the deals <h2>. Returns html unchanged on any miss."""
    if not html or DEALS_HEADING_MATCH not in html.lower():
        return html
    soup = BeautifulSoup(html, 'html.parser')
    heading = next(
        (h for h in soup.find_all('h2') if DEALS_HEADING_MATCH in h.get_text(' ', strip=True).lower()),
        None,
    )
    if heading is None:
        return html
    ul = heading.find_next_sibling('ul')
    if ul is None:
        return html
    first = ul.find('li', recursive=False)
    game = (first.get('data-game') or '').strip() if first else ''
    if not game:
        logger.info('Deals section has no data-game on the first item — no artwork')
        return html

    art = lookup(game)
    if not art:
        logger.info(f'No artwork found for featured deal {game!r}')
        return html

    figure = soup.new_tag('p', attrs={'class': 'deal-artwork'})
    img = soup.new_tag('img', src=art['artwork_url'], alt=art['track_name'],
                       width=str(ARTWORK_SIZE // 2), loading='lazy')
    if art.get('track_url'):
        link = soup.new_tag('a', href=art['track_url'])
        link.append(img)
        figure.append(link)
    else:
        figure.append(img)
    heading.insert_after(figure)
    logger.info(f'Featured deal artwork added for {game!r}')
    return str(soup)
