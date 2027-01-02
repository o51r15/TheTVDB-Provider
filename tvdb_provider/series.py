"""The TV provider.

Every show response carries a `SeasonType` array listing the TheTVDB
orders that show has. Plex puts those in the show's Edit -> Advanced ->
Episode ordering menu, and sends the one chosen back as `episodeOrder`
on the show request. Nothing chosen means aired order.

After that first request Plex fetches seasons and episodes by key alone,
with no order attached, so the order is part of the key:
    show-<seriesId>                        e.g. show-78874
    season-<seriesId>-<order>-<seasonNo>   e.g. season-78874-dvd-1
    ep-<episodeId>-<order>                 e.g. ep-297999-dvd

Keys without an order (v1.0.0's format) still parse, and are served in
aired order.

Movies are a second provider from the same server, at /tvdb/movies with
their own identifier (see movies.py and make_tv_provider), under
movie-<movieId> keys.
"""
import itertools
import logging
import re
from concurrent.futures import ThreadPoolExecutor
import unicodedata
from datetime import date

from flask import Blueprint, jsonify, make_response, request

from .config import config, truthy
from . import enrich, fanart, locale, mapping, movies, plexmeta, tmdbmeta, tvdb

log = logging.getLogger(__name__)

SHOW, SEASON, EPISODE = 2, 3, 4


# --------------------------------------------------------------- keys / guids

def show_key(series_id):
    return 'show-%s' % mapping.safe_rating_key(series_id)


def season_key(series_id, season_no, key_order=None):
    if key_order:
        return 'season-%s-%s-%s' % (mapping.safe_rating_key(series_id),
                                    key_order, season_no)
    return 'season-%s-%s' % (mapping.safe_rating_key(series_id), season_no)


def episode_key(episode_id, key_order=None):
    if key_order:
        return 'ep-%s-%s' % (mapping.safe_rating_key(episode_id), key_order)
    return 'ep-%s' % mapping.safe_rating_key(episode_id)


def remote_guids(series_id, record=None):
    """A show's Guid list: IMDb, TMDB (TV ids, type 12) and TheTVDB.
    See mapping.outside_guids."""
    return mapping.outside_guids(series_id, record, mapping.TMDB_TV, config)


# Season-type slugs are lowercase letters only (official, dvd, absolute,
# alternate, regional, altdvd, alttwo, default), which is what lets an
# ordered key be told apart from a plain one.
ORDERED_SEASON_RE = re.compile(r'^season-(\d+)-([a-z]+)-(\d+)$')
ORDERED_EPISODE_RE = re.compile(r'^ep-(\d+)-([a-z]+)$')


def parse_key(rating_key):
    """-> (kind, series_id|episode_id, season_no|None, order|None)

    order is None for a key without one.

    An unparseable key yields (None, None, None) so the route can 404.
    Validating the season segment matters: 'season-121361' with no season
    number would otherwise rpartition into series_id='' and season='121361',
    look up series '', and answer with a ratingKey Plex never asked for -
    which Plex discards silently.
    """
    rating_key = mapping.text_of(rating_key)
    found = ORDERED_SEASON_RE.match(rating_key)
    if found:
        return 'season', found.group(1), int(found.group(3)), found.group(2)
    found = ORDERED_EPISODE_RE.match(rating_key)
    if found:
        return 'episode', found.group(1), None, found.group(2)
    if rating_key.startswith('season-'):
        rest = rating_key[len('season-'):]
        series_id, _, season_no = rest.rpartition('-')
        if not series_id or not season_no.isdigit():
            return None, None, None, None
        return 'season', series_id, int(season_no), None
    if rating_key.startswith('show-'):
        ident = rating_key[len('show-'):]
        return ('show', ident, None, None) if ident else NO_KEY
    if rating_key.startswith('ep-'):
        ident = rating_key[len('ep-'):]
        return ('episode', ident, None, None) if ident else NO_KEY
    return NO_KEY


NO_KEY = (None, None, None, None)


# ------------------------------------------------------------------- ordering

# Served when Plex names no order. TheTVDB calls aired order 'official'.
DEFAULT_ORDER = 'official'


# Plex's own ids for TheTVDB orders are tvdbAiring / tvdbDvd / tvdbAbsolute
# (its docs example and its own provider's episodeOrder=tvdbAiring), so the
# SeasonType ids follow that form. Plain TheTVDB slugs are accepted too.
def to_plex_order(slug):
    if slug == 'official':
        return 'tvdbAiring'
    return 'tvdb%s' % slug.capitalize()


def from_plex_order(value):
    """A Plex episodeOrder value -> TheTVDB slug, or None if it is not
    one of ours (tmdbAiring, say)."""
    value = mapping.text_of(value).strip()
    low = value.lower()
    if low in ('tvdbairing', 'aired', 'official'):
        return 'official'
    if low.startswith('tvdb') and low[4:].isalpha():
        return low[4:]
    if low.isalpha():
        return low
    return None


def is_tvdb_order(value):
    """Whether a Plex episodeOrder value names one of TheTVDB's orders,
    as this provider lists them (tvdbAiring, tvdbDvd, ...), and not
    another agent's (tmdbAiring)."""
    low = mapping.text_of(value).strip().lower()
    return low.startswith('tvdb') or low in ('aired', 'official')


def requested_order(source):
    """The order Plex asked for, under either spelling, or None.

    Plex's docs call the parameter `episodeOrdering`; its endpoint
    reference and its own provider use `episodeOrder`. Both are read until
    a server log shows which one actually arrives.
    """
    if not hasattr(source, 'get'):
        return None
    for name in ('episodeOrder', 'episodeOrdering'):
        value = source.get(name)
        if value not in (None, ''):
            return value
    return None


def offered_orders(extended):
    """-> [(slug, label)] for the season types this series has seasons in,
    aired first."""
    seen = {}
    rows = (extended or {}).get('seasons') or []
    for row in rows:
        kind = row.get('type') if isinstance(row, dict) else None
        if not isinstance(kind, dict):
            continue
        slug = mapping.text_of(kind.get('type')).lower()
        if not slug.isalpha() or slug in seen:
            continue
        label = mapping.text_of(kind.get('alternateName')
                                or kind.get('name') or slug)
        seen[slug] = (kind.get('id') or 99, label)
    ordered = sorted(seen.items(),
                     key=lambda kv: (kv[0] != 'official', kv[1][0]))
    return [(slug, label) for slug, (_, label) in ordered]


def released_episode_ids(series_id, today=None):
    """Ids of the regular (non-special) aired-order episodes already out.

    Specials are left out because orders group them differently, and
    episodes with no air date or one in the future are left out because
    no other order can be expected to have them yet.
    """
    today = today or date.today().isoformat()
    out = set()
    for ep in tvdb.series_episodes(series_id, DEFAULT_ORDER) or []:
        if not isinstance(ep, dict) or ep.get('seasonNumber') == 0:
            continue
        aired = mapping.date_of(ep)
        if aired and aired <= today and ep.get('id') is not None:
            out.add(mapping.text_of(ep['id']))
    return out


def playable_orders(series_id, extended):
    """offered_orders, minus the orders that would lose episodes.

    An order with no episodes is never listed. TheTVDB can carry season
    rows for an order with nothing in them (AEW Dynamite has DVD seasons
    and no DVD episodes), and picking it hands Plex a show with no seasons.

    With TVDB_FULL_ORDERS_ONLY on, an order is also dropped unless it
    contains every released aired episode. Abby's DVD order on TheTVDB
    stops two episodes short, so picking it left those files with no
    metadata. Off (the default) lists partial orders too.

    Aired is kept regardless: it is the default and has the fallback.
    Episode lists are cached for a day, so the checks are cheap after the
    first request.
    """
    out, released = [], None
    for slug, label in offered_orders(extended):
        if slug == DEFAULT_ORDER:
            out.append((slug, label))
            continue
        before = tvdb.failures()
        rows = tvdb.series_episodes(series_id, slug)
        if rows is None and tvdb.failures() > before:
            # TheTVDB didn't answer for this order, which isn't the same
            # as the order being empty. It stays listed: dropped, a show
            # set to it answered "no seasons" for one timeout, and Plex
            # takes that as final. And the show itself is still whole, so
            # this doesn't count against it (tvdb.forgive): a show isn't
            # refused because one of its other orders won't load. Asked
            # for in that order, its seasons answer 503 on their own.
            tvdb.forgive(before)
            out.append((slug, label))
            continue
        if not rows:
            continue
        if config.full_orders_only:
            if released is None:
                released = released_episode_ids(series_id)
            have = {mapping.text_of(r.get('id')) for r in rows
                    if isinstance(r, dict)}
            missing = released - have
            if missing:
                log.debug('series %s: %r order is missing %d released '
                          'episode(s); not listed', series_id, slug,
                          len(missing))
                continue
        out.append((slug, label))
    return out


def season_type_block(extended, series_id=None):
    """The SeasonType array Plex reads to fill its episode-ordering menu."""
    out = []
    orders = (playable_orders(series_id, extended) if series_id
              else offered_orders(extended))
    for slug, label in orders:
        tag = label[:-len(' Order')] if label.endswith(' Order') else label
        out.append({'id': to_plex_order(slug), 'source': 'tvdb',
                    'tag': tag, 'title': '%s (%s)' % (config.title, label)})
    return out


def ordered_episodes(series_id, order, fallback=True):
    """Episodes of a series in the wanted order, or None on failure.

    Falls back to the series' default order when the requested one holds
    nothing: TheTVDB's own note is that "episodes don't have to exist
    within every season type", and an empty season is read by Plex as
    authoritative rather than as something to retry.

    Titles and overviews come in the request's language where TheTVDB has
    them; see translate_episodes.
    """
    used = order
    rows = tvdb.series_episodes(series_id, order)
    if rows is None:
        return None
    if not rows:
        if not (fallback and config.order_fallback and order != 'default'):
            return []
        log.info('series %s has no episodes in %r order; using default',
                 series_id, order)
        used = 'default'
        rows = tvdb.series_episodes(series_id, used)
        if not rows:
            return rows
    return translate_episodes(series_id, used, rows)


def translate_episodes(series_id, order, rows):
    """rows with name and overview in the request's language.

    TheTVDB's /episodes/{type}/{lang} list is the same list in the same
    order, with name null and overview "" where there is no translation.
    Each field is taken from the first language that has it, else left as
    the base list has it. Numbers, ids and dates always come from the base
    list, which is in the show's original language. So the languages are
    tried only up to the original one: from there on the base list is the
    answer, and a Japanese library keeps an anime's Japanese titles rather
    than taking the English fallback. Returns copies; the cached rows are
    shared.
    """
    base = tvdb.series(series_id)
    original = base.get('originalLanguage') if isinstance(base, dict) \
        else None
    wanted = []
    for lang in locale.request_languages():
        if lang == original:
            break
        wanted.append(lang)
    if not wanted:
        return rows
    ids = [row.get('id') for row in rows if isinstance(row, dict)]
    texts = {}
    for lang in wanted:
        for row in tvdb.series_episodes(series_id, order, lang=lang) or []:
            if not isinstance(row, dict) or row.get('id') is None:
                continue
            entry = texts.setdefault(row['id'], {})
            for field in ('name', 'overview'):
                value = row.get(field)
                if field not in entry and isinstance(value, str) and \
                        value.strip():
                    entry[field] = value
        if all(len(texts.get(i, ())) == 2 for i in ids):
            break
    out = []
    for row in rows:
        found = texts.get(row.get('id')) if isinstance(row, dict) else None
        if not found:
            out.append(row)
            continue
        # The base list's name is in the show's original language: Plex's
        # original title, as its own agent sends for an anime's episodes.
        base_name = row.get('name')
        row = dict(row, **found)
        if isinstance(base_name, str) and base_name.strip() and \
                base_name != row.get('name'):
            row['originalName'] = base_name
        out.append(row)
    return out


def episode_numbers(ep, order):
    """-> (season_number, episode_number) as Plex should file it.

    In absolute order TheTVDB returns a continuous number and no
    meaningful season, so everything lands in season 1 - which is what
    absolute ordering means to Plex as well.
    """
    number = ep.get('number')
    if number is None:
        number = ep.get('episodeNumber')
    season_no = ep.get('seasonNumber')
    if order == 'absolute':
        absolute = ep.get('absoluteNumber') or number
        return 1, absolute
    if season_no is None:
        season_no = 1
    return season_no, number


# -------------------------------------------------------------------- mapping

def content_rating(record):
    """The rating for the library's certification country, in Plex's form,
    or None when TheTVDB has none for that country.

    TheTVDB lists one rating per country (Breaking Bad: gbr 18, usa TV-MA).
    Only the library's country counts (the US when Plex sends none).
    Before 1.4 the show's own country, the US, then whatever came first
    were tried in turn, so a US library could show Ocean's Eleven as
    br/12; a rating from another country is worse than none. Plex writes
    US ratings bare and every other country's with a prefix: TV-MA, gb/18,
    de/16.
    """
    country = locale.request_country()
    for r in record.get('contentRatings') or []:
        if isinstance(r, dict) and r.get('name') and \
                mapping.text_of(r.get('country')).lower() == country:
            prefix = locale.COUNTRY_ALPHA2.get(country)
            if country == 'usa' or not prefix:
                return r['name']
            return '%s/%s' % (prefix, r['name'])
    return None


# TheTVDB company types: 1 Network, 2 Studio, 3 Production Company.
NETWORK, STUDIO, PRODUCTION = 1, 2, 3


def _companies(record):
    rows = record.get('companies') if isinstance(record, dict) else None
    return [c for c in rows if isinstance(c, dict) and c.get('name')] \
        if isinstance(rows, list) else []


def _company_type(company):
    kind = company.get('companyType')
    return kind.get('companyTypeId') if isinstance(kind, dict) else None


def show_network(record):
    """The show's original network, else the first network listed."""
    network = record.get('originalNetwork') if isinstance(record, dict) \
        else None
    if isinstance(network, dict) and network.get('name'):
        return mapping.text_of(network['name'])
    for company in _companies(record):
        if _company_type(company) == NETWORK:
            return mapping.text_of(company['name'])
    return ''


def show_studio(record):
    """Who made the show, as Plex's studio: TheTVDB's studio, else its
    main production company. Plex's own agent shows the maker (TRIGGER
    for Kill la Kill); before 1.5.0 this sent the network (MBS)."""
    companies = _companies(record)
    for wanted in ((STUDIO, None), (PRODUCTION, STUDIO),
                   (PRODUCTION, None)):
        for company in companies:
            if _company_type(company) != wanted[0]:
                continue
            if wanted[1] and company.get('primaryCompanyType') != wanted[1]:
                continue
            return mapping.text_of(company['name'])
    return ''


def show_country(record):
    """The show's country of origin as an English name, or ''."""
    code = mapping.text_of((record or {}).get('originalCountry')).lower()
    if not code:
        return ''
    # A tag the item can go without: TheTVDB's list of country names not
    # loading isn't a reason to refuse the show (tvdb.forgive).
    before = tvdb.failures()
    names = tvdb.country_names()
    tvdb.forgive(before)
    return mapping.country_tag(names.get(code, ''))


def series_to_show(series, identifier, extended=None, translations=None,
                   order=None):
    series_id = series.get('id')
    rating_key = show_key(series_id)
    record = extended if isinstance(extended, dict) else series
    title = mapping.translated(record, translations, 'name') or ''

    item = {
        'ratingKey': rating_key,
        'key': '/library/metadata/%s' % rating_key,
        'guid': '%s://show/%s' % (identifier, rating_key),
        'type': 'show',
        'title': title,
    }
    # TheTVDB's base record is in the show's original language.
    original = mapping.text_of(record.get('name')).strip()
    if original and original != title:
        item['originalTitle'] = original
    # The extended record carries remoteIds; the base one doesn't, so a
    # show served from it gets TheTVDB's own id only.
    guids = remote_guids(series_id, record)
    if guids:
        item['Guid'] = guids

    overview = mapping.translated(record, translations, 'overview')
    if overview:
        item['summary'] = overview

    year = mapping.year_of(record)
    if year:
        item['year'] = year
    aired = mapping.date_of(record)
    if aired:
        item['originallyAvailableAt'] = aired

    status = record.get('status')
    if isinstance(status, dict) and status.get('name'):
        item['status'] = status['name']

    runtime = record.get('averageRuntime') or record.get('runtime')
    if isinstance(runtime, int) and runtime > 0:
        item['duration'] = runtime * 60000

    rating = content_rating(record)
    if rating:
        item['contentRating'] = rating

    network = show_network(record)
    studio = show_studio(record) or network
    if studio:
        item['studio'] = studio
    country = show_country(record)
    if country:
        item['Country'] = [{'tag': country}]

    genres = mapping.tags_from(record, 'genres')
    if genres:
        item['Genre'] = genres
    item.update(mapping.people_by_job(record))
    if item.get('Role'):
        enrich.fill_cast('show', record, item['Role'])

    theme = enrich.theme(series_id) or tvdb.theme_url(series_id)
    if theme:
        item['theme'] = theme
    found = enrich.ratings('show', series_id, record)
    if found:
        item['Rating'] = found
    tagline = enrich.tagline('show', record)
    if tagline:
        item['tagline'] = tagline

    images = mapping.images_for(record, title) + \
        fanart.show_images(series_id, title)
    if images:
        item['Image'] = images
        for img in images:
            if img['type'] == 'coverPoster' and 'thumb' not in item:
                item['thumb'] = img['url']
            if img['type'] == 'background' and 'art' not in item:
                item['art'] = img['url']

    collections = []
    if config.collections_from_networks and (network or studio):
        collections.append({'tag': network or studio})
    if config.collections_from_genres:
        collections.extend(genres)
    if collections:
        item['Collection'] = collections

    # Useful for debugging a mismatched library: the order actually served.
    if order:
        item['slug'] = mapping.text_of(record.get('slug'))
    types = season_type_block(extended or series, series_id)
    if types:
        item['SeasonType'] = types
    return item


def season_title(season_no, text=None):
    """A season's title: TheTVDB's name for it, else "Specials" for
    season 0, else "Season N". Plain "Season N" with TVDB_SEASON_TITLES
    off."""
    if not config.season_titles:
        return 'Season %s' % season_no
    name = (text or {}).get('name')
    if name:
        return name
    return 'Specials' if int(season_no) == 0 else 'Season %s' % season_no


def make_season(series, season_no, identifier, episode_count=None,
                series_id=None, posters=None, key_order=None, text=None):
    # The caller passes the id from the requested key so the response
    # echoes the ratingKey Plex asked for; rebuilding it from the record
    # would produce a different key on any alias or redirect, and Plex
    # discards a response whose key it did not request.
    if series_id is None:
        series_id = series.get('id')
    rating_key = season_key(series_id, season_no, key_order)
    parent_rk = show_key(series_id)
    series_title = mapping.text_of(series.get('name'))

    item = {
        'ratingKey': rating_key,
        'key': '/library/metadata/%s' % rating_key,
        'guid': '%s://season/%s' % (identifier, rating_key),
        'type': 'season',
        'title': season_title(season_no, text),
        'index': int(season_no),
        'parentRatingKey': parent_rk,
        'parentKey': '/library/metadata/%s' % parent_rk,
        'parentGuid': '%s://show/%s' % (identifier, parent_rk),
        'parentTitle': series_title,
        'parentType': 'show',
    }
    if config.season_titles and (text or {}).get('overview'):
        item['summary'] = text['overview']
    season_id = season_ids(series_id, key_order).get(int(season_no))
    if season_id and config.guid_tvdb:
        item['Guid'] = [{'id': 'tvdb://%s' % season_id}]
    if episode_count is not None:
        item['leafCount'] = episode_count
    # Only posters the caller already language-ranked. Taking
    # series['image'] directly is how Arabic and Bulgarian posters reached
    # a library whose shows had English ones: the base field carries no
    # language, so it bypassed the filter entirely.
    #
    # Seasons used to get a bare `thumb` and no Image array, and every
    # season in the test library showed its show's poster, with the season
    # posters only listed under Edit. Shows and episodes, which do send an
    # Image array, had theirs applied.
    #
    # Posters only. fanart.tv's season "background" is its seasonthumb, a
    # 500x281 thumbnail; as the first background here Plex would make it
    # the season's backdrop in place of the show's. It's only on /images,
    # where it's offered rather than applied.
    images = [img for img in
              season_images(series_id, season_no, key_order, posters)
              if img['type'] == 'coverPoster']
    if images:
        item['Image'] = images
        item['thumb'] = images[0]['url']
    return item


def season_images(series_id, season_no, order, posters):
    """A season's art: its TheTVDB posters (already ranked, best first),
    then fanart.tv's season art in aired order only - fanart.tv numbers
    seasons the way aired order does, so in another order its art would
    belong to a different season. /images sends all of it; the season
    itself carries the posters."""
    if isinstance(posters, str):
        posters = [posters]
    art = [{'type': 'coverPoster', 'url': url, 'alt': ''}
           for url in (posters or []) if url]
    if (order or DEFAULT_ORDER) == DEFAULT_ORDER:
        art += fanart.season_images(series_id, season_no)
    return art


def episode_to_item(ep, identifier, order, series=None, translations=None,
                    key_order=None):
    episode_id = ep.get('id')
    rating_key = episode_key(episode_id, key_order)
    series_id = ep.get('seriesId') or (series or {}).get('id')
    season_no, number = episode_numbers(ep, order)

    parent_rk = season_key(series_id, season_no, key_order)
    grandparent_rk = show_key(series_id)

    item = {
        'ratingKey': rating_key,
        'key': '/library/metadata/%s' % rating_key,
        'guid': '%s://episode/%s' % (identifier, rating_key),
        'type': 'episode',
        'title': mapping.translated(ep, translations, 'name') or '',
        'parentRatingKey': parent_rk,
        'parentKey': '/library/metadata/%s' % parent_rk,
        'parentGuid': '%s://season/%s' % (identifier, parent_rk),
        'parentIndex': int(season_no),
        'parentType': 'season',
        'grandparentRatingKey': grandparent_rk,
        'grandparentKey': '/library/metadata/%s' % grandparent_rk,
        'grandparentGuid': '%s://show/%s' % (identifier, grandparent_rk),
        'grandparentType': 'show',
    }
    if number is not None:
        item['index'] = int(number)
    if series and series.get('name'):
        item['grandparentTitle'] = mapping.text_of(series['name'])

    overview = mapping.translated(ep, translations, 'overview')
    if overview:
        item['summary'] = overview
    aired = mapping.date_of(ep)
    if aired:
        item['originallyAvailableAt'] = aired
        if aired[:4].isdigit():
            item['year'] = int(aired[:4])

    runtime = ep.get('runtime')
    if isinstance(runtime, int) and runtime > 0:
        item['duration'] = runtime * 60000

    absolute = ep.get('absoluteNumber')
    if isinstance(absolute, int) and absolute > 0:
        item['absoluteIndex'] = absolute

    # The episode's own ids (tvdb://, and imdb:// when the episode's full
    # record is at hand) for Trakt, Kometa and the like.
    guids = mapping.outside_guids(episode_id, ep, None)
    if guids:
        item['Guid'] = guids

    original = ep.get('originalName')
    if isinstance(original, str) and original.strip() and \
            original != item['title']:
        item['originalTitle'] = original

    people = mapping.people_by_job(ep)
    if config.episode_main_cast and config.include_cast and series_id:
        regulars = main_cast(series_id)
        names = {m['tag'] for m in regulars}
        people['Role'] = regulars + [r for r in people.get('Role', [])
                                     if r['tag'] not in names]
        if not people['Role']:
            del people['Role']
        for n, role in enumerate(people.get('Role', []), 1):
            role['order'] = n
    item.update(people)

    # TMDB numbers episodes in aired order only.
    if (order or DEFAULT_ORDER) in (DEFAULT_ORDER, 'default') and series_id:
        found = enrich.episode_rating(tvdb.series_extended(series_id),
                                      season_no, number)
        if found:
            item['Rating'] = found

    art = episode_art(ep, item['title'])
    if art:
        item['thumb'] = art[0]['url']
        item['Image'] = art
    return item


def main_cast(series_id):
    """The show's main cast (TheTVDB's featured actors), as Plex Role
    entries, for every episode. Copies: callers renumber them."""
    extended = tvdb.series_extended(series_id)
    chars = [c for c in (extended or {}).get('characters') or []
             if isinstance(c, dict) and c.get('isFeatured') and
             (c.get('peopleType') or 'Actor') == 'Actor']
    chars.sort(key=lambda c: (c.get('sort') or 999))
    return [dict(r) for r in
            mapping.people_by_job({'characters': chars}).get('Role', [])]


def episode_art(ep, title=''):
    """An episode's still as Plex's Image array: one snapshot, the type
    Plex's provider docs name for episodes.

    The episode metadata always sent it this way, but /images ran the
    episode through the show artwork mapping, which calls a record's
    `image` a coverPoster - so the same picture had two types depending
    on which endpoint Plex asked. Both now use this.
    """
    if not isinstance(ep, dict):
        return []
    still = mapping._image_url(ep.get('image'))
    if not still:
        return []
    return [{'type': 'snapshot', 'url': still, 'alt': title or ''}]


# ------------------------------------------------------------------- plumbing

def container(items, identifier, offset=0, total=None):
    items = items if isinstance(items, list) else [items]
    return jsonify({'MediaContainer': {
        'identifier': identifier,
        'size': len(items),
        'totalSize': len(items) if total is None else total,
        'offset': offset,
        'Metadata': items,
    }})


def paging():
    """Plex sends X-Plex-Container-Start/Size as QUERY PARAMETERS on GETs,
    not only as headers. Reading headers alone makes every children page
    return the same slice, and Plex will walk offsets 0..580 receiving
    identical bodies without ever complaining."""
    def _int(name, default):
        raw = request.args.get(name)
        if raw is None:
            raw = request.headers.get(name)
        try:
            return int(raw)
        except (TypeError, ValueError):
            return default

    start = max(0, _int('X-Plex-Container-Start', 0))
    size = _int('X-Plex-Container-Size', config.max_results)
    # max(0, ...): Plex sends Size=0 to read totalSize cheaply, and
    # clamping that to 1 returns an item it did not ask for.
    return start, max(0, min(size, config.max_page_size))


def with_people(rows):
    """rows with each episode's people, when TVDB_EPISODE_PEOPLE is on.

    Episode lists carry no people; each episode's extended record does.
    Plex refreshes a show from these lists without fetching each episode,
    so this is the only way guest stars, directors and writers reach it on
    a show refresh. One call per episode in the page, cached for a day. A
    failed call leaves that episode without people, never fails the list.
    Returns copies; the cached rows are shared.
    """
    if not config.episode_people:
        return rows

    def one(row):
        if isinstance(row, dict) and row.get('id') is not None \
                and 'characters' not in row:
            ext = tvdb.episode_extended(row['id'],
                                        ttl=config.episode_cache_ttl)
            if isinstance(ext, dict):
                extra = {k: ext[k] for k in ('characters', 'remoteIds')
                         if isinstance(ext.get(k), list)}
                if extra:
                    row = dict(row, **extra)
        return row
    # Eight at a time: a 60-episode season one by one took longer than
    # Plex waits for an answer (about 90 seconds) on a cold cache.
    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(one, rows))


def children_block(items):
    """Plex wants Children as a CONTAINER, not a bare array.

    A list fails the *whole* response with
    'failed to parse JSON response: object expected at 1:NN', NN being the
    byte offset of the offending '[' - so every season match is discarded
    and no episode can ever bind.
    """
    return {'size': len(items), 'Metadata': items}


def wants_children():
    # One truthy definition everywhere. Two that disagreed about 'True'
    # meant includeChildren was honoured on one route and ignored on
    # another, and a season returned without children binds nothing.
    return truthy(request.args.get('includeChildren'))


def season_artwork(series_id, order):
    """season number -> poster URLs, best first, for the order being served.

    Two details matter. The extended record's `seasons` array is **per
    season type**, so a DVD-ordered library must read the dvd rows or it
    numbers posters against the aired seasons. And season artwork (type 7)
    carries a `seasonId`, so posters can be language-ranked per season
    rather than falling back to the series image - which is what was
    happening when wrong-language posters appeared.
    """
    extended = tvdb.series_extended(series_id)
    if not isinstance(extended, dict):
        return {}

    prefer = locale.request_languages()

    ranked = {}
    for art in (extended.get('artworks') or []):
        if not isinstance(art, dict) or art.get('type') != 7:
            continue
        sid = art.get('seasonId')
        url = mapping._image_url(art.get('image'))
        if not sid or not url:
            continue
        rank = (mapping._lang_rank(art.get('language'), prefer),
                -(art.get('score') or 0))
        ranked.setdefault(sid, []).append((rank, url))

    rows = [s for s in (extended.get('seasons') or []) if isinstance(s, dict)]

    def season_type_of(row):
        kind = row.get('type')
        return kind.get('type') if isinstance(kind, dict) else None

    want = None if order == 'default' else order
    matching = [s for s in rows if season_type_of(s) == want] if want else []
    if not matching:
        matching = rows

    out = {}
    for row in matching:
        number = row.get('number')
        if number is None:
            continue
        urls = [url for _, url in sorted(ranked.get(row.get('id')) or [],
                                         key=lambda pair: pair[0])]
        own = mapping._image_url(row.get('image'))
        if own and own not in urls:
            urls.append(own)
        if urls:
            out.setdefault(int(number), [])
            for url in urls:
                if url not in out[int(number)]:
                    out[int(number)].append(url)
    return out


def season_ids(series_id, order):
    """season number -> TheTVDB season id, for the order being served."""
    extended = tvdb.series_extended(series_id) if series_id else None
    if not isinstance(extended, dict):
        return {}
    want = DEFAULT_ORDER if order in (None, 'default') else order
    out = {}
    for row in extended.get('seasons') or []:
        if isinstance(row, dict) and isinstance(row.get('type'), dict) and \
                row['type'].get('type') == want and \
                row.get('number') is not None and row.get('id') is not None:
            out.setdefault(int(row['number']), row['id'])
    return out


def _language_list(value):
    """TheTVDB's nameTranslations / overviewTranslations as a set of codes.

    Seen as a list of codes and as a list holding one comma-joined string
    ("eng,zho,fra"), so both are read.
    """
    if isinstance(value, str):
        value = [value]
    out = set()
    for item in value if isinstance(value, list) else []:
        if isinstance(item, str):
            out.update(code.strip() for code in item.split(',')
                       if code.strip())
    return out


def season_texts(series_id, order, numbers=None):
    """season number -> {'name', 'overview'} in the request's language,
    for the order being served. {} with TVDB_SEASON_TITLES off.

    TheTVDB keeps a name per season and season type ("Murder House",
    "Year Two"), but the season record's own overview is empty: summaries
    live only in its translations. So each season's record is read for
    which languages it has text in, and only those are fetched, in the
    request's language order. A season with no text costs one call; the
    rest one call per language, all cached.

    The base record's name is used only when the show's original language
    is one the request accepts: TheTVDB writes it in that language, so an
    English library would otherwise get a Japanese season name.

    Only seasons of the served type count: season 2 of the DVD order is
    not season 2 of the aired one. `numbers` limits the work to the
    seasons being returned.
    """
    if not config.season_titles:
        return {}
    extended = tvdb.series_extended(series_id)
    if not isinstance(extended, dict):
        return {}
    want = DEFAULT_ORDER if order in (None, 'default') else order
    rows = [s for s in (extended.get('seasons') or [])
            if isinstance(s, dict) and s.get('id') is not None
            and s.get('number') is not None
            and isinstance(s.get('type'), dict)
            and s['type'].get('type') == want]
    if numbers is not None:
        wanted = {int(n) for n in numbers}
        rows = [s for s in rows if int(s['number']) in wanted]
    if not rows:
        return {}
    languages = locale.request_languages()
    original = mapping.text_of(extended.get('originalLanguage'))
    base_ok = bool(original) and original in languages

    def one(row):
        try:
            return texts_of(row)
        except Exception:  # a season title is never worth a failed list
            log.warning('series %s season %s: name and summary skipped',
                        series_id, row.get('number'), exc_info=True)
            return int(row['number']), {}

    def texts_of(row):
        ext = tvdb.season_extended(row['id']) or {}
        have = _language_list(ext.get('nameTranslations')) | \
            _language_list(ext.get('overviewTranslations'))
        text = {}
        for lang in languages:
            if lang not in have:
                continue
            found = tvdb.season_translation(row['id'], lang)
            if not isinstance(found, dict):
                continue
            for field in ('name', 'overview'):
                value = found.get(field)
                if not text.get(field) and isinstance(value, str) and \
                        value.strip():
                    text[field] = value.strip()
            if text.get('name') and text.get('overview'):
                break
        if not text.get('name') and base_ok:
            name = mapping.text_of(row.get('name') or ext.get('name'))
            if name.strip():
                text['name'] = name.strip()
        return int(row['number']), text

    # Eight at a time, like episode people: a show with 30 seasons is 30
    # records from cold.
    with ThreadPoolExecutor(max_workers=8) as pool:
        return {no: text for no, text in pool.map(one, rows) if text}


def seasons_from(episodes, order):
    """Season numbers and their episode counts, from the ordered list."""
    counts = {}
    for ep in episodes:
        season_no, _ = episode_numbers(ep, order)
        if season_no is None:
            continue
        counts[int(season_no)] = counts.get(int(season_no), 0) + 1
    return counts


# --------------------------------------------------------------- the provider

# Where a season match carries the title of its show.
SHOW_TITLE_KEYS = ('parentTitle', 'grandparentTitle', 'showTitle')
SEASON_FOLDER_RE = re.compile(r'^(season\s*\d+|specials|s\d{1,2})$', re.I)
BRACKET_YEAR_RE = re.compile(r'\((19\d{2}|20\d{2})\)')


def show_folder(path):
    """The show's folder out of a file path, or ''.

    'TV\\Firefly (2002)\\Season 1\\x.mkv' -> 'Firefly (2002)': the folder
    above a season folder, else the file's own folder.
    """
    parts = [p for p in re.split(r'[\\/]', mapping.text_of(path)) if p]
    for i in range(len(parts) - 1, 0, -1):
        if SEASON_FOLDER_RE.match(parts[i].strip()):
            return parts[i - 1]
    return parts[-2] if len(parts) >= 2 else ''


# A German specialty: "ä", "ö", "ü" may be written "ae", "oe", "ue", and
# "ß" as "ss". That is where the umlauts come from (the dots began as a
# small "e" written above the vowel), and it is still the accepted
# spelling wherever the letters are unavailable: typewriters, ASCII-only
# systems and, from that time on, many file and folder names. So
# "Loewenzahn" is a valid spelling of TheTVDB's "Löwenzahn", and both are
# the same name. casefold() already reads "ß" as "ss".
UMLAUT_FOLD = str.maketrans({'ä': 'ae', 'ö': 'oe', 'ü': 'ue'})
UMLAUT_PAIR_RE = re.compile(r'ae|oe|ue|ss', re.I)
UMLAUT_OF = {'ae': 'ä', 'oe': 'ö', 'ue': 'ü'}


def _comparable(text):
    """A title reduced to letters and digits, for 'is this the same name'.

    Letters in any script count: Japanese, Korean or Cyrillic titles used
    to reduce to '' here, and '' equalled every other non-Latin name.
    A German umlaut equals its two-letter spelling (see UMLAUT_FOLD).
    """
    text = unicodedata.normalize('NFKC', mapping.text_of(text)).casefold()
    return re.sub(r'[\W_]+', '', text.translate(UMLAUT_FOLD))


TITLE_BREAK_RE = re.compile(r':\s|\s[-\u2013\u2014]\s')


def _without_trailing_tag(text):
    """text without one tag in brackets at its end ("Doctor Who (2005)"
    -> "Doctor Who"), or None when it doesn't end in one. Plain string
    work: the regex this replaces took time in the square of the length
    on a long run of spaces."""
    end = text.rstrip()
    if not end.endswith(')'):
        return None
    start = end.rfind('(', 0, len(end) - 1)
    if start < 0 or ')' in end[start + 1:-1]:
        return None
    return end[:start].rstrip()


def _around_ampersand(text, joiner):
    """text with each "&" and the spaces around it replaced by joiner."""
    parts = text.split('&')
    if len(parts) == 1:
        return text
    last = len(parts) - 1
    return joiner.join(p.rstrip() if i == 0 else
                       p.lstrip() if i == last else p.strip()
                       for i, p in enumerate(parts))
LEADING_ARTICLE_RE = re.compile(r'^\s*(?:the|a|an)\s+', re.I)


def _spellings(text):
    """A name as written, without a leading "The"/"A"/"An", and with "&"
    read as "and": Plex folders write "Fall Guy" and "Captain Caveman &
    Son" for TheTVDB's "The Fall Guy" and "Captain Caveman and Son"."""
    text = mapping.text_of(text)
    anded = _around_ampersand(text, ' and ')
    return {text, anded, LEADING_ARTICLE_RE.sub('', text),
            LEADING_ARTICLE_RE.sub('', anded)}


def name_forms(text):
    """The comparable forms of a name: as it is, and without a trailing
    tag like "(2005)" or "(US)". TheTVDB adds those to tell shows with the
    same name apart ("Doctor Who (2005)", "Magic Knight Rayearth (2026)"),
    while Plex usually has the bare title. The year is checked apart.
    Each also without a leading article and with "&" as "and"."""
    forms = set()
    for spelling in _spellings(text):
        forms.add(_comparable(spelling))
        bare = _without_trailing_tag(spelling)
        while bare is not None:
            forms.add(_comparable(bare))
            bare = _without_trailing_tag(bare)
    forms.discard('')
    return forms


def wanted_forms(query):
    """The forms a query is looked for in (see name_forms): a set, empty
    when the query has nothing comparable in it."""
    out = {_comparable(s) for s in _spellings(query)}
    out.discard('')
    return out


def is_named(wanted, name):
    """Is `name` one of the names `wanted` (from wanted_forms) stands for?"""
    return bool(wanted) and bool(wanted & name_forms(name))


def _as_written(text):
    """name_forms without the article and "&" spellings."""
    text = mapping.text_of(text)
    forms = {_comparable(text)}
    text = _without_trailing_tag(text)
    while text is not None:
        forms.add(_comparable(text))
        text = _without_trailing_tag(text)
    forms.discard('')
    return forms


def named_as_written(query, name):
    """Named exactly as the query is written, not only once a leading
    article is added or dropped or "&" read as "and"."""
    wanted = _as_written(query)
    return bool(wanted) and bool(wanted & _as_written(name))


def row_names(row):
    """Every name a search row goes by: its name, translations, aliases."""
    names = [row.get('name')]
    if isinstance(row.get('translations'), dict):
        names += list(row['translations'].values())
    if isinstance(row.get('aliases'), list):
        names += row['aliases']
    return [n for n in names if n]


def year_bucket(row, year):
    """0 within a year of the asked year (or no year asked), 1 when
    TheTVDB has no year, 2 further out. The same lines match_scores
    draws, so ranking never puts a row it scores lower ahead."""
    if not year:
        return 0
    found = _row_year(row)
    if found is None:
        return 1
    return 0 if abs(found - int(year)) <= 1 else 2


def _year_distance(row, year):
    found = _row_year(row)
    if not year or found is None:
        return 99
    return abs(found - int(year))


def umlaut_spellings(query, limit=4):
    """A title with its written-out German umlauts put back, for searching:
    "Loewenzahn" -> "Löwenzahn". At most `limit` spellings, likeliest
    first; [] when the title has nothing to put back.

    Not every "ae", "oe", "ue" is an umlaut. Left alone: a pair that ends
    a word ("Blue", "Joe"), "ue" after q, a or e ("Quelle", "Mauer",
    "Feuer"), and "-ael" ending a word ("Michael"). What is left can still
    be wrong ("Duell"), which only costs a search that finds nothing: the
    result is compared with the title like any other.

    "ss" is its own case, because far more titles have a real "ss" than
    one standing in for "ß": the umlauts alone are tried before the
    spelling with "ß" as well. With two or three umlauts, the spellings
    with only some of them put back follow ("Duell der Maenner").
    """
    umlauts, eszetts = [], []
    for found in UMLAUT_PAIR_RE.finditer(query):
        at, pair = found.start(), found.group().lower()
        before = query[at - 1].lower() if at else ''
        after = query[at + 2:at + 4]
        if pair == 'ss':
            if before.isalpha():        # no word starts with "ß"
                eszetts.append((at, 'ß'))
            continue
        if not after[:1].isalpha():
            continue
        if pair == 'ue' and before in ('q', 'a', 'e', 'ä'):
            continue
        if pair == 'ae' and after[:1].lower() == 'l' and \
                not after[1:2].isalpha():
            continue
        umlaut = UMLAUT_OF[pair]
        umlauts.append((at, umlaut.upper() if found.group()[0].isupper()
                        else umlaut))

    def spelled(places):
        # Built in one pass. Cutting the title open again for every pair
        # copied all of it each time, which took time in the square of
        # the number of pairs (9 seconds for 80,000 of them).
        parts, last = [], 0
        for at, letter in sorted(places):
            parts.append(query[last:at])
            parts.append(letter)
            last = at + 2
        parts.append(query[last:])
        return ''.join(parts)

    out = []
    for places in [umlauts, umlauts + eszetts] + [
            list(some) for size in (2, 1) if size < len(umlauts) <= 3
            for some in itertools.combinations(umlauts, size)]:
        text = spelled(places)
        if text != query and text not in out:
            out.append(text)
    return out[:limit]


def _title_parts(query):
    """The pieces of a long title, most specific first: "Star Wars:
    Episode VII - The Force Awakens" -> The Force Awakens, then Star Wars
    (an "Episode ..." or "Part ..." piece on its own is skipped). TheTVDB
    has that film as "Star Wars: The Force Awakens" and finds nothing for
    the full Plex title."""
    pieces = [p.strip() for p in TITLE_BREAK_RE.split(query) if p.strip()]
    if len(pieces) < 2:
        return []
    return [p for p in reversed(pieces)
            if len(p) >= 3 and not re.match(r'^(episode|part|vol(ume)?)\b',
                                            p, re.I)]


def title_search(query, year=None, kind='series'):
    """(search rows for a title, best first; the indexes of rows found by
    searching a piece of the title, which count as named). Shows and
    movies alike.

    TheTVDB's year filter is exact, and a title's year there is often a
    year off from Plex's (House: Plex 1985, TheTVDB 1986; a folder says
    "Avatar - The Last Airbender (2023)" for TheTVDB's 2024 show), while a
    fuzzy search for the title still fills the page with other titles
    from the asked year. So when the asked year has nothing of that name,
    the years either side are tried, then no year at all.

    TheTVDB's search also misses titles it has: "The Fresh Prince of
    Bel-Air" finds nothing where "Fresh Prince of Bel-Air" finds it, and
    "The Girl Who Kicked the Hornet's Nest" nothing where "The Girl Who
    Kicked the Hornet's" finds it. With still nothing named, the title is
    searched with its German umlauts put back ("Loewenzahn" as
    "Löwenzahn", see umlaut_spellings), without its leading article,
    then without its last one, two, three words, and only a title whose
    name is the whole query counts.
    A long title that finds nothing at all is tried in pieces (the part
    after a colon or dash first), keeping only rows whose name contains
    every piece and, with a year, are within a year of it.
    """
    wanted = wanted_forms(query)

    def named(row):
        return isinstance(row, dict) and \
            any(is_named(wanted, n) for n in row_names(row))

    failed_before = tvdb.failures()

    def find(text, at=None):
        if tvdb.failures() > failed_before:
            # TheTVDB didn't answer a search. The other years and
            # spellings would each wait out their retries too (one show
            # match took 28 s and 12 calls to a TheTVDB that was down),
            # and the match is answered 503 whatever they find.
            return []
        rows = tvdb.search(text, year=at, kind=kind) if at else \
            tvdb.search(text, kind=kind)
        return [r for r in rows if isinstance(r, dict)]

    def as_written(row):
        return any(named_as_written(query, n) for n in row_names(row))

    rows = find(query, year)
    # Widened unless the asked year has a title named exactly so: one
    # named only with an article added ("The Ghost Game" for "Ghost
    # Game") may be another title.
    if year and not any(as_written(r) for r in rows):
        near = []
        for other in (int(year) - 1, int(year) + 1):
            near += [r for r in find(query, str(other)) if as_written(r)]
        anyyear = find(query) if not near or not rows else []
        if not near:
            # Also a title of that name with no year on TheTVDB, which no
            # year search can find.
            near = [r for r in anyyear
                    if named(r) and year_bucket(r, year) < 2]
        # The rest of the unfiltered search after the asked year's rows:
        # a title of that name further out still lists in Fix Match, and a
        # folder year that is simply wrong doesn't cost the whole search.
        rows = near + rows + anyyear
    if not any(named(r) for r in rows):
        # TheTVDB finds "Löwenzahn" for neither "Loewenzahn" nor a part
        # of it, so the umlauts are put back first.
        variants = umlaut_spellings(query)
        bare = LEADING_ARTICLE_RE.sub('', query)
        if bare != query and len(bare) >= 3:
            variants.append(bare)
        if '&' in query:
            # TheTVDB finds nothing for "Sex&Drugs&Rock&Roll" or with
            # "and"; with spaces it finds the show.
            variants += [_around_ampersand(query, ' and ').strip(),
                         _around_ampersand(query, ' ').strip()]
        words = query.split()
        variants += [' '.join(words[:-cut]) for cut in (1, 2, 3)
                     if len(words) - cut >= 2]
        for text in variants:
            found = [r for r in find(text) if named(r)]
            if found:
                rows = found + rows
                break
    trusted_ids = set()
    if not rows:
        pieces = _title_parts(query)
        every = [_comparable(p) for p in pieces]
        for piece in pieces:
            # A title counts only if its name holds every piece: "Marine:
            # Earning the Title" searched as "Marine" found Marine Life.
            found = [r for r in find(piece)
                     if all(w and w in _comparable(r.get('name'))
                            for w in every) and
                     (not year or _year_distance(r, year) <= 1)]
            if found:
                rows = found
                trusted_ids = {id(r) for r in found}
                break
    seen, unique = set(), []
    for row in rows:
        key = mapping.text_of(row.get('tvdb_id') or row.get('id'))
        if key and key not in seen:
            seen.add(key)
            unique.append(row)
    ranked = rank_by_title(unique, query, year)
    return ranked, {i for i, r in enumerate(ranked) if id(r) in trusted_ids}


def rank_by_title(rows, query, year):
    """Search rows with the ones named like the query first.

    TheTVDB ranks by popularity, so "Magic Knight Rayearth" comes back
    with the 1997 OVA "Rayearth" ahead of both series of that name, and
    Plex's automatic match takes the top result. Named rows first; among
    them within a year of the asked year, then with no year, then further
    out (match_scores' lines; ranking by the exact year only put
    "Avatar: The Last Airbender" (2005) ahead of the 2024 show a folder
    called "(2023)" meant, and capped the right one at 60); a row's own
    name ahead of a translation or alias; the nearer year; otherwise
    TheTVDB's order.
    """
    wanted = wanted_forms(query)
    rows = [r for r in rows if isinstance(r, dict)]
    order = {id(r): i for i, r in enumerate(rows)}
    try:
        languages = locale.request_languages()
    except RuntimeError:     # outside a request
        languages = []

    # Named as written before named only through an article or "&", at
    # the same year line or the next: "Ghost Game" (2024) is TheTVDB's
    # undated "Ghost Game", not "The Ghost Game" (2025).
    tiers = {(True, 0): 0, (True, 1): 1, (False, 0): 2, (False, 1): 3,
             (True, 2): 4, (False, 2): 5}

    def rank(row):
        names = row_names(row)
        named = any(is_named(wanted, n) for n in names)
        written = any(named_as_written(query, n) for n in names)
        # "Prison School" is TheTVDB's main series; "Prison School (MBS)"
        # only matches once its tag is dropped, and came first.
        # Its own name or its name in the library's languages, not a
        # translation into another one or an alias: both Prison School
        # series are named in Japanese, the main one is "Prison School" in
        # English, the MBS one only in French and as an alias.
        own = [row.get('name')]
        tr = row.get('translations')
        if isinstance(tr, dict):
            own += [tr.get(lang) for lang in languages]
        exact = bool(_comparable(query)) and any(
            _comparable(n) == _comparable(query) for n in own if n)
        return (0 if named else 1, tiers[(written, year_bucket(row, year))],
                0 if is_named(wanted, row.get('name')) else 1,
                0 if exact else 1,
                _year_distance(row, year), order[id(row)])
    return sorted(rows, key=rank)


# Match scores. Plex takes the top result of an automatic match only when
# it scores high enough; the line isn't documented for custom providers,
# and Plex's older agents used roughly 80. A guess (a film or show that
# isn't named like the title, or is years off) stays well under it, so an
# item TheTVDB doesn't have is left unmatched rather than matched wrong.
# Fix Match still lists every result.
SCORE_SURE, SCORE_FLOOR = 100, 82
SCORE_NO_YEAR, SCORE_YEARS_OFF, SCORE_GUESS = 75, 60, 50
# Seconds a client is asked to wait after an upstream that didn't answer.
RETRY_AFTER_FAILURE = 30


def _row_year(row):
    text = mapping.text_of(row.get('year')) if isinstance(row, dict) else ''
    return int(text) if text.isdigit() else None


def match_scores(rows, query, year=None, trusted=()):
    """A score per row, in the rows' order, never rising.

    Named like the query (its name, a translation or an alias) and within
    a year of the asked year (or no year asked): 100, then 98, ... down to
    82. Named, with no year on TheTVDB: 75 (it can be the one, but The
    Mikado (1983) found an undated "The Mikado" that wasn't). Named but
    further out: 60.
    Anything else is a guess: 50 and down. `trusted` holds the index of
    rows a narrower search already vouched for; they count as named.
    """
    wanted = wanted_forms(query)
    out, last, seen = [], SCORE_SURE, {}
    for i, row in enumerate(rows):
        named = i in trusted or (
            isinstance(row, dict) and
            any(is_named(wanted, n) for n in row_names(row)))
        found = _row_year(row)
        if not named:
            base, floor = SCORE_GUESS, 1
        elif not year or (found is not None and
                          abs(found - int(year)) <= 1):
            base, floor = SCORE_SURE, SCORE_FLOOR
        elif found is None:
            base, floor = SCORE_NO_YEAR, 61
        else:
            base, floor = SCORE_YEARS_OFF, 51
        step = seen.get(base, 0)
        seen[base] = step + 1
        score = min(last, max(floor, base - 2 * step))
        out.append(score)
        last = score
    return out


def record_names(record, translations=None):
    """Every name an extended record goes by: its name, its translations
    and its aliases (TheTVDB writes aliases as {language, name})."""
    names = [record.get('name')] if isinstance(record, dict) else []
    if isinstance(translations, dict):
        names.append(translations.get('name'))
    if isinstance(record, dict):
        tr = record.get('translations')
        if isinstance(tr, dict):
            names += [t.get('name') for t in tr.get('nameTranslations') or []
                      if isinstance(t, dict)]
        for alias in record.get('aliases') or []:
            names.append(alias.get('name') if isinstance(alias, dict)
                         else alias)
    return [mapping.text_of(n) for n in names if n]


def fits_hints(names, found_year, hints):
    """Does a record an id pointed at agree with the item Plex is matching?

    Plex sends the ids an item already carries, and keeps them after an
    Unmatch. A wrong match therefore came straight back: "Yellow Mirror"
    (2026) had been matched to a 1984 film, and every new match arrived
    with that film's IMDb id. So an id from a GUID must fit: within a year
    of the item's year, or, with no year to compare, named like its title.
    With neither a year nor a title there is nothing to disagree with.
    """
    year = mapping.hint_year(hints)
    if year and found_year:
        return abs(int(found_year) - int(year)) <= 1
    query = wanted_forms(mapping.clean_title(
        mapping.hint(hints, mapping.TITLE_KEYS)))
    if not query:
        return True
    return any(is_named(query, n) for n in names)


def without_dead(items, gone, manual):
    """Match results without entries TheTVDB lists but can't load.

    TheTVDB's search still returns some merged or deleted entries, and
    loading one answers 404: "Smoking Behind the Supermarket with You"
    (2026) found the dead 465973 at 100 and the live 483430 at 98, so
    Plex applied a match it could never load. Automatic: the sure
    results are checked in order until one loads (Plex loads it next
    anyway, so the call is cached, not wasted). Fix Match: the top five.
    Only a 404 drops one; an outage keeps every result.
    """
    out, checked = [], 0
    limit = 5 if manual else None
    for item in items:
        key = mapping.text_of(item.get('ratingKey'))
        found = re.search(r'(\d+)', key)
        sure = item.get('score', 0) >= SCORE_FLOOR
        check = found and (sure or manual) and \
            (limit is None or checked < limit) and \
            not key.startswith(plexmeta.PREFIX)
        if check:
            checked += 1
            if gone(found.group(1)):
                log.info('dropping %s: TheTVDB lists it but answers 404', key)
                continue
            if not manual and sure:
                limit = 0
        out.append(item)
    return out


def for_request(items, hints):
    """The match results to answer with.

    Fix Match (manual) gets every result, best first. An automatic match
    gets only sure ones (SCORE_FLOOR and up), capped at TVDB_MAX_RESULTS,
    and nothing at all when none is sure. Plex applies the top result of
    an automatic match whatever its score: in a real refresh it applied a
    50 ("Yellow Mirror" (2026), which TheTVDB doesn't have, became a 1984
    film). An item left unmatched can be fixed; a wrong match looks right.
    """
    if truthy(hints.get('manual')):
        return items
    return [i for i in items
            if i.get('score', 0) >= SCORE_FLOOR][:config.max_results]


def make_tv_provider(name, identifier, title, media='tv'):
    """One provider: media 'tv' (shows, seasons, episodes; each show offers
    its own orders through SeasonType) or 'movie'.

    Shows and movies are two providers with their own identifiers, never
    one: Plex refuses a secondary provider whose types don't fit the
    primary's, and Plex Movie is movies only, Plex Series TV only. A
    provider declaring both could be a library's primary but never a
    secondary anywhere (seen 2026-12-18: "The secondary provider's
    metadata types are not compatible with the primary provider in the
    group").
    """
    bp = Blueprint(name, __name__)
    order = DEFAULT_ORDER
    serves_movies = media == 'movie'

    def not_ours(rating_key):
        """A 404 for a key the other provider serves, else None."""
        if plexmeta.plex_key(rating_key):
            return None
        if tmdbmeta.parse_key(rating_key):
            if tmdbmeta.is_movie_key(rating_key) != serves_movies:
                return jsonify({'error': 'unrecognised rating key'}), 404
            return None
        if bool(movies.parse_key(rating_key)) != serves_movies:
            return jsonify({'error': 'unrecognised rating key'}), 404
        return None

    @bp.before_request
    def log_request():
        # Each request starts with no failed calls to its name (the
        # threads are reused): see tvdb.failed.
        tvdb.clear_failed()
        # At DEBUG: what Plex sent, including the order it asked for.
        log.debug('[%s] %s %s args=%s body=%s', name, request.method,
                  request.path, request.args.to_dict(),
                  request.get_json(silent=True) if request.method == 'POST'
                  else None)

    @bp.after_request
    def never_half_an_answer(resp):
        """An item built while a TheTVDB call failed isn't sent as a 200.

        Every route already answers 503 when the record itself can't be
        loaded. But an item is many calls (its translations, its episode
        list in each order, its country names), and with one of those
        missing it used to go out complete-looking: an anime with its
        Japanese title in an English library, an episode filed under its
        aired number in a DVD-ordered show. Plex stores what it is given
        until the next refresh. A 503 it asks again, and by then the
        calls that worked are cached, so the second try is cheap.

        Only for items TheTVDB serves: Plex's and TMDB's don't call it.
        Matches decide for themselves (a sure match found is still a
        match), and calls made on a worker pool for extras (episode
        people, season names) never count.
        """
        if resp.status_code == 200 and request.method == 'GET' and \
                '/library/metadata/' in request.path and tvdb.failed():
            log.info('[%s] %s: TheTVDB did not answer every call; '
                     'answering 503 rather than part of the item', name,
                     request.path)
            return make_response(unavailable())
        return resp

    def choose(series_id, source=None, key_order=None):
        """-> (season type to serve, fallback allowed, order for keys).

        A None season type means Plex asked for an order this series does
        not have; Plex's docs say to return no seasons then, rather than
        quietly serving a different order.
        """
        default = DEFAULT_ORDER
        if key_order:
            return key_order, key_order == default, key_order
        asked = requested_order(source) or requested_order(request.args)
        if asked is None:
            return default, True, default
        slug = from_plex_order(asked)
        if slug == default:
            return default, True, default
        offered = [o for o, _ in
                   playable_orders(series_id,
                                   tvdb.series_extended(series_id))]
        if slug not in offered:
            if not is_tvdb_order(asked):
                # Not an order of ours the show lacks: another agent's
                # order altogether. A library moved over from Plex's own
                # agent keeps tmdbAiring on every show, and has no
                # setting to clear it. Serving no seasons for it left
                # the whole library without episode names, so it gets
                # aired order, the same as a show with no order chosen.
                log.info('[%s] series %s: order %r is not one of '
                         "TheTVDB's; serving aired order", name, series_id,
                         asked)
                return default, True, default
            log.info('[%s] series %s: order %r (%s) not offered; serving '
                     'no seasons', name, series_id, asked, slug)
            return None, False, None
        return slug, False, slug

    def box(items, offset=0, total=None):
        return container(items, identifier, offset, total)

    def not_found():
        # Never an empty 200. Plex treats an empty container as
        # authoritative and stops; an error it will retry.
        if tvdb.busy_for() or tvdb.failed():
            # It refused to answer, or didn't: neither is the same as
            # not having it. Up to 1.4.5 a timeout answered 404 here,
            # which a client may take as "this no longer exists".
            return unavailable()
        return jsonify({'error': 'not found'}), 404

    def nothing(answer):
        """`answer` (an empty container: no match, no seasons), unless
        TheTVDB failed or is busy during this request. Then it isn't
        known to be nothing, and Plex gets a 503 to ask again: an empty
        200 it takes as final, which left seasons unmatched for good
        after one timeout during a scan."""
        if tvdb.busy_for() or tvdb.failed():
            return unavailable()
        return answer

    def unavailable():
        """503 when the upstream is unusable, rather than 'no results'.

        An auth failure answering an empty match container tells Plex
        there is genuinely no such show - which it believes, skipping the
        item and reverting the library to its built-in agent. A 5xx it
        retries instead.
        """
        busy = tvdb.busy_for()
        if busy:
            return come_back(jsonify({
                'error': 'upstream busy',
                'detail': 'TheTVDB asked to slow down; try again',
            }), busy)
        if tvdb.failed():
            return come_back(jsonify({
                'error': 'upstream unavailable',
                'detail': 'TheTVDB did not answer; try again',
            }), RETRY_AFTER_FAILURE)
        if tvdb.last_login_failure['kind'] == 'unreachable':
            return come_back(jsonify({
                'error': 'upstream unavailable',
                'detail': 'TheTVDB could not be reached; try again',
            }), RETRY_AFTER_FAILURE)
        return jsonify({
            'error': 'upstream unavailable',
            'detail': 'could not authenticate to TheTVDB; check '
                      'TVDB_API_KEY and TVDB_PIN',
        }), 503

    def come_back(resp, seconds):
        """The answer with how long to wait before asking again, when the
        upstream said so."""
        if seconds:
            resp.headers['Retry-After'] = str(seconds)
        return resp, 503

    def upstream_down():
        # Nor is it asked while it wants to be left alone (a 429).
        return tvdb.busy_for() > 0 or not tvdb.login()

    def load_series(series_id):
        """Extended record (+ translation), falling back to the base one.

        The extended record is a superset - name, overview, artworks,
        characters, genres - so fetching the base record as well was a
        third upstream call per show for nothing. Only asked for if
        extended is unavailable.
        """
        extended = tvdb.series_extended(series_id)
        base = extended or tvdb.series(series_id)
        if not base:
            return None, None, None
        translations = mapping.merged_translation(
            tvdb.series_translation, series_id, locale.request_languages())
        return base, extended, translations

    @bp.route('', methods=['GET'])
    @bp.route('/', methods=['GET'])
    def manifest():
        schemes = [{'scheme': identifier}]
        kinds = [movies.MOVIE] if serves_movies else [SHOW, SEASON, EPISODE]
        return jsonify({'MediaProvider': {
            'identifier': identifier,
            'title': title,
            'version': config.version,
            'Types': [{'type': kind, 'Scheme': schemes} for kind in kinds],
            'Feature': [
                {'type': 'metadata', 'key': '/library/metadata'},
                {'type': 'match', 'key': '/library/metadata/matches'},
            ],
        }})

    # ------------------------------------------------------------- matching

    def series_from_remote(remote):
        """A series id for an IMDb or TMDB id, else None.

        Only series rows count. TMDB numbers TV shows and movies
        separately, so /search/remoteid/1437 returns Firefly and also an
        unrelated movie with the same number.
        """
        for row in tvdb.search_remote_id(remote):
            record = row.get('series') if isinstance(row, dict) else None
            if isinstance(record, dict) and record.get('id'):
                return record['id']
        return None

    def series_candidates(hints):
        """Series ids from GUIDs and id hints, best first, as
        (id, from_guid). from_guid marks an id Plex sent with the item,
        which has to fit the item before it's used (see fits_hints); an
        id in the folder or file name was put there on purpose.

        In order: our own or a TheTVDB GUID (including the one the built-in
        TheTVDB agent or HAMA left behind), a {tvdb-...} hint, an IMDb or
        TMDB GUID, then an {imdb-...} or {tmdb-...} hint.
        """
        if not config.match_by_id_hint:
            return
        found = mapping.guid_tvdb_id(hints, identifier)
        if found:
            yield found, True
        for keys in (mapping.TITLE_KEYS, mapping.FILE_KEYS):
            found = mapping.extract_tvdb_id(mapping.hint(hints, keys))
            if found:
                yield found, False
        for value in mapping.hint_guids(hints):
            parsed = mapping.parse_guid(value, identifier)
            if parsed and parsed[0] in ('imdb', 'tmdb'):
                found = series_from_remote(parsed[1])
                if found:
                    yield found, True
        # A folder carrying only {imdb-...} or {tmdb-...} still resolves,
        # which is common for Sonarr-managed libraries.
        for keys in (mapping.TITLE_KEYS, mapping.FILE_KEYS):
            remote = mapping.extract_remote_id(mapping.hint(hints, keys))
            if remote:
                found = series_from_remote(remote)
                if found:
                    yield found, False

    def series_from_hints(hints):
        """The first series id from series_candidates, as a season match
        uses it (its parent show's ids), else None."""
        for found, _ in series_candidates(hints):
            return found
        return None

    def match_show(hints):
        for series_id, from_guid in series_candidates(hints):
            base, extended, translations = load_series(series_id)
            if not base:
                continue
            record = extended if isinstance(extended, dict) else base
            if from_guid and not fits_hints(
                    record_names(record, translations),
                    mapping.year_of(record), hints):
                log.info('[%s] show %s from the item\'s ids doesn\'t fit '
                         '%r; not using it', name, series_id,
                         mapping.hint(hints, mapping.TITLE_KEYS))
                continue
            item = series_to_show(base, identifier, extended, translations,
                                  order)
            item['score'] = 100
            return [item]

        query = mapping.clean_title(mapping.hint(hints, mapping.TITLE_KEYS))
        if not query and config.match_by_filename:
            query = mapping.clean_title(mapping.hint(hints, mapping.FILE_KEYS))
        if not query:
            return []

        year = mapping.hint_year(hints)
        results, trusted = title_search(query, year)

        languages = locale.request_languages()
        scores = match_scores(results, query, year, trusted)
        items = []
        for idx, row in enumerate(results):
            series_id = row.get('tvdb_id') or row.get('id')
            if not series_id:
                continue
            series_id = mapping.text_of(series_id).split('-')[-1]
            item = {
                'ratingKey': show_key(series_id),
                'key': '/library/metadata/%s' % show_key(series_id),
                'guid': '%s://show/%s' % (identifier, show_key(series_id)),
                'type': 'show',
                'title': mapping.in_language(row.get('translations'),
                                             languages,
                                             mapping.text_of(row.get('name'))),
                'score': scores[idx],
            }
            guids = remote_guids(series_id, row)
            if guids:
                item['Guid'] = guids
            year_value = mapping.text_of(row.get('year'))
            if year_value.isdigit():
                item['year'] = int(year_value)
            overview = mapping.in_language(row.get('overviews'), languages,
                                           row.get('overview'))
            if isinstance(overview, str) and overview:
                item['summary'] = overview
            thumb = mapping._image_url(row.get('image_url')) or \
                mapping._image_url(row.get('thumbnail'))
            if thumb:
                item['thumb'] = thumb
            items.append(item)

        return for_request(without_dead(items, tvdb.series_gone,
                                        truthy(hints.get('manual'))), hints)

    def series_from_title(hints):
        """The show a season belongs to, by searching its title.

        A season carries no id this provider can read when its show was
        matched by another agent (Plex's own agent leaves plex:// ids), or
        when Plex sends only titles. Answering that with no match left the
        whole season unmatched for good - every episode an "Episode N"
        placeholder that no refresh repairs (#16). So the show's title, or
        failing that its folder in the filename, is searched the way a
        show match is.

        Only a result whose name (or translation, or alias) is the show's
        title counts, and the show's year (parentYear, or one in the
        title or folder) picks between results with the same name; after
        that, a result whose own name (not a translation or alias) is the
        title. With no such result, or a tie neither settles, this is no
        match.
        A wrong guess is worse than none: an unmatched season can be
        repaired, but a season filed under another series (a remake, an
        OVA) puts that series' episodes on the files, and the repair tool
        then re-matched the whole show to it.
        """
        raw = mapping.text_of(mapping.hint(hints, SHOW_TITLE_KEYS))
        folder = show_folder(mapping.hint(hints, mapping.FILE_KEYS)) \
            if config.match_by_filename else ''
        if not raw:
            raw = folder
        query = mapping.clean_title(raw)
        wanted = wanted_forms(query)
        if not query or not wanted:
            return None
        # A year in the title or folder only counts in brackets, the way
        # Plex and Sonarr write it: "Firefly (2002)". A bare number is the
        # title itself for a show called 1923 or 1883, and taking it as the
        # year left those seasons unmatched.
        year = mapping.hint_year({'year': mapping.hint(
            hints, ('parentYear', 'grandparentYear'))})
        for text in (raw, folder):
            found = BRACKET_YEAR_RE.search(mapping.text_of(text))
            if not year and found:
                year = found.group(1)

        def named_in(results):
            named, own_name = [], []
            for row in results or []:
                if not isinstance(row, dict):
                    continue
                found = mapping.text_of(row.get('tvdb_id') or row.get('id'))
                found = found.split('-')[-1]
                if not found.isdigit():
                    continue
                if any(is_named(wanted, n) for n in row_names(row)) and \
                        found not in [f for f, _ in named]:
                    named.append((found, mapping.text_of(row.get('year'))))
                    if is_named(wanted, row.get('name')):
                        own_name.append(found)
            return named, own_name

        failed_before = tvdb.failures()
        results = tvdb.search(query, year=year)
        named, own_name = named_in(results)
        if year and not named and tvdb.failures() == failed_before:
            # TheTVDB's year filter is exact, and a fuzzy search for the
            # title still fills the page with other shows from that year.
            # A year off by one (a folder's year against TheTVDB's first
            # air date) then never sees the show, so ask again without it.
            results = tvdb.search(query)
            named, own_name = named_in(results)
        if year:
            same_year = [f for f, y in named if y == year]
            if len(same_year) == 1:
                best = same_year[0]
            elif not same_year and len(named) == 1 and \
                    named[0][1].isdigit() and \
                    abs(int(named[0][1]) - int(year)) <= 1:
                # TheTVDB's year is the first air date; a folder's year can
                # be off by one. Further out is a different show, such as
                # a remake TheTVDB doesn't have yet.
                best = named[0][0]
            else:
                best = None
        else:
            best = named[0][0] if len(named) == 1 else None
        if not best:
            # Still a tie: a show whose own name is the title beats ones
            # that only match through a translation or alias. Without this,
            # "Firefly" and "Breaking Bad" stayed unmatched because a
            # foreign show's translated title is the same. Two shows that
            # both carry the name (Scrubs, Merlin, a remake) still need
            # the year.
            if year:
                pool = [f for f, y in named if y == year] or \
                    [f for f, y in named if y.isdigit() and
                     abs(int(y) - int(year)) <= 1]
            else:
                pool = [f for f, _ in named]
            mine = [f for f in pool if f in own_name]
            if len(mine) == 1:
                best = mine[0]
        if best:
            log.info('[%s] season match: show %s found by searching %r (%s)',
                     name, best, query, year or 'no year')
        else:
            log.info('[%s] season match: no single show named %r%s among %d '
                     'results; leaving the season unmatched rather than '
                     'guess', name, query, ' (%s)' % year if year else '',
                     len(results))
        return best

    def match_season(hints):
        series_id = series_from_hints(hints)
        if not series_id:
            parent = mapping.hint(hints, ('parentGuid', 'grandparentGuid'))
            series_id = mapping.extract_tvdb_id(parent) or \
                mapping.guid_tvdb_id({'guid': parent}, identifier)
            if not series_id and config.match_by_id_hint:
                # The show's own IMDb or TMDB id, as Plex sends it for a
                # show matched elsewhere (seen: parentGuid imdb://tt4655480
                # for Chicago Med). Looking it up beats searching the title.
                parsed = mapping.parse_guid(parent, identifier)
                if parsed and parsed[0] in ('imdb', 'tmdb'):
                    series_id = series_from_remote(parsed[1])
        if not series_id:
            series_id = series_from_title(hints)
        # "No match" below only when TheTVDB answered and has none. When
        # it didn't answer (a timeout during a scan) an empty container
        # left the season unmatched for good; see nothing().
        if not series_id:
            return nothing(box([]))

        try:
            season_no = int(mapping.hint(hints, ('index', 'season',
                                                 'seasonNumber')) or 0)
        except (TypeError, ValueError):
            season_no = 0

        base = tvdb.series(series_id)
        if not base:
            return nothing(box([]))

        wanted, fallback, korder = choose(series_id, hints)
        if wanted is None:
            return nothing(box([]))
        episodes = ordered_episodes(series_id, wanted, fallback)
        if episodes is None:
            return nothing(box([]))

        in_season = [e for e in episodes
                     if episode_numbers(e, wanted)[0] == season_no]
        item = make_season(base, season_no, identifier, len(in_season),
                           series_id,
                           season_artwork(series_id, wanted).get(season_no),
                           korder,
                           season_texts(series_id, wanted,
                                        [season_no]).get(season_no))
        item['score'] = 100
        # Plex sends includeChildren=1 on the season match and binds its
        # files to the children in that response. A season returned
        # without its episodes binds nothing at all.
        if truthy(hints.get('includeChildren')) or wants_children():
            translations = None
            item['Children'] = children_block(
                [episode_to_item(e, identifier, wanted, base, translations,
                                 korder)
                 for e in with_people(in_season)])
        return box([item])

    def match_episode(hints):
        # Plex does not currently send a type 4 match - it matches the show,
        # then the season with includeChildren=1, and binds files to those
        # children. Implemented anyway so the route is not a silent hole.
        episode_id = mapping.extract_tvdb_id(
            mapping.hint(hints, mapping.TITLE_KEYS))
        if not episode_id:
            return box([])
        ep = tvdb.episode(episode_id)
        if not ep:
            return nothing(box([]))
        item = episode_to_item(ep, identifier, order, key_order=order)
        item['score'] = 100
        return box([item])

    def plex_rematch(hints):
        """An item already matched to Plex's data, matched again by its
        guid, or None. Only if Plex's item fits the item being matched:
        ids left on an item are what brought a wrong match back before."""
        for value in mapping.hint_guids(hints):
            key = plexmeta.own_guid_key(value, identifier)
            if not key:
                continue
            status, data = plexmeta.get('/library/metadata/%s' % key)
            found = ((data or {}).get('MediaContainer') or {}).get(
                'Metadata') or []
            if status != 200 or not found:
                return None
            item = plexmeta.rewrite(found[0], identifier)
            names = [mapping.text_of(item.get(f))
                     for f in ('title', 'originalTitle') if item.get(f)]
            if not fits_hints(names, item.get('year'), hints):
                return None
            item['score'] = 100
            return [item]
        return None

    def plex_proxy(key, tail=''):
        """One of our plex- items, answered from Plex's metadata."""
        args = {k: v for k, v in request.args.items()
                if k != 'X-Plex-Token'}
        status, data = plexmeta.get('/library/metadata/%s%s' % (key, tail),
                                    args)
        if status == 401 and tail in ('/images', '/extras'):
            # Plex's service wants a token for these; without one, nothing
            # to add rather than an error Plex retries.
            return box([], total=0)
        if status == 404:
            return not_found()
        if status != 200 or not isinstance(data, dict):
            return jsonify({'error': 'Plex metadata unavailable'}), 503
        return jsonify(plexmeta.rewrite(data, identifier))

    def tmdb_rematch(hints):
        """An item already matched to TMDB's data, matched again by its
        guid, if TMDB's item fits it; else None."""
        found = tmdbmeta.rematch(hints, identifier)
        if not found:
            return None
        item = found[0]
        names = [mapping.text_of(item.get(f))
                 for f in ('title', 'originalTitle') if item.get(f)]
        if not fits_hints(names, item.get('year'), hints):
            return None
        item['score'] = 100
        return [item]

    def tmdb_serve(rating_key, tail=''):
        """One of our TMDB items, answered from TMDB."""
        wrong = not_ours(rating_key)
        if wrong:
            return wrong
        start, size = paging()
        status, items, total = tmdbmeta.answer(rating_key, tail, identifier,
                                               start, size)
        if status == 404:
            return not_found()
        if status != 200:
            return come_back(jsonify({'error': 'TMDB unavailable'}),
                             tmdbmeta.busy_for())
        if tail == '/images':
            return jsonify({'MediaContainer': {
                'offset': 0, 'totalSize': len(items), 'identifier': identifier,
                'size': len(items), 'Image': items}})
        offset = start if tail in ('/children', '/grandchildren') else 0
        return box(items, offset=offset, total=total)

    # Fix Match sources by name, tried in TVDB_FALLBACK's order.
    sources = {'plex': plexmeta, 'tmdb': tmdbmeta}

    def fallback_items(hints, items):
        """The fallback sources' results, in order: the first source's
        named results cap at 81, the next one's at 80, and a title one
        source already offered isn't offered again by the next."""
        extra, rank = [], 0
        for name in config.fallback_order:
            source = sources[name]
            if not source.searchable():
                continue
            extra += source.fix_match_items(hints, identifier, items + extra,
                                            cap=SCORE_FLOOR - 1 - rank)
            rank += 1
        return extra

    @bp.route('/library/metadata/matches', methods=['POST'])
    def matches():
        hints = request.get_json(silent=True) or {}
        if not isinstance(hints, dict):
            # Valid JSON that isn't an object ("x", [1], 5) is no hints,
            # not a 500.
            hints = {}
        if not hints:
            hints = request.form.to_dict() or request.args.to_dict()
        log.debug('[%s] match hints: %s', name, hints)

        try:
            mtype = int(hints.get('type') or 0)
        except (TypeError, ValueError):
            mtype = 0
        # Each provider answers only its own types.
        if (mtype == movies.MOVIE) != serves_movies:
            return box([])

        # Seasons and episodes of a show matched through Plex come from
        # Plex, which needs nothing from TheTVDB.
        if mtype in (SEASON, EPISODE):
            # No match from either only when it answered: a call that
            # failed is a 503, or the season stays unmatched for good.
            from_plex = plexmeta.season_or_episode(hints, identifier)
            if from_plex is not None:
                if not from_plex and plexmeta.failed():
                    return jsonify({'error': 'Plex metadata unavailable'}), 503
                return box(from_plex)
            from_tmdb = tmdbmeta.season_or_episode(hints, identifier)
            if from_tmdb is not None:
                if not from_tmdb and tmdbmeta.failed():
                    return come_back(jsonify({'error': 'TMDB unavailable'}),
                                     tmdbmeta.busy_for())
                return box(from_tmdb)
        if mtype in (movies.MOVIE, SHOW):
            again = plex_rematch(hints)
            if again is None:
                again = tmdb_rematch(hints)
            if again is not None:
                return box(again)

        if upstream_down():
            return unavailable()

        if mtype in (movies.MOVIE, SHOW):
            manual = truthy(hints.get('manual'))
            if mtype == movies.MOVIE:
                items = for_request(without_dead(
                    movies.match(hints, identifier), tvdb.movie_gone,
                    manual), hints)
            else:
                items = match_show(hints)
            if not items and (tvdb.busy_for() or tvdb.failed()):
                # Nothing sure to offer, and TheTVDB didn't answer every
                # search: that isn't "no match".
                return unavailable()
            # Fix Match only, and only when TheTVDB has no sure match: a
            # title TheTVDB has is never offered from Plex or TMDB, so a
            # library using this agent gets TheTVDB's data wherever there
            # is any.
            if truthy(hints.get('manual')) and not any(
                    i.get('score', 0) >= SCORE_FLOOR for i in items):
                items = items + fallback_items(hints, items)
                items.sort(key=lambda i: -i.get('score', 0))
            # Paged after the automatic-match cap, with the true size: cut
            # to the page first, every page after the first came back empty.
            start, size = paging()
            return box(items[start:start + size], offset=start,
                       total=len(items))
        if mtype == SEASON:
            return match_season(hints)
        if mtype == EPISODE:
            return match_episode(hints)
        return box([])

    # ------------------------------------------------------------- metadata

    @bp.route('/library/metadata/<rating_key>', methods=['GET'])
    def metadata(rating_key):
        key = plexmeta.plex_key(rating_key)
        if key:
            return plex_proxy(key)
        if tmdbmeta.parse_key(rating_key):
            return tmdb_serve(rating_key)
        wrong = not_ours(rating_key)
        if wrong:
            return wrong
        movie_id = movies.parse_key(rating_key)
        if movie_id:
            if upstream_down():
                return unavailable()
            record, translations = movies.load(movie_id)
            if not record:
                return not_found()
            return box([movies.movie_to_item(record, identifier,
                                             translations, movie_id)])

        kind, ident, season_no, korder = parse_key(rating_key)

        # A bad key is the caller's fault whatever the upstream is doing,
        # so it answers 404 before the auth check.
        if kind is None:
            return jsonify({'error': 'unrecognised rating key'}), 404
        if upstream_down():
            return unavailable()

        if kind == 'show':
            base, extended, translations = load_series(ident)
            if not base:
                return not_found()
            item = series_to_show(base, identifier, extended, translations,
                                  order)
            if wants_children():
                wanted, fallback, korder = choose(ident)
                if wanted is None:
                    item['Children'] = children_block([])
                    return nothing(box([item]))
                episodes = ordered_episodes(ident, wanted, fallback)
                if episodes is None:
                    return not_found()
                counts = seasons_from(episodes, wanted)
                posters = season_artwork(ident, wanted)
                texts = season_texts(ident, wanted, counts)
                # Plex asks for the show with includeChildren=1 and expects
                # the seasons inline; a bare show reads as having none, so
                # nothing underneath can ever match.
                item['Children'] = children_block(
                    [make_season(base, no, identifier, counts[no], ident,
                                 posters.get(no), korder, texts.get(no))
                     for no in sorted(counts)])
            return box([item])

        if kind == 'season':
            base = tvdb.series(ident)
            if not base:
                return not_found()
            wanted, fallback, korder = choose(ident, key_order=korder)
            if wanted is None:
                return not_found()
            episodes = ordered_episodes(ident, wanted, fallback)
            if episodes is None:
                return not_found()
            in_season = [e for e in episodes
                         if episode_numbers(e, wanted)[0] == season_no]
            item = make_season(base, season_no, identifier, len(in_season),
                               ident,
                               season_artwork(ident, wanted).get(season_no),
                               korder,
                               season_texts(ident, wanted,
                                            [season_no]).get(season_no))
            if wants_children():
                item['Children'] = children_block(
                    [episode_to_item(e, identifier, wanted, base,
                                     key_order=korder)
                     for e in with_people(in_season)])
            return box([item])

        if kind == 'episode':
            ep = tvdb.episode_extended(ident) or tvdb.episode(ident)
            if not ep:
                return not_found()
            translations = mapping.merged_translation(
                tvdb.episode_translation, ident, locale.request_languages())
            series_id = ep.get('seriesId')
            base = tvdb.series(series_id) if series_id else None
            if not series_id:
                wanted, korder = order, korder or order
            else:
                wanted, fallback, korder = choose(series_id, key_order=korder)
                if wanted is None:
                    return not_found()
                # The episode record carries its aired numbering. In any
                # other order the season and number come from that order's
                # episode list, or Plex files it in the wrong place.
                for row in ordered_episodes(series_id, wanted,
                                            fallback) or []:
                    if mapping.text_of(row.get('id')) == \
                            mapping.text_of(ep.get('id')):
                        ep = dict(ep)
                        for field in ('seasonNumber', 'number',
                                      'absoluteNumber'):
                            if field in row:
                                ep[field] = row[field]
                        break
            return box([episode_to_item(ep, identifier, wanted, base,
                                        translations, korder)])

        return jsonify({'error': 'unrecognised rating key'}), 404

    @bp.route('/library/metadata/<rating_key>/children', methods=['GET'])
    def children(rating_key):
        wrong = not_ours(rating_key)
        if wrong:
            return wrong
        if plexmeta.plex_key(rating_key):
            return plex_proxy(plexmeta.plex_key(rating_key), '/children')
        if tmdbmeta.parse_key(rating_key):
            return tmdb_serve(rating_key, '/children')
        if movies.parse_key(rating_key):
            # A movie has nothing under it.
            return box([], total=0)
        kind, ident, season_no, korder = parse_key(rating_key)
        start, size = paging()

        # An unparseable key is not an empty collection. A 200 with an
        # empty container tells Plex the thing exists and is empty, which
        # it takes as final.
        if kind is None:
            return jsonify({'error': 'unrecognised rating key'}), 404
        if upstream_down():
            return unavailable()

        if kind == 'show':
            base = tvdb.series(ident)
            if not base:
                return not_found()
            wanted, fallback, korder = choose(ident)
            if wanted is None:
                return nothing(box([], total=0))
            episodes = ordered_episodes(ident, wanted, fallback)
            if episodes is None:
                return not_found()
            counts = seasons_from(episodes, wanted)
            posters = season_artwork(ident, wanted)
            page = sorted(counts)[start:start + size]
            texts = season_texts(ident, wanted, page)
            seasons = [make_season(base, no, identifier, counts[no], ident,
                                   posters.get(no), korder, texts.get(no))
                       for no in page]
            return box(seasons, offset=start, total=len(counts))

        if kind == 'season':
            base = tvdb.series(ident)
            if not base:
                return not_found()
            wanted, fallback, korder = choose(ident, key_order=korder)
            if wanted is None:
                return not_found()
            episodes = ordered_episodes(ident, wanted, fallback)
            if episodes is None:
                return not_found()
            in_season = [e for e in episodes
                         if episode_numbers(e, wanted)[0] == season_no]
            page = [episode_to_item(e, identifier, wanted, base,
                                    key_order=korder)
                    for e in with_people(in_season[start:start + size])]
            return box(page, offset=start, total=len(in_season))

        if kind is None:
            # An unparseable key is not an empty collection. A 200 with an
            # empty container tells Plex the thing exists and is empty,
            # which it takes as final.
            return jsonify({'error': 'unrecognised rating key'}), 404
        return box([], total=0)

    @bp.route('/library/metadata/<rating_key>/grandchildren', methods=['GET'])
    def grandchildren(rating_key):
        wrong = not_ours(rating_key)
        if wrong:
            return wrong
        if plexmeta.plex_key(rating_key):
            return plex_proxy(plexmeta.plex_key(rating_key),
                              '/grandchildren')
        if tmdbmeta.parse_key(rating_key):
            return tmdb_serve(rating_key, '/grandchildren')
        if movies.parse_key(rating_key):
            return box([], total=0)
        kind, ident, _, _ = parse_key(rating_key)
        start, size = paging()

        if kind is None:
            return jsonify({'error': 'unrecognised rating key'}), 404
        if kind != 'show':
            return box([], total=0)
        if upstream_down():
            return unavailable()

        base = tvdb.series(ident)
        if not base:
            return not_found()
        wanted, fallback, korder = choose(ident)
        if wanted is None:
            return nothing(box([], total=0))
        episodes = ordered_episodes(ident, wanted, fallback)
        if episodes is None:
            return not_found()
        page = [episode_to_item(e, identifier, wanted, base,
                                key_order=korder)
                for e in with_people(episodes[start:start + size])]
        return box(page, offset=start, total=len(episodes))

    @bp.route('/library/metadata/<rating_key>/extras', methods=['GET'])
    def extras(rating_key):
        if plexmeta.plex_key(rating_key):
            return plex_proxy(plexmeta.plex_key(rating_key), '/extras')
        if tmdbmeta.parse_key(rating_key):
            return box([], total=0)
        # Plex asks every show for extras; an empty container beats a 404.
        return box([], total=0)

    @bp.route('/library/metadata/<rating_key>/images', methods=['GET'])
    def images(rating_key):
        """Artwork for an item. Items matched to Plex's data get Plex's.

        Plex asks for this on every show and retries hard on a 404 - eight
        times in a row for one series in the first test library - so it
        answers a container even when there is no art to give.
        """
        if plexmeta.plex_key(rating_key):
            return plex_proxy(plexmeta.plex_key(rating_key), '/images')
        if tmdbmeta.parse_key(rating_key):
            return tmdb_serve(rating_key, '/images')
        wrong = not_ours(rating_key)
        if wrong:
            return wrong
        movie_id = movies.parse_key(rating_key)
        kind, ident, season_no, key_order = parse_key(rating_key)
        if kind is None and not movie_id:
            return jsonify({'error': 'unrecognised rating key'}), 404
        # TheTVDB unreachable is not "no artwork": an empty answer could
        # be taken as final, a 503 is tried again.
        if upstream_down():
            return unavailable()

        art = []
        if movie_id:
            record = tvdb.movie_extended(movie_id) or tvdb.movie(movie_id)
            if record:
                art = movies.images(record, mapping.text_of(record.get('name')))
        elif kind == 'episode':
            ep = tvdb.episode(ident)
            if ep:
                art = episode_art(ep, mapping.text_of(ep.get('name')))
        elif kind == 'season':
            # That season's posters in the order its key names, then
            # fanart.tv's. fanart.tv numbers seasons the way aired order
            # does, so in another order its season art would belong to a
            # different season and is left out.
            korder = key_order or DEFAULT_ORDER
            art = season_images(ident, season_no, korder,
                                season_artwork(ident, korder).get(season_no))
        elif kind == 'show':
            # The extended record carries the full artworks array; the base
            # record only has one poster.
            record = tvdb.series_extended(ident) or tvdb.series(ident)
            if record:
                name = mapping.text_of(record.get('name'))
                art = mapping.images_for(record, name) + \
                    fanart.show_images(ident, name)

        return jsonify({'MediaContainer': {
            'identifier': identifier,
            'size': len(art),
            'totalSize': len(art),
            'offset': 0,
            'Image': art,
        }})

    @bp.route('/names', methods=['GET'])
    def names_route():
        """The names of the shows TheTVDB has, 500 a page: [id, year, names].

        For an app that keeps a list of them, to tell what isn't worth a
        search. Pages run by id, so new shows are on the last ones; one
        past the end is empty. Each page is one call to TheTVDB.
        """
        page = request.args.get('page') or '0'
        if not (page.isascii() and page.isdigit() and len(page) < 7):
            return jsonify({'error': 'bad page'}), 400
        rows = None if upstream_down() else tvdb.series_page(int(page))
        if rows is None:
            return come_back(jsonify({'error': 'TheTVDB did not answer'}),
                             tvdb.busy_for())
        out = []
        for r in rows:
            names = [r.get('name')] + [
                a.get('name') for a in r.get('aliases') or []
                if isinstance(a, dict)]
            year = str(r.get('firstAired') or '')[:4]
            out.append([r.get('id'), int(year) if year.isdigit() else 0,
                        [n for n in dict.fromkeys(names) if n]])
        return jsonify({'page': int(page), 'shows': out})

    @bp.route('/selftest', methods=['GET'])
    def selftest_route():
        from . import selftest
        report = selftest.run(request.args.get('q') or 'Breaking Bad',
                              identifier=identifier, order=order)
        return jsonify(report), 200 if report.get('status') == 'ok' else 503

    return bp
