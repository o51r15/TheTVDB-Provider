"""TMDB's data through metamirror, for installs without their own TMDB key.

With TVDB_METAMIRROR on and no TMDB_API_KEY, everything this provider
would ask TMDB (the Fix Match fallback, items matched to TMDB, and the
rating and tagline enrichment) is asked of a metamirror server instead.
metamirror answers from its cached copy of TMDB's record, or fetches it
from TMDB with its own key. Setting TMDB_API_KEY sends the calls straight
to TMDB and this module is not used.

The key (METAMIRROR_KEY) is one shared key for every install. It only
gives TMDB's data, cached or passed through: metamirror decides that. It
is not a secret: anyone can read it here. METAMIRROR_URL is the server
(https://mmapi.sickbot.org unless set).

Items keep the keys they have with a TMDB key of their own (tmdbm-<id>,
tmdbs-<id>[-s<n>[-e<n>]]), so an item matched one way still works the
other way. metamirror's own keys never leave this module: each item is
found again by its TMDB id (`guid: tmdb://<id>` in a match request) and
its seasons and episodes by their numbers.

metamirror answers in Plex's provider format: the movie and TV addresses
under /p/<key>/provider/. The rating and tagline come from its JSON API
(/api/v1/lookup), which has them and the Plex format doesn't. TMDB's
reviews and per-episode ratings aren't offered there, so those need a
TMDB key of your own.

A refusal or an outage pauses the calls: a 429 for its Retry-After (30
seconds when it gives none, five minutes at most), anything else for 30
seconds. Meanwhile Fix Match lists no TMDB results and items matched to
TMDB answer 503, so Plex keeps what it has and asks again later.
"""
import logging
import re
import time

import requests

from .cache_core import Cache, MISSING, NEGATIVE
from .config import config
from . import cache_store, locale, mapping

log = logging.getLogger(__name__)

TTL = 6 * 3600
PAUSE = 30
PAUSE_MAX = 300
PATHS = {'movie': '/provider/movie', 'show': '/provider/tv'}
_GUID_TMDB_RE = re.compile(r'^tmdb://(\d+)$')
# What a match request may pass on. Our own guids never go: metamirror
# finds an item by its TMDB id instead.
MATCH_FIELDS = ('type', 'title', 'year', 'manual', 'language')

_session = requests.Session()
_cache = Cache(max_entries=config.cache_max_entries,
               store=cache_store.shared(config), namespace='mmtmdb')
_pause = {'until': 0.0}
_warned = set()


class Unavailable(Exception):
    """metamirror didn't answer, refused, or is paused."""


def enabled():
    return bool(config.metamirror and config.metamirror_url and
                config.metamirror_key)


def enrich_enabled():
    return enabled() and config.metamirror_enrich


def paused():
    return time.time() < _pause['until']


def _stop(seconds, why):
    _pause['until'] = time.time() + seconds
    if why not in _warned:
        _warned.add(why)
        log.warning('metamirror %s: TMDB calls paused for %ds', why,
                    seconds)


def _headers():
    headers = {'Accept': 'application/json',
               'X-Api-Key': config.metamirror_key}
    for name in ('X-Plex-Language', 'X-Plex-Country'):
        value = locale.plex_value(name)
        if value:
            headers[name] = value
    return headers


def _label(path):
    """A path for the log, with the key taken out (a key of your own may
    be private)."""
    path = path.split('?')[0]
    return path.replace(config.metamirror_key, '<key>') \
        if config.metamirror_key else path


def _call(method, path, body=None, params=None):
    """One request -> JSON (dict), None for a 404. Raises Unavailable.

    The key goes in a header; paths never carry it, and an error's own
    text (which holds the URL) is never logged."""
    if paused():
        raise Unavailable()
    url = config.metamirror_url.rstrip('/') + path
    try:
        if method == 'POST':
            resp = _session.post(url, json=body, params=params,
                                 headers=_headers(), timeout=config.timeout)
        else:
            resp = _session.get(url, params=params, headers=_headers(),
                                timeout=config.timeout)
    except requests.RequestException as err:
        log.info('metamirror %s failed: %s', _label(path),
                 type(err).__name__)
        _stop(PAUSE, 'unreachable')
        raise Unavailable()
    if resp.status_code == 404:
        return None
    if resp.status_code == 429:
        try:
            wait = int(resp.headers.get('Retry-After') or PAUSE)
        except (TypeError, ValueError, AttributeError):
            wait = PAUSE
        _stop(max(1, min(wait, PAUSE_MAX)), 'is rate limiting this key')
        raise Unavailable()
    if resp.status_code in (401, 403):
        _stop(PAUSE_MAX, 'refused METAMIRROR_KEY (%s)' % resp.status_code)
        raise Unavailable()
    if resp.status_code != 200:
        log.info('metamirror %s answered %s', _label(path),
                 resp.status_code)
        _stop(PAUSE, 'answered %s' % resp.status_code)
        raise Unavailable()
    try:
        data = resp.json()
    except ValueError:
        raise Unavailable()
    if not isinstance(data, dict):
        raise Unavailable()
    return data


def _language():
    return locale.plex_value('X-Plex-Language') or ''


def _cached(key, fetch):
    """fetch() once per TTL; a 404 (None) is cached too."""
    key = key + (_language(),)
    found = _cache.get(key, TTL)
    if found is NEGATIVE:
        return None
    if found is not MISSING:
        return found
    data = fetch()
    _cache.put(key, NEGATIVE if data is None else data)
    return data


def _rows(data, field='Metadata'):
    rows = ((data or {}).get('MediaContainer') or {}).get(field) or []
    return [r for r in rows if isinstance(r, dict)]


def _get(kind, path):
    """GET under the key's movie or TV provider -> JSON or None."""
    full = '/p/%s%s%s' % (config.metamirror_key, PATHS[kind], path)
    return _cached(('get', kind, path),
                   lambda: _call('GET', full,
                                 params={'X-Plex-Container-Size': 1000}))


def _match(kind, body):
    full = '/p/%s%s/library/metadata/matches' % (config.metamirror_key,
                                                 PATHS[kind])
    data = _call('POST', full, body=body)
    return _rows(data)


def tmdb_id_of(item):
    for guid in item.get('Guid') or []:
        found = _GUID_TMDB_RE.match(mapping.text_of(
            guid.get('id') if isinstance(guid, dict) else guid))
        if found:
            return found.group(1)
    return None


def _find(kind, tmdb_id):
    """metamirror's key for a TMDB id, or None. Cached."""
    def fetch():
        body = {'type': 1 if kind == 'movie' else 2,
                'guid': 'tmdb://%s' % tmdb_id}
        for row in _match(kind, body)[:1]:
            key = mapping.text_of(row.get('ratingKey'))
            if key:
                return {'key': key}
        return None
    found = _cached(('find', kind, str(tmdb_id)), fetch)
    return found['key'] if found else None


# ----------------------------------------------------------- our keys

def _movie_key(tmdb_id):
    return 'tmdbm-%s' % tmdb_id


def _show_key(tmdb_id, season=None, episode=None):
    key = 'tmdbs-%s' % tmdb_id
    if season is not None:
        key += '-s%s' % season
        if episode is not None:
            key += '-e%s' % episode
    return key


def _set(item, prefix, key, kind, identifier):
    item[prefix + ('RatingKey' if prefix else 'ratingKey')] = key
    item[prefix + ('Key' if prefix else 'key')] = '/library/metadata/%s' % key
    item[prefix + ('Guid' if prefix else 'guid')] = '%s://%s/%s' % (
        identifier, kind, key)


def own(item, tmdb_id, identifier):
    """metamirror's item with our keys and guids, by its type and
    numbers. Nested Children are done too. Returns the item."""
    kind = mapping.text_of(item.get('type'))
    for field in ('parentRatingKey', 'parentKey', 'parentGuid',
                  'grandparentRatingKey', 'grandparentKey',
                  'grandparentGuid'):
        item.pop(field, None)
    if kind == 'movie':
        _set(item, '', _movie_key(tmdb_id), 'movie', identifier)
    elif kind == 'show':
        _set(item, '', _show_key(tmdb_id), 'show', identifier)
    elif kind == 'season':
        _set(item, '', _show_key(tmdb_id, item.get('index')), 'season',
             identifier)
        _set(item, 'parent', _show_key(tmdb_id), 'show', identifier)
    elif kind == 'episode':
        season = item.get('parentIndex')
        _set(item, '', _show_key(tmdb_id, season, item.get('index')),
             'episode', identifier)
        _set(item, 'parent', _show_key(tmdb_id, season), 'season',
             identifier)
        _set(item, 'grandparent', _show_key(tmdb_id), 'show', identifier)
    children = item.get('Children')
    if isinstance(children, dict):
        for child in children.get('Metadata') or []:
            if isinstance(child, dict):
                own(child, tmdb_id, identifier)
    return item


# ------------------------------------------------------------- serving

def _seasons(mm_key):
    return _rows(_get('show', '/library/metadata/%s/children' % mm_key))


def _season_key(mm_key, number):
    for row in _seasons(mm_key):
        if row.get('index') == number:
            return mapping.text_of(row.get('ratingKey'))
    return None


def _episodes(season_key):
    return _rows(_get('show', '/library/metadata/%s/children' % season_key))


def answer(found, tail, identifier, start=0, size=50):
    """(status, items, total) for a parsed TMDB key (tmdbmeta.parse_key)
    and a route tail, through metamirror."""
    kind, tmdb_id, season, episode = found
    try:
        return _answer(kind, tmdb_id, season, episode, tail, identifier,
                       start, size)
    except Unavailable:
        return 503, None, 0


def _one(data, tmdb_id, identifier):
    rows = _rows(data)
    if not rows:
        return 404, None, 0
    item = own(dict(rows[0]), tmdb_id, identifier)
    return 200, [item], 1


def _list(rows, tmdb_id, identifier, start, size):
    items = [own(dict(r), tmdb_id, identifier) for r in rows]
    return 200, items[start:start + size], len(items)


def _images(kind, mm_key):
    data = _get(kind, '/library/metadata/%s/images' % mm_key)
    if data is None:
        return 404, None, 0
    art = _rows(data, 'Image')
    return 200, art, len(art)


def _answer(kind, tmdb_id, season, episode, tail, identifier, start, size):
    if tail == '/extras':
        return 200, [], 0
    if kind == 'movie':
        mm_key = _find('movie', tmdb_id)
        if not mm_key:
            return 404, None, 0
        if tail == '/images':
            return _images('movie', mm_key)
        if tail:
            return 200, [], 0
        return _one(_get('movie', '/library/metadata/%s' % mm_key),
                    tmdb_id, identifier)
    mm_key = _find('show', tmdb_id)
    if not mm_key:
        return 404, None, 0
    if kind == 'show':
        if tail == '/images':
            return _images('show', mm_key)
        if tail == '/children':
            return _list(_seasons(mm_key), tmdb_id, identifier, start, size)
        if tail == '/grandchildren':
            rows = _rows(_get('show', '/library/metadata/%s/grandchildren'
                              % mm_key))
            return _list(rows, tmdb_id, identifier, start, size)
        if tail:
            return 200, [], 0
        return _one(_get('show', '/library/metadata/%s' % mm_key),
                    tmdb_id, identifier)
    season_key = _season_key(mm_key, season)
    if not season_key:
        return 404, None, 0
    if kind == 'season':
        if tail == '/images':
            return _images('show', season_key)
        if tail == '/children':
            return _list(_episodes(season_key), tmdb_id, identifier, start,
                         size)
        if tail:
            return 200, [], 0
        return _one(_get('show', '/library/metadata/%s' % season_key),
                    tmdb_id, identifier)
    ep_key = next((mapping.text_of(r.get('ratingKey'))
                   for r in _episodes(season_key)
                   if r.get('index') == episode), None)
    if not ep_key:
        return 404, None, 0
    if tail == '/images':
        return _images('show', ep_key)
    if tail:
        return 200, [], 0
    return _one(_get('show', '/library/metadata/%s' % ep_key), tmdb_id,
                identifier)


# ------------------------------------------------------------- matching

def match(hints, identifier):
    """metamirror's TMDB results for the hints' title as our items, its
    order kept; rows without a TMDB id are left out. [] when it can't
    answer."""
    movie = mapping.text_of(hints.get('type')) == '1'
    body = {k: hints[k] for k in MATCH_FIELDS
            if hints.get(k) not in (None, '')}
    if not body.get('title'):
        return []
    try:
        rows = _match('movie' if movie else 'show', body)
    except Unavailable:
        return []
    out = []
    for row in rows:
        tmdb_id = tmdb_id_of(row)
        if not tmdb_id:
            continue
        item = {k: row[k] for k in ('type', 'title', 'originalTitle', 'year',
                                    'summary', 'thumb', 'art', 'Guid')
                if row.get(k) not in (None, '', [])}
        item['type'] = 'movie' if movie else 'show'
        out.append(own(item, tmdb_id, identifier))
    return out


def item(found, identifier):
    """The movie or show for a parsed key -> item, None when gone.
    Raises Unavailable."""
    status, items, _ = _answer(found[0], found[1], None, None, '',
                               identifier, 0, 1)
    if status == 503:
        raise Unavailable()
    return items[0] if status == 200 and items else None


def season_or_episode(tmdb_id, hints, identifier):
    """A season or episode match under a show matched through TMDB."""
    mtype = mapping.text_of(hints.get('type'))
    try:
        index = int(hints.get('index'))
        season = index if mtype == '3' else int(hints.get('parentIndex'))
    except (TypeError, ValueError):
        return []
    kind = 'season' if mtype == '3' else 'episode'
    status, items, _ = answer((kind, tmdb_id, season,
                               index if kind == 'episode' else None),
                              '', identifier)
    if status != 200 or not items:
        return []
    return [dict(items[0], score=100)]


# ----------------------------------------------------------- enrichment

def details(kind, tmdb_id):
    """TMDB's rating and tagline for a show ('tv') or movie, shaped like
    the fields of TMDB's own details that enrichment reads, or None."""
    if not enrich_enabled() or not tmdb_id:
        return None
    kind = 'movie' if kind == 'movie' else 'show'

    def fetch():
        try:
            data = _call('GET', '/api/v1/lookup',
                         params={'type': kind, 'tmdb': tmdb_id})
        except Unavailable:
            return MISSING
        fields = (data or {}).get('fields') or {}
        out = {}
        rating = fields.get('rating') or {}
        tagline = fields.get('tagline') or {}
        if rating.get('origin') == 'tmdb' and rating.get('value'):
            out['vote_average'] = rating['value']
            out['vote_count'] = 1
        if tagline.get('origin') == 'tmdb' and tagline.get('value'):
            out['tagline'] = tagline['value']
        return out or None
    key = ('details', kind, str(tmdb_id), _language())
    found = _cache.get(key, TTL)
    if found is NEGATIVE:
        return None
    if found is not MISSING:
        return found
    data = fetch()
    if data is MISSING:          # not answered: ask again next time
        return None
    _cache.put(key, NEGATIVE if data is None else data)
    return data


def stats():
    return {'url': config.metamirror_url or None,
            'paused': paused(),
            'enrich': config.metamirror_enrich}
