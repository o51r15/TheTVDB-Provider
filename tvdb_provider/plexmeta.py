"""Plex's own metadata, for the titles TheTVDB doesn't have.

In a library whose agent is this provider, Plex asks only this provider,
also after you pick a result from another agent in Fix Match. So a film or
show TheTVDB lacks could only be matched wrong or filled in by hand.

Plex's metadata service (metadata.provider.plex.tv, what Plex Movie and
Plex Series use) answers in the same format as this provider. With
PLEX_TOKEN set, Fix Match lists Plex's results when TheTVDB has no sure
match for the title (nothing scoring 82 or more), and an
item matched to one is served Plex's metadata through this provider from
then on: seasons and episodes too. The library keeps this provider as its
agent; only those items come from Plex.

Plex's items get keys of our own so the two can't be confused:
    plex-<Plex key>    e.g. plex-6a556817f2b72cb524f83c4c
and every key and guid in Plex's answers is rewritten to point back here
(plex://movie/X -> <identifier>://movie/plex-X). Outside ids (the Guid
list) are kept as Plex sends them.

Automatic matches never use Plex: only what you pick in Fix Match.
Plex's service wants the token for its match search only; metadata and
images answer without one (checked 2026-12-18). So items matched to Plex
earlier keep their data with no token or with TVDB_PLEX_FALLBACK=false;
those settings only stop Plex's results being offered in Fix Match.
The token is sent as a header and never appears in a URL or a log line.
"""
import logging
import re
import threading
import time

import requests

from .config import config
from . import mapping

log = logging.getLogger(__name__)

PREFIX = 'plex-'
_PLEX_KEY_RE = re.compile(r'^[0-9a-f]{16,40}$')
_PLEX_GUID_RE = re.compile(r'^plex://([a-z]+)/([0-9a-f]{16,40})$')
_PATH_RE = re.compile(r'/library/metadata/([0-9a-f]{16,40})(?=$|[/?])')
KEY_FIELDS = ('ratingKey', 'parentRatingKey', 'grandparentRatingKey')
PATH_FIELDS = ('key', 'parentKey', 'grandparentKey')
GUID_FIELDS = ('guid', 'parentGuid', 'grandparentGuid')
# Plex's own extras about the item, not metadata: dropped.
DROP_FIELDS = ('Similar', 'userState', 'publicPagesURL',
               'librarySectionID', 'librarySectionTitle')
# The match fields Plex's service reads. Our guids are translated; any
# other guid is left out: an item's leftover ids are what brought a wrong
# match back before.
MATCH_FIELDS = ('type', 'title', 'year', 'index', 'parentIndex', 'manual',
                'includeChildren', 'episodeOrder', 'episodeOrdering',
                'language')

_session = requests.Session()
_warned = set()
_local = threading.local()     # did this thread's last match() fail?


def _note_status(status):
    """Say once, as a warning, that Plex refused the token."""
    if status in (401, 403) and status not in _warned:
        _warned.add(status)
        log.warning('Plex refused PLEX_TOKEN (%s): Fix Match will list no '
                    'Plex results until it is replaced', status)


def searchable():
    # TVDB_PLEX_FALLBACK=false (the older switch) still turns Plex off.
    return bool(config.plex_token) and config.plex_fallback and \
        'plex' in config.fallback_order


def plex_key(rating_key):
    """The Plex key in one of our plex- keys, else None."""
    text = mapping.text_of(rating_key)
    if not text.startswith(PREFIX):
        return None
    key = text[len(PREFIX):]
    return key if _PLEX_KEY_RE.match(key) else None


def own_guid_key(value, identifier):
    """The Plex key in one of our guids for a Plex item, else None."""
    value = mapping.text_of(value).split('?', 1)[0]
    if not identifier or not value.startswith(identifier + '://'):
        return None
    return plex_key(value.rstrip('/').rsplit('/', 1)[-1])


def rewrite(value, identifier):
    """Plex's answer with every key and guid pointing back here."""
    if isinstance(value, list):
        return [rewrite(v, identifier) for v in value]
    if not isinstance(value, dict):
        return value
    out = {}
    for field, item in value.items():
        if field in DROP_FIELDS:
            continue
        if field in KEY_FIELDS and isinstance(item, str) and \
                _PLEX_KEY_RE.match(item):
            item = PREFIX + item
        elif field in PATH_FIELDS and isinstance(item, str):
            item = _PATH_RE.sub(lambda m: '/library/metadata/%s%s'
                                % (PREFIX, m.group(1)), item)
        elif field in GUID_FIELDS and isinstance(item, str):
            found = _PLEX_GUID_RE.match(item)
            if found:
                item = '%s://%s/%s%s' % (identifier, found.group(1), PREFIX,
                                         found.group(2))
        elif field == 'identifier':
            item = identifier
        else:
            item = rewrite(item, identifier)
        out[field] = item
    return out


def _headers():
    """The token goes in a header, never the URL: requests puts the URL,
    query string and all, in its error messages, and those are logged."""
    headers = {'Accept': 'application/json'}
    if config.plex_token:
        headers['X-Plex-Token'] = config.plex_token
    return headers


def _params(args=None):
    """Query arguments to pass on, without any token."""
    return {k: v for k, v in (args or {}).items()
            if k.lower() != 'x-plex-token'}


def _url(path):
    return '%s/%s' % (config.plex_base.rstrip('/'), path.lstrip('/'))


def get(path, args=None, timeout=None):
    """GET a path of Plex's service -> (status, JSON or None)."""
    try:
        resp = _session.get(_url(path), params=_params(args),
                            headers=_headers(),
                            timeout=timeout or config.timeout)
    except requests.RequestException as err:
        log.warning('Plex metadata %s failed: %s', path, err)
        return 503, None
    if resp.status_code != 200:
        _note_status(resp.status_code)
        log.info('Plex metadata %s answered %s', path, resp.status_code)
        return resp.status_code, None
    try:
        return 200, resp.json()
    except ValueError:
        return 502, None


def failed():
    """The last match() on this thread got no usable answer from Plex's
    service (as opposed to an answer with nothing in it)."""
    return getattr(_local, 'failed', False)


def match(hints, identifier):
    """Plex's match results for these hints, rewritten, or []. [] is
    also the answer when Plex's service fails; failed() tells which."""
    _local.failed = False
    if not searchable():
        return []
    body = {k: hints[k] for k in MATCH_FIELDS if hints.get(k) not in
            (None, '')}
    for field in ('parentGuid', 'grandparentGuid'):
        key = own_guid_key(hints.get(field), identifier)
        if key:
            kind = 'show'
            if field == 'parentGuid' and \
                    mapping.text_of(hints.get('type')) == '4':
                kind = 'season'
            body[field] = 'plex://%s/%s' % (kind, key)
    if not body.get('title') and 'parentGuid' not in body and \
            'grandparentGuid' not in body:
        return []
    try:
        resp = _session.post(_url('/library/metadata/matches'),
                             json=body, headers=_headers(),
                             timeout=config.timeout)
    except requests.RequestException as err:
        log.warning('Plex metadata match failed: %s', err)
        _local.failed = True
        return []
    if resp.status_code != 200:
        _note_status(resp.status_code)
        log.info('Plex metadata match answered %s', resp.status_code)
        _local.failed = True
        return []
    try:
        data = resp.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        _local.failed = True
        return []
    items = (data.get('MediaContainer') or {}).get('Metadata') or []
    return rewrite(items, identifier)


class Unavailable(Exception):
    """A source gave no usable answer, which is not the same as it having
    nothing: a caller that remembers "nothing" must not remember this."""


# record_by_guid, while Plex's service isn't answering it. Each lookup is
# an extra on a show or movie; without the pause every item waited out
# the timeout again, twice (ratings, then the theme).
LOOKUP_TIMEOUT = 10
LOOKUP_PAUSE = 60
REFUSED_PAUSE = 300
_lookup_pause = {'until': 0.0, 'why': ''}


def _lookup_failed(why, seconds):
    _lookup_pause.update(until=time.time() + seconds, why=why)
    return Unavailable(why)


def record_by_guid(kind, guid):
    """Plex's own record for an outside id ('tvdb://81189', 'tmdb://11307'),
    as Plex's metadata service has it, or None when it has none.

    Raises Unavailable when the service didn't answer or refused the
    token (and for the next minute, or five after a refusal, without
    asking again): up to 1.4.5 that was None too, and enrich remembered
    it for a day as "Plex has no such title".

    The service's match search takes an outside id as the only hint and
    answers with the one title it belongs to; the record is then read by
    Plex's key. The record has to list the same id in its Guids, so a near
    miss is never taken. Needs PLEX_TOKEN (the match search does). Used
    for what TheTVDB lacks (ratings, a theme song), not for matching.
    """
    if not config.plex_token or not guid:
        return None
    if time.time() < _lookup_pause['until']:
        raise Unavailable(_lookup_pause['why'])
    body = {'type': 1 if kind == 'movie' else 2, 'guid': guid}
    # An extra: it doesn't hold a response for the full TVDB_TIMEOUT.
    timeout = min(config.timeout, LOOKUP_TIMEOUT)
    try:
        resp = _session.post(_url('/library/metadata/matches'), json=body,
                             headers=_headers(), timeout=timeout)
    except requests.RequestException as err:
        log.info('Plex metadata lookup %s failed: %s', guid,
                 type(err).__name__)
        raise _lookup_failed(type(err).__name__, LOOKUP_PAUSE)
    if resp.status_code != 200:
        _note_status(resp.status_code)
        refused = resp.status_code in (401, 403)
        raise _lookup_failed('HTTP %s' % resp.status_code,
                             REFUSED_PAUSE if refused else LOOKUP_PAUSE)
    try:
        rows = (resp.json().get('MediaContainer') or {}).get('Metadata') or []
    except (ValueError, AttributeError):
        raise _lookup_failed('an answer that is not Plex\'s', LOOKUP_PAUSE)
    for row in rows[:1]:
        found = _PLEX_GUID_RE.match(mapping.text_of(row.get('guid')))
        if not found or found.group(1) != kind:
            continue
        status, data = get('/library/metadata/%s' % found.group(2),
                           timeout=timeout)
        if status == 404:
            return None
        if status != 200 or not isinstance(data, dict):
            raise _lookup_failed('HTTP %s' % status, LOOKUP_PAUSE)
        items = (data.get('MediaContainer') or {}).get('Metadata') or []
        record = items[0] if items and isinstance(items[0], dict) else None
        if record and guid in [mapping.text_of(g.get('id')) for g in
                               record.get('Guid') or []
                               if isinstance(g, dict)]:
            return record
    return None


def fix_match_items(hints, identifier, after, cap=None):
    """Plex's results for Fix Match, to list with TheTVDB's `after`.

    Marked in their summary and left out when they are the same title (by
    IMDb or TMDB id) as one of TheTVDB's results. Scored the way TheTVDB's
    are (series.match_scores), but never as high as a sure TheTVDB match:
    one named like the title and within a year gets at most 81, so it
    lists above TheTVDB's guesses ("Yellow Mirror" (2026) from Plex above
    a 1984 film TheTVDB offered at 50) and below TheTVDB's own match.
    Anything else from Plex is a guess and stays at 40 or under.
    """
    from .series import match_scores
    seen = set()
    for item in after:
        for guid in item.get('Guid') or []:
            if guid.get('id', '').startswith(('imdb://', 'tmdb://')):
                seen.add(guid['id'])
    found = []
    for item in match(hints, identifier):
        ids = {g.get('id') for g in item.get('Guid') or []}
        if not ids & seen:
            found.append(item)
    query = mapping.clean_title(mapping.hint(hints, mapping.TITLE_KEYS))
    scores = match_scores([{'name': i.get('title'), 'year': i.get('year')}
                           for i in found], query, mapping.hint_year(hints))
    return scored(found, scores, '[From Plex] ', cap)


def scored(found, scores, mark, cap=None):
    """A fallback source's Fix Match results, marked and scored: one named
    like the title and within a year at most `cap` (81 unless set: above
    TheTVDB's guesses, below a sure TheTVDB match), anything else a guess
    at 40 or under. The second source gets a cap one lower, so the first
    source's results list first."""
    from .series import SCORE_FLOOR
    top = SCORE_FLOOR - 1 if cap is None else cap
    guess = 40 - (SCORE_FLOOR - 1 - top)
    for item, score in zip(found, scores):
        item['summary'] = mark + (item.get('summary') or '')
        item['score'] = min(top, score) if score > 50 else \
            max(1, min(guess, score - 10))
    return found


def season_or_episode(hints, identifier):
    """A season or episode match under a show matched through Plex, or
    None when the parent isn't one of ours from Plex."""
    if not any(own_guid_key(hints.get(f), identifier)
               for f in ('parentGuid', 'grandparentGuid')):
        return None
    return match(dict(hints, manual=None), identifier)
