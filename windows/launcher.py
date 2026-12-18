"""Windows entry point: tvdb-provider.exe.

The Docker image runs gunicorn, which doesn't exist on Windows. This
serves the same app with waitress instead, in one process with eight
threads, so the in-memory cache is shared exactly as it is in Docker.

Settings come from tvdb-provider.env in the exe's own folder, in the same
KEY=value form as the Docker .env. Real environment variables win over the
file. On first run, when there is no file, a commented one is written and
the exe stops so the API key can be filled in.

Windows-only settings, also in that file:
  TVDB_HOST      address to listen on (default 0.0.0.0, every interface)
  PORT           port to listen on (default 8081)
  TVDB_LOG_FILE  true/false: also log to tvdb-provider.log (default true)
  TVDB_LOG_LEVEL is the same setting Docker uses (default INFO)
"""
import logging
import logging.handlers
import os
import sys

CONFIG_NAME = 'tvdb-provider.env'
LOG_NAME = 'tvdb-provider.log'
TRUE = ('1', 'true', 'yes', 'on')

WINDOWS_SECTION = '''
# --- Windows ------------------------------------------------------------
# Address and port to listen on. 0.0.0.0 accepts connections from other
# machines, which Plex needs if it runs somewhere else. Windows Firewall
# asks about this the first time; allow it on private networks.
#TVDB_HOST=0.0.0.0
#PORT=8081

# Also write the log to tvdb-provider.log next to the exe. It rolls over
# at 5 MB and keeps three old files.
#TVDB_LOG_FILE=true

# Running this next to the Docker provider on one Plex server? Plex allows
# one provider per identifier, so give this one its own (it must start
# with tv.plex.agents.custom.) and a different PORT:
#TVDB_IDENTIFIER=tv.plex.agents.custom.tvdbwin
#TVDB_TITLE=TheTVDB Windows
'''


def home():
    """The folder the exe (or this script) lives in."""
    if getattr(sys, 'frozen', False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def bundled(name):
    """A file packed into the exe, or the repo copy when run as a script."""
    base = getattr(sys, '_MEIPASS', None) or \
        os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
    return os.path.join(base, name)


def read_env_file(path):
    """KEY=value lines into os.environ. Real environment variables win."""
    loaded = 0
    with open(path, encoding='utf-8-sig') as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            if line.startswith('export '):
                line = line[len('export '):]
            key, value = line.split('=', 1)
            key, value = key.strip(), value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in '"\'':
                value = value[1:-1]
            if key and key not in os.environ:
                os.environ[key] = value
                loaded += 1
    return loaded


def resolve_cache_file(folder):
    """A relative TVDB_CACHE_FILE is next to the exe, not wherever Windows
    happened to start it from (System32 for a service or a shortcut)."""
    value = os.environ.get('TVDB_CACHE_FILE', '').strip()
    if value and not os.path.isabs(os.path.expanduser(value)):
        os.environ['TVDB_CACHE_FILE'] = os.path.join(folder, value)


def write_template(path):
    try:
        with open(bundled('.env.example'), encoding='utf-8') as fh:
            text = fh.read()
    except OSError:
        text = 'TVDB_API_KEY=\nTVDB_PIN=\n'
    with open(path, 'w', encoding='utf-8', newline='\r\n') as fh:
        fh.write(text.rstrip('\n') + '\n' + WINDOWS_SECTION)


def setup_logging(folder):
    level = getattr(logging, os.environ.get('TVDB_LOG_LEVEL', 'INFO').upper(),
                    logging.INFO)
    fmt = logging.Formatter('%(asctime)s %(levelname)s %(name)s: %(message)s')
    root = logging.getLogger()
    root.setLevel(level)
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    root.addHandler(console)
    log_path = None
    if os.environ.get('TVDB_LOG_FILE', 'true').strip().lower() in TRUE:
        log_path = os.path.join(folder, LOG_NAME)
        handler = logging.handlers.RotatingFileHandler(
            log_path, maxBytes=5 * 1024 * 1024, backupCount=3,
            encoding='utf-8')
        handler.setFormatter(fmt)
        root.addHandler(handler)
    return log_path


def pause():
    """Keep a double-clicked window open long enough to read the error."""
    if sys.stdin and sys.stdin.isatty():
        try:
            input('Press Enter to close.')
        except (EOFError, KeyboardInterrupt):
            pass


def main():
    folder = home()
    config_path = os.path.join(folder, CONFIG_NAME)
    if not os.path.exists(config_path):
        write_template(config_path)
        print('Wrote %s' % config_path)
        print('Put your TheTVDB API key (and PIN, if your key needs one) in '
              'it, then start tvdb-provider again.')
        pause()
        return 1
    read_env_file(config_path)
    resolve_cache_file(folder)

    # Config is read when the package is imported, so only import it now.
    log_path = setup_logging(folder)
    from tvdb_provider import create_app
    from tvdb_provider.config import config
    import waitress

    log = logging.getLogger('tvdb_provider.windows')
    host = os.environ.get('TVDB_HOST', '0.0.0.0')
    try:
        port = int(os.environ.get('PORT', '8081'))
    except ValueError:
        log.error('PORT=%r is not a number', os.environ.get('PORT'))
        pause()
        return 1

    app = create_app()
    log.info('tvdb-provider %s for Windows', config.version)
    log.info('settings: %s', config_path)
    log.info('log file: %s', log_path or 'off')
    log.info('add this to Plex: http://<this-pc>:%d/tvdb', port)
    log.info('and for movie libraries: http://<this-pc>:%d/tvdb/movies',
             port)
    try:
        waitress.serve(app, host=host, port=port, threads=8,
                       ident='tvdb-provider')
    except OSError as exc:
        log.error('could not listen on %s:%d (%s). Is something else using '
                  'the port? Set PORT in %s to change it.',
                  host, port, exc, CONFIG_NAME)
        pause()
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
