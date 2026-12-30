"""TheTVDB v4 client: bearer auth, tiered caching, paged fetches.

Shape and endpoint paths follow TheTVDB's own Python client
(tvdb-v4-official 1.1.0), which is the authoritative source for them -
the published Swagger page renders client-side and serves no paths to a
plain fetch.

Unlike ThePornDB's static API key, v4 uses a short login exchange:

    POST {base}/login  {"apikey": ..., "pin": ...}  -> data.token

The token then goes in an Authorization: Bearer header. It is long-lived,
but a provider that only trusted a TTL would serve 401s for as long as it
took the clock to run out, so an unauthorised reply triggers exactly one
re-login and retry.

Caching is tiered because the costs differ by orders of magnitude:

    reference data   a week    (season types, artwork types)
    episode lists    a day     (dozens of paged calls per series)
    everything else  an hour
    known-missing    5 min     (Plex retries a failed lookup hard)

TheTVDB's own guidance is to keep a local copy or caching proxy rather
than call it per request, and to use If-Modified-Since; this does the
former and honours 304 on the latter.
"""
import logging
import threading
import time

import requests

from . import cache_store
from .cache_core import Cache, MISSING, NEGATIVE
from .config import api_key_problem, config

log = logging.getLogger(__name__)

_local = threading.local()
_cache = Cache(max_entries=config.cache_max_entries,
               store=cache_store.shared(config), namespace='tvdb',
               negative_ttl=config.negative_cache_ttl)

_token = {'value': None, 'at': 0.0}
_token_lock = threading.Lock()


def _session():
    sess = getattr(_local, 'session', None)
    if sess is None:
        sess = requests.Session()
        _local.session = sess
    return sess


# ------------------------------------------------------- failed or missing

def failed():
    """Has a TheTVDB call on this thread failed since clear_failed()?

    get_json answers None both when TheTVDB has nothing (a 404) and when
    it gave no usable answer (a timeout, a 5xx, a refusal, no login). To
    Plex those must not look alike: "nothing" is final, and an empty or
    short answer after a failure left seasons unmatched and long shows
    cut off. So a route that is about to answer "not found" or "no
    match" asks this first and answers 503 instead, which Plex retries.

    Per thread, cleared at the start of each request (series.py). Calls
    made on a worker pool (episode people, season names) don't count:
    those are extras a response goes without, by design.
    """
    return failures() > 0


def failures():
    """How many calls have failed on this thread since clear_failed(). To
    tell whether one particular call failed, compare before and after."""
    return getattr(_local, 'failures', 0)


def clear_failed():
    _local.failures = 0


def forgive(count):
    """Set the count back to `count` (what failures() said before): for a
    call an item can go without, such as the names of countries or one
    order's episode list while the orders are being listed. Its failing
    shouldn't cost the whole item a 503."""
    _local.failures = count


def _failure():
    _local.failures = failures() + 1


def cache_stats():
    stats = _cache.stats()
    stats.update({
        'ttl': config.cache_ttl,
        'episodeTtl': config.episode_cache_ttl,
        'staticTtl': config.static_cache_ttl,
        'negativeTtl': config.negative_cache_ttl,
    })
    store = _cache.store
    stats['file'] = store.stats() if store is not None else {'enabled': False}
    return stats


def cache_clear():
    _cache.clear()
    _busy['until'] = 0.0


# --------------------------------------------------------------- rate limit

# The longest 429 waited out while a caller waits for the answer.
MAX_WAIT = 8
# Until when TheTVDB asked to be left alone (a 429 and its Retry-After).
_busy = {'until': 0.0}


def _slow_down(resp, attempt):
    """Note a 429 and return how long to wait for it."""
    try:
        wait = max(1.0, float(resp.headers.get('Retry-After')))
    except (AttributeError, TypeError, ValueError):
        wait = min(2 ** (attempt + 1), 10)
    _busy['until'] = time.monotonic() + wait
    return wait


def busy_for():
    """Seconds TheTVDB still wants to be left alone, or 0."""
    left = _busy['until'] - time.monotonic()
    return int(left) + 1 if left > 0 else 0


# ---------------------------------------------------------------------- auth

# Why the last login failed: 'rejected' (TheTVDB said no to the key) or
# 'unreachable' (no usable answer at all), so startup can say which.
last_login_failure = {'kind': None}


LOGIN_BACKOFF = 30
# A token this new that is refused isn't refused for its age, so it isn't
# swapped for another: that would be a login for every refused request.
RELOGIN_MIN_AGE = 60


def login(force=False, refused=None):
    """Return a bearer token, logging in if needed.

    Raises nothing: a failure returns None so callers degrade to 'not
    found' rather than a 500, and the reason is logged.

    After TheTVDB couldn't be reached or rejected the key, logins are not
    tried again for LOGIN_BACKOFF seconds. Logins are one at a time, so
    with TheTVDB hanging each waiting request used to sit out every
    timeout before it (8 requests at 30 s: the last answered after 4
    minutes, far past the 90 s Plex waits); now they answer 503 at once
    and Plex retries later.

    `refused` is a token TheTVDB just answered 401 to. If another request
    has replaced it meanwhile, that newer token is the answer and nobody
    logs in twice; otherwise it is dropped and a new one fetched.
    """
    if not force and time.time() < _token.get('down_until', 0):
        return None
    with _token_lock:
        if refused is not None and _token['value'] == refused:
            if time.time() - _token['at'] < RELOGIN_MIN_AGE:
                return None
            _token['value'] = None
        if not force and time.time() < _token.get('down_until', 0):
            return None
        if (_token['value'] and not force
                and time.time() - _token['at'] < config.token_ttl):
            return _token['value']
        # A token past TVDB_TOKEN_TTL that TheTVDB hasn't refused is still
        # good (they last a month): if the new login fails it is kept.
        old = None if force else _token['value']

        if not config.api_key:
            log.error('TVDB_API_KEY is not set; cannot authenticate')
            return None

        body = {'apikey': config.api_key}
        if config.pin:
            body['pin'] = config.pin

        url = '%s/login' % config.api_base.rstrip('/')
        try:
            resp = _session().post(
                url, json=body,
                headers={'Content-Type': 'application/json',
                         'Accept': 'application/json'},
                timeout=config.timeout)
        except requests.RequestException as exc:
            log.error('login failed: %s', exc)
            return _login_failed('unreachable', old)

        if resp.status_code >= 500:
            log.error('login failed: TheTVDB answered HTTP %s',
                      resp.status_code)
            return _login_failed('unreachable', old)

        if resp.status_code != 200:
            # 401 here means the key or the PIN is wrong, which retrying
            # does not fix. Say which: they are supplied separately and
            # the difference is not visible in a bare 401.
            # A key in the wrong shape is the likelier cause, so it is
            # named first; the PIN hint only applies to a well-formed key.
            problem = api_key_problem(config.api_key)
            if problem:
                log.error('login rejected (HTTP %s): %s',
                          resp.status_code, problem)
            else:
                log.error('login rejected (HTTP %s): check TVDB_API_KEY%s',
                          resp.status_code,
                          ' and TVDB_PIN' if config.pin else
                          ' (TVDB_PIN is unset; a user-supported project'
                          ' key needs a subscriber PIN)')
            return _login_failed('rejected', old)

        try:
            token = (resp.json().get('data') or {}).get('token')
        except (ValueError, AttributeError):
            token = None
            log.error('login returned a body that is not TheTVDB\'s')
        else:
            if not token:
                log.error('login succeeded but returned no token')
        if not token:
            # A 200 with no token in it (a proxy's page, say) is no
            # answer from TheTVDB: wait like any other outage.
            return _login_failed('unreachable', old)

        _token['value'] = token
        _token['at'] = time.time()
        _token['down_until'] = 0
        last_login_failure['kind'] = None
        log.info('authenticated to TheTVDB')
        return token


def _login_failed(kind, old):
    """What login answers after a login that didn't work. Caller holds
    the token lock.

    No new login for LOGIN_BACKOFF seconds either way: every request
    used to send its own, one behind the other, for a key that was going
    to be refused again. With a token still in hand (`old`: one being
    replaced for its age, not one TheTVDB refused) that token goes on
    being used meanwhile; with none, requests answer 503 until then.
    """
    last_login_failure['kind'] = kind
    if old:
        _token['at'] = time.time() - config.token_ttl + LOGIN_BACKOFF
        return old
    _token['down_until'] = time.time() + LOGIN_BACKOFF
    return None


def _auth_header(token):
    return {'Authorization': 'Bearer %s' % token,
            'Accept': 'application/json'}


# ------------------------------------------------------------------ requests

def get_json(path, params=None, ttl=None):
    """GET a v4 path and return its `data`, or None.

    None covers every failure - timeout, 5xx, 404 alike. Callers must
    translate that into an error status and never into an empty success:
    Plex treats an empty 200 container as authoritative and stops, where
    it would retry an error.
    """
    path = path.lstrip('/')
    if ttl is None:
        ttl = config.cache_ttl
    key = (path, tuple(sorted((params or {}).items())))

    cached = _cache.get(key, ttl)
    if cached is NEGATIVE:
        return None
    if cached is not MISSING:
        return cached

    # Single-flight: Plex fires concurrent children requests and gunicorn
    # runs several workers, so without this the same uncached episode list
    # is fetched more than once at the same time.
    lock = _cache.key_lock(key)
    with lock:
        cached = _cache.get(key, ttl)
        if cached is NEGATIVE:
            _cache.coalesced += 1
            return None
        if cached is not MISSING:
            _cache.coalesced += 1
            return cached
        return _fetch(path, params, key)


def _fetch(path, params, key, keep=True):
    """One upstream GET, with retries. Called with the path's lock held
    (get_json), so nothing in here may go back through get_json for the
    same path: the lock isn't re-entrant, and a request that did so
    waited on itself for good."""
    token = login()
    if not token:
        _failure()
        return None

    url = '%s/%s' % (config.api_base.rstrip('/'), path)
    last = None
    for attempt in range(max(1, config.retries)):
        try:
            _cache.upstream_calls += 1
            resp = _session().get(url, params=params,
                                  headers=_auth_header(token),
                                  timeout=config.timeout)
            if resp.status_code == 401:
                # The token went stale earlier than TVDB_TOKEN_TTL
                # claimed. One new token, and the same call again.
                log.info('token rejected; re-authenticating')
                fresh = login(refused=token)
                if fresh:
                    token = fresh
                    _cache.upstream_calls += 1
                    resp = _session().get(url, params=params,
                                          headers=_auth_header(token),
                                          timeout=config.timeout)
        except requests.RequestException as exc:
            last = str(exc)
            _cache.upstream_errors += 1
            time.sleep(min(2 ** attempt, 8))
            continue

        if resp.status_code == 401:
            # Still refused, or no new token to be had. That says nothing
            # about the record, so it is not remembered as missing.
            _cache.upstream_errors += 1
            _failure()
            log.warning('%s -> HTTP 401: TheTVDB refused the token', path)
            return None

        if resp.status_code in (400, 404):
            # Remember the absence, briefly. 404 is what TheTVDB answers
            # for a record, translation, season or episode it doesn't
            # have; 400 for a request it can't read (an id that isn't a
            # number, an empty search), which will be no better next time.
            if resp.status_code == 400:
                log.warning('%s -> HTTP 400', path)
            _cache.put(key, NEGATIVE)
            return None

        if resp.status_code == 429:
            # Too many requests says nothing about the show, so it is never
            # cached as missing. A short wait is waited here; a longer one
            # is passed on to the caller (busy_for).
            wait = _slow_down(resp, attempt)
            last = 'HTTP 429'
            _cache.upstream_errors += 1
            log.info('%s -> 429; TheTVDB asks to wait %.0fs', path, wait)
            if wait > MAX_WAIT:
                break
            time.sleep(wait)
            continue

        if resp.status_code >= 500:
            last = 'HTTP %s' % resp.status_code
            _cache.upstream_errors += 1
            time.sleep(min(2 ** attempt, 8))
            continue

        if resp.status_code != 200:
            # A 403 or anything else unexpected is TheTVDB refusing, not
            # the record being missing: not remembered. It used to be,
            # and gone() then reported the record as deleted.
            _cache.upstream_errors += 1
            _failure()
            log.warning('%s -> HTTP %s', path, resp.status_code)
            return None

        try:
            body = resp.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            # Not TheTVDB's answer (a proxy's page, a bare list): an
            # error, where a list used to raise and answer Plex a 500.
            log.warning('%s -> a body that is not TheTVDB\'s', path)
            _cache.upstream_errors += 1
            _failure()
            return None

        data = body.get('data')
        if data is None:
            _cache.put(key, NEGATIVE)
            return None
        if keep:
            _cache.put(key, data)
        return data

    # Transport or 5xx failure: deliberately NOT cached as negative. A
    # blip should not make a series look absent for the next five minutes.
    log.warning('%s failed after %d attempts: %s', path, config.retries, last)
    _failure()
    return None


def series_page(page):
    """One page (500) of every series there is, by id. Not cached: read in
    turn by whoever keeps a list of names, and 350 of them would push the
    shows out of the cache."""
    params = {'page': page}
    data = _fetch('series', params, ('series', (('page', page),)),
                  keep=False)
    return data if isinstance(data, list) else None


def get_paged(path, params=None, max_pages=None, ttl=None):
    """Collect every page of a paged endpoint into one list.

    v4 paginates with ?page=N and stops when a page comes back short or
    empty. max_pages guards against a pathological series walking forever.
    """
    limit = config.max_episode_pages if max_pages is None else max_pages
    out = []
    for page in range(max(1, limit)):
        args = dict(params or {})
        args['page'] = page
        data = get_json(path, args, ttl=ttl)
        if data is None:
            # Never a short list as if it were the whole one: Plex would
            # believe the series has fewer episodes than it does. Up to
            # 1.4.5 that only held for the first page; a later page that
            # failed (a show past 500 episodes) answered with what came
            # before it. TheTVDB ends a list with an empty page, never
            # with nothing, so no data on any page is no answer.
            return None
        rows = _episode_rows(data)
        if not rows:
            break
        out.extend(rows)
        if len(rows) < 100:
            break
    return out


def _episode_rows(data):
    """Episodes out of either response shape.

    /series/{id}/episodes/{type} answers {"series": {...},
    "episodes": [...]}, while flatter endpoints answer a bare list.
    """
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        rows = data.get('episodes')
        if isinstance(rows, list):
            return rows
    return []


# ----------------------------------------------------------------- endpoints

def search(query, year=None, kind='series'):
    params = {'query': query}
    if kind:
        params['type'] = kind
    if year:
        params['year'] = year
    data = get_json('search', params)
    return data if isinstance(data, list) else []


def search_remote_id(remote_id):
    """Exact lookup by an external id - a {tvdb-nnnnn} or IMDb hint."""
    data = get_json('search/remoteid/%s' % remote_id)
    return data if isinstance(data, list) else []


def gone(path, params=None):
    """Did TheTVDB answer 404 for this path, last time it was asked?

    get_json answers None for every failure; only a 404 (or a 400, for a
    request TheTVDB can't read) is remembered as an absence, so this
    tells a deleted or merged record from an outage or a refusal.
    """
    key = (path.lstrip('/'), tuple(sorted((params or {}).items())))
    return _cache.get(key, config.cache_ttl) is NEGATIVE


def series_gone(series_id):
    """A series TheTVDB's search still lists but that no longer loads
    (merged or deleted: 465973 for 483430, seen 2026)."""
    if series_extended(series_id) or series(series_id):
        return False
    return gone('series/%s/extended' % series_id) and \
        gone('series/%s' % series_id)


def movie_gone(movie_id):
    if movie_extended(movie_id) or movie(movie_id):
        return False
    return gone('movies/%s/extended' % movie_id) and \
        gone('movies/%s' % movie_id)


def series(series_id):
    data = get_json('series/%s' % series_id)
    return data if isinstance(data, dict) else None


def series_extended(series_id, short=False):
    params = {'short': 'true'} if short else None
    data = get_json('series/%s/extended' % series_id, params)
    return data if isinstance(data, dict) else None


def movie(movie_id):
    data = get_json('movies/%s' % movie_id)
    return data if isinstance(data, dict) else None


def movie_extended(movie_id):
    data = get_json('movies/%s/extended' % movie_id)
    return data if isinstance(data, dict) else None


def movie_translation(movie_id, lang):
    data = get_json('movies/%s/translations/%s' % (movie_id, lang))
    return data if isinstance(data, dict) else None


def series_episodes(series_id, season_type='default', lang=None, page=None):
    """Episodes of a series in one season type.

    This is the endpoint the whole provider exists for: it is what Plex
    loses on 2026-12-03, and the only source of DVD and absolute ordering.
    Cached for a day - it is the most expensive call here and the least
    volatile.
    """
    path = 'series/%s/episodes/%s' % (series_id, season_type)
    if lang:
        path = '%s/%s' % (path, lang)
    ttl = config.episode_cache_ttl
    if page is not None:
        return _episode_rows(get_json(path, {'page': page}, ttl=ttl) or {})
    return get_paged(path, ttl=ttl)


def series_artworks(series_id, lang=None, art_type=None):
    params = {}
    if lang:
        params['lang'] = lang
    if art_type:
        params['type'] = art_type
    data = get_json('series/%s/artworks' % series_id, params or None)
    return data if isinstance(data, dict) else None


def series_translation(series_id, lang):
    data = get_json('series/%s/translations/%s' % (series_id, lang))
    return data if isinstance(data, dict) else None


def episode(episode_id):
    data = get_json('episodes/%s' % episode_id)
    return data if isinstance(data, dict) else None


def theme_url(series_id):
    """Plex's theme song for a show, or None.

    Plex's theme library is keyed by the TheTVDB id, and Plex's provider
    docs use exactly this URL for a show's `theme`. Not every show has
    one, so the URL is checked first and the answer - either way - is
    remembered for a week. A timeout or server error isn't remembered:
    no theme this time, another try on the next refresh.
    """
    if not config.theme_music or not series_id:
        return None
    url = '%s/%s.mp3' % (config.theme_base.rstrip('/'), series_id)
    key = ('theme', url)
    cached = _cache.get(key, config.static_cache_ttl)
    if cached is not MISSING and cached is not NEGATIVE:
        return cached or None
    try:
        resp = _session().head(url, timeout=min(config.timeout, 10),
                               allow_redirects=True)
        if resp.status_code == 405:
            resp = _session().get(url, timeout=min(config.timeout, 10),
                                  headers={'Range': 'bytes=0-0'},
                                  stream=True)
            resp.close()
    except requests.RequestException as exc:
        log.debug('theme check for %s failed: %s', series_id, exc)
        return None
    if resp.status_code in (200, 206):
        _cache.put(key, url)
        log.debug('theme for %s: found', series_id)
        return url
    if resp.status_code == 404:
        _cache.put(key, '')
        log.debug('theme for %s: none', series_id)
        return None
    log.debug('theme check for %s: HTTP %s', series_id, resp.status_code)
    return None


def episode_extended(episode_id, ttl=None):
    data = get_json('episodes/%s/extended' % episode_id, ttl=ttl)
    return data if isinstance(data, dict) else None


def episode_translation(episode_id, lang):
    data = get_json('episodes/%s/translations/%s' % (episode_id, lang))
    return data if isinstance(data, dict) else None


def season_extended(season_id):
    data = get_json('seasons/%s/extended' % season_id)
    return data if isinstance(data, dict) else None


def country_names():
    """TheTVDB's country ids -> English names ('usa' -> 'United States')."""
    data = get_json('countries', ttl=config.static_cache_ttl)
    out = {}
    for row in data if isinstance(data, list) else []:
        if isinstance(row, dict) and row.get('id') and row.get('name'):
            out[str(row['id']).lower()] = str(row['name'])
    return out


def season_translation(season_id, lang):
    data = get_json('seasons/%s/translations/%s' % (season_id, lang))
    return data if isinstance(data, dict) else None


def season_types():
    """Valid season types, from upstream rather than hardcoded.

    The set has grown over time - there are seven, including two extra
    alternates - so the provider enumerates it instead of guessing.
    """
    data = get_json('seasons/types', ttl=config.static_cache_ttl)
    return data if isinstance(data, list) else []


def artwork_types():
    data = get_json('artwork/types', ttl=config.static_cache_ttl)
    return data if isinstance(data, list) else []
