"""fanart.tv artwork added to TheTVDB's own, when FANART_API_KEY is set.

Plex builds its Edit -> Poster / Background / Logo / Square Art lists from
the primary provider's /images alone; an additional provider is never asked
and only fills an empty slot with its first image. That's why the separate
Fanart.tv-Provider was retired: for fanart.tv's art to be choosable in Plex,
it has to come from this provider.

fanart.tv knows shows by their TheTVDB id, so no lookup is needed, and
movies by their TMDB or IMDb id, which the movie's own record carries.
Without a key nothing is added and nothing is fetched.

  shows   tvposter -> coverPoster, showbackground -> background,
          hdtvlogo / clearlogo -> clearLogo, tvsquare -> backgroundSquare
  seasons seasonposter -> coverPoster, seasonthumb -> background
  movies  movieposter -> coverPoster, moviebackground -> background,
          hdmovielogo / movielogo -> clearLogo

fanart.tv's art goes after TheTVDB's, so TheTVDB's best poster and
background stay the defaults.

Art is optional, so fanart.tv being slow or down never fails a request: one
retry at most, and a failure is remembered briefly so Plex's next requests
don't wait on it again.
"""
import logging
import threading
import time

import requests

from . import cache_store
from .cache_core import Cache, MISSING, NEGATIVE
from .config import config
from . import locale

log = logging.getLogger(__name__)

SHOW = (
    ('coverPoster', ('tvposter',)),
    ('background', ('showbackground',)),
    ('clearLogo', ('hdtvlogo', 'clearlogo')),
    ('backgroundSquare', ('tvsquare',)),
)
MOVIE = (
    ('coverPoster', ('movieposter',)),
    ('background', ('moviebackground',)),
    ('clearLogo', ('hdmovielogo', 'movielogo')),
)
SEASON = (
    ('coverPoster', ('seasonposter',)),
    ('background', ('seasonthumb',)),
)

USER_AGENT = 'tvdb-provider/%s (+https://github.com/o51r15/TheTVDB-Provider)'

_session = requests.Session()
_cache = Cache(max_entries=config.cache_max_entries,
               store=cache_store.shared(config), namespace='fanart')
_down_until = [0.0]
_down_lock = threading.Lock()
# TheTVDB three-letter codes back to the two-letter ones fanart.tv uses.
_TWO_LETTER = {three: two for two, three in locale.LANGUAGES.items()}


def enabled():
    return bool(config.fanart_api_key)


def stats():
    out = _cache.stats()
    out['enabled'] = enabled()
    return out


def _fetch(path):
    """GET one fanart.tv path -> dict, {} for nothing there, None on error."""
    headers = {'api-key': config.fanart_api_key,
               'Accept': 'application/json',
               'User-Agent': USER_AGENT % config.version}
    if config.fanart_client_key:
        headers['client-key'] = config.fanart_client_key
    url = '%s/%s' % (config.fanart_api_base.rstrip('/'), path)
    for attempt in range(2):
        _cache.upstream_calls += 1
        try:
            resp = _session.get(url, headers=headers,
                                timeout=config.fanart_timeout)
        except requests.RequestException as err:
            # The exception text can carry the URL, never the key: the key
            # travels in a header.
            log.warning('fanart.tv %s failed: %s', path, err)
            continue
        if resp.status_code == 404:
            return {}
        if resp.status_code == 200:
            try:
                value = resp.json()
            except ValueError:
                value = None
            if not isinstance(value, dict) or value.get('status') == 'error':
                # Not "no artwork", which fanart.tv answers as a 200 with
                # an empty object (checked 2026-12-30). This is a page
                # that isn't its JSON, or an error of its own: a failure,
                # where it used to be remembered for a day as no artwork.
                log.warning('fanart.tv %s answered something that is not '
                            'its artwork list', path)
                break
            return value
        if resp.status_code in (429, 500, 502, 503, 504) and attempt == 0:
            time.sleep(1)
            continue
        log.warning('fanart.tv %s answered %s', path, resp.status_code)
        break
    return None


def _get_tv(tvdb_id):
    """fanart.tv's record for a show, or {} when there's none or it fails."""
    return _get('tv/%s' % tvdb_id)


def _get(key):
    """fanart.tv's record at a path (tv/<id>, movies/<id>), or {} when
    there's none or it fails."""
    hit = _cache.get(key, config.fanart_cache_ttl)
    if hit is NEGATIVE:
        return {}
    if hit is not MISSING:
        return hit
    if time.time() < _down_until[0]:
        return {}
    with _cache.key_lock(key):
        hit = _cache.get(key, config.fanart_cache_ttl)
        if hit is NEGATIVE:
            return {}
        if hit is not MISSING:
            _cache.coalesced += 1
            return hit
        value = _fetch(key)
        if value is None:
            # fanart.tv is having trouble. Don't make the next requests wait
            # on it too; try again after a short pause.
            _cache.upstream_errors += 1
            with _down_lock:
                _down_until[0] = time.time() + config.negative_cache_ttl
            return {}
        _cache.put(key, value if value else NEGATIVE)
        return value


def _prefs():
    """fanart.tv languages to prefer: TVDB_LANGUAGE when it's set, else the
    library's language, then FANART_LANGUAGES."""
    if config.language:
        lang = _TWO_LETTER.get(locale.request_language(), '')
    else:
        lang = locale.plex_value('X-Plex-Language').split('-')[0].lower()
    out = [lang] if lang else []
    for lang in config.fanart_languages:
        if lang not in out:
            out.append(lang)
    return out


def _likes(row):
    try:
        return int(row.get('likes') or 0)
    except (TypeError, ValueError):
        return 0


def _pick(rows, prefs, textless_first):
    """Wanted languages first (textless first for backgrounds), most liked
    first within each. Other languages only when nothing wanted exists."""
    order = list(prefs)
    if textless_first and '00' in order:
        order.remove('00')
        order.insert(0, '00')
    rank_of = {lang: i for i, lang in enumerate(order)}
    worst = len(order)

    def rank(row):
        lang = (row.get('lang') or '').strip().lower()
        return rank_of.get(lang if lang not in ('', 'none') else '00', worst)

    ranked = sorted(rows, key=lambda r: (rank(r), -_likes(r)))
    kept = [r for r in ranked if rank(r) < worst]
    return kept or ranked


def _build(data, table, alt, season=None):
    out, prefs = [], _prefs()
    for plex_type, sources in table:
        chosen = []
        for source in sources:
            rows = [r for r in (data or {}).get(source) or []
                    if isinstance(r, dict) and r.get('url')]
            if season is not None:
                rows = [r for r in rows
                        if str(r.get('season', '')).strip() == str(season)]
            chosen.extend(_pick(rows, prefs, plex_type == 'background'))
        seen, count = set(), 0
        for row in chosen:
            if row['url'] in seen:
                continue
            seen.add(row['url'])
            out.append({'type': plex_type, 'url': row['url'], 'alt': alt})
            count += 1
            if config.fanart_max_per_type and \
                    count >= config.fanart_max_per_type:
                break
    return out


def _tvdb_id(series_id):
    text = str(series_id or '').strip()
    return text if text.isdigit() else ''


def show_images(series_id, title=''):
    """fanart.tv's art for a show, as Plex Image entries."""
    tvdb = _tvdb_id(series_id) if enabled() else ''
    if not tvdb:
        return []
    data = _get_tv(tvdb)
    return _build(data, SHOW, title) if data else []


def season_images(series_id, season_no, title=''):
    """fanart.tv's art for one season. fanart.tv numbers seasons the way
    aired order does, so only call this for aired order."""
    tvdb = _tvdb_id(series_id) if enabled() else ''
    if not tvdb or season_no is None:
        return []
    data = _get_tv(tvdb)
    return _build(data, SEASON, title, season=season_no) if data else []


def movie_images(ids, title=''):
    """fanart.tv's art for a movie, as Plex Image entries.

    fanart.tv knows movies by their TMDB or IMDb id; `ids` is those, best
    first, and the first one fanart.tv has a record for is used."""
    if not enabled():
        return []
    for ident in ids or []:
        ident = str(ident or '').strip()
        if not (ident.isdigit() or (ident.startswith('tt') and
                                    ident[2:].isdigit())):
            continue
        data = _get('movies/%s' % ident)
        if data:
            return _build(data, MOVIE, title)
    return []
