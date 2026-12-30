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
TRIM_BATCH = 5000         # entries dropped in one round when over the cap
TRIM_PAGES = 10000        # free pages handed back in one round (40 MB)
TRIM_PAUSE = 0.05         # seconds the lock is let go between rounds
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
        self._trimmer = None        # the thread cutting the file down
        self._cutting = False       # over the cap, not yet back under it
        self._cut = [0, 0]          # size it was, entries dropped so far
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
                    self._trim_later()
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
                self._give_back()
            except Exception as exc:
                self._fail('clear failed: %s' % exc)

    # ---------------------------------------------------- housekeeping

    def _cleanup(self):
        """Startup: drop what no TTL could still use. The cap is seen to
        after that, off this thread (_trim_later)."""
        with self._lock:
            if self.max_age:
                self._conn.execute('DELETE FROM entries WHERE stored_at < ?',
                                   (time.time() - self.max_age,))
            self._trim_later()

    def _trim_later(self):
        """Bring the file under its cap, on a thread of its own. Caller
        holds the lock.

        Cutting a file down is seconds of work: a 650 MB one to 450 MB
        took 9 to 23 on an SSD (2026-12-30). Done where it used to be,
        that was the provider not starting until it finished (and
        gunicorn restarts a worker that takes over 30 seconds to come
        up), or a request waiting on the lock for all of it. So it goes
        a few thousand entries at a time, with the lock let go between
        rounds: requests are answered in between, and what a round did
        stays done if the process stops part way.
        """
        self._since_trim = 0
        self._bytes_since_trim = 0
        if self._trimmer is not None and self._trimmer.is_alive():
            return
        # Free pages are normal (the next entries go into them); they are
        # only worth a thread once there are a cap's twentieth of them.
        if self._used_bytes() <= self.max_bytes and \
                self._free_pages() * self._page_size() < self.max_bytes // 20:
            return
        self._trimmer = threading.Thread(
            target=self._trim_rounds, name='tvdb-cache-trim', daemon=True)
        self._trimmer.start()

    def _trim_rounds(self):
        """The cutting-down thread: a round, the lock let go, the next."""
        while True:
            with self._lock:
                if not self.enabled:
                    return
                try:
                    if not self._trim_round():
                        return
                except Exception as exc:
                    self._fail('trim failed: %s' % exc)
                    return
            time.sleep(TRIM_PAUSE)

    def settle(self, timeout=120):
        """Wait until the file isn't being cut down any more."""
        thread = self._trimmer
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def _stored_bytes(self):
        """Size of what's stored, about what the file needs. Caller holds
        the lock."""
        return self._conn.execute(
            'SELECT COALESCE(SUM(LENGTH(value)), 0) + '
            'COALESCE(SUM(LENGTH(key)), 0) FROM entries').fetchone()[0]

    def _used_bytes(self):
        """What the entries take in the file: its pages in use (free pages
        are handed back, so they don't count). Caller holds the lock."""
        def one(pragma):
            return self._conn.execute('PRAGMA ' + pragma).fetchone()[0]
        return (one('page_count') - one('freelist_count')) * one('page_size')

    def _give_back(self):
        """Hand the file's free pages back to the disk. Caller holds the
        lock. The pragma frees a page per step, so it has to be read to
        the end: executed and left, it freed one page and the file stayed
        at its peak (62 MB of free pages in a 685 MB file, seen
        2026-12-30)."""
        self._conn.execute('PRAGMA incremental_vacuum').fetchall()

    def _free_pages(self):
        return self._conn.execute('PRAGMA freelist_count').fetchone()[0]

    def _page_size(self):
        return self._conn.execute('PRAGMA page_size').fetchone()[0]

    def _trim(self):
        """Everything _trim_later does, here and now. Caller holds the
        lock."""
        while self._trim_round():
            pass

    def _trim_round(self):
        """One step of bringing the file under its cap: drop a batch of
        the oldest entries, or hand back a batch of free pages, or finish.
        True while there is more to do. Caller holds the lock.

        The cap is on the pages the file uses, not on the sum of what is
        stored in them. Up to 1.4.5 it was the sum, and a file capped at
        500 MB held 510 MB of entries in 620 MB of pages.
        """
        used = self._used_bytes()
        if not self._cutting and used > self.max_bytes:
            self._cutting, self._cut = True, [used, 0]
        if self._cutting:
            # Down to 90% of the cap, so it isn't cutting on every check.
            over = used - (self.max_bytes - self.max_bytes // 10)
            # An entry's size is less than the pages it takes, so a round
            # can fall short; the next one measures again.
            doomed, freed = [], 0
            rows = self._conn.execute(
                'SELECT rowid, COALESCE(LENGTH(value), 0) + LENGTH(key) '
                'FROM entries ORDER BY stored_at LIMIT ?',
                (TRIM_BATCH if over > 0 else 0,))
            for rowid, size in rows:
                doomed.append((rowid,))
                freed += size
                if freed >= over:
                    break
            rows.close()
            if doomed:
                # One transaction a round. The connection commits every
                # statement by itself otherwise: a commit per entry.
                self._conn.execute('BEGIN')
                self._conn.executemany('DELETE FROM entries WHERE rowid=?',
                                       doomed)
                self._conn.execute('COMMIT')
                self._cut[1] += len(doomed)
                return True
            self._cutting = False
        if self._free_pages():
            # Handed back to the disk a batch at a time as well. The
            # pragma frees a page per step, so it is read to the end.
            self._conn.execute('PRAGMA incremental_vacuum(%d)'
                               % TRIM_PAGES).fetchall()
            return True
        # The deletes are in the write-ahead log until it is folded in;
        # left alone it stays the size of everything just dropped.
        self._conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchall()
        if self._cut[1]:
            log.info('cache file was %d MB with a cap of %d MB: dropped '
                     'the %d oldest entries, now %d MB',
                     self._cut[0] // MB, self.max_bytes // MB, self._cut[1],
                     self._used_bytes() // MB)
            self._cut = [0, 0]
        return False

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
