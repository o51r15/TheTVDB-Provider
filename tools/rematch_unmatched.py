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

    def put(self, path, params=None):
        self._request('PUT', path, params)

    def all_items(self, path, key='Metadata'):
        """Every item of a container, a page at a time."""
        out, start = [], 0
        while True:
            page = self.get(path, {'X-Plex-Container-Start': start,
                                   'X-Plex-Container-Size': PAGE})
            items = page.get(key) or []
            out.extend(items)
            total = page.get('totalSize', len(out))
            start += len(items)
            if not items or start >= total:
                return out


def ours(guid, agent):
    return isinstance(guid, str) and guid.startswith(agent + '://')


def show_libraries(plex, agent, names=None):
    libs = []
    for d in plex.get('/library/sections').get('Directory') or []:
        if d.get('type') != 'show' or d.get('agent') != agent:
            continue
        if names and d.get('title') not in names:
            continue
        libs.append(d)
    return libs


def check_show(plex, show, agent):
    """-> (unmatched seasons, unmatched episodes) under a matched show."""
    key = show['ratingKey']
    seasons = plex.all_items('/library/metadata/%s/children' % key)
    episodes = plex.all_items('/library/metadata/%s/allLeaves' % key)
    bad_seasons = [s for s in seasons
                   if s.get('type') == 'season' and not ours(s.get('guid'), agent)]
    bad_episodes = [e for e in episodes if not ours(e.get('guid'), agent)]
    return bad_seasons, bad_episodes


def find_affected(plex, agent, names=None, out=sys.stdout):
    """-> [(library, show, n seasons, n episodes)] for shows on the agent
    that are matched themselves but have unmatched seasons or episodes."""
    affected = []
    for lib in show_libraries(plex, agent, names):
        shows = plex.all_items('/library/sections/%s/all' % lib['key'])
        print('%s: checking %d shows' % (lib['title'], len(shows)), file=out)
        for show in shows:
            if not ours(show.get('guid'), agent):
                continue
            seasons, episodes = check_show(plex, show, agent)
            if seasons or episodes:
                affected.append((lib['title'], show, len(seasons),
                                 len(episodes)))
    return affected


def rematch(plex, show):
    plex.put('/library/metadata/%s/match' % show['ratingKey'],
             {'guid': show['guid'], 'name': show.get('title', '')})


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--plex', default='http://127.0.0.1:32400',
                    help='your Plex server, e.g. http://192.168.1.10:32400')
    ap.add_argument('--token', default=os.environ.get('PLEX_TOKEN'),
                    help='Plex token (default: the PLEX_TOKEN variable)')
    ap.add_argument('--agent', default=DEFAULT_AGENT,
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
        print('  [%s] %s: %d season(s), %d episode(s) unmatched'
              % (lib, show.get('title'), n_seasons, n_eps))
    if not args.apply:
        print('\nNothing changed. Run again with --apply to re-match them.')
        return 0

    print('\nRe-matching...')
    for _, show, _, _ in affected:
        try:
            rematch(plex, show)
            print('  %s: re-match requested' % show.get('title'))
        except urllib.error.URLError as exc:
            print('  %s: failed (%s)' % (show.get('title'), exc))
        time.sleep(args.pause)

    print('\nWaiting %d seconds for Plex to finish...' % args.wait)
    time.sleep(args.wait)
    left = 0
    for _, show, _, _ in affected:
        seasons, episodes = check_show(plex, show, args.agent)
        if seasons or episodes:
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
