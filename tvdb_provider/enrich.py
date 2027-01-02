"""What TheTVDB doesn't have, for items to look like Plex's own.

TheTVDB has no ratings, taglines, theme songs or reviews. Plex's own
agents show all four, and users switching to this provider miss them
(#25). Each comes from a source that has it:

    ratings   Plex's metadata service (PLEX_TOKEN): the IMDb, Rotten
              Tomatoes and TMDB ratings Plex's agents show, for the same
              title by its TheTVDB or TMDB id. Else TMDB's own rating
              (TMDB_API_KEY, or metamirror's copy of TMDB without one).
              PLEX_RATINGS and TMDB_RATINGS turn each off.
              Episodes: TMDB's, in aired order only (TMDB has no other).
    tagline   TMDB (in the library's language). TMDB_TAGLINES.
    theme     Plex's service: its record carries a signed link to the
              theme on tvthemes.plexapp.com, which refuses plain requests.
              PLEX_THEME_MUSIC.
    reviews   TMDB's user reviews, movies only: Plex keeps reviews for
              movies and drops them for shows and episodes (tested on PMS
              1.43.6). Sent without an icon: Plex's are Rotten Tomatoes'
              fresh and rotten, which a TMDB review isn't. TMDB_REVIEWS.

    cast      TMDB's photo and character name for actors TheTVDB has none
              for, on shows and movies, matched by name against TMDB's
              cast for the same title. TMDB_CAST_FILL.

Tested against PMS 1.43.6 (2026-12-27): Plex keeps a provider's Rating
array on shows, episodes and movies and draws the imdb, themoviedb and
rottentomatoes images; it keeps tagline, theme and movie reviews.

Everything is cached for a day, misses too, and a failure only means the
item goes without: it never fails a response.
"""
import logging
import re
import unicodedata

from .cache_core import Cache, MISSING, NEGATIVE
from .config import config
from . import cache_store, locale, mapping, mmtmdb, plexmeta, tmdbmeta
from .plexmeta import Unavailable

log = logging.getLogger(__name__)

TTL = 24 * 3600
_cache = Cache(max_entries=config.cache_max_entries,
               store=cache_store.shared(config), namespace='enrich')

# Rating images Plex's apps draw; anything else Plex stores but never shows.
RATING_PREFIXES = ('imdb://', 'themoviedb://', 'rottentomatoes://')
REVIEW_CHARS = 700
_ID_RE = re.compile(r'^\d+$')


def _tmdb(path, params=None):
    """A TMDB call for an extra: it waits 10 seconds at most, not
    TVDB_TIMEOUT. An item's rating or tagline isn't worth holding its
    response for half a minute while TMDB is slow."""
    return tmdbmeta.get(path, params,
                        timeout=min(config.timeout, plexmeta.LOOKUP_TIMEOUT))


def _cached(key, fetch):
    """fetch()'s answer, remembered for a day: "nothing" (None) too.

    A fetch that raises is not remembered. That has to include the
    source not answering (Unavailable): up to 1.4.5 a timeout came back
    as None like "nothing", so one bad minute at Plex's service or TMDB
    meant no ratings, theme or cast photos for that title for a day,
    kept across restarts by the cache file.
    """
    found = _cache.get(key, TTL)
    if found is NEGATIVE:
        return None
    if found is not MISSING:
        return found
    try:
        value = fetch()
    except Unavailable as err:
        log.info('%s: no answer (%s); asked again next time', key[0], err)
        return None
    except Exception:       # an extra is never worth a failed response
        log.warning('%s failed', key[0], exc_info=True)
        return None
    _cache.put(key, value if value is not None else NEGATIVE)
    return value


def remote_id(record, kind):
    """The one TMDB id of this kind (12 TV, 10 movie) in a record's
    remoteIds, or None when there's none or more than one."""
    rows = (record or {}).get('remoteIds') or \
        (record or {}).get('remote_ids') or []
    found = {mapping.text_of(r.get('id')).strip() for r in rows
             if isinstance(r, dict) and r.get('type') == kind}
    found = {f for f in found if _ID_RE.match(f)}
    return found.pop() if len(found) == 1 else None


# ------------------------------------------------------------- sources

def plex_record(kind, guid):
    """Plex's record for 'tvdb://<id>' (shows) or 'tmdb://<id>' (movies)."""
    if not config.plex_token or not guid:
        return None
    return _cached(('plexrec', kind, guid),
                   lambda: plexmeta.record_by_guid(kind, guid))


def tmdb_details(kind, tmdb_id):
    """TMDB's plain details ('tv' or 'movie'), in the library's language:
    from TMDB, or through metamirror without a TMDB key (mmtmdb.py)."""
    if not tmdb_id or not tmdb_available():
        return None
    return _tmdb('%s/%s' % (kind, tmdb_id),
                 {'language': tmdbmeta._language()})


def _plex_ratings(record):
    out = []
    for row in (record or {}).get('Rating') or []:
        if not isinstance(row, dict):
            continue
        image = mapping.text_of(row.get('image'))
        if not image.startswith(RATING_PREFIXES):
            continue
        try:
            value = round(float(row.get('value')), 1)
        except (TypeError, ValueError):
            continue
        entry = {'image': image, 'type': row.get('type') or 'audience',
                 'value': value}
        if entry not in out:
            out.append(entry)
    return out


def tmdb_available():
    """TMDB's details can be had: a TMDB key, or metamirror's."""
    return bool(config.tmdb_key) or mmtmdb.enrich_enabled()


def tmdb_rating(data):
    """TMDB's vote average as a Plex Rating entry, or None."""
    if not isinstance(data, dict) or not data.get('vote_count'):
        return None
    try:
        value = round(float(data.get('vote_average')), 1)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return {'image': 'themoviedb://image.rating', 'type': 'audience',
            'value': value}


# ------------------------------------------------------------ for items

def ratings(kind, tvdb_id=None, record=None):
    """A Plex Rating array for a show ('show', TheTVDB id) or a movie
    ('movie', its record for the TMDB id), from Plex's service, else TMDB (PLEX_RATINGS, TMDB_RATINGS)."""
    tmdb_kind, remote = ('tv', mapping.TMDB_TV) if kind == 'show' else \
        ('movie', mapping.TMDB_MOVIE)
    tmdb_id = remote_id(record, remote)
    for source in config.rating_sources:
        if source == 'plex':
            guid = 'tvdb://%s' % tvdb_id if kind == 'show' and tvdb_id \
                else ('tmdb://%s' % tmdb_id if tmdb_id else None)
            found = _plex_ratings(plex_record(kind, guid))
            if found:
                return found
        elif source == 'tmdb':
            entry = tmdb_rating(tmdb_details(tmdb_kind, tmdb_id)) \
                if tmdb_available() else None
            if entry:
                return [entry]
    return []


def episode_rating(record, season_no, number):
    """TMDB's rating for an episode, by its aired season and number."""
    if 'tmdb' not in config.rating_sources or not tmdb_available():
        return []
    tmdb_id = remote_id(record, mapping.TMDB_TV)
    if not tmdb_id or season_no is None or number is None:
        return []
    season = _tmdb('tv/%s/season/%d' % (tmdb_id, int(season_no)),
                   {'language': tmdbmeta._language()})
    for ep in (season or {}).get('episodes') or []:
        if isinstance(ep, dict) and ep.get('episode_number') == number:
            entry = tmdb_rating(ep)
            return [entry] if entry else []
    return []


def tagline(kind, record=None):
    """A show's or movie's tagline from TMDB, or ''."""
    if not config.tmdb_taglines or not tmdb_available():
        return ''
    tmdb_kind, remote = ('tv', mapping.TMDB_TV) if kind == 'show' else \
        ('movie', mapping.TMDB_MOVIE)
    tmdb_id = remote_id(record, remote)
    return mapping.text_of((tmdb_details(tmdb_kind, tmdb_id) or {})
                           .get('tagline')).strip()


def theme(tvdb_id):
    """The signed link to a show's theme on Plex's theme library, or ''."""
    if not config.theme_music or not tvdb_id:
        return ''
    link = mapping.text_of((plex_record('show', 'tvdb://%s' % tvdb_id)
                            or {}).get('theme'))
    return link if link.startswith('https://') else ''


_MARKUP_RE = re.compile(r'\*\*|__|\*|_|`')
# A run of #s and the space after it, as one greedy match that can't fail
# part way: '#+\s' took time in the square of a long run of #s.
_HEADING_RE = re.compile(r'#+(\s?)')


def _unlink(text):
    """Markdown links [words](address) as their words. A scan rather
    than a regex, which took time in the square of the length on text like
    "[a](" over and over."""
    out, at, close = [], 0, -1
    while True:
        start = text.find('[', at)
        if start < 0:
            break
        # The first "]" after this "[" is the one already found for an
        # earlier "[" if that lies ahead still. Looking again each time
        # read the same stretch once per "[" in a long run of them.
        if close <= start:
            close = text.find(']', start + 1)
        if close < 0:
            break
        if close == start + 1 or text[close + 1:close + 2] != '(':
            out.append(text[at:start + 1])
            at = start + 1
            continue
        end = text.find(')', close + 2)
        if end < 0:
            break
        if end == close + 2:
            out.append(text[at:start + 1])
            at = start + 1
            continue
        out.append(text[at:start])
        out.append(text[start + 1:close])
        at = end + 1
    out.append(text[at:])
    return ''.join(out)


def plain(text, limit=REVIEW_CHARS):
    """Review text as plain prose, cut at a word near `limit`.

    Plex's apps show markdown literally (asterisks and all), so links keep
    their words and emphasis marks go."""
    text = _unlink(mapping.text_of(text))
    text = _HEADING_RE.sub(lambda m: '' if m.group(1) else m.group(0), text)
    text = _MARKUP_RE.sub('', text)
    text = re.sub(r'\s+', ' ', text).strip()
    if len(text) <= limit:
        return text
    cut = text.rfind(' ', 0, limit)
    return text[:cut if cut > limit // 2 else limit].rstrip(' ,.;:') + '...'


def reviews(record):
    """TMDB's user reviews for a movie as Plex Review entries, newest
    first, at most TMDB_REVIEWS_MAX."""
    if not config.tmdb_reviews or not tmdb_available() or \
            config.tmdb_reviews_max < 1:
        return []
    tmdb_id = remote_id(record, mapping.TMDB_MOVIE)
    if not tmdb_id:
        return []
    data = _tmdb('movie/%s/reviews' % tmdb_id,
                 {'language': tmdbmeta._language()})
    rows = [r for r in (data or {}).get('results') or []
            if isinstance(r, dict) and r.get('content')]
    if not rows and locale.request_language() != 'eng':
        # Most of TMDB's reviews are in English.
        data = _tmdb('movie/%s/reviews' % tmdb_id)
        rows = [r for r in (data or {}).get('results') or []
                if isinstance(r, dict) and r.get('content')]
    rows.sort(key=lambda r: mapping.text_of(r.get('created_at')),
              reverse=True)
    out = []
    for row in rows[:config.tmdb_reviews_max]:
        author = mapping.text_of(row.get('author') or
                                 (row.get('author_details') or {})
                                 .get('username')).strip() or 'TMDB user'
        entry = {'tag': 'TMDB', 'source': author,
                 'text': plain(row.get('content'))}
        link = mapping.text_of(row.get('url'))
        if link.startswith('https://'):
            entry['link'] = link
        out.append(entry)
    return out


def _name_key(name):
    """A name to compare across TheTVDB and TMDB: no accents, case,
    punctuation or spaces ("Marcin Dorociński" == "marcin dorocinski")."""
    text = unicodedata.normalize('NFKD', mapping.text_of(name))
    text = ''.join(c for c in text if not unicodedata.combining(c))
    return re.sub(r'[\W_]+', '', text.casefold())


def _tmdb_cast(kind, tmdb_id):
    """{name key: (photo url or None, character or '')} from TMDB's cast
    for a movie ('movie') or a show ('tv', every season's roles). A name
    TMDB lists twice for different people is left out."""
    path = 'movie/%s/credits' % tmdb_id if kind == 'movie' else \
        'tv/%s/aggregate_credits' % tmdb_id
    data = _tmdb(path, {'language': tmdbmeta._language()})
    if not isinstance(data, dict):
        if tmdbmeta.failed():
            raise Unavailable('TMDB')
        return None
    out, twice = {}, set()
    for person in data.get('cast') or []:
        if not isinstance(person, dict):
            continue
        key = _name_key(person.get('name'))
        if not key:
            continue
        role = mapping.text_of(person.get('character')).strip() or \
            ' / '.join(mapping.text_of(r.get('character')).strip()
                       for r in person.get('roles') or []
                       if isinstance(r, dict) and r.get('character'))
        thumb = tmdbmeta._image(person.get('profile_path'), 'w300') \
            if person.get('profile_path') else None
        if key in out and out[key][2] != person.get('id'):
            twice.add(key)
        out.setdefault(key, (thumb, role, person.get('id')))
    return {k: v[:2] for k, v in out.items() if k not in twice}


def fill_cast(kind, record, roles):
    """TheTVDB's cast (a Plex Role array) with the photos and character
    names it lacks filled in from TMDB's cast for the same show or movie
    (TMDB_CAST_FILL). Nothing TheTVDB has is replaced, the order stays,
    and an actor TMDB doesn't list by the same name is left as is."""
    if not roles or not config.tmdb_cast_fill or not tmdb_available():
        return roles
    if all(r.get('thumb') and r.get('role') for r in roles):
        return roles
    tmdb_kind, remote = ('tv', mapping.TMDB_TV) if kind == 'show' else \
        ('movie', mapping.TMDB_MOVIE)
    tmdb_id = remote_id(record, remote)
    if not tmdb_id:
        return roles
    cast = _cached(('cast', tmdb_kind, tmdb_id, tmdbmeta._language()),
                   lambda: _tmdb_cast(tmdb_kind, tmdb_id))
    if not cast:
        return roles
    for entry in roles:
        found = cast.get(_name_key(entry.get('tag')))
        if not found:
            continue
        thumb, role = found
        if thumb and not entry.get('thumb'):
            entry['thumb'] = thumb
        if role and not entry.get('role'):
            entry['role'] = role
    return roles
