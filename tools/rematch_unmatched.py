#!/usr/bin/env python3
"""Re-match shows whose seasons or episodes never matched.

Before 1.2.1, a season whose show came with a plex:// id (a library that
used Plex's own agent before) or with only a title got no match, and Plex
kept the whole season as "Episode 1", "Episode 2"... placeholders. A
refresh never re-matches, so updating the provider doesn't repair them on
its own. This finds every show on the provider's agent that still has
unmatched seasons or episodes and re-matches it to the series it is
already matched to, which matches its seasons and episodes again.

    python3 rematch_unmatched.py --plex http://192.168.1.10:32400
    python3 rematch_unmatched.py --plex http://192.168.1.10:32400 --apply

The first form only lists what it would change. Your Plex token is read
from the PLEX_TOKEN environment variable or --token, and is never printed.
Standard library only, Python 3.9+.

What it can't fix, and lists instead: a show with nothing matched at all
(no TheTVDB id on the show or any season, so there's nothing to re-match
it to), a show whose seasons point at more than one series, and a show
still on another agent's id whose seasons point at a series that doesn't
look like it. All need Fix Match in Plex.

That last check needs the provider: for a show still on a plex:// id, the
series its seasons point at is looked up there (--provider, by default
http://127.0.0.1:8081/tvdb, which inside the container is the provider
itself) and the show is only re-matched when the series' title and year
agree with the show's in Plex. 1.2.1 to 1.3.0 could match a season to a
different series with the same name, such as a remake, and re-matching
the whole show to it moved the show to that series.
"""
import argparse
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_AGENT = 'tv.plex.agents.custom.tvdb'
PAGE = 200


class Plex(object):
    """Just enough of Plex's API, JSON in and out."""

    def __init__(self, base, token, timeout=60):
        self.base = base.rstrip('/')
        self.token = token
        self.timeout = timeout

    def _request(self, method, path, params=None):
        url = self.base + path
        if params:
            url += ('&' if '?' in url else '?') + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, method=method, headers={
            'Accept': 'application/json', 'X-Plex-Token': self.token})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            body = resp.read()
        return json.loads(body) if body.strip() else {}

    def get(self, path, params=None):
        return self._request('GET', path, params).get('MediaContainer', {})

    def put(self, path, params=None, timeout=None):
        saved = self.timeout
        self.timeout = timeout or saved
        try:
            self._request('PUT', path, params)
        finally:
            self.timeout = saved

    def all_items(self, path, key='Metadata'):
        """Every item of a container, a page at a time."""
        out, start = [], 0
        while True:
            page = self.get(path, {'X-Plex-Container-Start': start,
                                   'X-Plex-Container-Size': PAGE})
            items = page.get(key) or []
            out.extend(items)
            start += len(items)
            total = page.get('totalSize')
            # Without totalSize, a short page is the last one.
            if not items or (start >= total if isinstance(total, int)
                             else len(items) < PAGE):
                return out


class Provider(object):
    """The TheTVDB provider, to look a series up before trusting it."""

    def __init__(self, base, timeout=30):
        self.base = base.rstrip('/')
        self.timeout = timeout

    def show(self, series_id):
        """-> (title, year) of a series, or None if the provider can't say."""
        req = urllib.request.Request(
            '%s/library/metadata/show-%s' % (self.base, series_id),
            headers={'Accept': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read() or b'{}')
        except (urllib.error.URLError, OSError, ValueError):
            return None
        # Something other than the provider on that address (a proxy's
        # error page, a bare list) is "can't say", not a crash mid-run.
        container = data.get('MediaContainer') if isinstance(data, dict) \
            else None
        items = container.get('Metadata') if isinstance(container, dict) \
            else None
        if not isinstance(items, list) or not items or \
                not isinstance(items[0], dict):
            return None
        return items[0].get('title') or '', items[0].get('year')


def comparable(text):
    """A title reduced to letters and digits, in any script."""
    text = unicodedata.normalize('NFKC', text or '').casefold()
    return re.sub(r'[\W_]+', '', text)


TRAILING_TAG_RE = re.compile(r'\s*\([^()]*\)\s*$')


def name_forms(text):
    """A name as it is and without trailing tags such as "(2026)" or
    "(US)", which TheTVDB adds to tell same-named shows apart."""
    text = text or ''
    forms = {comparable(text)}
    while TRAILING_TAG_RE.search(text):
        text = TRAILING_TAG_RE.sub('', text)
        forms.add(comparable(text))
    forms.discard('')
    return forms


def looks_like(show, found):
    """-> '' if the series (title, year) agrees with the show in Plex,
    else why not."""
    if found is None:
        return "the provider couldn't look the series up"
    title, year = found
    names = name_forms(show.get('title')) | name_forms(show.get('originalTitle'))
    if not names & name_forms(title):
        return 'the series is called "%s"' % title
    show_year = show.get('year')
    if not isinstance(show_year, int) or not isinstance(year, int):
        return 'no year to check against'
    if abs(show_year - year) > 1:
        return 'the series is from %d, the show from %d' % (year, show_year)
    return ''


def ours(guid, agent):
    return isinstance(guid, str) and guid.startswith(agent + '://')


def series_from_guid(guid, agent):
    """The TheTVDB series id in one of the provider's own guids, or None.

    Show `…://show/show-354020`, season `…://season/season-354020-official-1`
    or `season-354020-1`. Episode guids carry an episode id, not a series
    id, so they aren't used.
    """
    if not ours(guid, agent):
        return None
    tail = guid.split('://', 1)[1]
    for prefix in ('show/show-', 'season/season-'):
        if tail.startswith(prefix):
            first = tail[len(prefix):].split('-')[0]
            return first if first.isdigit() else None
    return None


def plural(n, one, many=None):
    return '%d %s' % (n, one if n == 1 else (many or one + 's'))


class Scan(object):
    """What a pass over the libraries found, including what it skipped."""

    def __init__(self):
        self.tv_libraries = []   # (title, agent) of every TV library
        self.checked = []        # (title, number of shows) actually checked
        self.missing_names = []  # --library names not found on the agent
        self.shows = 0           # shows checked
        self.affected = []       # (library, show, n seasons, n episodes)
        self.not_matched = []    # (library, show): nothing of ours at all
        self.mixed = []          # (library, show, [series ids])
        self.doubtful = []       # (library, show, series id, reason)


def check_show(plex, show, agent, seasons=None):
    """-> (unmatched seasons, unmatched episodes) under a matched show."""
    key = show['ratingKey']
    if seasons is None:
        seasons = plex.all_items('/library/metadata/%s/children' % key)
    episodes = plex.all_items('/library/metadata/%s/allLeaves' % key)
    bad_seasons = [s for s in seasons
                   if s.get('type') == 'season' and not ours(s.get('guid'), agent)]
    bad_episodes = [e for e in episodes if not ours(e.get('guid'), agent)]
    return bad_seasons, bad_episodes


def scan(plex, agent, names=None, out=sys.stdout, provider=None):
    """Check every show in the TV libraries on the agent.

    Two shapes can be re-matched: a show that is matched but has
    unmatched seasons or episodes (#16), and a show still holding another
    agent's id (plex://) whose seasons did match - the series id is then
    read from a season. Each gets a 'target' guid: the one it will be
    re-matched to. Shows that can't be are recorded, not dropped.

    The second shape is only re-matched when the provider confirms the
    series has the show's title and year. Without a provider, or when it
    disagrees, the show goes on the doubtful list instead.
    """
    result = Scan()
    tv = [d for d in plex.get('/library/sections').get('Directory') or []
          if d.get('type') == 'show']
    result.tv_libraries = [(d.get('title'), d.get('agent')) for d in tv]
    libs = [d for d in tv if d.get('agent') == agent]
    if names:
        titles = set(d.get('title') for d in libs)
        result.missing_names = [n for n in names if n not in titles]
        libs = [d for d in libs if d.get('title') in names]

    for lib in libs:
        shows = plex.all_items('/library/sections/%s/all' % lib['key'])
        print('%s: checking %s' % (lib['title'], plural(len(shows), 'show')),
              file=out)
        result.checked.append((lib['title'], len(shows)))
        result.shows += len(shows)
        for show in shows:
            seasons = plex.all_items('/library/metadata/%s/children'
                                     % show['ratingKey'])
            if ours(show.get('guid'), agent):
                target = show['guid']
            else:
                ids = set(series_from_guid(s.get('guid'), agent)
                          for s in seasons)
                ids.discard(None)
                if not ids:
                    result.not_matched.append((lib['title'], show))
                    continue
                if len(ids) > 1:
                    result.mixed.append((lib['title'], show, sorted(ids)))
                    continue
                series_id = ids.pop()
                why = looks_like(show, provider.show(series_id)
                                 if provider else None)
                if why:
                    result.doubtful.append((lib['title'], show, series_id,
                                            why))
                    continue
                target = '%s://show/show-%s' % (agent, series_id)
            bad_seasons, bad_episodes = check_show(plex, show, agent, seasons)
            if bad_seasons or bad_episodes or target != show.get('guid'):
                show = dict(show, target=target)
                result.affected.append((lib['title'], show, len(bad_seasons),
                                        len(bad_episodes)))
    return result


def find_affected(plex, agent, names=None, out=sys.stdout, provider=None):
    """-> [(library, show, n seasons, n episodes)] that can be re-matched."""
    return scan(plex, agent, names, out, provider).affected


def rematch(plex, show, timeout=300):
    plex.put('/library/metadata/%s/match' % show['ratingKey'],
             {'guid': show.get('target') or show['guid'],
              'name': show.get('title', '')}, timeout=timeout)


def busy_titles(plex):
    """Titles Plex is in the middle of updating, from its activity list.

    Plex can get stuck updating a show whose episodes never matched (the
    single-episode refresh that never finishes, #16). While it is stuck it
    doesn't answer a re-match for that show; a Plex restart clears it.
    """
    try:
        acts = plex.get('/activities').get('Activity') or []
    except (urllib.error.URLError, OSError, ValueError):
        return []
    return [a.get('subtitle') or a.get('title') or '' for a in acts
            if 'metadata' in (a.get('type') or '')]


def stuck_on(show, busy):
    title = (show.get('title') or '').lower()
    return bool(title) and any(b.lower().startswith(title) for b in busy)


def report_nothing_checked(result, agent, names, out):
    """Explain why no show was checked. Always an error: exit 2."""
    if not result.tv_libraries:
        print('Plex has no TV libraries, so nothing was checked.', file=out)
        return 2
    on_agent = [t for t, a in result.tv_libraries if a == agent]
    if not on_agent:
        print('No TV library uses the agent %s, so nothing was checked.'
              % agent, file=out)
        print('TV libraries on this server and their agents:', file=out)
        for title, lib_agent in result.tv_libraries:
            print('  %s: %s' % (title, lib_agent), file=out)
        print('If one of them is on TheTVDB-Provider with a changed '
              'TVDB_IDENTIFIER, run again with --agent and that agent.',
              file=out)
        return 2
    print('No TV library on %s is called %s, so nothing was checked.'
          % (agent, ', '.join('"%s"' % n for n in result.missing_names)),
          file=out)
    print('TV libraries on %s: %s' % (agent, ', '.join(on_agent)), file=out)
    return 2


def report_skipped(result, out):
    if result.doubtful:
        print('\n%s still on another agent\'s id, whose seasons point at a '
              "series that doesn't look like the show. Re-matching would "
              'move the whole show to that series, so this script leaves '
              'them alone. Use Fix Match in Plex for these, and check their '
              'seasons are on the right series:'
              % plural(len(result.doubtful), 'show'), file=out)
        for lib, show, series_id, why in result.doubtful:
            print('  [%s] %s (%s): seasons on series %s, but %s'
                  % (lib, show.get('title'), show.get('year') or 'no year',
                     series_id, why), file=out)
    if result.not_matched:
        print('\n%s with nothing matched. There is no TheTVDB id on the '
              'show or any of its seasons to re-match to, so this script '
              'leaves them alone. Use Fix Match in Plex for these:'
              % plural(len(result.not_matched), 'show'), file=out)
        for lib, show in result.not_matched:
            print('  [%s] %s' % (lib, show.get('title')), file=out)
    if result.mixed:
        print('\n%s whose seasons point at different TheTVDB series. This '
              "script can't tell which is right, so it leaves them alone. "
              'Use Fix Match in Plex for these:'
              % plural(len(result.mixed), 'show'), file=out)
        for lib, show, ids in result.mixed:
            print('  [%s] %s: series %s'
                  % (lib, show.get('title'), ', '.join(ids)), file=out)


def main(argv=None, plex=None, out=None, provider=None):
    out = out or sys.stdout
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--plex', default='http://127.0.0.1:32400',
                    help='your Plex server, e.g. http://192.168.1.10:32400')
    ap.add_argument('--token', default=os.environ.get('PLEX_TOKEN'),
                    help='Plex token (default: the PLEX_TOKEN variable)')
    ap.add_argument('--agent',
                    default=os.environ.get('TVDB_IDENTIFIER') or DEFAULT_AGENT,
                    help='the provider identifier (default %(default)s)')
    ap.add_argument('--library', action='append',
                    help='only this library (repeatable)')
    ap.add_argument('--provider',
                    default=os.environ.get('TVDB_PROVIDER_URL') or
                    'http://127.0.0.1:8081/tvdb',
                    help='the provider, to check a series before re-matching '
                         'a show to it (default %(default)s)')
    ap.add_argument('--apply', action='store_true',
                    help='re-match the shows found (default: list only)')
    ap.add_argument('--pause', type=float, default=2.0,
                    help='seconds between shows when applying')
    ap.add_argument('--wait', type=float, default=60.0,
                    help='seconds to let Plex finish before re-checking')
    args = ap.parse_args(argv)
    if not args.token and plex is None:
        ap.error('set the PLEX_TOKEN environment variable or pass --token')

    plex = plex or Plex(args.plex, args.token)
    try:
        result = scan(plex, args.agent, args.library, out,
                      provider or Provider(args.provider))
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            print('Plex rejected the token (HTTP 401). Check PLEX_TOKEN.',
                  file=out)
        else:
            print('Plex answered HTTP %s. Check that %s is your Plex '
                  'server.' % (exc.code, args.plex), file=out)
        return 2
    except (urllib.error.URLError, OSError) as exc:
        print('Could not reach Plex at %s: %s' % (args.plex, exc), file=out)
        return 2

    if not result.checked:
        return report_nothing_checked(result, args.agent, args.library, out)
    if result.missing_names:
        print('Skipped: no TV library on %s is called %s.'
              % (args.agent, ', '.join('"%s"' % n
                                       for n in result.missing_names)),
              file=out)

    where = plural(len(result.checked), 'library', 'libraries')
    report_skipped(result, out)
    skipped = len(result.not_matched) + len(result.mixed) + \
        len(result.doubtful)

    if not result.affected:
        if skipped:
            print('\nNothing this script can re-match. %s checked in %s; '
                  'use Fix Match in Plex for the %s listed above.'
                  % (plural(result.shows, 'show'), where,
                     plural(skipped, 'show')), file=out)
        else:
            print('\nAll %s checked in %s are fully matched. Nothing to do.'
                  % (plural(result.shows, 'show'), where), file=out)
        return 0

    print('\n%s this script can re-match:'
          % plural(len(result.affected), 'show'), file=out)
    for lib, show, n_seasons, n_eps in result.affected:
        note = '' if show['target'] == show.get('guid') else \
            ' (show itself not matched; will match it to %s)' % \
            show['target'].split('://', 1)[1]
        print('  [%s] %s: %s, %s unmatched%s'
              % (lib, show.get('title'), plural(n_seasons, 'season'),
                 plural(n_eps, 'episode'), note), file=out)
    if not args.apply:
        print('\nNothing changed. Run again with --apply to re-match the %s '
              'above.' % plural(len(result.affected), 'show'), file=out)
        if skipped:
            print('--apply leaves the %s needing Fix Match alone.'
                  % plural(skipped, 'show'), file=out)
        return 0

    busy = busy_titles(plex)
    stuck = [s for _, s, _, _ in result.affected if stuck_on(s, busy)]
    if stuck:
        print('\nPlex is still busy updating: %s. If that never finishes, '
              'restart Plex Media Server first: a stuck update blocks the '
              're-match.' % ', '.join(s.get('title') for s in stuck),
              file=out)

    print('\nRe-matching...', file=out)
    for _, show, _, _ in result.affected:
        try:
            rematch(plex, show)
            print('  %s: re-match requested' % show.get('title'), file=out)
        except urllib.error.HTTPError as exc:
            print('  %s: Plex refused the re-match (HTTP %s).'
                  % (show.get('title'), exc.code), file=out)
        except (urllib.error.URLError, OSError) as exc:
            # TimeoutError is an OSError. One slow show shouldn't stop the
            # rest; the re-check below says whether it took.
            print('  %s: no answer from Plex (%s). It may still be working '
                  'on it, or be stuck updating this show: if it stays '
                  'unmatched, restart Plex and run this again.'
                  % (show.get('title'), exc), file=out)
        time.sleep(args.pause)

    print('\nWaiting %d seconds for Plex to finish, then checking again...'
          % args.wait, file=out)
    time.sleep(args.wait)
    left = 0
    for _, show, _, _ in result.affected:
        seasons, episodes = check_show(plex, show, args.agent)
        now = plex.get('/library/metadata/%s' % show['ratingKey'])
        now = (now.get('Metadata') or [{}])[0].get('guid')
        if seasons or episodes or not ours(now, args.agent):
            left += 1
            print('  %s: still %s, %s unmatched%s'
                  % (show.get('title'), plural(len(seasons), 'season'),
                     plural(len(episodes), 'episode'),
                     '' if ours(now, args.agent) else
                     ', show itself not matched'), file=out)
        else:
            print('  %s: fixed' % show.get('title'), file=out)
    total = len(result.affected)
    if left:
        print('\n%d of %s fixed, %d not.' % (total - left,
                                              plural(total, 'show'), left),
              file=out)
        print('Plex may still be working on them: wait a few minutes and run '
              'this again, or use --wait 300. If the same shows stay on the '
              "list, their files don't match a season or episode TheTVDB has "
              "in the show's episode order: check the file numbering and the "
              "show's Episode ordering in Plex, or use Fix Match.", file=out)
    else:
        print('\nAll %s fixed.' % plural(total, 'show'), file=out)
    if skipped:
        print('Still to do by hand: Fix Match in Plex for the %s listed '
              'earlier.' % plural(skipped, 'show'), file=out)
    return 1 if left else 0


if __name__ == '__main__':
    try:
        # A show title the console can't encode shouldn't stop the run.
        sys.stdout.reconfigure(errors='replace')
    except (AttributeError, ValueError):
        pass
    sys.exit(main())
