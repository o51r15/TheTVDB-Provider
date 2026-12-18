"""Movies, served by the same provider as the shows.

The manifest lists Plex's movie type (1) next to show, season and episode,
so Plex offers this provider for movie libraries too, at the same address.
Movies have their own keys, so nothing here can be mistaken for a show:
    movie-<movieId>    e.g. movie-169

TheTVDB numbers movies and series separately (movie 169 is The Matrix,
series 169 something else), and so does TMDB. Every id lookup here keeps
movie rows only, and the TMDB id in a movie's Guid list is TheTVDB's
type 10 (movie), never 12 (TV).
"""
import logging
import re

from .config import config
from . import fanart, locale, mapping, tvdb

log = logging.getLogger(__name__)

MOVIE = 1
KEY_RE = re.compile(r'^movie-(\d+)$')
_OWN_MOVIE_RE = re.compile(r'/movie-(\d+)(?:[?/]|$)')


def movie_key(movie_id):
    return 'movie-%s' % mapping.safe_rating_key(movie_id)


def parse_key(rating_key):
    """The movie id from a movie key, else None."""
    found = KEY_RE.match(mapping.text_of(rating_key))
    return found.group(1) if found else None


def remote_guids(movie_id, record=None):
    """A movie's Guid list: IMDb, TMDB (movie ids, type 10), TheTVDB."""
    return mapping.outside_guids(movie_id, record, mapping.TMDB_MOVIE,
                                 config)


# ------------------------------------------------------------------ records

def load(movie_id):
    """(record, translations), or (None, None).

    The extended record is a superset of the base one (artworks, people,
    remoteIds), so the base record is only asked for when it fails.
    """
    record = tvdb.movie_extended(movie_id) or tvdb.movie(movie_id)
    if not record:
        return None, None
    translations = mapping.merged_translation(
        tvdb.movie_translation, movie_id, locale.request_languages())
    return record, translations


def release_date(record):
    """The first release date, as ISO, or ''."""
    first = record.get('first_release')
    if isinstance(first, dict):
        value = mapping.text_of(first.get('date'))
        if value[:4].isdigit():
            return value[:10]
    dates = sorted(mapping.text_of(r.get('date'))[:10]
                   for r in record.get('releases') or []
                   if isinstance(r, dict) and
                   mapping.text_of(r.get('date'))[:4].isdigit())
    return dates[0] if dates else ''


def studio_of(record):
    for row in record.get('studios') or []:
        if isinstance(row, dict) and row.get('name'):
            return mapping.text_of(row['name'])
    companies = record.get('companies')
    if isinstance(companies, dict):
        for row in companies.get('studio') or []:
            if isinstance(row, dict) and row.get('name'):
                return mapping.text_of(row['name'])
    return ''


def images(record, title=''):
    """TheTVDB's movie art, then fanart.tv's (by the TMDB or IMDb id)."""
    art = mapping.images_for(record, title, mapping.MOVIE_ART_TYPE_MAP)
    return art + fanart.movie_images(fanart_ids(record), title)


def fanart_ids(record):
    """TMDB then IMDb ids for fanart.tv, whatever the Guid switches say."""
    out = []
    for kind, valid in ((mapping.TMDB_MOVIE, r'^\d+$'), (2, r'^tt\d+$')):
        for row in record.get('remoteIds') or record.get('remote_ids') or []:
            if isinstance(row, dict) and row.get('type') == kind:
                value = mapping.text_of(row.get('id')).strip()
                if re.match(valid, value) and value not in out:
                    out.append(value)
                    break
    return out


def movie_to_item(record, identifier, translations=None, movie_id=None):
    """A movie record (extended or base) as a Plex movie document."""
    from .series import content_rating
    if movie_id is None:
        movie_id = record.get('id')
    rating_key = movie_key(movie_id)
    title = mapping.translated(record, translations, 'name') or ''
    item = {
        'ratingKey': rating_key,
        'key': '/library/metadata/%s' % rating_key,
        'guid': '%s://movie/%s' % (identifier, rating_key),
        'type': 'movie',
        'title': title,
    }
    original = mapping.text_of(record.get('name'))
    if original and original != title:
        item['originalTitle'] = original
    guids = remote_guids(movie_id, record)
    if guids:
        item['Guid'] = guids

    overview = mapping.translated(record, translations, 'overview')
    if overview:
        item['summary'] = overview

    released = release_date(record)
    if released:
        item['originallyAvailableAt'] = released
    year = mapping.text_of(record.get('year'))
    if year.isdigit():
        item['year'] = int(year)
    elif released:
        item['year'] = int(released[:4])

    runtime = record.get('runtime')
    if isinstance(runtime, int) and runtime > 0:
        item['duration'] = runtime * 60000

    rating = content_rating(record)
    if rating:
        item['contentRating'] = rating

    studio = studio_of(record)
    if studio:
        item['studio'] = studio

    genres = mapping.tags_from(record, 'genres')
    if genres:
        item['Genre'] = genres
    countries = mapping.tags_from(record, 'production_countries')
    if countries:
        item['Country'] = countries
    item.update(mapping.people_by_job(record))

    art = images(record, title)
    if art:
        item['Image'] = art
        for img in art:
            if img['type'] == 'coverPoster' and 'thumb' not in item:
                item['thumb'] = img['url']
            if img['type'] == 'background' and 'art' not in item:
                item['art'] = img['url']

    collections = []
    if config.collections_from_networks and studio:
        collections.append({'tag': studio})
    if config.collections_from_genres:
        collections.extend(genres)
    if collections:
        item['Collection'] = collections
    return item


def row_to_item(row, identifier, score):
    """A /search row (type movie) as a match candidate, or None."""
    if not isinstance(row, dict):
        return None
    movie_id = mapping.text_of(row.get('tvdb_id') or row.get('id'))
    movie_id = movie_id.split('-')[-1]
    if not movie_id.isdigit():
        return None
    languages = locale.request_languages()
    key = movie_key(movie_id)
    item = {
        'ratingKey': key,
        'key': '/library/metadata/%s' % key,
        'guid': '%s://movie/%s' % (identifier, key),
        'type': 'movie',
        'title': mapping.in_language(row.get('translations'), languages,
                                     mapping.text_of(row.get('name'))),
        'score': score,
    }
    guids = remote_guids(movie_id, row)
    if guids:
        item['Guid'] = guids
    year = mapping.text_of(row.get('year'))
    if year.isdigit():
        item['year'] = int(year)
    overview = mapping.in_language(row.get('overviews'), languages,
                                   row.get('overview'))
    if isinstance(overview, str) and overview:
        item['summary'] = overview
    thumb = mapping._image_url(row.get('image_url')) or \
        mapping._image_url(row.get('thumbnail'))
    if thumb:
        item['thumb'] = thumb
    return item


# ----------------------------------------------------------------- matching

def movie_from_remote(remote):
    """A movie id for an IMDb or TMDB id, else None. Movie rows only:
    /search/remoteid/603 returns The Matrix and also a series that TMDB
    numbers 603 among its TV shows."""
    for row in tvdb.search_remote_id(remote):
        record = row.get('movie') if isinstance(row, dict) else None
        if isinstance(record, dict) and record.get('id'):
            return mapping.text_of(record['id'])
    return None


def movie_from_hints(hints, identifier):
    """A movie id from a GUID or an id hint, else None.

    In order: our own movie GUID, a tvdb:// GUID, a {tvdb-...} hint (in a
    movie library that is a movie id), then IMDb or TMDB, as a GUID or as
    an {imdb-...} / {tmdb-...} hint.
    """
    if not config.match_by_id_hint:
        return None
    guids = mapping.hint_guids(hints)
    for value in guids:
        if identifier and value.startswith(identifier + '://'):
            found = _OWN_MOVIE_RE.search(value)
            if found:
                return found.group(1)
    for value in guids:
        parsed = mapping.parse_guid(value, None)
        if parsed and parsed[0] == 'tvdb':
            return parsed[1]
    for keys in (mapping.TITLE_KEYS, mapping.FILE_KEYS):
        found = mapping.extract_tvdb_id(mapping.hint(hints, keys))
        if found:
            return found
    for value in guids:
        parsed = mapping.parse_guid(value, None)
        if parsed and parsed[0] in ('imdb', 'tmdb'):
            found = movie_from_remote(parsed[1])
            if found:
                return found
    for keys in (mapping.TITLE_KEYS, mapping.FILE_KEYS):
        remote = mapping.extract_remote_id(mapping.hint(hints, keys))
        if remote:
            found = movie_from_remote(remote)
            if found:
                return found
    return None


def match(hints, identifier):
    """-> the list of match candidates for a type 1 match request.

    An id (GUID or hint) gives the one movie it names, scored 100. Failing
    that the title is searched, movies only, with the year when there is
    one; a year that finds nothing is dropped and the title tried again.
    """
    from .series import rank_by_title
    movie_id = movie_from_hints(hints, identifier)
    if movie_id:
        record, translations = load(movie_id)
        if record:
            item = movie_to_item(record, identifier, translations, movie_id)
            item['score'] = 100
            return [item]
        log.info('movie %s named by a hint was not found on TheTVDB; '
                 'searching the title instead', movie_id)

    query = mapping.clean_title(mapping.hint(hints, mapping.TITLE_KEYS))
    if not query and config.match_by_filename:
        query = mapping.clean_title(mapping.hint(hints, mapping.FILE_KEYS))
    if not query:
        return []
    year = mapping.hint_year(hints)
    results = tvdb.search(query, year=year, kind='movie')
    if not results and year:
        results = tvdb.search(query, kind='movie')
    results = rank_by_title(results, query, year)
    items = []
    for row in results:
        item = row_to_item(row, identifier, max(1, 100 - len(items) * 2))
        if item:
            items.append(item)
    return items
