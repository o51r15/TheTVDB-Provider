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
"""
import argparse
import json
import os
import sys
import time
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


def show_libraries(plex, agent, names=None):
    libs = []
    for d in plex.get('/library/sections').get('Directory') or []:
        if d.get('type') != 'show' or d.get('agent') != agent:
            continue
        if names and d.get('title') not in names:
            continue
        libs.append(d)
    return libs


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


def find_affected(plex, agent, names=None, out=sys.stdout):
    """-> [(library, show, n seasons, n episodes)] for shows on the agent
    with unmatched seasons or episodes.

    Two shapes: a show that is matched but has unmatched seasons or
    episodes (#16), and a show still holding another agent's id (plex://)
    whose seasons did match - the series id is then read from a season.
    Each show gets a 'target' guid: the one it will be re-matched to. A
    show with nothing of ours at all is left out; that's a Fix Match.
    """
    affected = []
    for lib in show_libraries(plex, agent, names):
        shows = plex.all_items('/library/sections/%s/all' % lib['key'])
        print('%s: checking %d shows' % (lib['title'], len(shows)), file=out)
        for show in shows:
            seasons = plex.all_items('/library/metadata/%s/children'
                                     % show['ratingKey'])
            if ours(show.get('guid'), agent):
                target = show['guid']
            else:
                ids = {series_from_guid(s.get('guid'), agent) for s in seasons}
                ids.discard(None)
                if len(ids) != 1:
                    continue
                target = '%s://show/show-%s' % (agent, ids.pop())
            bad_seasons, bad_episodes = check_show(plex, show, agent, seasons)
            if bad_seasons or bad_episodes or target != show.get('guid'):
                show = dict(show, target=target)
                affected.append((lib['title'], show, len(bad_seasons),
                                 len(bad_episodes)))
    return affected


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


def main(argv=None):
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
    ap.add_argument('--apply', action='store_true',
                    help='re-match the shows found (default: list only)')
    ap.add_argument('--pause', type=float, default=2.0,
                    help='seconds between shows when applying')
    ap.add_argument('--wait', type=float, default=60.0,
                    help='seconds to let Plex finish before re-checking')
    args = ap.parse_args(argv)
    if not args.token:
        ap.error('set PLEX_TOKEN or pass --token')

    plex = Plex(args.plex, args.token)
    try:
        affected = find_affected(plex, args.agent, args.library)
    except urllib.error.HTTPError as exc:
        print('Plex answered HTTP %s. Check the address and token.'
              % exc.code, file=sys.stderr)
        return 2
    except (urllib.error.URLError, OSError) as exc:
        print('Could not reach Plex at %s: %s' % (args.plex, exc),
              file=sys.stderr)
        return 2

    if not affected:
        print('Nothing to fix: every season and episode is matched.')
        return 0
    print('\n%d show(s) with unmatched seasons or episodes:' % len(affected))
    for lib, show, n_seasons, n_eps in affected:
        note = '' if show['target'] == show.get('guid') else \
            ' (show itself not matched; will match it to %s)' % \
            show['target'].split('://', 1)[1]
        print('  [%s] %s: %d season(s), %d episode(s) unmatched%s'
              % (lib, show.get('title'), n_seasons, n_eps, note))
    if not args.apply:
        print('\nNothing changed. Run again with --apply to re-match them.')
        return 0

    busy = busy_titles(plex)
    stuck = [s for _, s, _, _ in affected if stuck_on(s, busy)]
    if stuck:
        print('\nPlex is still busy updating: %s. If that never finishes, '
              'restart Plex Media Server first: a stuck update blocks the '
              're-match.' % ', '.join(s.get('title') for s in stuck))

    print('\nRe-matching...')
    for _, show, _, _ in affected:
        try:
            rematch(plex, show)
            print('  %s: re-match requested' % show.get('title'))
        except (urllib.error.URLError, OSError) as exc:
            # TimeoutError is an OSError. One slow show shouldn't stop the
            # rest; the re-check below says whether it took.
            print('  %s: no answer from Plex (%s). If Plex is stuck '
                  'updating it, restart Plex and run this again.'
                  % (show.get('title'), exc))
        time.sleep(args.pause)

    print('\nWaiting %d seconds for Plex to finish...' % args.wait)
    time.sleep(args.wait)
    left = 0
    for _, show, _, _ in affected:
        seasons, episodes = check_show(plex, show, args.agent)
        now = plex.get('/library/metadata/%s' % show['ratingKey'])
        now = (now.get('Metadata') or [{}])[0].get('guid')
        if seasons or episodes or not ours(now, args.agent):
            left += 1
            print('  %s: still %d season(s), %d episode(s) unmatched'
                  % (show.get('title'), len(seasons), len(episodes)))
        else:
            print('  %s: fixed' % show.get('title'))
    if left:
        print('\n%d show(s) not fixed yet. Plex may still be working: run '
              'it again in a few minutes.' % left)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
