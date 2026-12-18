"""Movies, a second provider from the same server as the shows.

Served at /tvdb/movies with their own identifier (tv.plex.agents.custom.
tvdb.movies by default) and only Plex's movie type (1). Plex accepts a
secondary provider only when its types fit the primary's, and Plex Movie
is movies only while Plex Series is TV only, so one provider for both
could be a library's primary but never a secondary. Movie keys:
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


def movie_candidates(hints, identifier):
    """Movie ids from GUIDs and id hints, best first, as (id, from_guid).

    In order: our own movie GUID, a tvdb:// GUID, a {tvdb-...} hint (in a
    movie library that is a movie id), then IMDb or TMDB, as a GUID or as
    an {imdb-...} / {tmdb-...} hint. from_guid marks an id Plex sent with
    the item; it has to fit the item before it's used (series.fits_hints).
    An id in the folder or file name was put there on purpose.
    """
    if not config.match_by_id_hint:
        return
    guids = mapping.hint_guids(hints)
    for value in guids:
        if identifier and value.startswith(identifier + '://'):
            found = _OWN_MOVIE_RE.search(value)
            if found:
                yield found.group(1), True
    for value in guids:
        parsed = mapping.parse_guid(value, None)
        if parsed and parsed[0] == 'tvdb':
            yield parsed[1], True
    for keys in (mapping.TITLE_KEYS, mapping.FILE_KEYS):
        found = mapping.extract_tvdb_id(mapping.hint(hints, keys))
        if found:
            yield found, False
    for value in guids:
        parsed = mapping.parse_guid(value, None)
        if parsed and parsed[0] in ('imdb', 'tmdb'):
            found = movie_from_remote(parsed[1])
            if found:
                yield found, True
    for keys in (mapping.TITLE_KEYS, mapping.FILE_KEYS):
        remote = mapping.extract_remote_id(mapping.hint(hints, keys))
        if remote:
            found = movie_from_remote(remote)
            if found:
                yield found, False


def movie_from_hints(hints, identifier):
    """The first movie id from movie_candidates, unchecked, else None."""
    for found, _ in movie_candidates(hints, identifier):
        return found
    return None


# Words that end a movie's title in a release file name.
_FILE_STOP_RE = re.compile(
    r'^(?:(?:19|20)\d{2}|\d{3,4}p|2160p|4k|uhd|bluray|blu-ray|bdrip|brrip|'
    r'web-?dl|webrip|web|hdtv|dvdrip|remux|hdr|x26[45]|h\.?26[45]|hevc|'
    r'proper|repack|extended|unrated|remastered)$', re.I)
_FOLDER_YEAR_RE = re.compile(r'\((?:19|20)\d{2}\)')


def query_from_file(path):
    """A movie title out of a file path, for when Plex sends no title.

    The movie's folder when it is named the usual way ("Blade Runner
    (1982)"), else the file name up to its year or first release tag:
    Blade.Runner.1982.1080p.BluRay.mkv -> "Blade Runner".
    """
    parts = [p for p in re.split(r'[\\/]', mapping.text_of(path)) if p]
    if not parts:
        return ''
    if len(parts) >= 2 and _FOLDER_YEAR_RE.search(parts[-2]):
        return mapping.clean_title(parts[-2])
    name = re.sub(r'\.[A-Za-z0-9]{2,4}$', '', parts[-1])
    words = []
    for word in re.split(r'[\s._]+', name):
        if words and _FILE_STOP_RE.match(word.strip('()[]')):
            break
        words.append(word)
    return mapping.clean_title(' '.join(words))


def _year_of(row):
    text = mapping.text_of(row.get('year')) if isinstance(row, dict) else ''
    return int(text) if text.isdigit() else None


def _distance(row, year):
    found = _year_of(row)
    if not year or found is None:
        return 99
    return abs(found - int(year))


def _named(row, wanted):
    from .series import name_forms, row_names
    return isinstance(row, dict) and bool(wanted) and \
        any(wanted in name_forms(n) for n in row_names(row))


def _own_name(row, wanted):
    """Named so in its own name, not only a translation or alias."""
    from .series import name_forms
    return isinstance(row, dict) and bool(wanted) and \
        wanted in name_forms(row.get('name'))


def _year_bucket(row, year):
    """0 within a year, 1 when TheTVDB has no year, 2 further out. A film
    with no year on TheTVDB can still be the one; one four years off is
    another film that shares the name (Ghost Game, 2024, has no year
    there; a 2020 Thai film is also "Ghost Game" in English)."""
    found = _year_of(row)
    if not year:
        return 0
    if found is None:
        return 1
    return 0 if abs(found - int(year)) <= 1 else 2


def _parts(query):
    """The pieces of a long title, most specific first: "Star Wars:
    Episode VII - The Force Awakens" -> The Force Awakens, then Star Wars
    (an "Episode ..." or "Part ..." piece on its own is skipped). TheTVDB
    has that film as "Star Wars: The Force Awakens" and finds nothing for
    the full Plex title."""
    pieces = [p.strip() for p in re.split(r'\s*:\s+|\s+[-\u2013\u2014]\s+',
                                          query) if p.strip()]
    if len(pieces) < 2:
        return []
    return [p for p in reversed(pieces)
            if len(p) >= 3 and not re.match(r'^(episode|part|vol(ume)?)\b',
                                            p, re.I)]


def search(query, year=None):
    """(movie search rows for a title, best first; the indexes of rows found
    by searching a piece of the title, which count as named).

    TheTVDB's year filter is exact, and a movie's year there is often a
    year off from Plex's (House: Plex 1985, TheTVDB 1986; Parasite: 2020
    against 2019 for its US release), while a fuzzy search for the title
    still fills the page with other films from the asked year. So when
    the asked year has no film of that name, the years either side are
    tried, then no year at all. Films named exactly like the title come
    first: within a year of it, then with no year on TheTVDB, then further
    out; a film's own name ahead of a translation; TheTVDB's order after.

    A long title that finds nothing at all is tried in pieces (the part
    after a colon or dash first), keeping only films whose name contains
    every piece and, with a year, are within a year of it.
    """
    from .series import _comparable
    wanted = _comparable(query)
    rows = tvdb.search(query, year=year, kind='movie') if year else \
        tvdb.search(query, kind='movie')
    if year and not any(_named(r, wanted) for r in rows):
        near = []
        for other in (int(year) - 1, int(year) + 1):
            near += [r for r in tvdb.search(query, year=str(other),
                                            kind='movie')
                     if _named(r, wanted)]
        if not near:
            anyyear = tvdb.search(query, kind='movie')
            # Also a film of that name with no year on TheTVDB, which no
            # year search can find.
            near = [r for r in anyyear
                    if _named(r, wanted) and
                    (_distance(r, year) <= 1 or _year_of(r) is None)]
            if not near and not rows:
                # Nothing from that year at all: a folder year that is
                # simply wrong shouldn't cost the match.
                near = anyyear
        rows = near + rows
    if not rows:
        # TheTVDB finds nothing for some full titles that it does have:
        # "The Girl Who Kicked the Hornet's Nest" gives no results, while
        # "The Girl Who Kicked the Hornet's" finds exactly that film. So the
        # last words are dropped, one at a time, and only a film whose name
        # is the whole title counts.
        words = query.split()
        for cut in (1, 2, 3):
            if len(words) - cut < 2:
                break
            rows = [r for r in tvdb.search(' '.join(words[:-cut]),
                                           kind='movie')
                    if _named(r, wanted)]
            if rows:
                break
    trusted_ids = set()
    if not rows:
        pieces = _parts(query)
        every = [_comparable(p) for p in pieces]
        for piece in pieces:
            # A film counts only if its name holds every piece: "Marine:
            # Earning the Title" searched as "Marine" found Marine Life.
            found = [r for r in tvdb.search(piece, kind='movie')
                     if isinstance(r, dict) and all(
                         w and w in _comparable(r.get('name'))
                         for w in every) and
                     (not year or _distance(r, year) <= 1)]
            if found:
                rows = found
                trusted_ids = {id(r) for r in found}
                break
    seen, unique = set(), []
    for row in rows:
        key = mapping.text_of(row.get('tvdb_id') or row.get('id')) \
            if isinstance(row, dict) else ''
        if key and key not in seen:
            seen.add(key)
            unique.append(row)
    order = {id(r): i for i, r in enumerate(unique)}
    ranked = sorted(unique, key=lambda r: (
        0 if _named(r, wanted) else 1,
        _year_bucket(r, year),
        0 if _own_name(r, wanted) else 1,
        _distance(r, year),
        order[id(r)]))
    return ranked, {i for i, r in enumerate(ranked) if id(r) in trusted_ids}


def match(hints, identifier):
    """-> the list of match candidates for a type 1 match request.

    An id (GUID or hint) gives the one movie it names, scored 100. Failing
    that the title is searched, movies only, with the year when there is
    one; a year that finds nothing is dropped and the title tried again.
    """
    from .series import fits_hints, record_names
    for movie_id, from_guid in movie_candidates(hints, identifier):
        record, translations = load(movie_id)
        if not record:
            log.info('movie %s named by a hint was not found on TheTVDB',
                     movie_id)
            continue
        if from_guid and not fits_hints(record_names(record, translations),
                                        _year_of(record), hints):
            log.info('movie %s from the item\'s ids (%s, %s) doesn\'t fit '
                     '%r (%s); not using it', movie_id, record.get('name'),
                     record.get('year'),
                     mapping.hint(hints, mapping.TITLE_KEYS),
                     mapping.hint_year(hints))
            continue
        item = movie_to_item(record, identifier, translations, movie_id)
        item['score'] = 100
        return [item]

    query = mapping.clean_title(mapping.hint(hints, mapping.TITLE_KEYS))
    if not query and config.match_by_filename:
        query = query_from_file(mapping.hint(hints, mapping.FILE_KEYS))
    if not query:
        return []
    from .series import match_scores
    year = mapping.hint_year(hints)
    results, trusted = search(query, year)
    scores = match_scores(results, query, year, trusted)
    items = []
    for row, score in zip(results, scores):
        item = row_to_item(row, identifier, score)
        if item:
            items.append(item)
    return items
