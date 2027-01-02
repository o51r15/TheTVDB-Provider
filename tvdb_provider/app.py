"""Plex custom metadata provider for TheTVDB.

Plex is removing TheTVDB as a metadata source on 2026-12-03, and DVD and
absolute episode ordering exist in Plex only through it.

Shows at /tvdb, movies at /tvdb/movies (two providers, so each can be a
secondary under Plex Series or Plex Movie). Each show lists the TheTVDB
orders it has, and
Plex shows them in that show's Episode ordering setting. Up to v1.0.0
there was one provider per order instead (/aired, /dvd, ...); those are
gone.

Implements the provider contract documented at
https://developer.plex.tv/pms/  (API Info -> Metadata Providers).
"""
import logging
import re

from flask import Flask, jsonify

from .config import api_key_problem, config
from . import plexmeta, fanart, mmtmdb, series, tmdbmeta, tvdb

log = logging.getLogger(__name__)

PATH = '/tvdb'
MOVIES_PATH = '/tvdb/movies'


IDENTIFIER_RE = re.compile(r'^tv\.plex\.agents\.custom\.[A-Za-z0-9.]+$')


def identifier_problems():
    """What's wrong with the identifiers, as log lines; [] when nothing.

    Plex takes a provider with a malformed identifier without complaint
    and then fails every match ("Invalid metadata type (-1)" in its log,
    nothing in the library), which is hard to trace back to the setting.
    """
    out = []
    names = [('TVDB_IDENTIFIER', config.identifier)]
    if config.movies:
        names.append(('TVDB_MOVIES_IDENTIFIER', config.movies_identifier))
    for setting, value in names:
        if not IDENTIFIER_RE.match(value or ''):
            out.append('%s=%r: Plex needs tv.plex.agents.custom. followed by '
                       'letters, numbers and dots only' % (setting, value))
    if config.movies and config.identifier == config.movies_identifier:
        out.append('TVDB_IDENTIFIER and TVDB_MOVIES_IDENTIFIER are the same; '
                   'shows and movies need one each')
    return out


# The largest request body read, in bytes. A larger one is answered 413.
MAX_BODY = 1024 * 1024

_KEY_IN_URL_RE = re.compile(r'((?:api_key|apikey|token)=)[^&\s"\']+',
                            re.IGNORECASE)


class _NoKeysInUrls(logging.Filter):
    """Takes a key out of an address before it is logged.

    At TVDB_LOG_LEVEL=DEBUG the HTTP library logs every request it makes
    with its full address, and TMDB's v3 key travels in the address
    ("GET /3/movie/603?api_key=..."). Debug logs get pasted into issues,
    and the Windows build writes them to a file."""

    def filter(self, record):
        try:
            text = record.getMessage()
        except Exception:
            return True
        clean = _KEY_IN_URL_RE.sub(r'\1***', text)
        if clean != text:
            record.msg, record.args = clean, None
        return True


def keep_keys_out_of_logs():
    """Put the filter on the HTTP library's loggers, once."""
    for name in ('urllib3.connectionpool', 'urllib3', 'requests'):
        logger = logging.getLogger(name)
        if not any(isinstance(f, _NoKeysInUrls) for f in logger.filters):
            logger.addFilter(_NoKeysInUrls())


def create_app():
    logging.basicConfig(
        level=getattr(logging, config.log_level.upper(), logging.INFO),
        format='%(asctime)s %(levelname)s %(name)s: %(message)s')

    keep_keys_out_of_logs()

    app = Flask(__name__)
    # What Plex posts is a few hundred bytes. Without a cap a client could
    # post a body as large as the memory, and the whole of it is read.
    app.config['MAX_CONTENT_LENGTH'] = MAX_BODY
    app.register_blueprint(
        series.make_tv_provider('tvdb', config.identifier, config.title),
        url_prefix=PATH)
    if config.movies:
        app.register_blueprint(
            series.make_tv_provider('tvdbmovies', config.movies_identifier,
                                    config.movies_title, media='movie'),
            url_prefix=MOVIES_PATH)

    @app.route('/health')
    def health():
        return jsonify({
            'status': 'ok',
            'apiKeyConfigured': bool(config.api_key),
            'pinConfigured': bool(config.pin),
            'languageOverride': config.language or None,
            'provider': {'path': PATH, 'identifier': config.identifier,
                         'title': config.title, 'version': config.version},
            'orderFallback': config.order_fallback,
            'movies': ({'path': MOVIES_PATH,
                        'identifier': config.movies_identifier,
                        'title': config.movies_title}
                       if config.movies else None),
            'plexFallback': plexmeta.searchable(),
            # Fix Match sources in order, only those with their key set.
            'tmdbRoute': tmdbmeta.route(),
            'metamirror': mmtmdb.stats() if mmtmdb.enabled() else None,
            'fallback': [n for n in config.fallback_order
                         if {'plex': plexmeta.searchable,
                             'tmdb': tmdbmeta.searchable}[n]()],
            'cache': tvdb.cache_stats(),
            'fanart': fanart.stats(),
            'selftest': '%s/selftest?q=<show>' % PATH,
        })

    @app.route('/orders')
    def orders():
        """TheTVDB's season types, live.

        Doubles as the cheapest proof that the key and PIN work: it is an
        authenticated call that needs no series id.
        """
        types = tvdb.season_types()
        if not types:
            return jsonify({
                'status': 'error',
                'error': 'could not read /seasons/types - check '
                         'TVDB_API_KEY and TVDB_PIN',
            }), 503
        return jsonify({
            'status': 'ok',
            'seasonTypes': [
                {'id': t.get('id'),
                 'name': t.get('name'),
                 'type': t.get('type')}
                for t in types if isinstance(t, dict)
            ],
        })

    @app.errorhandler(400)
    def bad_request(err):
        return jsonify({'error': 'bad request'}), 400

    @app.errorhandler(404)
    def not_found(err):
        return jsonify({'error': 'not found'}), 404

    @app.errorhandler(500)
    def server_error(err):
        log.exception('unhandled error')
        return jsonify({'error': 'internal error'}), 500

    # Try the credentials now rather than guessing about them. A warning
    # that TVDB_PIN is unset is misleading on a licensed key, which works
    # without one; and a key that is wrong is better discovered at boot
    # than on the first library scan.
    if config.api_key_note:
        log.info(config.api_key_note)
    if not config.api_key:
        log.warning('TVDB_API_KEY is not set - upstream requests will fail')
    elif tvdb.login():
        log.info('TheTVDB credentials accepted (PIN %s)',
                 'supplied' if config.pin else 'not needed')
    elif tvdb.last_login_failure['kind'] == 'unreachable':
        log.error('Could not reach TheTVDB to check the API key. It will be '
                  'tried again on the first request')
    elif api_key_problem(config.api_key):
        log.error('TheTVDB rejected the API key. %s',
                  api_key_problem(config.api_key))
    elif not config.pin:
        log.error('TheTVDB rejected the API key and no TVDB_PIN is set - a '
                  'user-supported project key needs each subscriber PIN')
    else:
        log.error('TheTVDB rejected the API key and PIN')

    # The file is opened at import, before logging is set up, so its
    # state is said again here where it will be seen.
    store = tvdb._cache.store
    if store is not None and store.enabled:
        log.info('cache file %s: %d entries kept from before',
                 store.path, store.rows())
    elif store is not None:
        log.error('TVDB_CACHE_FILE is set but not in use, so the cache is '
                  'in memory only: %s', store.error)

    for problem in identifier_problems():
        log.error(problem)
    log.info('provider %s registered at %s', config.identifier, PATH)
    if config.movies:
        log.info('provider %s registered at %s', config.movies_identifier,
                 MOVIES_PATH)
    return app
