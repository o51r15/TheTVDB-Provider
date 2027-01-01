"""Configuration for the TheTVDB custom metadata provider.

Everything is read from environment variables: the new Plex metadata
provider API has no Plex-side preferences UI, so there is nowhere else to
put settings.

Two things here differ from the ThePornDB provider and are worth knowing:

* TheTVDB v4 keys are **per project, not per user**. A key is paired with
  each end user's own subscriber PIN. So both TVDB_API_KEY and TVDB_PIN
  are needed, and an empty PIN is valid only for a negotiated
  commercial-licence key.
* Episode **ordering** is the reason this provider exists. Plex is
  dropping TheTVDB on 2026-12-03, and DVD/absolute ordering exists in Plex
  only through it. The order is chosen per show in Plex itself, so it is
  not configured here.
"""
import os
import re
import sys


def truthy(value):
    """One definition of true, for env flags and query parameters alike.

    The ThePornDB provider had two that disagreed about 'True', so
    includeChildren was honoured in one place and ignored in another - and
    a season returned without its children binds no files at all. One
    definition, used everywhere.
    """
    return str(value).strip().lower() in ('1', 'true', 'yes', 'on')


# metamirror's shared key for TMDB's data (TVDB_METAMIRROR, mmtmdb.py).
METAMIRROR_URL = 'https://mmapi.sickbot.org'
METAMIRROR_KEY = 'mm_Tx9LSs7y9AcpXbJhu7dqC6iP1KK7cG4B'


def _bool(name, default=False):
    raw = os.environ.get(name)
    if raw is None:
        return default
    return truthy(raw)


def _str(name, default=''):
    val = os.environ.get(name)
    return default if val is None else val


FALLBACK_SOURCES = ('tmdb', 'plex')


def _fallback_order(raw, plex_allowed=True):
    """TVDB_FALLBACK as a list of sources, in order, no repeats.

    Unset: TMDB then Plex, with TVDB_PLEX_FALLBACK=false (the older
    switch) still leaving Plex out. Unknown names are ignored."""
    if raw is None:
        return [s for s in FALLBACK_SOURCES if s != 'plex' or plex_allowed]
    out = []
    for name in raw.replace(';', ',').split(','):
        name = name.strip().lower()
        if name in FALLBACK_SOURCES and name not in out:
            out.append(name)
    return out


def _bool_renamed(name, old_name, default=False):
    """A switch under its current name, else the name it had before."""
    if os.environ.get(name) is not None:
        return _bool(name, default)
    return _bool(old_name, default)


def _int(name, default):
    """An int setting that falls back instead of killing the process.

    Evaluated at class-definition time, so a non-numeric value would
    otherwise crash the container at import with a bare ValueError and no
    indication of which variable was at fault.
    """
    raw = os.environ.get(name)
    if raw is None or raw.strip() == '':
        return default
    try:
        return int(raw.strip())
    except ValueError:
        sys.stderr.write(
            '%s=%r is not a number; using %d\n' % (name, raw, default))
        return default


def _csv(name, default=()):
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return list(default)
    return [part.strip() for part in raw.split(',') if part.strip()]


V4_KEY = re.compile(r'^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$')
_BARE_HEX = re.compile(r'^[0-9a-fA-F]{32}$')


def normalise_api_key(raw):
    """-> (key, note). A v4 key is a dashed 36-character id.

    Keys get pasted with surrounding spaces or quotes, or with the dashes
    lost, and TheTVDB rejects every one of those as a plain 401. The
    32-character form is the same key, so the dashes go back in. The note
    says what was changed, for the startup log; it never contains the key.
    """
    key = (raw or '').strip()
    note = None
    if len(key) >= 2 and key[0] == key[-1] and key[0] in '"\'':
        key = key[1:-1].strip()
        note = 'removed quotes around TVDB_API_KEY'
    if _BARE_HEX.match(key):
        key = '-'.join((key[:8], key[8:12], key[12:16], key[16:20], key[20:]))
        note = 'TVDB_API_KEY had no dashes; added them'
    return key, note


def api_key_problem(key):
    """Why the key can't be a v4 key, or None if it looks like one."""
    if not key:
        return 'TVDB_API_KEY is not set'
    if V4_KEY.match(key):
        return None
    return ('TVDB_API_KEY does not look like a TheTVDB v4 key: expected 36 '
            'characters like xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx, got %d. '
            'Old v3 keys do not work with v4' % len(key))


class Config(object):
    # --- upstream ---
    # Trailing slash matters: the official client builds every path by
    # concatenation onto this base.
    api_base = _str('TVDB_API_BASE', 'https://api4.thetvdb.com/v4')
    api_key, api_key_note = normalise_api_key(_str('TVDB_API_KEY'))
    # Each end user's own $12/year subscriber PIN. Blank is valid only for
    # a negotiated commercial-licence key.
    pin = _str('TVDB_PIN')
    timeout = _int('TVDB_TIMEOUT', 30)
    retries = _int('TVDB_RETRIES', 3)
    cache_ttl = _int('TVDB_CACHE_TTL', 3600)
    # Reference data (season types, languages, artwork types) barely ever
    # changes; TheTVDB's own guidance is to cache it for about a week.
    static_cache_ttl = _int('TVDB_STATIC_CACHE_TTL', 604800)
    # Episode lists are the most expensive thing here - a long-running
    # series is dozens of paged calls - and they change rarely, so they
    # get their own, longer TTL.
    episode_cache_ttl = _int('TVDB_EPISODE_CACHE_TTL', 86400)
    # Remember that something is missing, too. Plex retries hard on a
    # failed image lookup (eight times in a row, observed), and without
    # this each retry was a fresh upstream call for a known-absent record.
    negative_cache_ttl = _int('TVDB_NEGATIVE_CACHE_TTL', 300)
    cache_max_entries = _int('TVDB_CACHE_MAX_ENTRIES', 2000)
    # Optional: also keep the cache in this SQLite file, so a restart or an
    # update doesn't start cold. Empty (the default) keeps it in memory
    # only, exactly as before. Same TTLs either way. Capped by size, oldest
    # dropped first (entries are compressed; one long anime's episode
    # lists are about 1 MB of it).
    cache_file = _str('TVDB_CACHE_FILE', '').strip()
    cache_file_max_mb = max(1, _int('TVDB_CACHE_FILE_MAX_MB', 500))
    # A v4 token lasts about a month. It is replaced after a week, well
    # before TheTVDB would refuse it; a refusal (401) gets a new one too.
    # Was 30 days up to 1.4.5, which trusted a token to its last hour.
    token_ttl = _int('TVDB_TOKEN_TTL', 604800)

    # --- fanart.tv ---
    # Optional. With a key, fanart.tv's posters, backgrounds, logos and
    # square art are added to TheTVDB's, so Plex can offer them under Edit.
    fanart_api_key = _str('FANART_API_KEY').strip().strip('"\'')
    fanart_client_key = _str('FANART_CLIENT_KEY').strip().strip('"\'')
    fanart_api_base = _str('FANART_API_BASE',
                           'https://webservice.fanart.tv/v3')
    # The library's language goes first; '00' is textless art.
    fanart_languages = [p.strip().lower() for p in
                        _str('FANART_LANGUAGES', 'en,00').split(',')
                        if p.strip()]
    fanart_max_per_type = _int('FANART_MAX_PER_TYPE', 20)
    fanart_cache_ttl = _int('FANART_CACHE_TTL', 86400)
    fanart_timeout = _int('FANART_TIMEOUT', 10)

    # --- provider identity ---
    identifier = _str('TVDB_IDENTIFIER', 'tv.plex.agents.custom.tvdb')
    title = _str('TVDB_TITLE', 'TheTVDB')
    version = _str('TVDB_VERSION', '1.4.9a')

    # --- ordering ---
    # Each show lists its orders to Plex and Plex picks one per show, so
    # there is nothing to configure here except the fallback: when a show
    # has no aired-order episodes, serve its default order rather than an
    # empty show - Plex takes an empty container as final.
    order_fallback = _bool('TVDB_ORDER_FALLBACK', True)
    # Only list an alternate order (DVD, absolute, ...) when it contains
    # every released aired episode. Off (the default) lists partial orders
    # as well, and picking one leaves the missing episodes without metadata.
    full_orders_only = _bool('TVDB_FULL_ORDERS_ONLY', False)

    # --- matching ---
    # Unset: each library's own language, as Plex sends it. Set: a global
    # override for every library.
    language = _str('TVDB_LANGUAGE', '')
    # Fall back to these in order when the requested language has no
    # translation for a field.
    language_fallbacks = _csv('TVDB_LANGUAGE_FALLBACKS', ('eng',))
    max_results = _int('TVDB_MAX_RESULTS', 20)
    max_page_size = _int('TVDB_MAX_PAGE_SIZE', 500)
    max_episode_pages = _int('TVDB_MAX_EPISODE_PAGES', 40)
    # Plex's scanner cannot be influenced by a provider at all, so a
    # {tvdb-nnnnn} id in the folder name is the only reliable way to pin a
    # stubborn show. Honoured from the title and the filename hints.
    match_by_id_hint = _bool('TVDB_MATCH_BY_ID_HINT', True)
    match_by_filename = _bool('TVDB_MATCH_BY_FILENAME', True)
    strip_path = _bool('TVDB_STRIP_PATH', True)

    # --- metadata shaping ---
    include_cast = _bool('TVDB_INCLUDE_CAST', True)
    include_crew = _bool('TVDB_INCLUDE_CREW', True)
    # Guest stars, director, writer and the episode's IMDb id on episodes
    # in season lists, which is how Plex loads episodes (it never asks for
    # one on its own during a show refresh). One extra TheTVDB call per
    # episode, cached a day, eight at a time: a 1,180-episode season loads
    # in about 16 s from cold. Set false to save those calls.
    episode_people = _bool('TVDB_EPISODE_PEOPLE', True)
    # Season names and summaries from TheTVDB ("Murder House", "Year Two")
    # in the library's language, where TheTVDB has them; a season without
    # a name stays "Season N", and season 0 becomes "Specials". Costs one
    # call per season plus one per language it has text in, cached a day.
    # Set false for plain "Season N" titles and no season summaries.
    season_titles = _bool('TVDB_SEASON_TITLES', True)
    # Each episode also lists the show's main cast (the actors TheTVDB
    # marks as featured), as Plex's own TV agent does, before its guest
    # stars. No extra calls. Set false for guest stars only.
    episode_main_cast = _bool('TVDB_EPISODE_MAIN_CAST', True)
    # Theme music from Plex's own theme library. Since December 2026
    # tvthemes.plexapp.com refuses plain requests, but Plex's metadata
    # service hands out a signed link to the same file for each show, so
    # with PLEX_TOKEN set the theme comes that way (see enrich.py). On by
    # default from 1.5.0; without a token there's nothing to fetch.
    # PLEX_THEME_MUSIC; TVDB_THEME_MUSIC, its old name, still works.
    theme_music = _bool_renamed('PLEX_THEME_MUSIC', 'TVDB_THEME_MUSIC', True)
    theme_base = _str('TVDB_THEME_BASE', 'https://tvthemes.plexapp.com')
    max_cast = _int('TVDB_MAX_CAST', 40)
    cast_image_type = _str('TVDB_CAST_IMAGE_TYPE', 'character')
    # With TVDB_CAST_IMAGE_TYPE=character, an actor whose character has no
    # image of its own gets no thumbnail (TheTVDB's site shows a green
    # placeholder and "needs role-specific image" there). Set true to use
    # the actor's own photo in that case; characters that do have an
    # image keep it. Off by default, which is the behaviour up to 1.4.9a.
    # No effect with TVDB_CAST_IMAGE_TYPE=person, which already falls back
    # the other way round.
    cast_image_fallback = _bool('TVDB_CAST_IMAGE_FALLBACK', False)
    collections_from_networks = _bool('TVDB_COLLECTIONS_FROM_NETWORKS', False)
    collections_from_genres = _bool('TVDB_COLLECTIONS_FROM_GENRES', False)
    artwork_language_filter = _bool('TVDB_ARTWORK_LANGUAGE_FILTER', True)
    # Outside ids in each show's Guid list, which Seerr, Kometa, Tautulli
    # and the like read. All on, as Plex's own TV agent sent them; each can
    # be turned off on its own.
    guid_imdb = _bool('TVDB_GUID_IMDB', True)
    guid_tmdb = _bool('TVDB_GUID_TMDB', True)
    guid_tvdb = _bool('TVDB_GUID_TVDB', True)
    # Movies as well, as a second provider from the same server: add
    # http://<host>:8081/tvdb/movies to Plex for movie libraries. Its own
    # identifier, because Plex accepts a secondary provider only when its
    # types fit the primary's (Plex Movie: movies; Plex Series: TV), so one
    # provider for both could never be a secondary. Off: /tvdb only.
    movies = _bool('TVDB_MOVIES', True)
    movies_identifier = _str('TVDB_MOVIES_IDENTIFIER',
                             identifier + '.movies')
    movies_title = _str('TVDB_MOVIES_TITLE', title + ' Movies')
    # Plex's own metadata in Fix Match, for the titles TheTVDB doesn't have
    # (see plexmeta.py). It needs a Plex account token; without one
    # nothing from Plex is offered. TVDB_PLEX_FALLBACK=false turns it off
    # with the token still set.
    plex_token = _str('PLEX_TOKEN', '').strip()
    plex_fallback = _bool('TVDB_PLEX_FALLBACK', True)
    plex_base = _str('PLEX_METADATA_BASE',
                     'https://metadata.provider.plex.tv')
    # TMDB's metadata, the other Fix Match source (see tmdbmeta.py): its
    # v3 API Key or v4 API Read Access Token.
    tmdb_key = _str('TMDB_API_KEY', '').strip()
    tmdb_base = _str('TMDB_API_BASE', 'https://api.themoviedb.org/3')
    # Which of the two Fix Match uses, in order: the first one's results
    # list first, and a title both have is offered once, from the first.
    # "tmdb,plex" (the default), "plex,tmdb", "plex", "tmdb" or "off". A
    # source without its key (TMDB_API_KEY, PLEX_TOKEN) is skipped.
    fallback_order = _fallback_order(os.environ.get('TVDB_FALLBACK'),
                                     plex_fallback)
    # TMDB's data through a metamirror server, for installs without
    # TMDB_API_KEY (see mmtmdb.py): the Fix Match fallback, items matched
    # to TMDB, and TMDB's ratings, taglines and reviews. TMDB_API_KEY,
    # when set, goes straight to TMDB and these are ignored. The key is one
    # shared key that only gives TMDB's data; it is not a secret.
    metamirror = _bool('TVDB_METAMIRROR', False)
    metamirror_url = _str('METAMIRROR_URL', METAMIRROR_URL).strip()
    metamirror_key = _str('METAMIRROR_KEY', METAMIRROR_KEY).strip()
    metamirror_enrich = _bool('TVDB_METAMIRROR_ENRICH', True)
    # What TheTVDB doesn't have, from the sources that do (see enrich.py).
    # Each setting is named for its source, which needs its own key.
    # Ratings: PLEX_RATINGS, the IMDb, Rotten Tomatoes and TMDB ratings
    # Plex's own agents show (needs PLEX_TOKEN); TMDB_RATINGS, TMDB's own
    # rating, used when Plex has none for a title, and for episodes in
    # aired order (needs TMDB_API_KEY).
    plex_ratings = _bool('PLEX_RATINGS', True)
    tmdb_ratings = _bool('TMDB_RATINGS', True)
    rating_sources = [name for name, on in (('plex', plex_ratings),
                                            ('tmdb', tmdb_ratings)) if on]
    # A tagline for shows and movies, from TMDB (needs TMDB_API_KEY).
    tmdb_taglines = _bool('TMDB_TAGLINES', True)
    # Movie reviews by TMDB's users (needs TMDB_API_KEY), shown in Plex's
    # Reviews row; at most TMDB_REVIEWS_MAX, each cut to about 700
    # characters with a link to the full review.
    tmdb_reviews = _bool('TMDB_REVIEWS', True)
    tmdb_reviews_max = _int('TMDB_REVIEWS_MAX', 5)
    # Photos and character names TheTVDB lacks for a show's or movie's
    # cast, from TMDB's cast for the same title, matched by name.
    tmdb_cast_fill = _bool('TMDB_CAST_FILL', True)

    # --- service ---
    log_level = _str('TVDB_LOG_LEVEL', 'INFO')


config = Config()
