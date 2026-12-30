"""TMDB's metadata, for the titles TheTVDB doesn't have.

The second "break glass" source next to Plex's own (plexmeta). With
TMDB_API_KEY set and tmdb in TVDB_FALLBACK, Fix Match lists TMDB's results
when TheTVDB has no sure match for the title (nothing scoring 82 or more),
and an item matched to one is served TMDB's metadata through this provider
from then on: a show's seasons and episodes too. Automatic matches never
use it.

TMDB doesn't speak Plex's provider format, so everything here is mapped
by hand from TMDB's API (v3). Keys of our own keep TMDB's items apart from
TheTVDB's and Plex's:
    tmdbm-603            a movie (TMDB movie 603)
    tmdbs-1396           a show (TMDB TV 1396)
    tmdbs-1396-s1        its season 1
    tmdbs-1396-s1-e2     its season 1 episode 2
Shows come in TMDB's aired order only; TheTVDB's DVD and absolute orders
don't exist there.

The key is TMDB's v3 "API Key" (sent as api_key) or its v4 "API Read
Access Token" (sent as a Bearer header). A v3 key has to go in the URL, so
no error text that could hold a URL is ever logged.

Without a TMDB key, and with TVDB_METAMIRROR on, the same calls go to
metamirror's copy of TMDB's API instead (mmtmdb.py): same paths, same
JSON, so nothing below changes but the address and the key.
"""
import logging
import re
import threading
import time

import requests

from .cache_core import Cache, MISSING, NEGATIVE
from .config import config
from . import cache_store, fanart, locale, mapping, mmtmdb

log = logging.getLogger(__name__)

MOVIE_PREFIX, SHOW_PREFIX = 'tmdbm-', 'tmdbs-'
_MOVIE_KEY_RE = re.compile(r'^tmdbm-(\d+)$')
_SHOW_KEY_RE = re.compile(r'^tmdbs-(\d+)(?:-s(\d+)(?:-e(\d+))?)?$')
IMAGE_BASE = 'https://image.tmdb.org/t/p/'
TTL = 6 * 3600

_session = requests.Session()
_cache = Cache(max_entries=config.cache_max_entries,
               store=cache_store.shared(config), namespace='tmdb')
_warned = set()
_local = threading.local()     # did this request's TMDB call fail?


# ---------------------------------------------------------------- keys

def parse_key(rating_key):
    """('movie', id, None, None), ('show'|'season'|'episode', id, season,
    episode), or None when the key isn't one of ours from TMDB."""
    text = mapping.text_of(rating_key)
    found = _MOVIE_KEY_RE.match(text)
    if found:
        return 'movie', found.group(1), None, None
    found = _SHOW_KEY_RE.match(text)
    if not found:
        return None
    show, season, episode = found.groups()
    if episode is not None:
        return 'episode', show, int(season), int(episode)
    if season is not None:
        return 'season', show, int(season), None
    return 'show', show, None, None


def is_movie_key(rating_key):
    found = parse_key(rating_key)
    return bool(found) and found[0] == 'movie'


def movie_key(tmdb_id):
    return '%s%s' % (MOVIE_PREFIX, tmdb_id)


def show_key(tmdb_id, season=None, episode=None):
    key = '%s%s' % (SHOW_PREFIX, tmdb_id)
    if season is not None:
        key += '-s%d' % int(season)
        if episode is not None:
            key += '-e%d' % int(episode)
    return key


def own_guid_key(value, identifier):
    """The rating key in one of our guids for a TMDB item, else None."""
    value = mapping.text_of(value).split('?', 1)[0]
    if not identifier or not value.startswith(identifier + '://'):
        return None
    key = value.rstrip('/').rsplit('/', 1)[-1]
    return key if parse_key(key) else None


# -------------------------------------------------------------- client

# TMDB asked directly, while it isn't answering: the same rules metamirror
# gets (mmtmdb.py). Every item makes several TMDB calls for its extras
# (rating, tagline, cast, reviews); without a pause each of them waited
# out the timeout again, on every item, for as long as TMDB was down.
PAUSE, PAUSE_MAX = 30, 300
_pause = {'until': 0.0}


def _stop(seconds, why):
    _pause['until'] = time.time() + seconds
    if why not in _warned:
        _warned.add(why)
        log.warning('TMDB %s: TMDB calls paused for %ds', why, seconds)


def _paused_for():
    left = _pause['until'] - time.time()
    return int(left) + 1 if left > 0 else 0


def busy_for():
    """Seconds until TMDB (or metamirror) is asked again, or 0."""
    return _paused_for() if direct() else mmtmdb.paused_for()


def direct():
    """TMDB_API_KEY set: TMDB is asked directly."""
    return bool(config.tmdb_key)


def via_metamirror():
    """No TMDB key, TVDB_METAMIRROR on: TMDB's data through metamirror
    (mmtmdb.py)."""
    return not config.tmdb_key and mmtmdb.enabled()


def route():
    return 'direct' if direct() else \
        ('metamirror' if via_metamirror() else None)


def searchable():
    return route() is not None and 'tmdb' in config.fallback_order


def _auth():
    """(base, params, headers) for the route."""
    if not config.tmdb_key:
        return mmtmdb.base(), {}, mmtmdb.headers()
    base, key = config.tmdb_base, config.tmdb_key
    if key.startswith('eyJ'):           # v4 read access token (a JWT)
        return base, {}, {'Authorization': 'Bearer %s' % key}
    return base, {'api_key': key}, {}


def _note_status(status):
    if status in (401, 403) and status not in _warned:
        _warned.add(status)
        log.warning('TMDB refused TMDB_API_KEY (%s): Fix Match will list no '
                    'TMDB results until it is replaced', status)


def get(path, params=None, timeout=None):
    """GET a TMDB path -> JSON dict, or None. Cached, misses too.

    Straight from TMDB with a TMDB key, else through metamirror.
    `timeout` (seconds) for a call that shouldn't wait TVDB_TIMEOUT out:
    the extras in enrich.py."""
    _local.failed = False
    if route() is None:
        return None
    params = {k: v for k, v in (params or {}).items() if v not in (None, '')}
    key = (path, tuple(sorted(params.items())))
    cached = _cache.get(key, TTL)
    if cached is NEGATIVE:
        return None
    if cached is not MISSING:
        return cached
    mirror = not direct()
    if mmtmdb.paused() if mirror else _paused_for():
        _local.failed = True
        return None
    base, auth, headers = _auth()
    headers['Accept'] = 'application/json'
    if mirror:
        for name in ('X-Plex-Language', 'X-Plex-Country'):
            value = locale.plex_value(name)
            if value:
                headers[name] = value
    url = '%s/%s' % (base.rstrip('/'), path.lstrip('/'))
    try:
        resp = _session.get(url, params=dict(params, **auth),
                            headers=headers,
                            timeout=timeout or config.timeout)
    except requests.RequestException as err:
        # Not the error's text: with a v3 key it holds the URL, key and all.
        log.warning('TMDB %s failed: %s', path, type(err).__name__)
        if mirror:
            mmtmdb.unreachable(err)
        else:
            _stop(PAUSE, 'unreachable (%s)' % type(err).__name__)
        _local.failed = True
        return None
    if mirror:
        state = mmtmdb.answered(resp)
        if state == 'missing':
            _cache.put(key, NEGATIVE)
            return None
        if state == 'failed':
            log.info('metamirror %s answered %s', mmtmdb.label(path),
                     resp.status_code)
            _local.failed = True
            return None
    elif resp.status_code == 404:
        _cache.put(key, NEGATIVE)
        return None
    elif resp.status_code != 200:
        status = resp.status_code
        _note_status(status)
        log.info('TMDB %s answered %s', path, status)
        if status in (429, 503):
            _stop(mmtmdb._retry_after(resp), 'answered %s' % status)
        elif status in (401, 403):
            _stop(PAUSE_MAX, 'refused TMDB_API_KEY (%s)' % status)
        elif status >= 500:
            _stop(PAUSE, 'answered %s' % status)
        # Any other status is about this one request, not about TMDB.
        _local.failed = True
        return None
    try:
        data = resp.json()
    except ValueError:
        data = None
    if isinstance(data, dict):
        _cache.put(key, data)
        return data
    _local.failed = True        # a 200 that isn't TMDB's JSON
    return None


def failed():
    """The last TMDB call on this thread failed (not "not found")."""
    return getattr(_local, 'failed', False)


def _language():
    """The library's language as TMDB wants it: "en-US", "de", "pt-BR"."""
    raw = locale.plex_value('X-Plex-Language')
    if config.language:
        two = {v: k for k, v in locale.LANGUAGES.items()}.get(
            config.language.lower(), config.language)
        return two
    return raw or 'en-US'


def _lang2():
    return _language().split('-')[0].lower() or 'en'


def _country2():
    """The library's certification country as an upper-case alpha-2."""
    tag = locale.COUNTRY_ALPHA2.get(locale.request_country()) or 'us'
    return tag.upper()


def _image(path, size='original'):
    path = mapping.text_of(path)
    return '%s%s%s' % (IMAGE_BASE, size, path) if path.startswith('/') else None


def _year(date):
    date = mapping.text_of(date)
    return int(date[:4]) if len(date) >= 4 and date[:4].isdigit() else None


def _date(date):
    date = mapping.text_of(date)
    return date[:10] if re.match(r'^\d{4}-\d{2}-\d{2}', date) else None


def _rating(code):
    """Plex writes US ratings bare and every other country's with a
    prefix: PG-13, gb/15, de/12."""
    country = _country2()
    return code if country == 'US' else '%s/%s' % (country.lower(), code)


# ------------------------------------------------------------- mapping

def _guids(tmdb_id, external):
    out = []
    external = external if isinstance(external, dict) else {}
    imdb = mapping.text_of(external.get('imdb_id'))
    if config.guid_imdb and re.match(r'^tt\d+$', imdb):
        out.append({'id': 'imdb://%s' % imdb})
    if config.guid_tmdb and tmdb_id:
        out.append({'id': 'tmdb://%s' % tmdb_id})
    tvdb = mapping.text_of(external.get('tvdb_id'))
    if config.guid_tvdb and tvdb.isdigit():
        out.append({'id': 'tvdb://%s' % tvdb})
    return out


CREW_JOBS = {'Director': 'Director', 'Screenplay': 'Writer',
             'Writer': 'Writer', 'Teleplay': 'Writer', 'Story': 'Writer',
             'Novel': 'Writer', 'Producer': 'Producer',
             'Executive Producer': 'Producer'}


def _people(cast, crew):
    """Plex Role, Director, Writer and Producer arrays."""
    out = {}
    if config.include_cast:
        roles = []
        for person in cast or []:
            if not isinstance(person, dict) or not person.get('name'):
                continue
            if len(roles) >= config.max_cast:
                break
            # aggregate_credits lists a show's roles under "roles".
            role = person.get('character') or ' / '.join(
                r.get('character') for r in person.get('roles') or []
                if isinstance(r, dict) and r.get('character'))
            entry = {'tag': person['name'], 'order': len(roles) + 1}
            if role:
                entry['role'] = role
            thumb = _image(person.get('profile_path'), 'w300')
            if thumb:
                entry['thumb'] = thumb
            roles.append(entry)
        if roles:
            out['Role'] = roles
    if config.include_crew:
        seen = set()
        for person in crew or []:
            if not isinstance(person, dict) or not person.get('name'):
                continue
            array = CREW_JOBS.get(person.get('job'))
            if not array or (array, person['name']) in seen:
                continue
            seen.add((array, person['name']))
            entry = {'tag': person['name']}
            thumb = _image(person.get('profile_path'), 'w300')
            if thumb:
                entry['thumb'] = thumb
            out.setdefault(array, []).append(entry)
    return out


def _tags(rows, field='name'):
    return [{'tag': r[field]} for r in rows or []
            if isinstance(r, dict) and r.get(field)]


def _countries(production, origin=None):
    """Plex Country tags, by name, from TMDB's production_countries.

    A show also has origin_country, as codes ("US"): those say which of
    the production countries count (Game of Thrones is made in the US and
    the UK, and is a US show), but a code is never sent as a tag. Up to
    1.4.5 it was, so a library held "US" from TMDB next to "United
    States" from TheTVDB, and "United States of America" from TMDB's
    movies: one country, three entries in the filter.
    """
    rows = [r for r in production or []
            if isinstance(r, dict) and r.get('name')]
    wanted = {c for c in origin or [] if isinstance(c, str)}
    if wanted:
        rows = [r for r in rows if r.get('iso_3166_1') in wanted] or rows
    out = []
    for row in rows:
        tag = {'tag': mapping.country_tag(row['name'])}
        if tag['tag'] and tag not in out:
            out.append(tag)
    return out


def _art(item, poster=None, backdrop=None):
    poster, backdrop = _image(poster), _image(backdrop)
    if poster:
        item['thumb'] = poster
    if backdrop:
        item['art'] = backdrop


def _detail_params(kind):
    lang = _lang2()
    extra = {'movie': 'credits,images,release_dates,external_ids',
             'tv': 'aggregate_credits,credits,images,content_ratings,'
                   'external_ids'}[kind]
    return {'language': _language(), 'append_to_response': extra,
            'include_image_language': '%s,en,null' % lang}


def load_movie(tmdb_id):
    return get('movie/%s' % tmdb_id, _detail_params('movie'))


def load_show(tmdb_id):
    return get('tv/%s' % tmdb_id, _detail_params('tv'))


def load_season(tmdb_id, season):
    return get('tv/%s/season/%d' % (tmdb_id, season),
               {'language': _language(), 'append_to_response': 'images',
                'include_image_language': '%s,en,null' % _lang2()})


def movie_rating(record):
    country = _country2()
    for row in (record.get('release_dates') or {}).get('results') or []:
        if isinstance(row, dict) and row.get('iso_3166_1') == country:
            dates = [d for d in row.get('release_dates') or []
                     if isinstance(d, dict) and d.get('certification')]
            # The theatrical release's rating first, else any.
            dates.sort(key=lambda d: 0 if d.get('type') == 3 else 1)
            if dates:
                return _rating(dates[0]['certification'])
    return None


def show_rating(record):
    country = _country2()
    for row in (record.get('content_ratings') or {}).get('results') or []:
        if isinstance(row, dict) and row.get('iso_3166_1') == country and \
                row.get('rating'):
            return _rating(row['rating'])
    return None


def _base(key, kind, identifier, title):
    return {'ratingKey': key, 'key': '/library/metadata/%s' % key,
            'guid': '%s://%s/%s' % (identifier, kind, key), 'type': kind,
            'title': title or ''}


def movie_to_item(record, identifier):
    tmdb_id = record.get('id')
    key = movie_key(tmdb_id)
    item = _base(key, 'movie', identifier, record.get('title'))
    if record.get('original_title') and \
            record['original_title'] != item['title']:
        item['originalTitle'] = record['original_title']
    for field, value in (('summary', record.get('overview')),
                         ('tagline', record.get('tagline')),
                         ('originallyAvailableAt',
                          _date(record.get('release_date'))),
                         ('year', _year(record.get('release_date'))),
                         ('contentRating', movie_rating(record))):
        if value:
            item[field] = value
    if record.get('runtime'):
        item['duration'] = int(record['runtime']) * 60000
    companies = _tags(record.get('production_companies'))
    if companies:
        item['studio'] = companies[0]['tag']
    for field, rows in (('Genre', _tags(record.get('genres'))),
                        ('Country',
                         _countries(record.get('production_countries')))):
        if rows:
            item[field] = rows
    collection = record.get('belongs_to_collection')
    if isinstance(collection, dict) and collection.get('name'):
        item['Collection'] = [{'tag': collection['name']}]
    guids = _guids(tmdb_id, record.get('external_ids') or
                   {'imdb_id': record.get('imdb_id')})
    if guids:
        item['Guid'] = guids
    credits = record.get('credits') or {}
    item.update(_people(credits.get('cast'), credits.get('crew')))
    _art(item, record.get('poster_path'), record.get('backdrop_path'))
    from . import enrich        # enrich imports this module
    ids = {'remoteIds': [{'id': str(tmdb_id), 'type': mapping.TMDB_MOVIE}]}
    found = enrich.ratings('movie', None, ids)
    if found:
        item['Rating'] = found
    found = enrich.reviews(ids)
    if found:
        item['Review'] = found
    return item


def show_to_item(record, identifier, with_seasons=False):
    tmdb_id = record.get('id')
    key = show_key(tmdb_id)
    item = _base(key, 'show', identifier, record.get('name'))
    if record.get('original_name') and \
            record['original_name'] != item['title']:
        item['originalTitle'] = record['original_name']
    for field, value in (('summary', record.get('overview')),
                         ('tagline', record.get('tagline')),
                         ('originallyAvailableAt',
                          _date(record.get('first_air_date'))),
                         ('year', _year(record.get('first_air_date'))),
                         ('contentRating', show_rating(record))):
        if value:
            item[field] = value
    runtimes = [r for r in record.get('episode_run_time') or []
                if isinstance(r, int) and r > 0]
    if runtimes:
        item['duration'] = runtimes[0] * 60000
    networks = _tags(record.get('networks'))
    if networks:
        item['studio'] = networks[0]['tag']
    if _tags(record.get('genres')):
        item['Genre'] = _tags(record.get('genres'))
    countries = _countries(record.get('production_countries'),
                           record.get('origin_country'))
    if countries:
        item['Country'] = countries
    guids = _guids(tmdb_id, record.get('external_ids'))
    if guids:
        item['Guid'] = guids
    agg = record.get('aggregate_credits') or {}
    credits = record.get('credits') or {}
    item.update(_people(agg.get('cast') or credits.get('cast'),
                        credits.get('crew')))
    _art(item, record.get('poster_path'), record.get('backdrop_path'))
    from . import enrich        # enrich imports this module
    tvdb_id = (record.get('external_ids') or {}).get('tvdb_id')
    found = enrich.ratings('show', tvdb_id, {'remoteIds': [
        {'id': str(tmdb_id), 'type': mapping.TMDB_TV}]})
    if found:
        item['Rating'] = found
    seasons = season_rows(record)
    item['childCount'] = len(seasons)
    if with_seasons:
        item['Children'] = {'size': len(seasons), 'Metadata': [
            season_to_item(record, s, identifier) for s in seasons]}
    return item


def season_rows(show):
    return sorted([s for s in show.get('seasons') or []
                   if isinstance(s, dict) and
                   isinstance(s.get('season_number'), int)],
                  key=lambda s: s['season_number'])


def _parent(item, show, identifier):
    pkey = show_key(show.get('id'))
    item.update({'parentRatingKey': pkey,
                 'parentKey': '/library/metadata/%s' % pkey,
                 'parentGuid': '%s://show/%s' % (identifier, pkey),
                 'parentTitle': show.get('name') or ''})
    poster = _image(show.get('poster_path'))
    if poster:
        item['parentThumb'] = poster


def season_to_item(show, season, identifier, episodes=None):
    number = season.get('season_number')
    key = show_key(show.get('id'), number)
    item = _base(key, 'season', identifier,
                 season.get('name') or ('Specials' if number == 0 else
                                        'Season %d' % number))
    item['index'] = number
    _parent(item, show, identifier)
    if season.get('overview'):
        item['summary'] = season['overview']
    if _date(season.get('air_date')):
        item['originallyAvailableAt'] = _date(season['air_date'])
        item['year'] = _year(season['air_date'])
    _art(item, season.get('poster_path') or show.get('poster_path'),
         show.get('backdrop_path'))
    count = season.get('episode_count')
    if episodes is not None:
        count = len(episodes)
        item['Children'] = {'size': count, 'Metadata': episodes}
    if isinstance(count, int):
        item['leafCount'] = count
    return item


def episode_to_item(show, season_no, episode, identifier):
    number = episode.get('episode_number')
    key = show_key(show.get('id'), season_no, number)
    item = _base(key, 'episode', identifier, episode.get('name') or
                 'Episode %s' % number)
    item['index'] = number
    item['parentIndex'] = season_no
    skey = show_key(show.get('id'), season_no)
    gkey = show_key(show.get('id'))
    item.update({
        'parentRatingKey': skey, 'parentKey': '/library/metadata/%s' % skey,
        'parentGuid': '%s://season/%s' % (identifier, skey),
        'grandparentRatingKey': gkey,
        'grandparentKey': '/library/metadata/%s' % gkey,
        'grandparentGuid': '%s://show/%s' % (identifier, gkey),
        'grandparentTitle': show.get('name') or ''})
    for field, value in (('summary', episode.get('overview')),
                         ('originallyAvailableAt',
                          _date(episode.get('air_date'))),
                         ('year', _year(episode.get('air_date')))):
        if value:
            item[field] = value
    if episode.get('runtime'):
        item['duration'] = int(episode['runtime']) * 60000
    still = _image(episode.get('still_path'))
    if still:
        item['thumb'] = still
    item.update(_people(episode.get('guest_stars'), episode.get('crew')))
    from . import enrich        # enrich imports this module
    if 'tmdb' in config.rating_sources:
        found = enrich.tmdb_rating(episode)
        if found:
            item['Rating'] = [found]
    return item


def season_episodes(show, season_no, identifier):
    """(season item with its episodes, [episode items]) or (None, None)."""
    row = next((s for s in season_rows(show)
                if s['season_number'] == season_no), None)
    data = load_season(show.get('id'), season_no)
    if row is None or data is None:
        return None, None
    eps = [episode_to_item(show, season_no, e, identifier)
           for e in data.get('episodes') or [] if isinstance(e, dict)]
    merged = dict(row, **{k: data[k] for k in ('name', 'overview',
                                               'poster_path', 'air_date')
                          if data.get(k)})
    return season_to_item(show, merged, identifier, eps), eps


# --------------------------------------------------------------- images

def _image_entries(images, alt, kinds):
    out, seen = [], set()
    for field, plex_type in kinds:
        for row in (images or {}).get(field) or []:
            url = _image(row.get('file_path')) if isinstance(row, dict) \
                else None
            if url and url not in seen:
                seen.add(url)
                out.append({'type': plex_type, 'url': url, 'alt': alt})
    return out


def images_for(kind, tmdb_id, season=None, episode=None):
    """Plex Image entries for one of our TMDB items."""
    if kind == 'movie':
        record = load_movie(tmdb_id)
        if not record:
            return None
        art = _image_entries(record.get('images'), record.get('title'), (
            ('posters', 'coverPoster'), ('backdrops', 'background'),
            ('logos', 'clearLogo')))
        imdb = (record.get('external_ids') or {}).get('imdb_id') or \
            record.get('imdb_id')
        return art + fanart.movie_images([tmdb_id, imdb], record.get('title'))
    show = load_show(tmdb_id)
    if not show:
        return None
    tvdb_id = (show.get('external_ids') or {}).get('tvdb_id')
    if kind == 'show':
        art = _image_entries(show.get('images'), show.get('name'), (
            ('posters', 'coverPoster'), ('backdrops', 'background'),
            ('logos', 'clearLogo')))
        return art + fanart.show_images(tvdb_id, show.get('name'))
    data = load_season(tmdb_id, season)
    if data is None:
        return None
    if kind == 'season':
        art = _image_entries(data.get('images'), data.get('name'),
                             (('posters', 'coverPoster'),))
        if not art and _image(data.get('poster_path')):
            art = [{'type': 'coverPoster', 'alt': data.get('name'),
                    'url': _image(data['poster_path'])}]
        return art + fanart.season_images(tvdb_id, season, show.get('name'))
    for row in data.get('episodes') or []:
        if isinstance(row, dict) and row.get('episode_number') == episode:
            still = _image(row.get('still_path'))
            return [{'type': 'snapshot', 'url': still,
                     'alt': row.get('name')}] if still else []
    return None


# ------------------------------------------------------------- serving

def answer(rating_key, tail, identifier, start=0, size=50):
    """(status, items, total) for one of our TMDB keys and a route tail
    ('', '/children', '/grandchildren', '/images', '/extras')."""
    found = parse_key(rating_key)
    if not found:
        return 404, None, 0
    status, items, total = _answer(found, tail, identifier, start, size)
    if status == 404 and failed():
        return 503, None, 0
    return status, items, total


def _answer(found, tail, identifier, start, size):
    kind, tmdb_id, season, episode = found
    include = mapping.text_of(
        locale.plex_value('includeChildren')) in ('1', 'true')
    if tail == '/extras':
        return 200, [], 0
    if tail == '/images':
        art = images_for(kind, tmdb_id, season, episode)
        if art is None:
            return 404, None, 0
        return 200, art, len(art)
    if kind == 'movie':
        if tail:
            return 200, [], 0
        record = load_movie(tmdb_id)
        return (200, [movie_to_item(record, identifier)], 1) if record \
            else (404, None, 0)
    show = load_show(tmdb_id)
    if not show:
        return 404, None, 0
    if kind == 'show':
        if tail == '/children':
            rows = [season_to_item(show, s, identifier)
                    for s in season_rows(show)]
            return 200, rows[start:start + size], len(rows)
        if tail == '/grandchildren':
            eps = []
            for s in season_rows(show):
                _, more = season_episodes(show, s['season_number'],
                                          identifier)
                if more is None and failed():
                    # Never the list minus one season, as if that were
                    # the whole show: answer() turns this into a 503.
                    return 404, None, 0
                eps += more or []
            return 200, eps[start:start + size], len(eps)
        return 200, [show_to_item(show, identifier, with_seasons=include)], 1
    if kind == 'season':
        item, eps = season_episodes(show, season, identifier)
        if item is None:
            return 404, None, 0
        if tail == '/children':
            return 200, eps[start:start + size], len(eps)
        if tail:
            return 200, [], 0
        if not include:
            item.pop('Children', None)
        return 200, [item], 1
    _, eps = season_episodes(show, season, identifier)
    for ep in eps or []:
        if ep.get('index') == episode:
            return (200, [ep], 1) if not tail else (200, [], 0)
    return 404, None, 0


# ------------------------------------------------------------- matching

def search(hints, movie):
    """TMDB search rows for the hints' title (and year)."""
    query = mapping.clean_title(mapping.hint(hints, mapping.TITLE_KEYS))
    if not query:
        return []
    year = mapping.hint_year(hints)
    params = {'query': query, 'language': _language(), 'page': 1}
    if movie:
        params['year'] = year
        rows = (get('search/movie', params) or {}).get('results') or []
        if not rows and year:
            rows = (get('search/movie', dict(params, year=None)) or {}).get(
                'results') or []
    else:
        params['first_air_date_year'] = year
        rows = (get('search/tv', params) or {}).get('results') or []
        if not rows and year:
            rows = (get('search/tv', dict(params, first_air_date_year=None))
                    or {}).get('results') or []
    return [r for r in rows if isinstance(r, dict) and r.get('id')]


def row_to_item(row, movie, identifier):
    if movie:
        item = _base(movie_key(row['id']), 'movie', identifier,
                     row.get('title'))
        date = row.get('release_date')
        original = row.get('original_title')
    else:
        item = _base(show_key(row['id']), 'show', identifier,
                     row.get('name'))
        date = row.get('first_air_date')
        original = row.get('original_name')
    if original and original != item['title']:
        item['originalTitle'] = original
    if _year(date):
        item['year'] = _year(date)
    if row.get('overview'):
        item['summary'] = row['overview']
    _art(item, row.get('poster_path'), row.get('backdrop_path'))
    if config.guid_tmdb:
        item['Guid'] = [{'id': 'tmdb://%s' % row['id']}]
    return item


def match(hints, identifier):
    """TMDB's results for these hints as items, best first (TMDB's order)."""
    if not searchable():
        return []
    movie = mapping.text_of(hints.get('type')) == '1'
    return [row_to_item(r, movie, identifier) for r in search(hints, movie)]


def rematch(hints, identifier):
    """An item already matched to TMDB's data, by its guid -> [item], or
    None. The caller checks it fits the item."""
    for value in mapping.hint_guids(hints):
        key = own_guid_key(value, identifier)
        found = parse_key(key) if key else None
        if not found or found[0] not in ('movie', 'show'):
            continue
        record = load_movie(found[1]) if found[0] == 'movie' else \
            load_show(found[1])
        if not record:
            return None
        item = movie_to_item(record, identifier) if found[0] == 'movie' \
            else show_to_item(record, identifier)
        return [item]
    return None


def season_or_episode(hints, identifier):
    """A season or episode match under a show matched through TMDB, or
    None when the parent isn't one of ours from TMDB."""
    show_id = None
    for field in ('parentGuid', 'grandparentGuid'):
        key = own_guid_key(hints.get(field), identifier)
        found = parse_key(key) if key else None
        if found and found[0] in ('show', 'season'):
            show_id = found[1]
            if found[0] == 'season' and hints.get('parentIndex') is None:
                hints = dict(hints, parentIndex=found[2])
            break
    if show_id is None:
        return None
    show = load_show(show_id)
    if not show:
        return []
    mtype = mapping.text_of(hints.get('type'))
    try:
        index = int(hints.get('index'))
    except (TypeError, ValueError):
        return []
    if mtype == '3':
        row = next((s for s in season_rows(show)
                    if s['season_number'] == index), None)
        if row is None:
            return []
        item = season_to_item(show, row, identifier)
        item['score'] = 100
        return [item]
    try:
        season = int(hints.get('parentIndex'))
    except (TypeError, ValueError):
        return []
    _, eps = season_episodes(show, season, identifier)
    for ep in eps or []:
        if ep.get('index') == index:
            return [dict(ep, score=100)]
    return []


def fix_match_items(hints, identifier, after, cap=None):
    """TMDB's results for Fix Match, to list after `after` (TheTVDB's
    results and any earlier source's). A title already listed there (by
    TMDB or IMDb id) is left out, so a title both sources have comes from
    the one listed first. Scored like Plex's (plexmeta.scored)."""
    from .plexmeta import scored
    from .series import match_scores, rank_by_title
    seen = set()
    for item in after:
        for guid in item.get('Guid') or []:
            if guid.get('id', '').startswith(('imdb://', 'tmdb://')):
                seen.add(guid['id'])
    found = [i for i in match(hints, identifier)
             if not {g.get('id') for g in i.get('Guid') or []} & seen]
    query = mapping.clean_title(mapping.hint(hints, mapping.TITLE_KEYS))
    year = mapping.hint_year(hints)
    # TMDB orders by popularity; ranked like TheTVDB's rows first, so a
    # right title below a guess isn't capped by the guess's score.
    rows = [{'name': i.get('title'), 'year': i.get('year'), 'item': i,
             'aliases': [i['originalTitle']] if i.get('originalTitle')
             else []} for i in found]
    rows = rank_by_title(rows, query, year)
    found = [r['item'] for r in rows]
    scores = match_scores(rows, query, year)
    return scored(found, scores, '[From TMDB] ', cap)
