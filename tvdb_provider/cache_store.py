"""Optional SQLite file behind the in-memory cache (TVDB_CACHE_FILE).

The memory cache is lost on every restart and update, so a full library
refresh afterwards asks TheTVDB for everything again. This keeps the same
entries in one file as well. It is a second layer only: the memory cache
stays in front, with the same TTLs and the same single-flight, and every
entry keeps the time it was first stored, so a restart never makes
anything live longer than it would have.

Entries are stored zlib-compressed. TheTVDB's episode lists are big and
very repetitive (a long anime is ~700 KB per page, per order), and the
file is capped by size (TVDB_CACHE_FILE_MAX_MB), oldest dropped first,
with the freed space handed back so the file doesn't stay at its peak.

Off unless TVDB_CACHE_FILE is set. Whatever goes wrong with the file - bad
path, no permission, disk full, locked - the layer turns itself off with
one log line and the provider carries on in memory. A file that isn't a
database any more is moved aside to <name>.bad and started fresh, and one
written by another format version is simply started over: a cache is only
ever a copy.

One connection behind a lock: the provider is one process with threads,
in Docker (gunicorn, one worker) and on Windows (waitress) alike.
"""
import json
import logging
import os
import sqlite3
import threading
import time
import zlib

from .cache_core import NEGATIVE

log = logging.getLogger(__name__)

FORMAT_VERSION = '2'      # 1 stored plain JSON text
TRIM_EVERY = 500          # writes between size checks, at most
MB = 1024 * 1024

_shared = {}
_shared_lock = threading.Lock()


def shared(config):
    """The one Store for TVDB_CACHE_FILE, or None when it isn't set.

    TheTVDB and fanart.tv caches share the file, kept apart by namespace.
    """
    path = config.cache_file
    if not path:
        return None
    with _shared_lock:
        store = _shared.get(path)
        if store is None:
            longest = max(config.cache_ttl, config.static_cache_ttl,
                          config.episode_cache_ttl, config.negative_cache_ttl,
                          getattr(config, 'fanart_cache_ttl', 0))
            store = Store(path, config.cache_file_max_mb * MB, longest)
            _shared[path] = store
        return store


def _remove(path):
    for extra in ('', '-wal', '-shm'):
        if os.path.exists(path + extra):
            os.remove(path + extra)


class Store(object):
    def __init__(self, path, max_bytes=500 * MB, max_age=None):
        self.path = os.path.abspath(os.path.expanduser(path))
        self.max_bytes = max(1, int(max_bytes))
        self.max_age = max_age
        self.enabled = False
        self.error = None
        self.disk_hits = 0
        self.writes = 0
        self.skipped = 0
        self._lock = threading.Lock()
        self._conn = None
        self._since_trim = 0
        self._bytes_since_trim = 0
        self._open()

    # ------------------------------------------------------------- open

    def _connect(self):
        folder = os.path.dirname(self.path)
        if folder and not os.path.isdir(folder):
            os.makedirs(folder)
        # SQLite only says "unable to open database file"; say what to fix.
        # It needs to write the folder too, for its -wal and -shm files.
        if not os.access(folder or '.', os.W_OK):
            who = ('uid %s' % os.getuid()) if hasattr(os, 'getuid') \
                else 'this user'
            raise PermissionError('the folder %s is not writable by %s; in '
                                  'Docker, chown it to 1000:1000 or mount '
                                  'it read-write' % (folder, who))
        conn = sqlite3.connect(self.path, timeout=5,
                               check_same_thread=False,
                               isolation_level=None)
        try:
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if tables:
                row = None
                if 'meta' in tables:
                    row = conn.execute("SELECT value FROM meta WHERE "
                                       "name='format'").fetchone()
                if row is None or row[0] != FORMAT_VERSION:
                    # Another format: start the file over. Removing it,
                    # rather than dropping the table, lets the new one be
                    # set up for space to be handed back.
                    conn.close()
                    _remove(self.path)
                    log.info('cache file %s was another format; started '
                             'a new one', self.path)
                    return self._connect()
            else:
                # Only takes effect before the first table exists.
                conn.execute('PRAGMA auto_vacuum=INCREMENTAL')
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('PRAGMA synchronous=NORMAL')
            conn.execute('CREATE TABLE IF NOT EXISTS meta '
                         '(name TEXT PRIMARY KEY, value TEXT)')
            conn.execute("INSERT OR REPLACE INTO meta VALUES "
                         "('format', ?)", (FORMAT_VERSION,))
            conn.execute('CREATE TABLE IF NOT EXISTS entries ('
                         'ns TEXT NOT NULL, key TEXT NOT NULL, '
                         'stored_at REAL NOT NULL, negative INTEGER '
                         'NOT NULL, value BLOB, PRIMARY KEY (ns, key))')
            conn.execute('CREATE INDEX IF NOT EXISTS entries_age '
                         'ON entries (stored_at)')
        except Exception:
            conn.close()
            raise
        return conn

    def _open(self):
        try:
            try:
                self._conn = self._connect()
            except sqlite3.DatabaseError as exc:
                if isinstance(exc, sqlite3.OperationalError):
                    raise
                # "file is not a database" and the like: set it aside.
                bad = self.path + '.bad'
                log.warning('cache file %s is damaged (%s); moved to %s '
                            'and starting a new one', self.path, exc, bad)
                os.replace(self.path, bad)
                for extra in ('-wal', '-shm'):
                    if os.path.exists(self.path + extra):
                        os.remove(self.path + extra)
                self._conn = self._connect()
            self.enabled = True
            self._cleanup()
            log.info('cache file: %s (%d entries)', self.path, self.rows())
        except Exception as exc:
            self._fail('cannot use %s: %s' % (self.path, exc))

    def _fail(self, reason):
        """Turn the file off for good and say why, once."""
        if self.enabled or self.error is None:
            log.warning('cache file off, memory only from now on: %s',
                        reason)
        self.enabled = False
        self.error = reason
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    # ----------------------------------------------------------- access

    @staticmethod
    def _key(key):
        return json.dumps(key, separators=(',', ':'))

    def get(self, ns, key, ttl, negative_ttl=None):
        """-> (stored_at, value or NEGATIVE), or None if absent/expired.

        A negative entry expires on negative_ttl when one is given, not
        on the caller's (positive) ttl: the file must not resurrect a
        known-missing entry the memory layer has already let expire.
        """
        if not self.enabled:
            return None
        with self._lock:
            if not self.enabled:
                return None
            try:
                row = self._conn.execute(
                    'SELECT stored_at, negative, value FROM entries '
                    'WHERE ns=? AND key=?', (ns, self._key(key))).fetchone()
            except Exception as exc:
                self._fail('read failed: %s' % exc)
                return None
        if row is None:
            return None
        stored_at, negative, value = row
        limit = ttl
        if negative and negative_ttl is not None:
            limit = negative_ttl
        if time.time() - stored_at > limit:
            return None
        if negative:
            self.disk_hits += 1
            return stored_at, NEGATIVE
        try:
            value = json.loads(zlib.decompress(value))
        except (TypeError, ValueError, zlib.error):
            return None
        self.disk_hits += 1
        return stored_at, value

    def put(self, ns, key, value, stored_at=None):
        if not self.enabled:
            return
        negative = value is NEGATIVE
        try:
            blob = None if negative else zlib.compress(
                json.dumps(value, separators=(',', ':')).encode('utf-8'), 6)
            skey = self._key(key)
        except (TypeError, ValueError):
            self.skipped += 1   # memory only for this one
            return
        when = time.time() if stored_at is None else stored_at
        with self._lock:
            if not self.enabled:
                return
            try:
                self._conn.execute(
                    'INSERT OR REPLACE INTO entries VALUES (?, ?, ?, ?, ?)',
                    (ns, skey, when, 1 if negative else 0, blob))
                self.writes += 1
                self._since_trim += 1
                self._bytes_since_trim += len(blob or b'') + len(skey)
                if (self._since_trim >= TRIM_EVERY or
                        self._bytes_since_trim >= self.max_bytes // 20):
                    self._trim()
            except Exception as exc:
                self._fail('write failed: %s' % exc)

    def clear(self, ns=None):
        if not self.enabled:
            return
        with self._lock:
            try:
                if ns is None:
                    self._conn.execute('DELETE FROM entries')
                else:
                    self._conn.execute('DELETE FROM entries WHERE ns=?',
                                       (ns,))
                self._conn.execute('PRAGMA incremental_vacuum')
            except Exception as exc:
                self._fail('clear failed: %s' % exc)

    # ---------------------------------------------------- housekeeping

    def _cleanup(self):
        """Startup: drop what no TTL could still use, then the cap."""
        with self._lock:
            if self.max_age:
                self._conn.execute('DELETE FROM entries WHERE stored_at < ?',
                                   (time.time() - self.max_age,))
            self._trim()

    def _stored_bytes(self):
        """Size of what's stored, about what the file needs. Caller holds
        the lock."""
        return self._conn.execute(
            'SELECT COALESCE(SUM(LENGTH(value)), 0) + '
            'COALESCE(SUM(LENGTH(key)), 0) FROM entries').fetchone()[0]

    def _trim(self):
        """Oldest first down to the size cap, then hand the freed space
        back. Caller holds the lock."""
        self._since_trim = 0
        self._bytes_since_trim = 0
        over = self._stored_bytes() - self.max_bytes
        if over <= 0:
            return
        # Down to 90% of the cap, so it isn't trimming on every write.
        over += self.max_bytes // 10
        doomed, freed = [], 0
        for rowid, size in self._conn.execute(
                'SELECT rowid, COALESCE(LENGTH(value), 0) + LENGTH(key) '
                'FROM entries ORDER BY stored_at').fetchall():
            doomed.append((rowid,))
            freed += size
            if freed >= over:
                break
        self._conn.executemany('DELETE FROM entries WHERE rowid=?', doomed)
        self._conn.execute('PRAGMA incremental_vacuum')

    # ---------------------------------------------------------- report

    def rows(self):
        if not self.enabled:
            return 0
        with self._lock:
            try:
                return self._conn.execute('SELECT COUNT(*) FROM entries'
                                          ).fetchone()[0]
            except Exception as exc:
                self._fail('count failed: %s' % exc)
                return 0

    def size(self):
        total = 0
        for extra in ('', '-wal', '-shm'):
            try:
                total += os.path.getsize(self.path + extra)
            except OSError:
                pass
        return total

    def stats(self):
        out = {'enabled': self.enabled, 'path': self.path,
               'maxBytes': self.max_bytes, 'diskHits': self.disk_hits,
               'writes': self.writes}
        if self.enabled:
            out['entries'] = self.rows()
            out['bytes'] = self.size()
        if self.error:
            out['error'] = self.error
        return out

    def close(self):
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None
            self.enabled = False
