"""TMDB's data through metamirror, for installs without their own TMDB key.

With TVDB_METAMIRROR on and no TMDB_API_KEY, every TMDB call this provider
makes (the Fix Match fallback, items matched to TMDB, and the ratings,
taglines and reviews from enrich.py) goes to a metamirror server instead
of TMDB. metamirror answers from its cached copy of TMDB's record, or
fetches it from TMDB with its own key and keeps it. Setting TMDB_API_KEY
sends the calls straight to TMDB and metamirror isn't used.

metamirror serves TMDB's own API (v3) at /api/v1/tmdb/3: the same paths,
parameters and JSON, append_to_response included. So tmdbmeta.py's code is
the same both ways and only the address and the key differ: this module
gives those, and keeps the provider polite when metamirror says no.

The key (METAMIRROR_KEY) is one shared key for every install. It only
gives TMDB's data, cached or passed through: metamirror decides that. It
is not a secret: anyone can read it here. It goes in the X-Api-Key header,
never in a URL, and is kept out of the log all the same, since a key of
your own may be private. METAMIRROR_URL is the server
(https://mmapi.sickbot.org unless set).

When metamirror refuses or doesn't answer, TMDB calls pause:
    429 or 503   for its Retry-After (30 seconds when it gives none,
                 five minutes at most)
    401 or 403   five minutes
    anything else, or no answer, 30 seconds
Meanwhile Fix Match lists no TMDB results, enrichment goes without, and
items matched to TMDB answer 503, so Plex keeps what it has and asks again
later.
"""
import logging
import time

from .config import config

log = logging.getLogger(__name__)

API_PATH = '/api/v1/tmdb/3'
PAUSE = 30
PAUSE_MAX = 300

_pause = {'until': 0.0, 'why': ''}
_counts = {'calls': 0, 'cached': 0, 'failed': 0}
_warned = set()


def enabled():
    return bool(config.metamirror and config.metamirror_url and
                config.metamirror_key)


def enrich_enabled():
    return enabled() and config.metamirror_enrich


def base():
    """metamirror's TMDB API, as tmdbmeta's base address."""
    return config.metamirror_url.rstrip('/') + API_PATH


def headers():
    return {'X-Api-Key': config.metamirror_key}


def label(text):
    """Text for the log, with the key taken out."""
    text = str(text)
    key = config.metamirror_key
    return text.replace(key, '<key>') if key else text


def paused():
    return time.time() < _pause['until']


def paused_for():
    """Seconds until TMDB is asked again, or 0."""
    left = _pause['until'] - time.time()
    return int(left) + 1 if left > 0 else 0


def _stop(seconds, why):
    _pause.update(until=time.time() + seconds, why=why)
    if why not in _warned:
        _warned.add(why)
        log.warning('metamirror %s: TMDB calls paused for %ds', why,
                    seconds)


def _retry_after(resp):
    try:
        wait = int(float(resp.headers.get('Retry-After') or PAUSE))
    except (TypeError, ValueError, AttributeError):
        wait = PAUSE
    return max(1, min(wait, PAUSE_MAX))


def answered(resp):
    """Count an answer and pause on a refusal or an error. 'ok', 'missing'
    (TMDB has no such record) or 'failed'."""
    _counts['calls'] += 1
    if (resp.headers.get('X-Metamirror-Cache') or '').lower() in (
            'hit', 'archive'):
        _counts['cached'] += 1
    status = resp.status_code
    if status == 200:
        return 'ok'
    if status == 404 and _tmdb_not_found(resp):
        return 'missing'
    _counts['failed'] += 1
    if status in (429, 503):
        _stop(_retry_after(resp), 'answered %s' % status)
    elif status in (401, 403):
        _stop(PAUSE_MAX, 'refused METAMIRROR_KEY (%s)' % status)
    else:
        # A 404 that isn't TMDB's own: a metamirror without the TMDB API.
        _stop(PAUSE, 'answered %s' % status)
    return 'failed'


def unreachable(err):
    _counts['calls'] += 1
    _counts['failed'] += 1
    _stop(PAUSE, 'unreachable (%s)' % type(err).__name__)


def _tmdb_not_found(resp):
    """TMDB's own "not found" body ({"status_code": 34, ...}), which is
    worth caching, rather than metamirror lacking the address."""
    try:
        body = resp.json()
    except ValueError:
        return False
    return isinstance(body, dict) and 'status_code' in body


def stats():
    return dict(_counts, url=config.metamirror_url or None,
                paused=paused(), enrich=config.metamirror_enrich)
