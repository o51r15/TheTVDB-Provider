"""Config, mapping and client tests.

Each test here corresponds to something that actually broke, either in
this provider or in the ThePornDB one it is modelled on. Run directly:

    python3 tests/test_provider.py
"""
import importlib
import io
import json
import logging
import os
import sys
import time
import unittest

import requests
from unittest import mock

# Defaults left alone so the TTL-tier assertions mean something; the
# cache tests use their own Cache instance rather than the module's.
# Episode people are on by default; tests that don't stub episode
# records keep them off, and the people tests turn them on.
os.environ.update({'TVDB_API_KEY': 'k', 'TVDB_EPISODE_PEOPLE': 'false'})
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                '..'))

from tvdb_provider import cache_core, mapping, tvdb  # noqa: E402
from tvdb_provider import config as config_mod  # noqa: E402


def reload_config(**env):
    """Re-import config under a given environment.

    Settings are evaluated at class-definition time, so changing one means
    reloading the module.
    """
    saved = {k: os.environ.get(k) for k in env}
    os.environ.update({k: v for k, v in env.items() if v is not None})
    for k, v in env.items():
        if v is None:
            os.environ.pop(k, None)
    try:
        return importlib.reload(config_mod)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class ConfigTest(unittest.TestCase):
    def test_one_truthy_definition(self):
        # tv.py in the ThePornDB provider had two that disagreed about
        # 'True', so includeChildren was honoured on one route and ignored
        # on another, and a season without children binds nothing.
        for value in ('1', 'true', 'TRUE', 'True', 'yes', 'on', ' on '):
            self.assertTrue(config_mod.truthy(value), value)
        for value in ('0', 'false', 'no', 'off', '', 'maybe', None):
            self.assertFalse(config_mod.truthy(value), value)

    def test_bad_int_falls_back_instead_of_crashing(self):
        # These were int(_str(...)) at class-definition time, so one
        # non-numeric value killed the container at import with a bare
        # ValueError naming no variable.
        cfg = reload_config(TVDB_TIMEOUT='not-a-number')
        self.assertEqual(cfg.config.timeout, 30)
        reload_config(TVDB_TIMEOUT=None)

    def test_api_key_without_dashes_gets_them_back(self):
        # A key pasted without its dashes is the same key, but TheTVDB
        # answers it with a bare 401 that reads like a missing PIN.
        key = '0123abcd-4567-89ef-0123-456789abcdef'
        for raw in (key, key.replace('-', ''), '  %s  ' % key,
                    '"%s"' % key, "'%s'" % key.replace('-', '')):
            norm, _ = config_mod.normalise_api_key(raw)
            self.assertEqual(norm, key, raw)
        self.assertIsNone(config_mod.normalise_api_key(key)[1])
        note = config_mod.normalise_api_key(key.replace('-', ''))[1]
        self.assertIn('dashes', note)
        self.assertNotIn(key.replace('-', ''), note)

    def test_api_key_problem_names_the_shape_not_the_key(self):
        self.assertIsNone(config_mod.api_key_problem(
            '0123abcd-4567-89ef-0123-456789abcdef'))
        self.assertIn('not set', config_mod.api_key_problem(''))
        problem = config_mod.api_key_problem('1D62F2F90030C444')
        self.assertIn('36 characters', problem)
        self.assertIn('got 16', problem)
        self.assertNotIn('1D62F2F90030C444', problem)

    def test_config_normalises_the_key_it_reads(self):
        cfg = reload_config(
            TVDB_API_KEY='0123abcd456789ef0123456789abcdef')
        self.assertEqual(cfg.config.api_key,
                         '0123abcd-4567-89ef-0123-456789abcdef')
        reload_config()  # back to the environment the other tests run in

    def test_cache_file_is_off_unless_set(self):
        cfg = reload_config(TVDB_CACHE_FILE=None,
                            TVDB_CACHE_FILE_MAX_MB=None).config
        self.assertEqual(cfg.cache_file, '')
        self.assertEqual(cfg.cache_file_max_mb, 500)
        cfg = reload_config(TVDB_CACHE_FILE='  /data/cache.db  ',
                            TVDB_CACHE_FILE_MAX_MB='nope').config
        self.assertEqual(cfg.cache_file, '/data/cache.db')
        self.assertEqual(cfg.cache_file_max_mb, 500)
        cfg = reload_config(TVDB_CACHE_FILE_MAX_MB='0').config
        self.assertEqual(cfg.cache_file_max_mb, 1)
        reload_config(TVDB_CACHE_FILE=None, TVDB_CACHE_FILE_MAX_MB=None)



class CoercionTest(unittest.TestCase):
    def test_text_of_never_raises(self):
        # A field that is usually text arrives as a number or None often
        # enough that .strip() on it is a 500.
        self.assertEqual(mapping.text_of('x'), 'x')
        self.assertEqual(mapping.text_of(None), '')
        self.assertEqual(mapping.text_of(7), '7')
        self.assertEqual(mapping.text_of(0), '0')

    def test_date_of_tries_every_tvdb_spelling(self):
        self.assertEqual(mapping.date_of({'aired': '2002-09-20'}),
                         '2002-09-20')
        self.assertEqual(mapping.date_of({'firstAired': '2002-09-20'}),
                         '2002-09-20')
        # Truncates a datetime, and survives a null on an unaired episode.
        self.assertEqual(mapping.date_of({'aired': '2002-09-20T01:00:00Z'}),
                         '2002-09-20')
        self.assertEqual(mapping.date_of({'aired': None}), '')
        self.assertEqual(mapping.date_of({}), '')
        self.assertEqual(mapping.date_of(None), '')

    def test_safe_rating_key(self):
        # Plex accepts only [a-zA-Z0-9_-]; anything else and the GUID it
        # builds is rejected, which shows up as the item never matching
        # with nothing in the log to say why.
        self.assertEqual(mapping.safe_rating_key('78874'), '78874')
        self.assertEqual(mapping.safe_rating_key('a b/c'), 'a-b-c')
        self.assertEqual(mapping.safe_rating_key(78874), '78874')


class HintTest(unittest.TestCase):
    def test_hint_reads_every_spelling(self):
        # The same field arrives as title or name, filename or file,
        # depending on library type. Reading one spelling only makes every
        # lookup answer an empty container, and Plex then reverts the
        # library to its built-in agent.
        self.assertEqual(mapping.hint({'title': 'A'}, mapping.TITLE_KEYS), 'A')
        self.assertEqual(mapping.hint({'name': 'B'}, mapping.TITLE_KEYS), 'B')
        self.assertEqual(mapping.hint({'file': '/x/y.mkv'},
                                      mapping.FILE_KEYS), '/x/y.mkv')
        self.assertEqual(mapping.hint({'filename': 'z.mkv'},
                                      mapping.FILE_KEYS), 'z.mkv')
        self.assertEqual(mapping.hint({}, mapping.TITLE_KEYS), '')
        self.assertEqual(mapping.hint(None, mapping.TITLE_KEYS), '')

    def test_hint_skips_empty_values(self):
        self.assertEqual(
            mapping.hint({'title': '', 'name': 'real'}, mapping.TITLE_KEYS),
            'real')

    def test_extract_tvdb_id(self):
        for text in ('Firefly (2002) {tvdb-78874}', '{tvdb-78874}',
                     'tvdb-78874', 'Show {tvdb_78874}'):
            self.assertEqual(mapping.extract_tvdb_id(text), '78874', text)
        self.assertIsNone(mapping.extract_tvdb_id('Firefly (2002)'))

    def test_extract_remote_id(self):
        # Sonarr-managed folders routinely carry an IMDb or TMDB id and no
        # TVDB one; TheTVDB resolves either via /search/remoteid.
        self.assertEqual(mapping.extract_remote_id('X {imdb-tt0303461}'),
                         'tt0303461')
        self.assertEqual(mapping.extract_remote_id('X {tmdb-1437}'), '1437')
        self.assertIsNone(mapping.extract_remote_id('X'))

    def test_parse_guid(self):
        own = 'tv.plex.agents.custom.tvdb'
        cases = [
            (own + '://show/show-78874', ('own', '78874')),
            (own + '://season/season-78874-dvd-1', ('own', '78874')),
            (own + '://season/season-78874-3', ('own', '78874')),
            (own + '://episode/ep-297989', None),
            ('tvdb://78874', ('tvdb', '78874')),
            ('com.plexapp.agents.thetvdb://354020?lang=de', ('tvdb', '354020')),
            ('com.plexapp.agents.thetvdb://78874/1/2?lang=en',
             ('tvdb', '78874')),
            ('COM.PLEXAPP.AGENTS.THETVDB://78874', ('tvdb', '78874')),
            ('com.plexapp.agents.hama://tvdb-78874?lang=en', ('tvdb', '78874')),
            ('com.plexapp.agents.hama://tvdb2-78874?lang=en',
             ('tvdb', '78874')),
            ('com.plexapp.agents.hama://tvdb4-78874-s1', ('tvdb', '78874')),
            ('com.plexapp.agents.hama://tvdb5-78874', None),
            ('com.plexapp.agents.hama://anidb-1234?lang=en', None),
            ('imdb://tt0303461', ('imdb', 'tt0303461')),
            ('com.plexapp.agents.imdb://tt0303461?lang=en',
             ('imdb', 'tt0303461')),
            ('tmdb://1437', ('tmdb', '1437')),
            ('com.plexapp.agents.themoviedb://1437?lang=en', ('tmdb', '1437')),
            ('plex://show/5d9c086c46115600200aa2fe', None),
            ('local://12345', None),
            ('other.agent://tvdb://78874', None),
            ('', None), (None, None), ('garbage', None),
        ]
        for value, expected in cases:
            self.assertEqual(mapping.parse_guid(value, own), expected, value)

    def test_hint_guids(self):
        self.assertEqual(mapping.hint_guids({'guid': 'tvdb://1'}),
                         ['tvdb://1'])
        self.assertEqual(
            mapping.hint_guids({'guid': 'tvdb://1',
                                'guids': ['imdb://tt1', 'tvdb://1'],
                                'Guid': [{'id': 'tmdb://2'}, {'x': 1}]}),
            ['tvdb://1', 'imdb://tt1', 'tmdb://2'])
        self.assertEqual(mapping.hint_guids({}), [])
        self.assertEqual(mapping.hint_guids(None), [])

    def test_guid_tvdb_id_legacy(self):
        own = 'tv.plex.agents.custom.tvdb'
        for value in ('com.plexapp.agents.thetvdb://354020?lang=de',
                      'tvdb://354020',
                      'com.plexapp.agents.hama://tvdb3-354020'):
            self.assertEqual(mapping.guid_tvdb_id({'guid': value}, own),
                             '354020', value)
        # An IMDb GUID first must not hide a TheTVDB one after it.
        self.assertEqual(
            mapping.guid_tvdb_id({'Guid': [{'id': 'imdb://tt1'},
                                           {'id': 'tvdb://354020'}]}, own),
            '354020')
        self.assertIsNone(mapping.guid_tvdb_id({'guid': 'imdb://tt1'}, own))
        self.assertIsNone(
            mapping.guid_tvdb_id({'guid': own + '://episode/ep-297989'}, own))
        self.assertEqual(mapping.guid_tvdb_id({'guid': 'tvdb-78874'}, own),
                         '78874')

    def test_guid_tvdb_id(self):
        ident = 'tv.plex.agents.custom.tvdb.dvd'
        self.assertEqual(
            mapping.guid_tvdb_id({'guid': ident + '://show/show-78874'},
                                 ident), '78874')
        self.assertEqual(
            mapping.guid_tvdb_id({'guid': ident + '://season/season-78874-3'},
                                 ident), '78874')
        self.assertIsNone(mapping.guid_tvdb_id({'guid': 'other://x/1'},
                                               ident))

    def test_clean_title(self):
        cases = {
            '/data/TV/Firefly (2002)/Firefly - S01E01.mkv': 'Firefly',
            'Firefly (2002) {tvdb-78874}': 'Firefly',
            'Breaking.Bad.S02E05.mkv': 'Breaking Bad',
            'Season 3': '',
            'Firefly': 'Firefly',
        }
        for raw, want in cases.items():
            self.assertEqual(mapping.clean_title(raw), want, raw)

    def test_clean_title_keeps_dotted_names(self):
        # A title with spaces keeps its dots: TheTVDB finds nothing for
        # "Agents of S H I E L D". A dot-separated filename still gets its
        # dots turned into spaces, except inside a letter-dot acronym.
        cases = {
            'Mr. Robot': 'Mr. Robot',
            "Marvel's Agents of S.H.I.E.L.D.":
                "Marvel's Agents of S.H.I.E.L.D.",
            'Mr. Robot (2015)': 'Mr. Robot',
            'TV/Mr. Robot (2015)/Season 1/Mr. Robot - S01E01.mkv':
                'Mr. Robot',
            'Mr.Robot.S01E01.720p.mkv': 'Mr Robot 720p',
            'Agents.of.S.H.I.E.L.D.S01E01.mkv': 'Agents of S.H.I.E.L.D.',
            'The.Office.US.S01E01.mkv': 'The Office US',
            'Some_Show_S01E01.mkv': 'Some Show',
            'S.W.A.T.': 'S.W.A.T.',
        }
        for raw, want in cases.items():
            self.assertEqual(mapping.clean_title(raw), want, raw)

    def test_hint_year(self):
        self.assertEqual(mapping.hint_year({'year': '2002'}), '2002')
        self.assertEqual(mapping.hint_year({'title': 'Firefly (2002)'}),
                         '2002')
        self.assertEqual(
            mapping.hint_year({'originallyAvailableAt': '2002-09-20'}),
            '2002')
        self.assertIsNone(mapping.hint_year({'title': 'Firefly'}))


class ImageTest(unittest.TestCase):
    def test_image_url_accepts_string_or_object(self):
        # TheTVDB image fields are sometimes a URL and sometimes an object.
        self.assertEqual(mapping._image_url('http://x/a.jpg'),
                         'http://x/a.jpg')
        self.assertEqual(mapping._image_url({'image': 'http://x/b.jpg'}),
                         'http://x/b.jpg')
        self.assertIsNone(mapping._image_url(None))
        self.assertIsNone(mapping._image_url({}))

    def test_images_follow_the_request_language(self):
        from flask import Flask
        record = {'artworks': [
            {'type': 2, 'image': 'https://x/en.jpg', 'language': 'eng',
             'score': 100},
            {'type': 2, 'image': 'https://x/de.jpg', 'language': 'deu',
             'score': 1},
        ]}
        app = Flask('art-test')
        with app.test_request_context('/?X-Plex-Language=de'):
            urls = [i['url'] for i in mapping.images_for(record, 'T')]
        self.assertEqual(urls, ['https://x/de.jpg', 'https://x/en.jpg'])
        with app.test_request_context('/'):
            urls = [i['url'] for i in mapping.images_for(record, 'T')]
        self.assertEqual(urls[0], 'https://x/en.jpg')

    def test_images_for_dedupes(self):
        record = {'image': 'http://x/a.jpg', 'poster': 'http://x/a.jpg',
                  'fanart': 'http://x/bg.jpg'}
        urls = [i['url'] for i in mapping.images_for(record, 'T')]
        self.assertEqual(urls, ['http://x/a.jpg', 'http://x/bg.jpg'])

    def test_people_respects_cap(self):
        chars = [{'personName': 'P%d' % n, 'name': 'R%d' % n,
                  'peopleType': 'Actor'} for n in range(5)]
        # reload_config restores the environment on the way out, so the
        # assertion has to happen while the override is live.
        os.environ['TVDB_MAX_CAST'] = '2'
        try:
            importlib.reload(config_mod)
            importlib.reload(mapping)
            self.assertEqual(config_mod.config.max_cast, 2)
            self.assertEqual(
                len(mapping.people_from({'characters': chars})), 2)
        finally:
            os.environ.pop('TVDB_MAX_CAST', None)
            importlib.reload(config_mod)
            importlib.reload(mapping)
        self.assertEqual(len(mapping.people_from({'characters': chars})), 5)

    def test_cast_follows_thetvdbs_cast_order(self):
        # The Great Escape: TheTVDB lists Steve McQueen first, the API's
        # characters ended with him, and so did Plex's cast list.
        record = {'characters': [
            {'personName': 'James Garner', 'name': 'Hendley', 'peopleType': 'Actor', 'sort': 2},
            {'personName': 'Til Kiwe', 'name': 'Frick', 'peopleType': 'Actor', 'sort': 0},
            {'personName': 'John Sturges', 'peopleType': 'Director', 'sort': 9},
            {'personName': 'Heinz Weiss', 'name': 'Kramer', 'peopleType': 'Actor'},
            {'personName': 'Robert Graf', 'name': 'Werner', 'peopleType': 'Actor', 'sort': 13},
            {'personName': 'James Clavell', 'peopleType': 'Writer'},
            {'personName': 'Steve McQueen', 'name': 'Hilts', 'peopleType': 'Actor', 'sort': 1}]}
        people = mapping.people_by_job(record)
        self.assertEqual([(r['tag'], r['order']) for r in people['Role']],
                         [('Steve McQueen', 1), ('James Garner', 2),
                          ('Robert Graf', 3), ('Til Kiwe', 4),
                          ('Heinz Weiss', 5)])
        self.assertEqual([d['tag'] for d in people['Director']], ['John Sturges'])
        self.assertEqual([w['tag'] for w in people['Writer']], ['James Clavell'])

    def test_cast_cap_keeps_the_top_of_the_bill(self):
        cast = [{'personName': 'P%d' % n, 'name': 'R%d' % n,
                 'peopleType': 'Actor', 'sort': 50 - n} for n in range(50)]
        roles = mapping.people_from({'characters': cast})
        self.assertEqual(len(roles), 40)
        self.assertEqual(roles[0]['tag'], 'P49')
        self.assertEqual(roles[-1]['tag'], 'P10')

    def test_cast_without_an_order_stays_as_the_api_lists_it(self):
        cast = [{'personName': name, 'peopleType': 'Actor', 'sort': sort}
                for name, sort in (('B', 0), ('A', None), ('C', '3'), ('D', True))]
        self.assertEqual([r['tag'] for r in mapping.people_from({'characters': cast})],
                         ['B', 'A', 'C', 'D'])

    def test_people_skips_unnamed(self):
        chars = [{'name': 'Role only'}, {'personName': 'Real Person'}]
        roles = mapping.people_from({'characters': chars})
        self.assertEqual([r['tag'] for r in roles], ['Real Person'])

    def test_clear_logo_and_square_art(self):
        # TheTVDB ClearLogo (23) and series Icon (5) fill Plex's Logo and
        # Square Art; ClearArt (22) and season icons (10) have no slot.
        record = {'artworks': [
            {'type': 2, 'image': 'http://x/poster.jpg', 'language': 'eng'},
            {'type': 23, 'image': 'http://x/logo.png', 'language': 'eng'},
            {'type': 5, 'image': 'http://x/icon.jpg', 'language': None},
            {'type': 22, 'image': 'http://x/clearart.png'},
            {'type': 10, 'image': 'http://x/season-icon.jpg'},
            {'type': 1, 'image': 'http://x/banner.jpg', 'language': 'eng'},
        ]}
        types = [(i['type'], i['url']) for i in
                 mapping.images_for(record, 'T')]
        self.assertIn(('clearLogo', 'http://x/logo.png'), types)
        self.assertIn(('backgroundSquare', 'http://x/icon.jpg'), types)
        urls = [u for _, u in types]
        self.assertNotIn('http://x/clearart.png', urls)
        self.assertNotIn('http://x/season-icon.jpg', urls)
        # Plex drops banners from providers, so they aren't sent.
        self.assertNotIn('http://x/banner.jpg', urls)

    def test_logo_in_another_language_is_left_out(self):
        # A poster in the wrong language beats no poster; a logo in the
        # wrong language is just wrong text, so it isn't sent at all.
        record = {'artworks': [
            {'type': 2, 'image': 'http://x/jp-poster.jpg', 'language': 'jpn'},
            {'type': 23, 'image': 'http://x/jp-logo.png', 'language': 'jpn'},
        ]}
        types = {i['type'] for i in mapping.images_for(record, 'T')}
        self.assertIn('coverPoster', types)
        self.assertNotIn('clearLogo', types)
        record['artworks'].append(
            {'type': 23, 'image': 'http://x/en-logo.png', 'language': 'eng'})
        logos = [i['url'] for i in mapping.images_for(record, 'T')
                 if i['type'] == 'clearLogo']
        self.assertEqual(logos, ['http://x/en-logo.png'])

    RAYEARTH_PEOPLE = {'characters': [
        {'peopleType': 'Actor', 'personName': 'Hikaru VA', 'name': 'Hikaru',
         'image': 'http://x/hikaru.jpg', 'personImgURL': 'http://x/va.jpg'},
        {'peopleType': 'Director', 'personName': 'Yui Umemoto', 'name': None},
        {'peopleType': 'Creator', 'personName': 'Clamp', 'name': None},
        {'peopleType': 'Executive Producer', 'personName': 'EP Person'},
        {'peopleType': 'Crew', 'personName': 'Someone Else'},
        {'peopleType': 'Guest Star', 'personName': 'Guest', 'name': 'Visitor'},
    ]}

    def test_people_sorted_by_job(self):
        # Before 1.3.0 the director and the creator (Clamp) were listed as
        # cast of Magic Knight Rayearth.
        people = mapping.people_by_job(self.RAYEARTH_PEOPLE)
        self.assertEqual([(r['tag'], r.get('role')) for r in people['Role']],
                         [('Hikaru VA', 'Hikaru'), ('Guest', 'Visitor')])
        self.assertEqual([d['tag'] for d in people['Director']],
                         ['Yui Umemoto'])
        self.assertEqual([w['tag'] for w in people['Writer']], ['Clamp'])
        self.assertEqual([p['tag'] for p in people['Producer']],
                         ['EP Person'])
        self.assertNotIn('Someone Else', str(people))
        self.assertNotIn('role', people['Director'][0])

    def test_crew_and_cast_switches(self):
        os.environ['TVDB_INCLUDE_CREW'] = 'false'
        try:
            importlib.reload(config_mod)
            importlib.reload(mapping)
            people = mapping.people_by_job(self.RAYEARTH_PEOPLE)
        finally:
            os.environ.pop('TVDB_INCLUDE_CREW', None)
            importlib.reload(config_mod)
            importlib.reload(mapping)
        self.assertEqual(sorted(people), ['Role'])
        os.environ['TVDB_INCLUDE_CAST'] = 'false'
        os.environ['TVDB_MAX_CAST'] = '1'
        try:
            importlib.reload(config_mod)
            importlib.reload(mapping)
            people = mapping.people_by_job(self.RAYEARTH_PEOPLE)
        finally:
            os.environ.pop('TVDB_INCLUDE_CAST', None)
            os.environ.pop('TVDB_MAX_CAST', None)
            importlib.reload(config_mod)
            importlib.reload(mapping)
        self.assertNotIn('Role', people)
        self.assertEqual(len(people['Writer']), 1)

    def test_cast_cap_leaves_crew_alone(self):
        chars = [{'peopleType': 'Actor', 'personName': 'A%d' % n}
                 for n in range(5)]
        chars.append({'peopleType': 'Director', 'personName': 'D'})
        os.environ['TVDB_MAX_CAST'] = '2'
        try:
            importlib.reload(config_mod)
            importlib.reload(mapping)
            people = mapping.people_by_job({'characters': chars})
        finally:
            os.environ.pop('TVDB_MAX_CAST', None)
            importlib.reload(config_mod)
            importlib.reload(mapping)
        self.assertEqual(len(people['Role']), 2)
        self.assertEqual([d['tag'] for d in people['Director']], ['D'])

    def test_actor_with_two_roles_is_kept_once(self):
        chars = [{'peopleType': 'Actor', 'personName': 'Nolan North',
                  'name': 'Deadpool'},
                 {'peopleType': 'Actor', 'personName': 'Nolan North',
                  'name': 'Superboy'},
                 {'peopleType': 'Actor', 'personName': 'Nolan North',
                  'name': 'Superboy'},
                 {'peopleType': 'Actor', 'personName': 'Other'}]
        roles = mapping.people_by_job({'characters': chars})['Role']
        self.assertEqual([r['tag'] for r in roles], ['Nolan North', 'Other'])
        self.assertEqual(roles[0]['role'], 'Deadpool / Superboy')
        self.assertEqual(roles[1]['order'], 2)

    def test_a_name_with_an_unclosed_bracket_is_cut_there(self):
        # Mayday (2026) on TheTVDB, 2026-12-27: a role pasted into the name.
        chars = [{'peopleType': 'Actor', 'personName':
                  'Marcin Doroci\u0144ski (podkomisarz S\u0142awomir '
                  'Desperski'},
                 {'peopleType': 'Actor', 'personName': 'John Smith (II)'},
                 {'peopleType': 'Actor', 'personName': '(Uncredited'}]
        roles = mapping.people_by_job({'characters': chars})['Role']
        self.assertEqual([r['tag'] for r in roles],
                         ['Marcin Doroci\u0144ski', 'John Smith (II)',
                          '(Uncredited'])

    def test_tags_from_dedupes(self):
        record = {'genres': [{'name': 'Drama'}, {'name': 'Drama'},
                             {'name': 'Sci-Fi'}]}
        self.assertEqual(mapping.tags_from(record, 'genres'),
                         [{'tag': 'Drama'}, {'tag': 'Sci-Fi'}])
        self.assertEqual(mapping.tags_from({}, 'genres'), [])

    def test_default_returns_character_image(self):
        cast = [{'personName': 'P%d' % n,
                 'name': 'R%d' % n,
                 'peopleType': 'Actor',
                 'image': 'http://x/characterImage.jpg',
                 'personImgURL': 'http://x/personImage.jpg'} for n in range(5)]
        roles = mapping.people_from({'characters': cast})
        self.assertEqual(len(roles), 5)
        for n in range(5):
            self.assertEqual(roles[n]['role'], 'R%d' % n)
            self.assertEqual(roles[n]['thumb'], "http://x/characterImage.jpg")

    def test_invalid_option_returns_character_image(self):
        cast = [{'personName': 'P%d' % n,
                 'name': 'R%d' % n,
                 'peopleType': 'Actor',
                 'image': 'http://x/characterImage.jpg',
                 'personImgURL': 'http://x/personImage.jpg'} for n in range(5)]
        os.environ['TVDB_CAST_IMAGE_TYPE'] = 'yearbookphoto'
        try:
            importlib.reload(config_mod)
            importlib.reload(mapping)
            self.assertEqual(config_mod.config.cast_image_type.lower(), 'yearbookphoto')
            roles = mapping.people_from({'characters': cast})
        finally:
            os.environ.pop('TVDB_CAST_IMAGE_TYPE', None)
            importlib.reload(config_mod)
            importlib.reload(mapping)

        self.assertEqual(len(roles), 5)
        for n in range(5):
            self.assertEqual(roles[n]['role'], 'R%d' % n)
            self.assertEqual(roles[n]['thumb'], "http://x/characterImage.jpg")

    def _cast_thumbs(self, fallback):
        # The Great Escape: TheTVDB has a character image for Donald
        # Pleasence's role and none for Steve McQueen's.
        cast = [{'personName': 'Steve McQueen', 'name': 'Hilts',
                 'peopleType': 'Actor', 'image': '',
                 'personImgURL': 'http://x/mcqueen.jpg'},
                {'personName': 'Donald Pleasence', 'name': 'Blythe',
                 'peopleType': 'Actor', 'image': 'http://x/blythe.jpg',
                 'personImgURL': 'http://x/pleasence.jpg'},
                {'personName': 'Til Kiwe', 'name': 'Frick',
                 'peopleType': 'Actor', 'image': None, 'personImgURL': None}]
        if fallback is not None:
            os.environ['TVDB_CAST_IMAGE_FALLBACK'] = fallback
        try:
            importlib.reload(config_mod)
            importlib.reload(mapping)
            roles = mapping.people_from({'characters': cast})
        finally:
            os.environ.pop('TVDB_CAST_IMAGE_FALLBACK', None)
            importlib.reload(config_mod)
            importlib.reload(mapping)
        return [r.get('thumb') for r in roles]

    def test_missing_character_image_stays_empty_by_default(self):
        self.assertEqual(self._cast_thumbs(None),
                         [None, 'http://x/blythe.jpg', None])
        self.assertEqual(self._cast_thumbs('false'),
                         [None, 'http://x/blythe.jpg', None])

    def test_person_photo_stands_in_for_a_missing_character_image(self):
        self.assertEqual(self._cast_thumbs('true'),
                         ['http://x/mcqueen.jpg', 'http://x/blythe.jpg', None])

    def test_return_person_image(self):
        cast = [{'personName': 'P%d' % n,
                 'name': 'R%d' % n,
                 'peopleType': 'Actor',
                 'image': 'http://x/characterImage.jpg',
                 'personImgURL': 'http://x/personImage.jpg'} for n in range(5)]
        os.environ['TVDB_CAST_IMAGE_TYPE'] = 'person'
        try:
            importlib.reload(config_mod)
            importlib.reload(mapping)
            self.assertEqual(config_mod.config.cast_image_type.lower(), 'person')
            roles = mapping.people_from({'characters': cast})
        finally:
            os.environ.pop('TVDB_CAST_IMAGE_TYPE', None)
            importlib.reload(config_mod)
            importlib.reload(mapping)


        self.assertEqual(len(roles), 5)
        for n in range(5):
            self.assertEqual(roles[n]['role'], 'R%d' % n)
            self.assertEqual(roles[n]['thumb'], "http://x/personImage.jpg")

    def test_return_person_image_with_mixed_case(self):
        cast = [{'personName': 'P%d' % n,
                 'name': 'R%d' % n,
                 'peopleType': 'Actor',
                 'image': 'http://x/characterImage.jpg',
                 'personImgURL': 'http://x/personImage.jpg'} for n in range(5)]
        os.environ['TVDB_CAST_IMAGE_TYPE'] = 'pErSoN'
        try:
            importlib.reload(config_mod)
            importlib.reload(mapping)
            self.assertEqual(config_mod.config.cast_image_type.lower(), 'person')
            roles = mapping.people_from({'characters': cast})
        finally:
            os.environ.pop('TVDB_CAST_IMAGE_TYPE', None)
            importlib.reload(config_mod)
            importlib.reload(mapping)


        self.assertEqual(len(roles), 5)
        for n in range(5):
            self.assertEqual(roles[n]['role'], 'R%d' % n)
            self.assertEqual(roles[n]['thumb'], "http://x/personImage.jpg")

    def test_return_character_image(self):
        cast = [{'personName': 'P%d' % n,
                 'name': 'R%d' % n,
                 'peopleType': 'Actor',
                 'image': 'http://x/characterImage.jpg',
                 'personImgURL': 'http://x/personImage.jpg'} for n in range(5)]
        os.environ['TVDB_CAST_IMAGE_TYPE'] = 'character'
        try:
            importlib.reload(config_mod)
            importlib.reload(mapping)
            self.assertEqual(config_mod.config.cast_image_type.lower(), 'character')
            roles = mapping.people_from({'characters': cast})
        finally:
            os.environ.pop('TVDB_CAST_IMAGE_TYPE', None)
            importlib.reload(config_mod)
            importlib.reload(mapping)


        self.assertEqual(len(roles), 5)
        for n in range(5):
            self.assertEqual(roles[n]['role'], 'R%d' % n)
            self.assertEqual(roles[n]['thumb'], "http://x/characterImage.jpg")

    def test_person_setting_ignores_surrounding_spaces(self):
        cast = [{'personName': 'P', 'name': 'R', 'peopleType': 'Actor',
                 'image': 'http://x/characterImage.jpg',
                 'personImgURL': 'http://x/personImage.jpg'}]
        os.environ['TVDB_CAST_IMAGE_TYPE'] = ' person '
        try:
            importlib.reload(config_mod)
            importlib.reload(mapping)
            roles = mapping.people_from({'characters': cast})
        finally:
            os.environ.pop('TVDB_CAST_IMAGE_TYPE', None)
            importlib.reload(config_mod)
            importlib.reload(mapping)
        self.assertEqual(roles[0]['thumb'], 'http://x/personImage.jpg')

    def test_return_character_image_if_no_person_image(self):
        cast = [{'personName': 'P%d' % n,
                 'name': 'R%d' % n,
                 'peopleType': 'Actor',
                 'image': 'http://x/characterImage.jpg'} for n in range(5)]
        os.environ['TVDB_CAST_IMAGE_TYPE'] = 'person'
        try:
            importlib.reload(config_mod)
            importlib.reload(mapping)
            self.assertEqual(config_mod.config.cast_image_type.lower(), 'person')
            roles = mapping.people_from({'characters': cast})
        finally:
            os.environ.pop('TVDB_CAST_IMAGE_TYPE', None)
            importlib.reload(config_mod)
            importlib.reload(mapping)


        self.assertEqual(len(roles), 5)
        for n in range(5):
            self.assertEqual(roles[n]['role'], 'R%d' % n)
            self.assertEqual(roles[n]['thumb'], "http://x/characterImage.jpg")

class RateLimitTest(unittest.TestCase):
    """A 429 is about us, not about the show."""

    def setUp(self):
        self.slept = []
        for target, name, new in (
                (tvdb, 'login', lambda force=False: 'token'),
                (tvdb.time, 'sleep', self.slept.append)):
            patch = mock.patch.object(target, name, new)
            patch.start()
            self.addCleanup(patch.stop)
        tvdb.cache_clear()
        self.addCleanup(tvdb.cache_clear)

    def answers(self, *given):
        def reply(status, headers=None, data=None):
            return mock.Mock(status_code=status, headers=headers or {},
                             json=lambda: {'data': data})
        sess = mock.Mock()
        sess.get.side_effect = [reply(*g) for g in given]
        patch = mock.patch.object(tvdb, '_session', lambda: sess)
        patch.start()
        self.addCleanup(patch.stop)
        return sess

    def test_a_short_wait_is_waited(self):
        self.answers((429, {'Retry-After': '3'}), (200, None, {'id': 1}))
        self.assertEqual(tvdb.get_json('series/1'), {'id': 1})
        self.assertEqual(self.slept, [3.0])

    def test_a_long_one_is_passed_on_and_not_a_missing_show(self):
        sess = self.answers((429, {'Retry-After': '45'}),
                            (200, None, {'id': 1}))
        self.assertIsNone(tvdb.get_json('series/1'))
        self.assertEqual(self.slept, [])
        self.assertIn(tvdb.busy_for(), (45, 46))
        self.assertEqual(tvdb.get_json('series/1'), {'id': 1})
        self.assertEqual(sess.get.call_count, 2)


class BusyAnswerTest(unittest.TestCase):
    """While TheTVDB wants to be left alone: 503 with the wait, never "no such
    show" or an empty match."""

    def test_the_wait_is_passed_on(self):
        from tvdb_provider.app import create_app
        client = create_app().test_client()
        self.addCleanup(tvdb.cache_clear)

        def refused(*args, **kwargs):
            tvdb._busy['until'] = tvdb.time.monotonic() + 45
            return None
        for ask in (lambda: client.get('/tvdb/library/metadata/show-1'),
                    lambda: client.post('/tvdb/library/metadata/matches',
                                        json={'type': 2, 'title': 'X'})):
            tvdb.cache_clear()
            with mock.patch.object(tvdb, 'login', lambda force=False: 't'), \
                    mock.patch.object(tvdb, 'get_json', refused):
                for _ in range(2):  # refused meanwhile, and known before
                    got = ask()
                    self.assertEqual(got.status_code, 503)
                    self.assertIn(got.headers.get('Retry-After'),
                                  ('45', '46'))


class NamesTest(unittest.TestCase):
    """The names of every show, a page at a time (/tvdb/names)."""

    def ask(self, page, status=200, rows=()):
        from tvdb_provider.app import create_app
        tvdb.cache_clear()
        self.addCleanup(tvdb.cache_clear)
        self.asked = []

        def get(url, params=None, **kwargs):
            self.asked.append((url.rsplit('/', 1)[1], params))
            return type('R', (), {
                'status_code': status, 'headers': {'Retry-After': '45'},
                'json': lambda self: {'data': list(rows)}})()
        sess = type('S', (), {'get': staticmethod(get)})()
        with mock.patch.object(tvdb, 'login', lambda force=False: 't'), \
                mock.patch.object(tvdb, '_session', lambda: sess):
            c = create_app().test_client()
            return c.get('/tvdb/names?page=%s' % page), c

    def test_a_page(self):
        got, client = self.ask(3, rows=[
            {'id': 7, 'name': 'Firefly', 'firstAired': '2002-09-20',
             'aliases': [{'language': 'deu', 'name': 'Der Aufbruch'},
                         {'language': 'eng', 'name': 'Firefly'}]},
            {'id': 8, 'name': None, 'firstAired': '', 'aliases': None}])
        self.assertEqual(got.get_json(), {'page': 3, 'shows': [
            [7, 2002, ['Firefly', 'Der Aufbruch']], [8, 0, []]]})
        self.assertEqual(self.asked, [('series', {'page': 3})])
        key = ('series', (('page', 3),))
        self.assertIs(tvdb._cache.get(key, 999), tvdb.MISSING)

    def test_past_the_end_and_nonsense(self):
        self.assertEqual(self.ask(999)[0].get_json()['shows'], [])
        for bad in ('-1', 'x', '1' * 9):
            self.assertEqual(self.ask(bad)[0].status_code, 400)
            self.assertEqual(self.asked, [])

    def test_a_busy_thetvdb_is_not_an_end(self):
        got, _ = self.ask(1, status=429)
        self.assertEqual(got.status_code, 503)
        self.assertIn(got.headers.get('Retry-After'), ('45', '46'))


class ThemeTest(unittest.TestCase):
    """Theme songs come from Plex's theme library, keyed by TheTVDB id."""

    class FakeSession(object):
        def __init__(self, status=200, error=False):
            self.status, self.error, self.calls = status, error, []

        def head(self, url, **kwargs):
            self.calls.append(url)
            if self.error:
                raise tvdb.requests.ConnectionError('down')
            return type('R', (), {'status_code': self.status})()

    def setUp(self):
        tvdb.config.theme_music = True
        self.addCleanup(lambda: tvdb.config.__dict__.pop('theme_music', None))

    def test_on_by_default_again(self):
        # Off in 1.3.1 to 1.4.5 because tvthemes.plexapp.com blocks plain
        # requests; on again from 1.5.0, when the theme comes through the
        # signed link in Plex's metadata (enrich.theme, needs PLEX_TOKEN).
        # PLEX_THEME_MUSIC from 1.5.0, named for where the theme comes
        # from; TVDB_THEME_MUSIC, its old name, still works.
        cfg = reload_config(PLEX_THEME_MUSIC=None, TVDB_THEME_MUSIC=None)
        self.assertTrue(cfg.config.theme_music)
        cfg = reload_config(PLEX_THEME_MUSIC='false', TVDB_THEME_MUSIC=None)
        self.assertFalse(cfg.config.theme_music)
        cfg = reload_config(PLEX_THEME_MUSIC=None, TVDB_THEME_MUSIC='false')
        self.assertFalse(cfg.config.theme_music)
        cfg = reload_config(PLEX_THEME_MUSIC='true', TVDB_THEME_MUSIC='false')
        self.assertTrue(cfg.config.theme_music)
        reload_config(PLEX_THEME_MUSIC=None, TVDB_THEME_MUSIC=None)

    def lookup(self, status=200, error=False, sid=78874, times=2):
        sess = self.FakeSession(status, error)
        saved = tvdb._session
        tvdb._session = lambda: sess
        tvdb.cache_clear()
        try:
            results = [tvdb.theme_url(sid) for _ in range(times)]
        finally:
            tvdb._session = saved
            tvdb.cache_clear()
        return results, sess.calls

    def test_found_once_then_remembered(self):
        results, calls = self.lookup(200)
        self.assertEqual(results,
                         ['https://tvthemes.plexapp.com/78874.mp3'] * 2)
        self.assertEqual(len(calls), 1)

    def test_missing_is_remembered(self):
        results, calls = self.lookup(404)
        self.assertEqual(results, [None, None])
        self.assertEqual(len(calls), 1)

    def test_network_error_is_tried_again(self):
        results, calls = self.lookup(error=True)
        self.assertEqual(results, [None, None])
        self.assertEqual(len(calls), 2)

    def test_setting_off_makes_no_call(self):
        tvdb.config.theme_music = False
        results, calls = self.lookup(200)
        self.assertEqual(results, [None, None])
        self.assertEqual(calls, [])


class RematchToolTest(unittest.TestCase):
    """tools/rematch_unmatched.py, against a fake Plex."""

    AGENT = 'tv.plex.agents.custom.tvdb'

    class FakePlex(object):
        def __init__(self, data):
            self.data, self.puts = data, []

        def get(self, path, params=None):
            return self.data.get(path.split('?')[0], {})

        def all_items(self, path, key='Metadata'):
            return self.get(path).get(key) or []

        def put(self, path, params=None, timeout=None):
            self.puts.append((path, params))

    class FakeProvider(object):
        """The provider's answer for a series: (title, year), or None."""

        def __init__(self, shows=None):
            self.shows = {"354020": ("Abby's", 2019)} if shows is None \
                else shows
            self.asked = []

        def show(self, series_id):
            self.asked.append(series_id)
            return self.shows.get(series_id)

    @classmethod
    def setUpClass(cls):
        import importlib.util
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            '..', 'tools', 'rematch_unmatched.py')
        spec = importlib.util.spec_from_file_location('rematch', path)
        cls.tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.tool)

    def test_paging_without_total_size(self):
        tool = self.tool
        pages = []

        class Paged(tool.Plex):
            def __init__(self):
                pass

            def get(self, path, params=None):
                start = params['X-Plex-Container-Start']
                pages.append(start)
                n = max(0, min(tool.PAGE, 450 - start))
                return {'Metadata': [{'i': start + k} for k in range(n)]}

        items = Paged().all_items('/library/sections/1/all')
        self.assertEqual(len(items), 450)
        self.assertEqual(pages, [0, tool.PAGE, 2 * tool.PAGE])

    def plex(self):
        own = self.AGENT + '://'
        return self.FakePlex({
            '/library/sections': {'Directory': [
                {'key': '1', 'title': 'TV', 'type': 'show',
                 'agent': self.AGENT},
                {'key': '2', 'title': 'Other', 'type': 'show',
                 'agent': 'tv.plex.agents.series'},
                {'key': '3', 'title': 'Films', 'type': 'movie',
                 'agent': self.AGENT}]},
            '/library/sections/1/all': {'Metadata': [
                {'ratingKey': '10', 'title': 'Fine', 'guid': own + 'show/show-1'},
                {'ratingKey': '20', 'title': 'Wizards of Baking',
                 'guid': own + 'show/show-450159'},
                {'ratingKey': '30', 'title': 'Unmatched show',
                 'guid': 'local://30'},
                {'ratingKey': '50', 'title': "Abby's", 'year': 2019,
                 'guid': 'plex://show/5d9c08ff'}]},
            '/library/metadata/50/children': {'Metadata': [
                {'type': 'season',
                 'guid': own + 'season/season-354020-official-1'}]},
            '/library/metadata/50/allLeaves': {'Metadata': [
                {'guid': 'local://422886'}, {'guid': 'local://422887'}]},
            '/library/metadata/10/children': {'Metadata': [
                {'type': 'season', 'guid': own + 'season/season-1-1'}]},
            '/library/metadata/10/allLeaves': {'Metadata': [
                {'guid': own + 'episode/ep-1'}]},
            '/library/metadata/20/children': {'Metadata': [
                {'type': 'season', 'guid': own + 'season/season-450159-1'},
                {'type': 'season', 'guid': 'plex://show/66472d53'},
                {'type': 'season', 'guid': 'local://137851'}]},
            '/library/metadata/20/allLeaves': {'Metadata': [
                {'guid': own + 'episode/ep-12021577'},
                {'guid': 'local://196276'}, {'guid': None}]},
            '/library/sections/2/all': {'Metadata': [
                {'ratingKey': '40', 'guid': 'plex://show/x'}]},
        })

    def test_finds_only_matched_shows_with_unmatched_children(self):
        plex = self.plex()
        affected = self.tool.find_affected(plex, self.AGENT,
                                           out=io.StringIO(),
                                           provider=self.FakeProvider())
        self.assertEqual([(lib, show['title'], s, e, show['target'])
                          for lib, show, s, e in affected],
                         [('TV', 'Wizards of Baking', 2, 2,
                           self.AGENT + '://show/show-450159'),
                          # Still on a plex:// id, but its season says
                          # which series it is.
                          ('TV', "Abby's", 0, 2,
                           self.AGENT + '://show/show-354020')])
        self.assertEqual(plex.puts, [])

    def test_series_from_guid(self):
        own = self.AGENT + '://'
        f = self.tool.series_from_guid
        self.assertEqual(f(own + 'show/show-78874', self.AGENT), '78874')
        self.assertEqual(f(own + 'season/season-78874-dvd-1', self.AGENT),
                         '78874')
        self.assertEqual(f(own + 'season/season-78874-1', self.AGENT),
                         '78874')
        self.assertIsNone(f(own + 'episode/ep-297990-official', self.AGENT))
        self.assertIsNone(f('plex://show/5d9c', self.AGENT))

    def test_rematch_uses_the_shows_own_guid(self):
        plex = self.plex()
        show = {'ratingKey': '20', 'title': 'Wizards of Baking',
                'guid': self.AGENT + '://show/show-450159'}
        self.tool.rematch(plex, show)
        self.assertEqual(plex.puts, [(
            '/library/metadata/20/match',
            {'guid': self.AGENT + '://show/show-450159',
             'name': 'Wizards of Baking'})])

    def test_stuck_update_is_noticed(self):
        plex = self.FakePlex({'/activities': {'Activity': [
            {'type': 'library.update.item.metadata',
             'title': 'Updating Metadata', 'subtitle': "Abby's S01"}]}})
        busy = self.tool.busy_titles(plex)
        self.assertTrue(self.tool.stuck_on({'title': "Abby's"}, busy))
        self.assertFalse(self.tool.stuck_on({'title': 'Firefly'}, busy))

    def rayearth_plex(self):
        # #16 follow-up: a show still on Plex's own id, whose season 1.2.1
        # to 1.3.0 matched to the 1994 series of the same name.
        own = self.AGENT + '://'
        return self.FakePlex({
            '/library/sections': {'Directory': [
                {'key': '1', 'title': 'Anime', 'type': 'show',
                 'agent': self.AGENT}]},
            '/library/sections/1/all': {'Metadata': [
                {'ratingKey': '70', 'title': 'Magic Knight Rayearth',
                 'year': 2026, 'guid': 'plex://show/66472d53'}]},
            '/library/metadata/70/children': {'Metadata': [
                {'type': 'season',
                 'guid': own + 'season/season-71634-official-1'}]},
            '/library/metadata/70/allLeaves': {'Metadata': [
                {'guid': own + 'episode/ep-1'}]},
        })

    def test_plex_show_is_not_moved_to_a_series_from_another_year(self):
        plex = self.rayearth_plex()
        provider = self.FakeProvider(
            {'71634': ('Magic Knight Rayearth', 1994)})
        rc, text = self.run_tool(plex, '--apply', provider=provider)
        self.assertEqual(plex.puts, [])
        self.assertEqual(provider.asked, ['71634'])
        self.assertIn('[Anime] Magic Knight Rayearth (2026): seasons on '
                      'series 71634, but the series is from 1994, the show '
                      'from 2026', text)
        self.assertIn('Use Fix Match in Plex for these', text)

    def test_plex_show_is_not_moved_without_the_provider(self):
        plex = self.rayearth_plex()
        rc, text = self.run_tool(plex, '--apply',
                                 provider=self.FakeProvider({}))
        self.assertEqual(plex.puts, [])
        self.assertIn("the provider couldn't look the series up", text)

    def test_plex_show_with_a_matching_series_is_rematched(self):
        plex = self.rayearth_plex()
        provider = self.FakeProvider(
            {'71634': ('Magic Knight Rayearth', 2026)})
        rc, text = self.run_tool(plex, '--apply', provider=provider)
        self.assertEqual(plex.puts, [('/library/metadata/70/match', {
            'guid': self.AGENT + '://show/show-71634',
            'name': 'Magic Knight Rayearth'})])

    def test_plex_show_with_a_differently_named_series_is_left(self):
        plex = self.rayearth_plex()
        provider = self.FakeProvider({'71634': ('Rayearth', 2026)})
        rc, text = self.run_tool(plex, '--apply', provider=provider)
        self.assertEqual(plex.puts, [])
        self.assertIn('the series is called "Rayearth"', text)

    def test_series_title_with_a_year_tag_still_agrees(self):
        # Live: TheTVDB's English title for the 2026 remake.
        plex = self.rayearth_plex()
        provider = self.FakeProvider(
            {'71634': ('Magic Knight Rayearth (2026)', 2026)})
        rc, text = self.run_tool(plex, '--apply', provider=provider)
        self.assertEqual(len(plex.puts), 1)

    def test_series_or_show_without_a_year_is_left(self):
        plex = self.rayearth_plex()
        provider = self.FakeProvider({'71634': ('Magic Knight Rayearth', None)})
        rc, text = self.run_tool(plex, '--apply', provider=provider)
        self.assertEqual(plex.puts, [])
        self.assertIn('no year to check against', text)

    def test_provider_answering_something_else_is_no_answer(self):
        # A proxy's page or a bare list at the provider's address used to
        # raise AttributeError and stop the whole run.
        bodies = [b'[1, 2]', b'"text"', b'{"MediaContainer": []}',
                  b'{"MediaContainer": {"Metadata": ["x"]}}', b'not json',
                  b'{"MediaContainer": {"Metadata": [{"title": "T", '
                  b'"year": 2001}]}}']
        got = []
        for body in bodies:
            resp = mock.MagicMock()
            resp.read.return_value = body
            resp.__enter__.return_value = resp
            with mock.patch.object(self.tool.urllib.request, 'urlopen',
                                   return_value=resp):
                got.append(self.tool.Provider('http://p/tvdb').show('1'))
        self.assertEqual(got, [None] * 5 + [('T', 2001)])

    def test_comparable_titles(self):
        c = self.tool.comparable
        self.assertEqual(c('Harry Potter: Wizards of Baking'),
                         c('harry potter - wizards of baking'))
        self.assertNotEqual(c('魔法騎士レイアース'), c('進撃の巨人'))
        self.assertEqual(c(None), '')

    def test_library_filter(self):
        affected = self.tool.find_affected(self.plex(), self.AGENT,
                                           names=['Nope'],
                                           out=io.StringIO())
        self.assertEqual(affected, [])

    # What it says must match what it checked (1.3.1). 1.3.0 said
    # "Nothing to fix: every season and episode is matched" when no
    # library was on the agent, when --library named nothing, and when
    # the only problem was a show with nothing matched.

    def run_tool(self, plex, *args, **kwargs):
        out = io.StringIO()
        rc = self.tool.main(['--token', 'x', '--pause', '0', '--wait', '0']
                            + list(args), plex=plex, out=out,
                            provider=kwargs.get('provider') or
                            self.FakeProvider())
        return rc, out.getvalue()

    def test_no_library_on_the_agent_is_an_error(self):
        plex = self.FakePlex({'/library/sections': {'Directory': [
            {'key': '2', 'title': 'TV Shows', 'type': 'show',
             'agent': 'tv.plex.agents.series'}]}})
        rc, text = self.run_tool(plex)
        self.assertEqual(rc, 2)
        self.assertIn('No TV library uses the agent ' + self.AGENT, text)
        self.assertIn('TV Shows: tv.plex.agents.series', text)
        self.assertNotIn('matched', text.replace('unmatched', ''))

    def test_unknown_library_name_is_an_error(self):
        rc, text = self.run_tool(self.plex(), '--library', 'Nope')
        self.assertEqual(rc, 2)
        self.assertIn('called "Nope"', text)
        self.assertIn('TV libraries on %s: TV' % self.AGENT, text)

    def test_show_with_nothing_matched_is_reported(self):
        own = self.AGENT + '://'
        plex = self.FakePlex({
            '/library/sections': {'Directory': [
                {'key': '1', 'title': 'Metadata Test', 'type': 'show',
                 'agent': self.AGENT}]},
            '/library/sections/1/all': {'Metadata': [
                {'ratingKey': '10', 'title': 'Fine',
                 'guid': own + 'show/show-1'},
                {'ratingKey': '30', 'title': 'Unmatched show',
                 'guid': 'local://30'}]},
            '/library/metadata/10/children': {'Metadata': [
                {'type': 'season', 'guid': own + 'season/season-1-1'}]},
            '/library/metadata/10/allLeaves': {'Metadata': [
                {'guid': own + 'episode/ep-1'}]},
            '/library/metadata/30/children': {'Metadata': [
                {'type': 'season', 'guid': 'local://31'}]},
        })
        rc, text = self.run_tool(plex)
        self.assertEqual(rc, 0)
        self.assertIn('1 show with nothing matched', text)
        self.assertIn('[Metadata Test] Unmatched show', text)
        self.assertIn('Nothing this script can re-match', text)
        self.assertNotIn('fully matched', text)

    def test_seasons_from_two_series_are_reported(self):
        own = self.AGENT + '://'
        plex = self.FakePlex({
            '/library/sections': {'Directory': [
                {'key': '1', 'title': 'TV', 'type': 'show',
                 'agent': self.AGENT}]},
            '/library/sections/1/all': {'Metadata': [
                {'ratingKey': '60', 'title': 'Mixed',
                 'guid': 'plex://show/abc'}]},
            '/library/metadata/60/children': {'Metadata': [
                {'type': 'season', 'guid': own + 'season/season-11-1'},
                {'type': 'season', 'guid': own + 'season/season-22-2'}]},
        })
        rc, text = self.run_tool(plex)
        self.assertIn('point at different TheTVDB series', text)
        self.assertIn('[TV] Mixed: series 11, 22', text)
        self.assertNotIn('fully matched', text)

    def test_all_matched_says_how_much_was_checked(self):
        own = self.AGENT + '://'
        plex = self.FakePlex({
            '/library/sections': {'Directory': [
                {'key': '1', 'title': 'TV', 'type': 'show',
                 'agent': self.AGENT}]},
            '/library/sections/1/all': {'Metadata': [
                {'ratingKey': '10', 'title': 'Fine',
                 'guid': own + 'show/show-1'}]},
            '/library/metadata/10/children': {'Metadata': [
                {'type': 'season', 'guid': own + 'season/season-1-1'}]},
            '/library/metadata/10/allLeaves': {'Metadata': [
                {'guid': own + 'episode/ep-1'}]},
        })
        rc, text = self.run_tool(plex)
        self.assertEqual(rc, 0)
        self.assertIn('All 1 show checked in 1 library are fully matched',
                      text)

    def test_list_only_names_both_kinds_and_changes_nothing(self):
        plex = self.plex()
        rc, text = self.run_tool(plex)
        self.assertEqual(rc, 0)
        self.assertEqual(plex.puts, [])
        self.assertIn('2 shows this script can re-match', text)
        self.assertIn('[TV] Wizards of Baking: 2 seasons, 2 episodes', text)
        self.assertIn('[TV] Unmatched show', text)
        self.assertIn('--apply leaves the 1 show needing Fix Match alone',
                      text)

    def test_apply_rematches_only_what_it_can_and_reports_what_is_left(self):
        plex = self.plex()
        rc, text = self.run_tool(plex, '--apply')
        # The fake Plex never changes, so nothing gets fixed.
        self.assertEqual(rc, 1)
        self.assertEqual([p for p, _ in plex.puts],
                         ['/library/metadata/20/match',
                          '/library/metadata/50/match'])
        self.assertIn('0 of 2 shows fixed, 2 not.', text)
        self.assertIn('Fix Match in Plex for the 1 show listed earlier', text)

    def test_refused_rematch_is_not_called_no_answer(self):
        import urllib.error
        plex = self.plex()

        def refuse(path, params=None, timeout=None):
            raise urllib.error.HTTPError(path, 500, 'boom', {}, None)
        plex.put = refuse
        rc, text = self.run_tool(plex, '--apply')
        self.assertIn('Plex refused the re-match (HTTP 500)', text)
        self.assertNotIn('no answer from Plex', text)

    def test_bad_token_says_so(self):
        import urllib.error
        plex = self.plex()

        def reject(path, params=None):
            raise urllib.error.HTTPError(path, 401, 'Unauthorized', {}, None)
        plex.get = reject
        rc, text = self.run_tool(plex)
        self.assertEqual(rc, 2)
        self.assertIn('Plex rejected the token (HTTP 401)', text)


class CacheTest(unittest.TestCase):
    def setUp(self):
        tvdb.cache_clear()
        self.cache = cache_core.Cache(max_entries=5)

    def test_cache_is_bounded(self):
        # A plain dict grew for the life of the process: an entry was only
        # ever dropped when that exact key was requested again after
        # expiry.
        for n in range(20):
            self.cache.put(('path%d' % n, ()), {'n': n})
        self.assertLessEqual(self.cache.stats()['entries'], 5)
        self.assertGreater(self.cache.stats()['evictions'], 0)

    def test_expired_entry_is_a_miss(self):
        self.cache.put(('p', ()), {'v': 1})
        self.assertIs(self.cache.get(('p', ()), ttl=-1), cache_core.MISSING)

    def test_absent_and_negative_are_distinguishable(self):
        # 'nothing cached' and 'cached knowledge that upstream has
        # nothing' must not look alike, or a known-missing record is
        # re-fetched on every retry.
        self.assertIs(self.cache.get(('nope', ()), ttl=60),
                      cache_core.MISSING)
        self.cache.put(('nope', ()), cache_core.NEGATIVE)
        self.assertIs(self.cache.get(('nope', ()), ttl=60),
                      cache_core.NEGATIVE)

    def test_negative_entry_expires_on_the_negative_ttl(self):
        # Callers ask with their tier's positive TTL (a day for episode
        # lists), so a 404 used to be remembered for a day and
        # TVDB_NEGATIVE_CACHE_TTL changed nothing: a show added upstream
        # after one failed lookup stayed missing until the tier ran out.
        cache = cache_core.Cache(max_entries=5, negative_ttl=300)
        cache.put(('gone', ()), cache_core.NEGATIVE)
        self.assertIs(cache.get(('gone', ()), ttl=86400),
                      cache_core.NEGATIVE)
        cache._data[('gone', ())] = (time.time() - 600,
                                     cache_core.NEGATIVE)
        self.assertIs(cache.get(('gone', ()), ttl=86400),
                      cache_core.MISSING)
        # The negative TTL must not shorten a positive entry.
        cache.put(('here', ()), {'v': 1})
        cache._data[('here', ())] = (time.time() - 600, {'v': 1})
        self.assertEqual(cache.get(('here', ()), ttl=86400), {'v': 1})

    def test_only_thetvdb_lookups_use_the_negative_ttl(self):
        # TVDB_NEGATIVE_CACHE_TTL is for a show TheTVDB didn't have a
        # moment ago. "fanart.tv has no artwork", "TMDB has no record"
        # and an empty extra are answers that keep, and keep their own
        # module's TTL: asking again every five minutes would spend
        # fanart.tv's and metamirror's rate limits on nothing new.
        from tvdb_provider import enrich, fanart, tmdbmeta
        self.assertEqual(tvdb._cache.negative_ttl,
                         tvdb.config.negative_cache_ttl)
        for module in (enrich, fanart, tmdbmeta):
            self.assertIsNone(module._cache.negative_ttl, module)

    def test_counters_track_hits_and_misses(self):
        self.cache.put(('k', ()), 'v')
        self.cache.get(('k', ()), ttl=60)
        self.cache.get(('absent', ()), ttl=60)
        stats = self.cache.stats()
        self.assertEqual(stats['hits'], 1)
        self.assertEqual(stats['misses'], 1)
        self.assertEqual(stats['hitRate'], 0.5)

    def test_hit_rate_is_none_before_any_traffic(self):
        self.assertIsNone(self.cache.stats()['hitRate'])

    def test_key_lock_is_stable_per_key(self):
        # Single-flight depends on the same key yielding the same lock.
        self.assertIs(self.cache.key_lock(('a', ())),
                      self.cache.key_lock(('a', ())))
        self.assertIsNot(self.cache.key_lock(('a', ())),
                         self.cache.key_lock(('b', ())))

    def test_ttl_tiers_are_distinct(self):
        # Episode lists are dozens of paged calls and barely change;
        # reference data changes less still.
        stats = tvdb.cache_stats()
        self.assertLess(stats['ttl'], stats['episodeTtl'])
        self.assertLess(stats['episodeTtl'], stats['staticTtl'])
        self.assertLess(stats['negativeTtl'], stats['ttl'])

    def test_episode_rows_handles_both_shapes(self):
        # /series/{id}/episodes/{type} answers {"series":…, "episodes":[…]},
        # while flatter endpoints answer a bare list.
        self.assertEqual(tvdb._episode_rows([{'id': 1}]), [{'id': 1}])
        self.assertEqual(tvdb._episode_rows({'episodes': [{'id': 2}]}),
                         [{'id': 2}])
        self.assertEqual(tvdb._episode_rows({'series': {}}), [])
        self.assertEqual(tvdb._episode_rows(None), [])


class EpisodeOrderTest(unittest.TestCase):
    """SeasonType on the show, episodeOrder honoured.

    Two episodes whose positions swap between aired and DVD order, the
    Firefly shape, so a wrong order is visible in the numbering.
    """
    SERIES = {
        'id': 78874, 'name': 'Firefly', 'firstAired': '2002-09-20',
        'seasons': [
            {'id': 1, 'number': 1,
             'type': {'id': 1, 'type': 'official', 'name': 'Aired Order'}},
            {'id': 2, 'number': 1,
             'type': {'id': 2, 'type': 'dvd', 'name': 'DVD Order'}},
            # Season rows with no episodes behind them, as AEW Dynamite has
            # for DVD order on TheTVDB.
            {'id': 3, 'number': 1,
             'type': {'id': 3, 'type': 'absolute',
                      'name': 'Absolute Order'}},
        ],
    }
    EPISODES = {
        'official': [
            {'id': 10, 'seriesId': 78874, 'seasonNumber': 1, 'number': 1,
             'name': 'The Train Job'},
            {'id': 20, 'seriesId': 78874, 'seasonNumber': 1, 'number': 2,
             'name': 'Serenity'},
        ],
        'dvd': [
            {'id': 20, 'seriesId': 78874, 'seasonNumber': 1, 'number': 1,
             'name': 'Serenity'},
            {'id': 10, 'seriesId': 78874, 'seasonNumber': 1, 'number': 2,
             'name': 'The Train Job'},
        ],
    }

    # Abby's on TheTVDB: a DVD order that leaves out released episodes.
    # Same numbering otherwise, so it is an unfinished copy of aired order.
    PARTIAL = {
        'id': 354020, 'name': "Abby's", 'firstAired': '2019-03-28',
        'seasons': [
            {'id': 11, 'number': 1,
             'type': {'id': 1, 'type': 'official', 'name': 'Aired Order'}},
            {'id': 12, 'number': 1,
             'type': {'id': 2, 'type': 'dvd', 'name': 'DVD Order'}},
        ],
    }
    PARTIAL_EPISODES = {
        'official': [
            {'id': 101, 'seasonNumber': 1, 'number': 1, 'name': 'Pilot',
             'aired': '2019-03-28'},
            {'id': 102, 'seasonNumber': 1, 'number': 2,
             'name': 'Rule Change', 'aired': '2019-03-28'},
            {'id': 103, 'seasonNumber': 1, 'number': 3,
             'name': 'Free Alcohol Day', 'aired': '2019-04-04'},
        ],
        'dvd': [
            {'id': 103, 'seasonNumber': 1, 'number': 3,
             'name': 'Free Alcohol Day', 'aired': '2019-04-04'},
        ],
    }

    # A show still airing: the DVD order has everything released so far
    # and only lacks an episode that hasn't aired yet.
    AIRING = {
        'id': 500, 'name': 'Still Airing', 'firstAired': '2025-01-01',
        'seasons': PARTIAL['seasons'],
    }
    AIRING_EPISODES = {
        'official': [
            {'id': 501, 'seasonNumber': 1, 'number': 1, 'name': 'One',
             'aired': '2025-01-01'},
            {'id': 502, 'seasonNumber': 1, 'number': 2, 'name': 'Two',
             'aired': '2099-01-01'},
            {'id': 509, 'seasonNumber': 0, 'number': 1, 'name': 'Special',
             'aired': '2025-02-01'},
        ],
        'dvd': [
            {'id': 501, 'seasonNumber': 1, 'number': 1, 'name': 'One',
             'aired': '2025-01-01'},
        ],
    }

    @classmethod
    def setUpClass(cls):
        cls.saved = {}
        aired = {e['id']: e for e in cls.EPISODES['official']}
        shows = {'78874': (cls.SERIES, cls.EPISODES),
                 '354020': (cls.PARTIAL, cls.PARTIAL_EPISODES),
                 '500': (cls.AIRING, cls.AIRING_EPISODES)}
        # The two Magic Knight Rayearths, for the season-by-title tests.
        for sid, year in (('452013', '2026'), ('71634', '1994')):
            shows[sid] = (dict(cls.SERIES, id=int(sid),
                               name='魔法騎士レイアース',
                               firstAired='%s-01-01' % year), cls.EPISODES)
        record = lambda sid: shows.get(str(sid), (None, {}))[0]
        stubs = {
            'login': lambda: True,
            'series': record,
            'series_extended': lambda sid, short=False: record(sid),
            'season_extended': lambda sid: None,
            'season_translation': lambda sid, lang: None,
            'series_translation': lambda sid, lang: None,
            'series_episodes': lambda sid, kind='default', lang=None,
                page=None: list(shows.get(str(sid), (None, {}))[1]
                                .get(kind, [])),
            'episode': lambda eid: aired.get(int(eid)),
            'episode_extended': lambda eid: aired.get(int(eid)),
            'episode_translation': lambda eid, lang: None,
            'theme_url': lambda sid: None,
        }
        for fn, stub in stubs.items():
            cls.saved[fn] = getattr(tvdb, fn)
            setattr(tvdb, fn, stub)
        from tvdb_provider import app as app_mod
        cls.client = app_mod.create_app().test_client()

    @classmethod
    def tearDownClass(cls):
        for fn, original in cls.saved.items():
            setattr(tvdb, fn, original)

    def get(self, path):
        response = self.client.get('/tvdb' + path)
        self.assertEqual(response.status_code, 200, path)
        return response.get_json()['MediaContainer']['Metadata']

    def test_episode_still_same_on_metadata_children_and_images(self):
        # /images called the still a coverPoster while /metadata called
        # it a snapshot. Found while looking into #20 (not its cause).
        with mock.patch.dict(self.EPISODES['official'][0],
                             {'image': 'still-10'}):
            want = [('snapshot', 'still-10')]
            ep = self.get('/library/metadata/ep-10-official')[0]
            self.assertEqual([(i['type'], i['url']) for i in ep['Image']],
                             want)
            self.assertEqual(ep['thumb'], 'still-10')
            kids = self.get(
                '/library/metadata/season-78874-official-1/children')
            one = [e for e in kids if e['ratingKey'] == 'ep-10-official']
            self.assertEqual([(i['type'], i['url']) for i in one[0]['Image']],
                             want)
            resp = self.client.get(
                '/tvdb/library/metadata/ep-10-official/images')
            self.assertEqual(resp.status_code, 200)
            self.assertEqual([(i['type'], i['url']) for i in
                              resp.get_json()['MediaContainer']['Image']],
                             want)

    def test_episode_without_still_has_no_art(self):
        ep = self.get('/library/metadata/ep-20-official')[0]
        self.assertNotIn('thumb', ep)
        self.assertNotIn('Image', ep)
        resp = self.client.get('/tvdb/library/metadata/ep-20-official/images')
        self.assertEqual(resp.get_json()['MediaContainer']['Image'], [])

    def test_show_lists_orders_in_plex_form_aired_first(self):
        show = self.get('/library/metadata/show-78874')[0]
        self.assertEqual(
            [(t['id'], t['tag'], t['title']) for t in show['SeasonType']],
            [('tvdbAiring', 'Aired', 'TheTVDB (Aired Order)'),
             ('tvdbDvd', 'DVD', 'TheTVDB (DVD Order)')])

    def test_order_with_seasons_but_no_episodes_is_not_offered(self):
        # Offering it let Plex pick it, and the show came back with no
        # seasons at all.
        show = self.get('/library/metadata/show-78874')[0]
        self.assertNotIn('tvdbAbsolute',
                         [t['id'] for t in show['SeasonType']])

    REMOTE_IDS = [{'id': 'tt0303461', 'type': 2, 'sourceName': 'IMDB'},
                  {'id': '61037', 'type': 10, 'sourceName': 'TheMovieDB.com'},
                  {'id': '1437', 'type': 12, 'sourceName': 'TheMovieDB.com'}]
    ALL_IDS = [{'id': 'imdb://tt0303461'}, {'id': 'tmdb://1437'},
               {'id': 'tvdb://78874'}]

    def match_guids(self, body):
        response = self.client.post('/tvdb/library/metadata/matches',
                                    json=dict({'type': 2}, **body))
        self.assertEqual(response.status_code, 200)
        return [m.get('Guid') for m in
                response.get_json()['MediaContainer'].get('Metadata', [])]

    def test_match_body_that_is_not_an_object_is_no_hints(self):
        # Found by the stress test, 2026-12-20: a JSON string, list or
        # number as the body was a 500 ('str' has no .get).
        for body in ('"x"', '[1, 2]', '5', 'null', 'not json'):
            for path in ('/tvdb', '/tvdb/movies'):
                response = self.client.post(
                    path + '/library/metadata/matches', data=body,
                    content_type='application/json')
                self.assertEqual(response.status_code, 200, (path, body))

    def test_show_carries_its_tvdb_guid(self):
        # Seerr reads ids from Guid only, so check what Plex really gets
        # on both the metadata and the match answers. #21
        show = self.get('/library/metadata/show-78874')[0]
        self.assertEqual(show['Guid'], [{'id': 'tvdb://78874'}])
        self.assertEqual(self.match_guids({'guid': 'tvdb://78874'}),
                         [[{'id': 'tvdb://78874'}]])

    def test_show_carries_imdb_and_tmdb_from_the_extended_record(self):
        with mock.patch.dict(self.SERIES, {'remoteIds': self.REMOTE_IDS}):
            show = self.get('/library/metadata/show-78874')[0]
            self.assertEqual(show['Guid'], self.ALL_IDS)
            self.assertEqual(self.match_guids({'guid': 'tvdb://78874'}),
                             [self.ALL_IDS])

    def test_title_match_results_carry_the_ids_too(self):
        # These answered with no Guid at all before.
        row = {'tvdb_id': '78874', 'name': 'Firefly', 'year': '2002',
               'remote_ids': self.REMOTE_IDS}
        with mock.patch.object(tvdb, 'search', lambda *a, **k: [row]):
            self.assertEqual(
                self.match_guids({'title': 'Firefly', 'year': 2002}),
                [self.ALL_IDS])

    def test_base_record_only_gives_tvdb_only(self):
        # The extended call failed; the base record has no remoteIds.
        base = dict(self.SERIES, remoteIds=None)
        with mock.patch.object(tvdb, 'series_extended',
                               lambda sid, short=False: None), \
                mock.patch.object(tvdb, 'series', lambda sid: base):
            show = self.get('/library/metadata/show-78874')[0]
        self.assertEqual(show['Guid'], [{'id': 'tvdb://78874'}])

    def test_all_switches_off_sends_no_guid_list(self):
        from tvdb_provider import series
        with mock.patch.dict(self.SERIES, {'remoteIds': self.REMOTE_IDS}), \
                mock.patch.multiple(series.config, guid_imdb=False,
                                    guid_tmdb=False, guid_tvdb=False):
            show = self.get('/library/metadata/show-78874')[0]
        self.assertNotIn('Guid', show)

    def order_ids(self, series_id):
        show = self.get('/library/metadata/show-%s' % series_id)[0]
        return [t['id'] for t in show.get('SeasonType', [])]

    def strict(self, on=True):
        # The provider's own config object: ConfigTest reloads the module,
        # so importing config here would patch a copy it never reads.
        from tvdb_provider import series
        series.config.full_orders_only = on

    def test_partial_order_offered_by_default(self):
        self.assertEqual(self.order_ids(354020), ['tvdbAiring', 'tvdbDvd'])

    def test_partial_order_hidden_when_flag_on(self):
        # Abby's DVD order left out two released episodes, and picking it
        # left those files with no metadata.
        self.strict()
        try:
            self.assertEqual(self.order_ids(354020), ['tvdbAiring'])
        finally:
            self.strict(False)

    def test_unaired_and_special_episodes_not_required(self):
        # With the flag on, a show still airing keeps its DVD order when
        # the only gaps are an episode that hasn't aired and a special.
        self.strict()
        try:
            self.assertEqual(self.order_ids(500), ['tvdbAiring', 'tvdbDvd'])
        finally:
            self.strict(False)

    def test_no_order_defaults_to_aired(self):
        eps = self.get('/library/metadata/season-78874-official-1/children')
        self.assertEqual([e['title'] for e in eps],
                         ['The Train Job', 'Serenity'])

    def test_both_parameter_spellings_switch_order(self):
        for name in ('episodeOrder', 'episodeOrdering'):
            seasons = self.get('/library/metadata/show-78874/children?'
                               '%s=tvdbDvd' % name)
            self.assertEqual(seasons[0]['ratingKey'], 'season-78874-dvd-1')

    def test_order_survives_in_keys_down_the_tree(self):
        show = self.get('/library/metadata/show-78874?includeChildren=1'
                        '&episodeOrder=tvdbDvd')[0]
        season = show['Children']['Metadata'][0]
        eps = self.get('/library/metadata/%s/children' % season['ratingKey'])
        self.assertEqual([(e['index'], e['title'], e['ratingKey'])
                          for e in eps],
                         [(1, 'Serenity', 'ep-20-dvd'),
                          (2, 'The Train Job', 'ep-10-dvd')])
        self.assertEqual(eps[0]['parentRatingKey'], 'season-78874-dvd-1')

    def test_single_episode_is_renumbered_for_its_order(self):
        # The episode record carries aired numbering; served in DVD order
        # it must take the DVD position or Plex files it in the wrong slot.
        ep = self.get('/library/metadata/ep-10-dvd')[0]
        self.assertEqual((ep['parentIndex'], ep['index']), (1, 2))
        ep = self.get('/library/metadata/ep-10-official')[0]
        self.assertEqual((ep['parentIndex'], ep['index']), (1, 1))

    def test_order_the_show_lacks_returns_no_seasons(self):
        self.assertEqual(self.get('/library/metadata/show-78874/children?'
                                  'episodeOrder=tvdbAbsolute'), [])
        show = self.get('/library/metadata/show-78874?includeChildren=1'
                        '&episodeOrder=tvdbAbsolute')[0]
        self.assertEqual(show['Children']['size'], 0)

    def test_another_agents_order_gets_aired_order(self):
        # A library moved over from Plex's own agent keeps asking for
        # tmdbAiring on every show. That isn't an order TheTVDB lacks for
        # this show, it isn't TheTVDB's at all, and answering it with no
        # seasons left every episode in the library without a name.
        for order in ('tmdbAiring', 'tmdbairing', 'imdbAiring'):
            seasons = self.get('/library/metadata/show-78874/children?'
                               'episodeOrder=%s' % order)
            self.assertEqual(seasons[0]['ratingKey'],
                             'season-78874-official-1', order)
        show = self.get('/library/metadata/show-78874?includeChildren=1'
                        '&episodeOrder=tmdbAiring')[0]
        self.assertEqual(show['Children']['Metadata'][0]['ratingKey'],
                         'season-78874-official-1')

    EP_PEOPLE = [
        {'peopleType': 'Writer', 'personName': 'Joss Whedon'},
        {'peopleType': 'Director', 'personName': 'Joss Whedon'},
        {'peopleType': 'Guest Star', 'personName': 'Guest A', 'name': 'Niska'},
    ]

    def with_extended(self, people_on, fail=False):
        """Run a season children GET with episode_extended stubbed.
        Returns (episodes, ids fetched)."""
        fetched = []
        saved = tvdb.episode_extended

        def extended(eid, ttl=None):
            fetched.append(int(eid))
            if fail:
                return None
            return {'id': int(eid), 'characters': self.EP_PEOPLE}
        tvdb.episode_extended = extended
        tvdb.config.episode_people = people_on
        try:
            eps = self.get('/library/metadata/season-78874-official-1'
                           '/children')
        finally:
            tvdb.episode_extended = saved
            del tvdb.config.episode_people
        return eps, fetched

    def test_episode_people_are_on_by_default(self):
        cfg = reload_config(TVDB_EPISODE_PEOPLE=None)
        self.assertTrue(cfg.config.episode_people)
        reload_config(TVDB_EPISODE_PEOPLE='false')

    def test_season_list_has_no_people_when_turned_off(self):
        eps, fetched = self.with_extended(False)
        self.assertEqual(fetched, [])
        self.assertNotIn('Director', eps[0])

    def test_season_list_people_when_turned_on(self):
        eps, fetched = self.with_extended(True)
        self.assertEqual(sorted(fetched), [10, 20])
        self.assertEqual([d['tag'] for d in eps[0]['Director']],
                         ['Joss Whedon'])
        self.assertEqual(eps[0]['Role'][0]['role'], 'Niska')

    def test_failed_people_lookup_keeps_the_list(self):
        eps, fetched = self.with_extended(True, fail=True)
        self.assertEqual(len(eps), 2)
        self.assertNotIn('Director', eps[0])

    def test_single_episode_has_its_people(self):
        # The single-episode route already reads the extended record, so
        # its people cost nothing extra and don't need the setting.
        saved = tvdb.episode_extended
        aired = {e['id']: e for e in self.EPISODES['official']}
        tvdb.episode_extended = lambda eid, ttl=None: dict(
            aired[int(eid)], characters=self.EP_PEOPLE)
        try:
            ep = self.get('/library/metadata/ep-10-official')[0]
        finally:
            tvdb.episode_extended = saved
        self.assertEqual([w['tag'] for w in ep['Writer']], ['Joss Whedon'])
        self.assertEqual([r['tag'] for r in ep['Role']], ['Guest A'])

    def test_season_match_honours_order_in_hints(self):
        response = self.client.post('/tvdb/library/metadata/matches', json={
            'type': 3, 'parentGuid': 'tvdb-78874', 'index': 1,
            'includeChildren': 1, 'episodeOrder': 'tvdbDvd'})
        season = response.get_json()['MediaContainer']['Metadata'][0]
        self.assertEqual(season['ratingKey'], 'season-78874-dvd-1')
        self.assertEqual(season['Children']['Metadata'][0]['title'],
                         'Serenity')

    def match(self, body, remote=None):
        """POST a show match with remote-id lookups and title search
        stubbed, returning (ratingKeys, ids looked up, titles searched)."""
        looked, searched = [], []
        remote = remote or {}
        saved = tvdb.search_remote_id, tvdb.search

        def fake_remote(rid):
            looked.append(rid)
            return remote.get(rid, [])

        def fake_search(query, *args, **kwargs):
            searched.append(query)
            return []
        tvdb.search_remote_id, tvdb.search = fake_remote, fake_search
        try:
            body = dict({'type': 2}, **body)
            response = self.client.post('/tvdb/library/metadata/matches',
                                        json=body)
            self.assertEqual(response.status_code, 200)
            items = response.get_json()['MediaContainer'].get('Metadata', [])
        finally:
            tvdb.search_remote_id, tvdb.search = saved
        return [i['ratingKey'] for i in items], looked, searched

    FIREFLY_REMOTE = {
        'tt0303461': [{'series': {'id': 78874}}],
        # TMDB numbers TV and movies separately; TheTVDB returns both.
        '1437': [{'movie': {'id': 61037}}, {'series': {'id': 78874}}],
        '9999': [{'movie': {'id': 61037}}],
    }

    def test_legacy_tvdb_guid_matches_without_search(self):
        # The built-in TheTVDB agent's GUID, as captured from Plex 1.43.5.
        for guid in ('com.plexapp.agents.thetvdb://354020?lang=de',
                     'tvdb://354020',
                     'com.plexapp.agents.hama://tvdb2-354020?lang=en'):
            # Plex's title can differ from TheTVDB's (another agent named
            # it); the id still wins while the year fits.
            keys, looked, searched = self.match(
                {'guid': guid, 'title': 'Something Else', 'year': 2019})
            self.assertEqual(keys, ['show-354020'], guid)
            self.assertEqual((looked, searched), ([], []), guid)

    def test_imdb_and_tmdb_guids_resolve_to_the_series(self):
        for guid in ('imdb://tt0303461',
                     'com.plexapp.agents.imdb://tt0303461?lang=en',
                     'tmdb://1437',
                     'com.plexapp.agents.themoviedb://1437?lang=en'):
            keys, looked, searched = self.match(
                {'guid': guid, 'title': 'Something Else', 'year': 2002},
                self.FIREFLY_REMOTE)
            self.assertEqual(keys, ['show-78874'], guid)
            self.assertEqual(searched, [], guid)

    def test_an_id_left_on_the_item_that_does_not_fit_is_ignored(self):
        # Plex keeps an item's ids after Unmatch and sends them with every
        # new match, so a wrong match came straight back.
        for body in ({'guid': 'tvdb://354020', 'title': 'Firefly',
                      'year': 2002},
                     {'guid': 'imdb://tt0303461', 'title': "Abby's",
                      'year': 2019},
                     {'guid': 'tvdb://354020', 'title': 'Firefly'}):
            keys, looked, searched = self.match(body, self.FIREFLY_REMOTE)
            self.assertEqual(keys, [], body)
            self.assertEqual(set(searched), {body['title']}, body)

    def test_an_id_left_on_the_item_fits_by_name_without_a_year(self):
        keys, _, searched = self.match({'guid': 'tvdb://354020',
                                        'title': "Abby's"})
        self.assertEqual((keys, searched), (['show-354020'], []))

    def test_a_folder_id_is_trusted_even_against_the_year(self):
        keys, _, searched = self.match({'title': 'Firefly {tvdb-354020}',
                                        'year': 2002})
        self.assertEqual((keys, searched), (['show-354020'], []))

    def test_a_bad_guid_falls_through_to_the_folder_id(self):
        keys, _, _ = self.match({'guid': 'tvdb://354020',
                                 'title': 'Firefly {tvdb-78874}',
                                 'year': 2002})
        self.assertEqual(keys, ['show-78874'])

    def test_movie_only_remote_result_is_ignored(self):
        keys, looked, searched = self.match(
            {'guid': 'tmdb://9999', 'title': 'Firefly'}, self.FIREFLY_REMOTE)
        self.assertEqual(looked, ['9999'])
        self.assertEqual(searched, ['Firefly'])
        self.assertEqual(keys, [])

    def test_tvdb_guid_beats_imdb_guid(self):
        keys, looked, _ = self.match(
            {'Guid': [{'id': 'imdb://tt0303461'}, {'id': 'tvdb://354020'}]},
            self.FIREFLY_REMOTE)
        self.assertEqual((keys, looked), (['show-354020'], []))

    def test_folder_imdb_hint_skips_movie_rows(self):
        keys, _, searched = self.match(
            {'title': 'Firefly {tmdb-1437}'}, self.FIREFLY_REMOTE)
        self.assertEqual((keys, searched), (['show-78874'], []))

    def test_season_match_takes_legacy_parent_guid(self):
        response = self.client.post('/tvdb/library/metadata/matches', json={
            'type': 3, 'index': 1, 'includeChildren': 1,
            'parentGuid': 'com.plexapp.agents.thetvdb://78874?lang=en'})
        season = response.get_json()['MediaContainer']['Metadata'][0]
        self.assertEqual(season['ratingKey'], 'season-78874-official-1')

    def test_season_match_looks_up_an_imdb_or_tmdb_parent(self):
        # Captured from Plex: {'type': 3, 'parentTitle': 'Chicago Med',
        # 'parentYear': 2015, 'parentGuid': 'imdb://tt4655480', ...}. The
        # season went to the title search although the id was right there.
        saved = tvdb.search_remote_id, tvdb.search
        looked, searched = [], []

        def fake_remote(rid):
            looked.append(rid)
            return self.FIREFLY_REMOTE.get(rid, [])

        def fake_search(query, *args, **kwargs):
            searched.append(query)
            return []
        tvdb.search_remote_id, tvdb.search = fake_remote, fake_search
        try:
            for guid, rid in (('imdb://tt0303461', 'tt0303461'),
                              ('tmdb://1437', '1437')):
                del looked[:]
                response = self.client.post(
                    '/tvdb/library/metadata/matches', json={
                        'type': 3, 'index': 1, 'includeChildren': 1,
                        'parentTitle': 'Something Else', 'parentYear': 2002,
                        'parentGuid': guid})
                items = response.get_json()['MediaContainer']['Metadata']
                self.assertEqual(items[0]['ratingKey'],
                                 'season-78874-official-1', guid)
                self.assertEqual(looked, [rid], guid)
            self.assertEqual(searched, [])
            # A movie-only answer is no answer: on to the title search.
            response = self.client.post(
                '/tvdb/library/metadata/matches', json={
                    'type': 3, 'index': 1, 'parentTitle': 'Firefly',
                    'parentGuid': 'tmdb://9999'})
            self.assertEqual(searched, ['Firefly'])
        finally:
            tvdb.search_remote_id, tvdb.search = saved

    def season_match(self, body, rows):
        """POST a season match with title search stubbed. Returns
        (season ratingKey or None, episode count, (query, year) searched)."""
        searched = []
        saved = tvdb.search

        def fake_search(query, year=None, *args, **kwargs):
            searched.append((query, year))
            return [dict(r) for r in rows]
        tvdb.search = fake_search
        try:
            response = self.client.post(
                '/tvdb/library/metadata/matches',
                json=dict({'type': 3, 'index': 1, 'includeChildren': 1},
                          **body))
            self.assertEqual(response.status_code, 200)
            items = response.get_json()['MediaContainer'].get('Metadata', [])
        finally:
            tvdb.search = saved
        if not items:
            return None, 0, searched
        children = (items[0].get('Children') or {}).get('Metadata', [])
        return items[0]['ratingKey'], len(children), searched

    FIREFLY_ROWS = [
        # A different show first, as a fuzzy search ranks it: the name
        # that matches the title must still win.
        {'tvdb_id': '500', 'name': 'Firefly Lane'},
        {'tvdb_id': '78874', 'name': 'Firefly', 'year': '2002'},
    ]

    def test_season_with_plex_parent_guid_found_by_title(self):
        # #16: a library that was on Plex's own agent. The season's parent
        # carries a plex:// id, which used to mean no match, and the whole
        # season stayed "Episode N" placeholders.
        key, episodes, searched = self.season_match(
            {'parentGuid': 'plex://show/66472d53d2b7492ad1c5101a',
             'parentTitle': 'Firefly'}, self.FIREFLY_ROWS)
        self.assertEqual(key, 'season-78874-official-1')
        self.assertEqual(episodes, 2)
        self.assertEqual(searched[0][0], 'Firefly')

    def test_season_with_only_a_file_path_uses_the_show_folder(self):
        key, _, searched = self.season_match(
            {'filename': 'TV\\Firefly (2002)\\Season 1\\'
                         'Firefly - S01E01 - Serenity.mkv'},
            self.FIREFLY_ROWS)
        self.assertEqual(key, 'season-78874-official-1')
        self.assertEqual(searched[0], ('Firefly', '2002'))

    def test_season_title_search_ignores_punctuation(self):
        rows = [{'tvdb_id': '500', 'name': 'Something Else'},
                {'tvdb_id': '78874', 'name': 'Harry Potter: Wizards of Baking'}]
        key, _, _ = self.season_match(
            {'parentTitle': 'Harry Potter - Wizards of Baking'}, rows)
        self.assertEqual(key, 'season-78874-official-1')

    # Live TheTVDB search for "Magic Knight Rayearth" (2026-12-09): the
    # 1997 OVA first, then the 2026 remake, then the 1994 series. Names
    # come back in Japanese; the English title is in translations.
    RAYEARTH_ROWS = [
        {'tvdb_id': '358557', 'name': 'レイアース (1997)', 'year': '1997',
         'translations': {'eng': 'Rayearth'}},
        {'tvdb_id': '452013', 'name': '魔法騎士レイアース', 'year': '2026',
         'translations': {'eng': 'Magic Knight Rayearth'}},
        {'tvdb_id': '71634', 'name': '魔法騎士レイアース', 'year': '1994',
         'translations': {'eng': 'Magic Knight Rayearth'}},
    ]

    def show_search(self, body, rows):
        saved = tvdb.search
        tvdb.search = lambda query, year=None, *a, **k: [dict(r) for r in rows]
        try:
            response = self.client.post('/tvdb/library/metadata/matches',
                                        json=dict({'type': 2}, **body))
        finally:
            tvdb.search = saved
        return [(m['ratingKey'], m['score']) for m in
                response.get_json()['MediaContainer'].get('Metadata', [])]

    def test_show_search_puts_exact_names_first(self):
        # TheTVDB's own order put the 1997 OVA "Rayearth" on top, and
        # Plex's automatic match takes the top result.
        items = self.show_search({'title': 'Magic Knight Rayearth',
                                  'manual': 1}, self.RAYEARTH_ROWS)
        self.assertEqual([k for k, _ in items],
                         ['show-452013', 'show-71634', 'show-358557'])
        self.assertEqual(items[0][1], 100)
        # An automatic match leaves out the OVA, which isn't named so.
        items = self.show_search({'title': 'Magic Knight Rayearth'},
                                 self.RAYEARTH_ROWS)
        self.assertEqual([k for k, _ in items],
                         ['show-452013', 'show-71634'])

    def test_show_search_year_breaks_a_tie(self):
        items = self.show_search(
            {'title': 'Magic Knight Rayearth (1994)'}, self.RAYEARTH_ROWS)
        self.assertEqual(items[0][0], 'show-71634')

    def test_season_title_search_uses_the_parent_year(self):
        # #16 follow-up: a remake's season was matched to the 1994 series.
        for year, expected in ((2026, 'season-452013-official-1'),
                               (1994, 'season-71634-official-1')):
            key, _, _ = self.season_match(
                {'parentGuid': 'plex://show/abc',
                 'parentTitle': 'Magic Knight Rayearth', 'parentYear': year},
                self.RAYEARTH_ROWS)
            self.assertEqual(key, expected, year)

    def test_season_title_search_year_off_by_one_only(self):
        only_1994 = [self.RAYEARTH_ROWS[2]]
        key, _, _ = self.season_match(
            {'parentGuid': 'plex://show/abc',
             'parentTitle': 'Magic Knight Rayearth', 'parentYear': 1995},
            only_1994)
        self.assertEqual(key, 'season-71634-official-1')
        # A 2026 remake TheTVDB doesn't list must not land on the 1994 show.
        key, _, _ = self.season_match(
            {'parentGuid': 'plex://show/abc',
             'parentTitle': 'Magic Knight Rayearth', 'parentYear': 2026},
            only_1994)
        self.assertIsNone(key)

    def test_season_title_search_ignores_a_tag_on_the_name(self):
        # TheTVDB's own name carries "(2005)"; Plex has the bare title.
        rows = [{'tvdb_id': '71634', 'name': 'Doctor Who', 'year': '1963'},
                {'tvdb_id': '452013', 'name': 'Doctor Who (2005)',
                 'year': '2005'}]
        key, _, _ = self.season_match(
            {'parentGuid': 'plex://show/abc', 'parentTitle': 'Doctor Who',
             'parentYear': 2005}, rows)
        self.assertEqual(key, 'season-452013-official-1')

    def test_season_title_search_does_not_guess(self):
        # No result carries the show's name: no match, not the first hit.
        key, _, _ = self.season_match(
            {'parentGuid': 'plex://show/abc', 'parentTitle': 'Firefly'},
            [{'tvdb_id': '500', 'name': 'Firefly Lane'}])
        self.assertIsNone(key)

    def test_season_title_search_refuses_a_tie(self):
        # Same name twice and no year to tell them apart: no match.
        key, _, _ = self.season_match(
            {'parentGuid': 'plex://show/abc',
             'parentTitle': 'Magic Knight Rayearth'}, self.RAYEARTH_ROWS)
        self.assertIsNone(key)

    # Live TheTVDB search for "Firefly" (2026-12-10): a Turkish show whose
    # English translation is also "Firefly" came back with it.
    FIREFLY_AND_TRANSLATION_ROWS = [
        {'tvdb_id': '78874', 'name': 'Firefly', 'year': '2002'},
        {'tvdb_id': '329088', 'name': 'Ateşböceği', 'year': '2017',
         'translations': {'eng': 'Firefly'}},
    ]

    def test_season_title_search_own_name_beats_a_translation(self):
        # Without a year, 1.3.1's first cut left Firefly and Breaking Bad
        # unmatched: another show's translated title is the same.
        key, _, _ = self.season_match(
            {'parentGuid': 'plex://show/abc', 'parentTitle': 'Firefly'},
            self.FIREFLY_AND_TRANSLATION_ROWS)
        self.assertEqual(key, 'season-78874-official-1')
        # Same year on both: the own name still decides.
        rows = [dict(r, year='2002') for r in
                self.FIREFLY_AND_TRANSLATION_ROWS]
        key, _, _ = self.season_match(
            {'parentGuid': 'plex://show/abc', 'parentTitle': 'Firefly',
             'parentYear': 2002}, rows)
        self.assertEqual(key, 'season-78874-official-1')

    def test_season_title_search_two_shows_with_the_name_need_a_year(self):
        rows = [{'tvdb_id': '71634', 'name': 'Merlin', 'year': '2008'},
                {'tvdb_id': '70001', 'name': 'Merlin', 'year': '1998'},
                {'tvdb_id': '70002', 'name': 'Merlino',
                 'translations': {'eng': 'Merlin'}, 'year': '2012'}]
        key, _, _ = self.season_match(
            {'parentGuid': 'plex://show/abc', 'parentTitle': 'Merlin'}, rows)
        self.assertIsNone(key)
        key, _, _ = self.season_match(
            {'parentGuid': 'plex://show/abc', 'parentTitle': 'Merlin',
             'parentYear': 2008}, rows)
        self.assertEqual(key, 'season-71634-official-1')

    def test_season_title_search_translation_alone_still_matches(self):
        # Kill la Kill's own name on TheTVDB is Japanese; the English
        # title is only a translation, and it is the only show called that.
        rows = [{'tvdb_id': '452013', 'name': 'キルラキル', 'year': '2013',
                 'translations': {'eng': 'Kill la Kill'}},
                {'tvdb_id': '500', 'name': 'Kill Bill'}]
        key, _, _ = self.season_match(
            {'parentGuid': 'plex://show/abc', 'parentTitle': 'Kill la Kill'},
            rows)
        self.assertEqual(key, 'season-452013-official-1')

    def year_search(self, body, by_year, anyway):
        """A season match whose search honours the year the way TheTVDB
        does: exact year rows when one is given, `anyway` without."""
        saved = tvdb.search
        asked = []

        def fake_search(query, year=None, *args, **kwargs):
            asked.append(year)
            rows = by_year.get(str(year), []) if year else anyway
            return [dict(r) for r in rows]
        tvdb.search = fake_search
        try:
            response = self.client.post(
                '/tvdb/library/metadata/matches',
                json=dict({'type': 3, 'index': 1}, **body))
        finally:
            tvdb.search = saved
        items = response.get_json()['MediaContainer'].get('Metadata', [])
        return (items[0]['ratingKey'] if items else None), asked

    def test_season_title_search_asks_again_without_a_year_off_by_one(self):
        # TheTVDB's year filter is exact and its search fuzzy: Firefly with
        # 2003 returns other 2003 shows, never the 2002 series.
        key, asked = self.year_search(
            {'parentGuid': 'plex://show/abc', 'parentTitle': 'Firefly',
             'parentYear': 2003},
            {'2003': [{'tvdb_id': '500', 'name': 'Firefly Lane',
                       'year': '2003'}]},
            [{'tvdb_id': '78874', 'name': 'Firefly', 'year': '2002'}])
        self.assertEqual(key, 'season-78874-official-1')
        self.assertEqual(asked, ['2003', None])

    def test_season_title_search_off_by_one_with_a_translation_rival(self):
        # Firefly (2002) a year out from the folder's 2003, plus the 2017
        # show whose English title is also "Firefly": two named results
        # and none from 2003, so the one-result year allowance didn't
        # apply and the season was left unmatched.
        key, _ = self.year_search(
            {'parentGuid': 'plex://show/abc', 'parentTitle': 'Firefly',
             'parentYear': 2003}, {}, self.FIREFLY_AND_TRANSLATION_ROWS)
        self.assertEqual(key, 'season-78874-official-1')
        # Two years out is another show, as before.
        key, _ = self.year_search(
            {'parentGuid': 'plex://show/abc', 'parentTitle': 'Firefly',
             'parentYear': 2004}, {}, self.FIREFLY_AND_TRANSLATION_ROWS)
        self.assertIsNone(key)

    def test_season_title_that_is_a_number_is_not_a_year(self):
        # The show 1923 (TheTVDB year 2022): its title was read as the
        # year and the season was left unmatched.
        key, asked = self.year_search(
            {'parentGuid': 'plex://show/abc', 'parentTitle': '1923'}, {},
            [{'tvdb_id': '78874', 'name': '1923', 'year': '2022'}])
        self.assertEqual(key, 'season-78874-official-1')
        self.assertEqual(asked, [None])
        # A bracketed year in the title or folder still counts.
        key, asked = self.year_search(
            {'parentGuid': 'plex://show/abc', 'parentTitle': 'Firefly (2002)'},
            {'2002': [{'tvdb_id': '78874', 'name': 'Firefly',
                       'year': '2002'}]}, [])
        self.assertEqual((key, asked), ('season-78874-official-1', ['2002']))
        key, asked = self.year_search(
            {'parentGuid': 'plex://show/abc',
             'filename': 'TV\\Firefly (2002)\\Season 1\\x.mkv'},
            {'2002': [{'tvdb_id': '78874', 'name': 'Firefly',
                       'year': '2002'}]}, [])
        self.assertEqual((key, asked), ('season-78874-official-1', ['2002']))

    def test_season_title_search_by_alias(self):
        rows = [{'tvdb_id': '78874', 'name': 'Something Else',
                 'aliases': ['Firefly'], 'year': '2002'}]
        key, _, _ = self.season_match(
            {'parentGuid': 'plex://show/abc', 'parentTitle': 'Firefly'}, rows)
        self.assertEqual(key, 'season-78874-official-1')

    def test_season_title_search_compares_non_latin_titles(self):
        # A title in Japanese once reduced to '' and equalled any other
        # Japanese name.
        key, _, _ = self.season_match(
            {'parentGuid': 'plex://show/abc', 'parentTitle': '魔法騎士レイアース',
             'parentYear': 2026}, self.RAYEARTH_ROWS)
        self.assertEqual(key, 'season-452013-official-1')
        key, _, _ = self.season_match(
            {'parentGuid': 'plex://show/abc', 'parentTitle': '進撃の巨人'},
            self.RAYEARTH_ROWS)
        self.assertIsNone(key)

    def test_season_with_an_id_does_not_search(self):
        key, _, searched = self.season_match(
            {'parentGuid': 'tvdb-78874', 'parentTitle': 'Firefly'},
            self.FIREFLY_ROWS)
        self.assertEqual(key, 'season-78874-official-1')
        self.assertEqual(searched, [])

    def test_season_with_nothing_to_go_on_is_no_match(self):
        key, _, searched = self.season_match(
            {'parentGuid': 'plex://show/abc'}, self.FIREFLY_ROWS)
        self.assertIsNone(key)
        self.assertEqual(searched, [])

    SERIES_TR = {
        ('78874', 'deu'): {'name': 'Firefly', 'overview': 'Deutsch'},
        ('78874', 'eng'): {'name': 'Firefly', 'overview': 'English'},
        ('354020', 'eng'): {'name': "Abby's", 'overview': 'Abby English'},
    }
    EPISODE_TR = {
        ('10', 'deu'): {'name': 'Der Zugraub', 'overview': ''},
        ('10', 'eng'): {'name': 'The Train Job', 'overview': 'Eng ep'},
    }

    def translated_get(self, path, headers=None):
        """GET with translation stubs that log every language asked for."""
        asked = []
        saved = tvdb.series_translation, tvdb.episode_translation

        def series_tr(sid, lang):
            asked.append(('series', str(sid), lang))
            return self.SERIES_TR.get((str(sid), lang))

        def episode_tr(eid, lang):
            asked.append(('episode', str(eid), lang))
            return self.EPISODE_TR.get((str(eid), lang))
        tvdb.series_translation, tvdb.episode_translation = \
            series_tr, episode_tr
        try:
            response = self.client.get('/tvdb' + path, headers=headers or {})
            self.assertEqual(response.status_code, 200, path)
            items = response.get_json()['MediaContainer']['Metadata']
        finally:
            tvdb.series_translation, tvdb.episode_translation = saved
        return items[0], asked

    def test_library_language_picks_the_translation(self):
        show, asked = self.translated_get(
            '/library/metadata/show-78874?X-Plex-Language=de-DE')
        self.assertEqual(show['summary'], 'Deutsch')
        # A full German translation needs no English call.
        self.assertEqual(asked, [('series', '78874', 'deu')])

    def test_header_language_on_a_match(self):
        # Plex sends the language as a header on a match POST.
        saved = tvdb.series_translation
        tvdb.series_translation = lambda sid, lang: \
            self.SERIES_TR.get((str(sid), lang))
        try:
            show = self.client.post(
                '/tvdb/library/metadata/matches',
                json={'type': 2, 'guid': 'tvdb://78874'},
                headers={'X-Plex-Language': 'de'}).get_json()
        finally:
            tvdb.series_translation = saved
        self.assertEqual(show['MediaContainer']['Metadata'][0]['summary'],
                         'Deutsch')

    def test_no_language_is_english(self):
        show, asked = self.translated_get('/library/metadata/show-78874')
        self.assertEqual(show['summary'], 'English')
        self.assertEqual(asked, [('series', '78874', 'eng')])

    def test_missing_translation_falls_back_to_english(self):
        show, asked = self.translated_get(
            '/library/metadata/show-354020?X-Plex-Language=de')
        self.assertEqual(show['summary'], 'Abby English')
        self.assertEqual(asked, [('series', '354020', 'deu'),
                                 ('series', '354020', 'eng')])

    def test_episode_falls_back_per_field(self):
        # German title, but the German overview is empty: English overview.
        ep, _ = self.translated_get(
            '/library/metadata/ep-10-official?X-Plex-Language=de')
        self.assertEqual((ep['title'], ep['summary']),
                         ('Der Zugraub', 'Eng ep'))

    def test_override_beats_library_language(self):
        from tvdb_provider import locale, series
        self.assertIs(locale.config, series.config)
        locale.config.language = 'eng'
        try:
            show, _ = self.translated_get(
                '/library/metadata/show-78874?X-Plex-Language=de-DE')
        finally:
            locale.config.language = ''
        self.assertEqual(show['summary'], 'English')

    GERMAN = {
        'official': [
            {'id': 10, 'seasonNumber': 1, 'number': 1,
             'name': 'Der Zugraub', 'overview': 'Ein Zug.'},
            # TheTVDB's shape for a missing translation.
            {'id': 20, 'seasonNumber': 1, 'number': 2,
             'name': None, 'overview': ''},
        ],
        'dvd': [
            {'id': 20, 'seasonNumber': 1, 'number': 1,
             'name': 'Serenity DE', 'overview': ''},
            {'id': 10, 'seasonNumber': 1, 'number': 2,
             'name': 'Der Zugraub', 'overview': ''},
        ],
    }

    def season_in(self, path, original=None, german=None, english=None):
        """GET a season's children with translated lists stubbed. Returns
        (episodes, languages fetched)."""
        fetched = []
        saved = tvdb.series_episodes, tvdb.series
        base_episodes, base_series = saved

        def episodes(sid, kind='default', lang=None, page=None):
            if lang is None:
                return base_episodes(sid, kind)
            fetched.append((kind, lang))
            source = {'deu': german or self.GERMAN, 'eng': english or {}}
            return [dict(r) for r in source.get(lang, {}).get(kind, [])]

        def series(sid):
            record = base_series(sid)
            return dict(record, originalLanguage=original) if record \
                else record
        tvdb.series_episodes, tvdb.series = episodes, series
        try:
            eps = self.get(path)
        finally:
            tvdb.series_episodes, tvdb.series = saved
        return eps, fetched

    def test_season_episode_titles_in_library_language(self):
        eps, fetched = self.season_in(
            '/library/metadata/season-78874-official-1/children'
            '?X-Plex-Language=de-DE', original='eng')
        # Untranslated episode 20 keeps its base title; numbers unchanged.
        self.assertEqual([(e['index'], e['title']) for e in eps],
                         [(1, 'Der Zugraub'), (2, 'Serenity')])
        self.assertEqual(eps[0]['summary'], 'Ein Zug.')
        # English is the original language, so no English pass.
        self.assertEqual(fetched, [('official', 'deu')])

    def test_dvd_order_reads_the_dvd_translation(self):
        eps, fetched = self.season_in(
            '/library/metadata/season-78874-dvd-1/children'
            '?X-Plex-Language=de', original='eng')
        self.assertEqual([e['title'] for e in eps],
                         ['Serenity DE', 'Der Zugraub'])
        self.assertEqual(fetched, [('dvd', 'deu')])

    def test_english_library_on_english_show_costs_nothing(self):
        eps, fetched = self.season_in(
            '/library/metadata/season-78874-official-1/children',
            original='eng')
        self.assertEqual(fetched, [])
        self.assertEqual(eps[0]['title'], 'The Train Job')

    def test_untranslated_field_falls_to_english_pass(self):
        # A Japanese show in a German library: German where TheTVDB has
        # it, then English, then the original.
        english = {'official': [
            {'id': 10, 'name': 'Train Job EN', 'overview': 'EN 10'},
            {'id': 20, 'name': 'Serenity EN', 'overview': 'EN 20'},
        ]}
        eps, fetched = self.season_in(
            '/library/metadata/season-78874-official-1/children'
            '?X-Plex-Language=de', original='jpn', english=english)
        self.assertEqual([(e['title'], e.get('summary')) for e in eps],
                         [('Der Zugraub', 'Ein Zug.'),
                          ('Serenity EN', 'EN 20')])
        self.assertEqual(fetched, [('official', 'deu'), ('official', 'eng')])

    def test_original_language_library_keeps_the_base_list(self):
        # A Japanese library on a Japanese show: the base list is already
        # Japanese, so the English fallback must not replace it.
        english = {'official': [
            {'id': 10, 'name': 'Train Job EN', 'overview': 'EN 10'},
            {'id': 20, 'name': 'Serenity EN', 'overview': 'EN 20'},
        ]}
        eps, fetched = self.season_in(
            '/library/metadata/season-78874-official-1/children'
            '?X-Plex-Language=ja', original='jpn', english=english)
        self.assertEqual(fetched, [])
        self.assertEqual([e['title'] for e in eps],
                         ['The Train Job', 'Serenity'])

    def test_translation_does_not_touch_the_cached_list(self):
        before = [dict(r) for r in self.EPISODES['official']]
        self.season_in('/library/metadata/season-78874-official-1/children'
                       '?X-Plex-Language=de', original='eng')
        self.assertEqual(self.EPISODES['official'], before)

    def search_match(self, rows, headers=None):
        saved = tvdb.search
        tvdb.search = lambda query, *a, **k: rows
        try:
            response = self.client.post(
                '/tvdb/library/metadata/matches', headers=headers or {},
                json={'type': 2, 'title': 'Something', 'manual': 1})
        finally:
            tvdb.search = saved
        return response.get_json()['MediaContainer']['Metadata']

    SEARCH_ROWS = [
        {'tvdb_id': '78874', 'name': 'Firefly', 'overview': 'English',
         'translations': {'deu': 'Firefly DE', 'eng': 'Firefly'},
         'overviews': {'deu': 'Deutsch', 'eng': 'English'}},
        # Only an English translation: German library gets English.
        {'tvdb_id': '354020', 'name': "Abby's", 'overview': 'Abby base',
         'translations': {'eng': "Abby's"}, 'overviews': {'eng': 'Abby EN'}},
        # No maps at all: the row's own fields.
        {'tvdb_id': '500', 'name': 'Bare', 'overview': 'Bare overview'},
    ]

    def show_scores(self, title, year, rows):
        saved = tvdb.search
        tvdb.search = lambda query, *a, **k: rows
        try:
            body = {'type': 2, 'title': title, 'manual': 1}
            if year:
                body['year'] = year
            response = self.client.post('/tvdb/library/metadata/matches',
                                        json=body)
        finally:
            tvdb.search = saved
        return [(m['ratingKey'], m['score']) for m in
                response.get_json()['MediaContainer']['Metadata']]

    def test_show_not_named_like_the_title_is_a_guess(self):
        # A show TheTVDB doesn't have mustn't come back at 100, or Plex
        # applies whatever the fuzzy search put first.
        rows = [{'tvdb_id': '1', 'name': 'Fireflies', 'year': '2010'},
                {'tvdb_id': '78874', 'name': 'Firefly', 'year': '2002'}]
        self.assertEqual(self.show_scores('Firefly', 2002, rows),
                         [('show-78874', 100), ('show-1', 50)])
        self.assertEqual(self.show_scores('Fireflyz', None, rows[:1]),
                         [('show-1', 50)])

    def test_show_automatic_match_gets_only_sure_results(self):
        rows = [{'tvdb_id': '1', 'name': 'Fireflies', 'year': '2010'},
                {'tvdb_id': '78874', 'name': 'Firefly', 'year': '2002'}]
        saved = tvdb.search
        tvdb.search = lambda query, *a, **k: rows
        try:
            def auto(title):
                r = self.client.post('/tvdb/library/metadata/matches',
                                     json={'type': 2, 'title': title,
                                           'year': 2002})
                return [m['ratingKey'] for m in
                        r.get_json()['MediaContainer']['Metadata']]
            self.assertEqual(auto('Firefly'), ['show-78874'])
            self.assertEqual(auto('Serenity'), [])
        finally:
            tvdb.search = saved

    def test_show_years_off_is_below_auto_match(self):
        rows = [{'tvdb_id': '9', 'name': 'Scrubs', 'year': '2001'}]
        self.assertEqual(self.show_scores('Scrubs', 2026, rows),
                         [('show-9', 60)])
        self.assertEqual(self.show_scores('Scrubs', 2002, rows),
                         [('show-9', 100)])

    def test_search_results_in_library_language(self):
        items = self.search_match(self.SEARCH_ROWS,
                                  {'X-Plex-Language': 'de-DE'})
        self.assertEqual([(i['title'], i.get('summary')) for i in items],
                         [('Firefly DE', 'Deutsch'), ("Abby's", 'Abby EN'),
                          ('Bare', 'Bare overview')])

    def test_search_results_english_by_default(self):
        items = self.search_match(self.SEARCH_ROWS)
        self.assertEqual([i['title'] for i in items],
                         ['Firefly', "Abby's", 'Bare'])
        self.assertEqual(items[1]['summary'], 'Abby EN')

    def rated(self, ratings, country=None, original=None):
        from flask import Flask
        from tvdb_provider import series
        record = {'contentRatings': ratings}
        if original:
            record['originalCountry'] = original
        path = '/?X-Plex-Country=%s' % country if country else '/'
        with Flask('rating-test').test_request_context(path):
            return series.content_rating(record)

    BREAKING_BAD = [{'name': '18', 'country': 'gbr'},
                    {'name': 'TV-MA', 'country': 'usa'}]

    def test_rating_for_library_country(self):
        self.assertEqual(self.rated(self.BREAKING_BAD, 'GB', 'usa'), 'gb/18')
        self.assertEqual(self.rated(self.BREAKING_BAD, 'US', 'usa'), 'TV-MA')

    def test_no_rating_when_the_library_country_has_none(self):
        # Before 1.4 the show's own country, then the US, then the first
        # listed were tried, and a US library could show a Brazilian br/12.
        self.assertEqual(self.rated(self.BREAKING_BAD), 'TV-MA')
        self.assertIsNone(self.rated(self.BREAKING_BAD, 'DE', 'usa'))
        self.assertIsNone(self.rated(self.BREAKING_BAD, 'DE', 'gbr'))
        self.assertIsNone(
            self.rated([{'name': '16', 'country': 'deu'}], 'FR'))
        self.assertEqual(
            self.rated([{'name': '16', 'country': 'deu'}], 'DE'), 'de/16')
        self.assertIsNone(self.rated([{'name': '12', 'country': 'bra'}]))
        self.assertIsNone(self.rated([{'name': 'X'}]))
        self.assertIsNone(self.rated([]))

    def test_per_order_providers_are_gone(self):
        # v1.0.0 registered /aired, /dvd, /absolute and /alternate. 1.0.1
        # is one provider at /tvdb, and the old paths must not answer.
        for path in ('/aired', '/dvd', '/absolute', '/alternate', '/test'):
            self.assertEqual(self.client.get(path).status_code, 404, path)

    def test_key_without_order_serves_aired(self):
        # v1.0.0's season key carried no order. It still parses, and gets
        # aired order rather than a 404.
        eps = self.get('/library/metadata/season-78874-1/children')
        self.assertEqual([e['title'] for e in eps],
                         ['The Train Job', 'Serenity'])

class LocaleTest(unittest.TestCase):
    def setUp(self):
        from flask import Flask
        from tvdb_provider import locale
        self.locale = locale
        self.app = Flask('locale-test')
        self.saved = locale.config.language
        locale.config.language = ''

    def tearDown(self):
        self.locale.config.language = self.saved

    def lang(self, path='/', headers=None):
        with self.app.test_request_context(path, headers=headers or {}):
            return self.locale.request_language()

    def country(self, path='/', headers=None):
        with self.app.test_request_context(path, headers=headers or {}):
            return self.locale.request_country()

    def test_tables_only_point_at_thetvdb_ids(self):
        loc = self.locale
        for tag, code in list(loc.LANGUAGES.items()) + \
                list(loc.LANGUAGE_REGIONS.items()):
            self.assertIn(code, loc.THETVDB_LANGUAGES, tag)
        for tag, code in loc.COUNTRIES.items():
            self.assertIn(code, loc.THETVDB_COUNTRIES, tag)

    def test_every_thetvdb_id_is_reachable(self):
        loc = self.locale
        reached = set(loc.LANGUAGES.values()) | \
            set(loc.LANGUAGE_REGIONS.values())
        self.assertEqual(loc.THETVDB_LANGUAGES - reached, set())
        self.assertEqual(loc.THETVDB_COUNTRIES - set(loc.COUNTRIES.values()),
                         set())

    def test_known_mappings(self):
        # deu, not the bibliographic ger; nld, not dut.
        cases = {'de': 'deu', 'de-DE': 'deu', 'DE_at': 'deu', 'en': 'eng',
                 'nl': 'nld', 'fr-CA': 'fra', 'ja': 'jpn', 'nb': 'nor',
                 'pt': 'por', 'pt-PT': 'por', 'pt-BR': 'pt',
                 'zh': 'zho', 'zh-CN': 'zho', 'zh-TW': 'zhtw',
                 'zh-Hant-HK': 'zhtw', 'zh-HK': 'yue', 'eng': 'eng',
                 'xx': None, '': None, None: None}
        for raw, code in cases.items():
            self.assertEqual(self.locale.tvdb_language(raw), code, raw)
        for raw, code in {'DE': 'deu', 'gb': 'gbr', 'US': 'usa',
                          'XK': 'unk', 'usa': 'usa', 'ZZ': None}.items():
            self.assertEqual(self.locale.tvdb_country(raw), code, raw)

    def test_query_then_header_then_default(self):
        self.assertEqual(self.lang('/?X-Plex-Language=de-DE'), 'deu')
        self.assertEqual(self.lang(headers={'X-Plex-Language': 'fr'}), 'fra')
        self.assertEqual(self.lang('/?X-Plex-Language=de',
                                   {'X-Plex-Language': 'fr'}), 'deu')
        self.assertEqual(self.lang(), 'eng')
        self.assertEqual(self.lang('/?X-Plex-Language=xx'), 'eng')
        self.assertEqual(self.country('/?X-Plex-Country=GB'), 'gbr')
        self.assertEqual(self.country(headers={'X-Plex-Country': 'DE'}),
                         'deu')
        self.assertEqual(self.country(), 'usa')

    def test_override_wins_over_plex(self):
        self.locale.config.language = 'jpn'
        self.assertEqual(self.lang('/?X-Plex-Language=de-DE'), 'jpn')
        # Country is never overridden.
        self.assertEqual(self.country('/?X-Plex-Country=DE'), 'deu')
        # 1.0's TheTVDB codes keep their meaning: pt is Brazilian.
        self.locale.config.language = 'pt'
        self.assertEqual(self.lang(), 'pt')
        self.locale.config.language = 'de'
        self.assertEqual(self.lang(), 'deu')

    def test_outside_a_request(self):
        self.assertEqual(self.locale.request_language(), 'eng')
        self.assertEqual(self.locale.request_country(), 'usa')

    def test_requests_do_not_leak(self):
        self.assertEqual(self.lang('/?X-Plex-Language=de'), 'deu')
        self.assertEqual(self.lang('/?X-Plex-Language=fr'), 'fra')
        self.assertEqual(self.lang(), 'eng')


# ------------------------------------------------------------------ fanart.tv

# fanart.tv's record for Firefly, trimmed.
FANART = {
    'tvposter': [{'url': 'fa-poster-de', 'lang': 'de', 'likes': '9'},
                 {'url': 'fa-poster-en', 'lang': 'en', 'likes': '1'}],
    'showbackground': [{'url': 'fa-bg-en', 'lang': 'en', 'likes': '5'},
                       {'url': 'fa-bg-00', 'lang': '', 'likes': '0'}],
    'hdtvlogo': [{'url': 'fa-logo', 'lang': 'en', 'likes': '3'}],
    'clearlogo': [{'url': 'fa-logo-old', 'lang': 'en', 'likes': '1'}],
    'tvsquare': [{'url': 'fa-square', 'lang': '00', 'likes': '0'}],
    'seasonposter': [{'url': 'fa-s1', 'lang': 'en', 'season': '1'},
                     {'url': 'fa-s2', 'lang': 'en', 'season': '2'}],
    'tvbanner': [{'url': 'fa-banner', 'lang': 'en'}],
}


class FanartTest(unittest.TestCase):
    """fanart.tv art added after TheTVDB's, with FANART_API_KEY set."""

    SERIES = {
        'id': 78874, 'name': 'Firefly', 'firstAired': '2002-09-20',
        'image': 'tvdb-poster',
        'artworks': [
            {'type': 2, 'image': 'tvdb-poster-en', 'language': 'eng',
             'score': 10},
            {'type': 7, 'image': 'tvdb-s1-aired', 'language': 'eng',
             'seasonId': 1, 'score': 5},
            {'type': 7, 'image': 'tvdb-s1-aired-de', 'language': 'deu',
             'seasonId': 1, 'score': 9},
            {'type': 7, 'image': 'tvdb-s1-dvd', 'language': 'eng',
             'seasonId': 2, 'score': 5},
        ],
        'seasons': [
            {'id': 1, 'number': 1,
             'type': {'id': 1, 'type': 'official', 'name': 'Aired Order'}},
            {'id': 2, 'number': 1,
             'type': {'id': 2, 'type': 'dvd', 'name': 'DVD Order'}},
        ],
    }
    EPISODES = {
        'official': [{'id': 10, 'seriesId': 78874, 'seasonNumber': 1,
                      'number': 1, 'name': 'The Train Job'}],
        'dvd': [{'id': 10, 'seriesId': 78874, 'seasonNumber': 1,
                 'number': 2, 'name': 'The Train Job'}],
    }

    @classmethod
    def setUpClass(cls):
        cls.saved = {}
        record = lambda sid: cls.SERIES if str(sid) == '78874' else None
        stubs = {
            'login': lambda: True,
            'series': record,
            'series_extended': lambda sid, short=False: record(sid),
            'season_extended': lambda sid: None,
            'season_translation': lambda sid, lang: None,
            'series_translation': lambda sid, lang: None,
            'series_episodes': lambda sid, kind='default', lang=None,
                page=None: list(cls.EPISODES.get(kind, [])),
            'episode': lambda eid: None,
            'episode_extended': lambda eid: None,
            'episode_translation': lambda eid, lang: None,
            'theme_url': lambda sid: None,
        }
        for fn, stub in stubs.items():
            cls.saved[fn] = getattr(tvdb, fn)
            setattr(tvdb, fn, stub)
        from tvdb_provider import app as app_mod, fanart
        cls.fanart = fanart
        cls.client = app_mod.create_app().test_client()

    @classmethod
    def tearDownClass(cls):
        for fn, original in cls.saved.items():
            setattr(tvdb, fn, original)

    def setUp(self):
        self.fanart._cache.clear()
        self.fanart._down_until[0] = 0.0
        patcher = mock.patch.object(self.fanart, '_fetch',
                                    return_value=FANART)
        self.fetch = patcher.start()
        self.addCleanup(patcher.stop)
        self.key('k')

    def key(self, value, client=''):
        cfg = self.fanart.config
        old = (cfg.fanart_api_key, cfg.fanart_client_key)
        cfg.fanart_api_key, cfg.fanart_client_key = value, client
        self.addCleanup(setattr, cfg, 'fanart_api_key', old[0])
        self.addCleanup(setattr, cfg, 'fanart_client_key', old[1])

    def art(self, key):
        resp = self.client.get('/tvdb/library/metadata/%s/images' % key)
        self.assertEqual(resp.status_code, 200)
        return [(i['type'], i['url'])
                for i in resp.get_json()['MediaContainer']['Image']]

    def test_no_key_adds_nothing_and_asks_nothing(self):
        self.key('')
        self.assertNotIn('fa-poster-en',
                         [url for _, url in self.art('show-78874')])
        self.fetch.assert_not_called()

    def test_show_art_after_tvdb_with_logo_and_square(self):
        got = self.art('show-78874')
        fan = [pair for pair in got if pair[1].startswith('fa-')]
        # English before German, textless backgrounds first, both logo
        # kinds, the square art, and no banner.
        self.assertEqual(fan, [
            ('coverPoster', 'fa-poster-en'),
            ('background', 'fa-bg-00'), ('background', 'fa-bg-en'),
            ('clearLogo', 'fa-logo'), ('clearLogo', 'fa-logo-old'),
            ('backgroundSquare', 'fa-square')])
        # TheTVDB's poster stays first, so it stays the default.
        self.assertEqual(got[0], ('coverPoster', 'tvdb-poster-en'))
        self.fetch.assert_called_once_with('tv/78874')

    def test_library_language_comes_first(self):
        resp = self.client.get('/tvdb/library/metadata/show-78874/images'
                               '?X-Plex-Language=de-DE')
        urls = [i['url'] for i in resp.get_json()['MediaContainer']['Image']
                if i['type'] == 'coverPoster' and i['url'].startswith('fa-')]
        self.assertEqual(urls, ['fa-poster-de', 'fa-poster-en'])

    def test_show_metadata_carries_the_art_too(self):
        resp = self.client.get('/tvdb/library/metadata/show-78874')
        show = resp.get_json()['MediaContainer']['Metadata'][0]
        types = [i['type'] for i in show['Image']]
        self.assertIn('clearLogo', types)
        self.assertIn('backgroundSquare', types)
        self.assertEqual(show['thumb'], 'tvdb-poster-en')

    def test_season_art_is_that_seasons_own(self):
        # The season's posters for the order in its key, best language
        # first, then fanart.tv's for the same season - not the show's.
        self.assertEqual(self.art('season-78874-official-1'), [
            ('coverPoster', 'tvdb-s1-aired'),
            ('coverPoster', 'tvdb-s1-aired-de'),
            ('coverPoster', 'fa-s1')])
        self.assertEqual(self.art('season-78874-1'),
                         self.art('season-78874-official-1'))

    def test_season_fanart_in_aired_order_only(self):
        # fanart.tv numbers seasons by aired order; in DVD order its
        # season 1 art could belong to a different season.
        self.assertEqual(self.art('season-78874-dvd-1'),
                         [('coverPoster', 'tvdb-s1-dvd')])

    def season_meta(self, path):
        resp = self.client.get('/tvdb/library/metadata/%s' % path)
        self.assertEqual(resp.status_code, 200)
        return resp.get_json()['MediaContainer']['Metadata']

    def test_season_metadata_carries_its_posters(self):
        # A season with only a bare thumb showed its show's poster in
        # Plex; the Image array is what Plex applies. Same posters as
        # /images, in the same order.
        for key in ('season-78874-official-1', 'season-78874-dvd-1',
                    'season-78874-1'):
            season = self.season_meta(key)[0]
            got = [(i['type'], i['url']) for i in season['Image']]
            self.assertEqual(got, [p for p in self.art(key)
                                   if p[0] == 'coverPoster'], key)
            self.assertEqual(season['thumb'], got[0][1], key)

    def test_season_background_is_offered_not_applied(self):
        # fanart.tv's seasonthumb (a 500x281 thumbnail) is a background.
        # Sent with the season, Plex made it the season's backdrop; it's
        # only listed under Edit, and never taken as the poster.
        from tvdb_provider import series
        bg = {'type': 'background', 'url': 'fa-bg', 'alt': ''}
        with mock.patch.object(series.fanart, 'season_images',
                               return_value=[bg]):
            item = series.make_season(self.SERIES, 1, 'x', 1, '78874', [],
                                      'official')
            self.assertNotIn('Image', item)
            self.assertNotIn('thumb', item)
            item = series.make_season(self.SERIES, 1, 'x', 1, '78874',
                                      ['tvdb-s1'], 'official')
            self.assertEqual([i['type'] for i in item['Image']],
                             ['coverPoster'])
            self.assertIn(('background', 'fa-bg'),
                          self.art('season-78874-official-1'))

    def test_season_match_carries_its_posters(self):
        # Plex binds a season from the match response; it needs the posters
        # there as much as in the season's own details.
        resp = self.client.post('/tvdb/library/metadata/matches', json={
            'type': 3, 'index': 1, 'includeChildren': 1,
            'parentGuid': 'tv.plex.agents.custom.tvdb://show/show-78874'})
        season = resp.get_json()['MediaContainer']['Metadata'][0]
        self.assertEqual([(i['type'], i['url']) for i in season['Image']],
                         [('coverPoster', 'tvdb-s1-aired'),
                          ('coverPoster', 'tvdb-s1-aired-de'),
                          ('coverPoster', 'fa-s1')])
        self.assertEqual(season['thumb'], 'tvdb-s1-aired')

    def test_season_children_and_inline_seasons_carry_art(self):
        want = [('coverPoster', 'tvdb-s1-aired'),
                ('coverPoster', 'tvdb-s1-aired-de'),
                ('coverPoster', 'fa-s1')]
        listed = self.season_meta('show-78874/children')
        self.assertEqual([(i['type'], i['url']) for i in listed[0]['Image']],
                         want)
        show = self.season_meta('show-78874?includeChildren=1')[0]
        inline = show['Children']['Metadata'][0]
        self.assertEqual([(i['type'], i['url']) for i in inline['Image']],
                         want)

    def test_fanart_down_is_fast_and_remembered(self):
        self.fetch.return_value = None
        first = self.art('show-78874')
        self.assertEqual(self.art('show-78874'), first)
        self.assertFalse([u for _, u in first if u.startswith('fa-')])
        self.assertEqual(self.fetch.call_count, 1)

    def test_fanart_miss_is_cached(self):
        self.fetch.return_value = {}
        self.art('show-78874')
        self.art('show-78874')
        self.assertEqual(self.fetch.call_count, 1)

    def test_health_never_shows_the_fanart_key(self):
        self.key('fanart-secret', 'client-secret')
        body = self.client.get('/health').get_data(as_text=True)
        self.assertNotIn('fanart-secret', body)
        self.assertNotIn('client-secret', body)
        self.assertIn('"enabled":true', body.replace(' ', ''))


class FanartClientTest(unittest.TestCase):
    class Resp(object):
        def __init__(self, status, body=None):
            self.status_code, self.body = status, body

        def json(self):
            if self.body is None:
                raise ValueError('no json')
            return self.body

    def setUp(self):
        from tvdb_provider import fanart
        self.fanart = fanart
        mock.patch('time.sleep').start()
        self.addCleanup(mock.patch.stopall)
        cfg = fanart.config
        old = (cfg.fanart_api_key, cfg.fanart_client_key)
        self.addCleanup(setattr, cfg, 'fanart_api_key', old[0])
        self.addCleanup(setattr, cfg, 'fanart_client_key', old[1])
        cfg.fanart_api_key, cfg.fanart_client_key = 'k', ''

    def session(self, *responses):
        sess = mock.Mock()
        sess.get.side_effect = list(responses)
        mock.patch.object(self.fanart, '_session', sess).start()
        return sess

    def test_one_retry_at_most(self):
        sess = self.session(*[self.Resp(503)] * 5)
        self.assertIsNone(self.fanart._fetch('tv/1'))
        self.assertEqual(sess.get.call_count, 2)

    def test_404_is_nothing_not_an_error(self):
        self.session(self.Resp(404))
        self.assertEqual(self.fanart._fetch('tv/1'), {})

    def test_no_artwork_is_an_empty_object_and_only_that(self):
        # fanart.tv answers a show or movie it has nothing for with a 200
        # and {} (checked 2026-12-30). A 200 that isn't its JSON, or that
        # carries an error of its own, used to count as that too, and was
        # remembered for a day as "no artwork".
        self.session(self.Resp(200, {}))
        self.assertEqual(self.fanart._fetch('tv/1'), {})
        for body in (None, ['a list'], {'status': 'error',
                                        'error message': 'Not found'}):
            self.session(self.Resp(200, body))
            self.assertIsNone(self.fanart._fetch('tv/1'), body)

    def test_a_failure_is_not_remembered_as_no_artwork(self):
        self.fanart._cache.clear()
        self.addCleanup(self.fanart._cache.clear)
        mock.patch.object(self.fanart, '_down_until', [0.0]).start()
        self.session(self.Resp(200, None))
        self.assertEqual(self.fanart._get('tv/7'), {})
        self.fanart._down_until[0] = 0.0
        self.session(self.Resp(200, {'tvposter': [{'url': 'u'}]}))
        self.assertEqual(self.fanart._get('tv/7'), {'tvposter': [{'url': 'u'}]})

    def test_key_sent_as_header_never_in_the_url(self):
        self.fanart.config.fanart_client_key = 'c'
        sess = self.session(self.Resp(200, {'name': 'x'}))
        self.assertEqual(self.fanart._fetch('tv/1'), {'name': 'x'})
        args, kwargs = sess.get.call_args
        self.assertEqual((kwargs['headers']['api-key'],
                          kwargs['headers']['client-key']), ('k', 'c'))
        self.assertNotIn('k', args[0].rsplit('/', 2)[-2:])


class GuidTest(unittest.TestCase):
    """series_to_show() never set Guid, only the combined guid string.

    Seerr's Plex scanner reads external ids from the Guid array, not from
    guid, so a show from this provider reported "No Guid metadata for this
    title" and stayed unavailable there forever, even though it played fine
    in Plex. #21
    """

    # Firefly's remoteIds as TheTVDB returned them on 2026-12-15.
    FIREFLY = {'remoteIds': [
        {'id': '10.5240/156F-4BD8-212D-892F-3F5B-4', 'type': 13,
         'sourceName': 'EIDR'},
        {'id': 'tt0303461', 'type': 2, 'sourceName': 'IMDB'},
        {'id': 'firefly/', 'type': 7, 'sourceName': 'Reddit'},
        {'id': '1437', 'type': 12, 'sourceName': 'TheMovieDB.com'},
        {'id': '180', 'type': 19, 'sourceName': 'TV Maze'},
    ]}

    def guids(self, series_id, record=None, **settings):
        from tvdb_provider import series
        settings = dict({'guid_imdb': True, 'guid_tmdb': True,
                         'guid_tvdb': True}, **settings)
        with mock.patch.multiple(series.config, **settings):
            return [g['id'] for g in series.remote_guids(series_id, record)]

    def test_tvdb_guid_present(self):
        self.assertEqual(self.guids(76132), ['tvdb://76132'])

    def test_guid_is_a_string_not_the_raw_id(self):
        # 76132 (int) in, a "scheme://value" string out.
        guid = self.guids(76132)[0]
        self.assertIsInstance(guid, str)
        self.assertEqual(guid, 'tvdb://76132')

    def test_imdb_and_tmdb_from_the_extended_record(self):
        self.assertEqual(self.guids(78874, self.FIREFLY),
                         ['imdb://tt0303461', 'tmdb://1437', 'tvdb://78874'])

    def test_search_row_spelling_works_too(self):
        row = {'remote_ids': self.FIREFLY['remoteIds']}
        self.assertEqual(self.guids(78874, row),
                         ['imdb://tt0303461', 'tmdb://1437', 'tvdb://78874'])

    def test_tmdb_movie_id_is_never_used(self):
        # Type 10 is also named "TheMovieDB.com", but it is a movie id.
        record = {'remoteIds': [
            {'id': '61037', 'type': 10, 'sourceName': 'TheMovieDB.com'}]}
        self.assertEqual(self.guids(78874, record), ['tvdb://78874'])

    def test_imdb_person_and_company_ids_are_never_used(self):
        record = {'remoteIds': [
            {'id': 'nm0000123', 'type': 16, 'sourceName': 'IMDB'},
            {'id': 'co0012345', 'type': 17, 'sourceName': 'IMDB'}]}
        self.assertEqual(self.guids(78874, record), ['tvdb://78874'])

    def test_malformed_ids_are_dropped(self):
        record = {'remoteIds': [
            {'id': 'https://www.imdb.com/title/tt0303461/', 'type': 2},
            {'id': '1437a', 'type': 12}]}
        self.assertEqual(self.guids(78874, record), ['tvdb://78874'])

    def test_two_different_ids_for_one_source_are_left_out(self):
        record = {'remoteIds': [
            {'id': 'tt0303461', 'type': 2}, {'id': 'tt9999999', 'type': 2},
            {'id': '1437', 'type': 12}, {'id': ' 1437 ', 'type': 12}]}
        # IMDb disagrees with itself, so it goes; TMDB repeats one id.
        self.assertEqual(self.guids(78874, record),
                         ['tmdb://1437', 'tvdb://78874'])

    def test_base_record_without_remote_ids_gives_tvdb_only(self):
        self.assertEqual(self.guids(78874, {'id': 78874, 'name': 'Firefly'}),
                         ['tvdb://78874'])

    def test_each_source_can_be_turned_off(self):
        self.assertEqual(self.guids(78874, self.FIREFLY, guid_imdb=False),
                         ['tmdb://1437', 'tvdb://78874'])
        self.assertEqual(self.guids(78874, self.FIREFLY, guid_tmdb=False),
                         ['imdb://tt0303461', 'tvdb://78874'])
        self.assertEqual(self.guids(78874, self.FIREFLY, guid_tvdb=False),
                         ['imdb://tt0303461', 'tmdb://1437'])
        self.assertEqual(self.guids(78874, self.FIREFLY, guid_imdb=False,
                                    guid_tmdb=False, guid_tvdb=False), [])

    def test_settings_default_on(self):
        config = reload_config(TVDB_GUID_IMDB=None, TVDB_GUID_TMDB=None,
                               TVDB_GUID_TVDB=None).config
        self.assertTrue(config.guid_imdb and config.guid_tmdb
                        and config.guid_tvdb)
        config = reload_config(TVDB_GUID_TMDB='false').config
        self.assertFalse(config.guid_tmdb)
        self.assertTrue(config.guid_imdb and config.guid_tvdb)


class StoreTest(unittest.TestCase):
    """The optional SQLite file (TVDB_CACHE_FILE) on its own."""

    def setUp(self):
        import shutil
        import tempfile
        from tvdb_provider import cache_store
        self.mod = cache_store
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, 'cache.db')
        self.stores = []
        self.addCleanup(shutil.rmtree, self.dir, True)

    def tearDown(self):
        for store in self.stores:
            store.close()

    def store(self, path=None, **kwargs):
        store = self.mod.Store(path or self.path, **kwargs)
        self.stores.append(store)
        return store

    KEY = ('series/78874/episodes/default', (('page', 0),))

    def test_put_then_get(self):
        s = self.store()
        self.assertTrue(s.enabled)
        s.put('tvdb', self.KEY, {'episodes': [{'id': 1}]})
        s.put('tvdb', ('theme', 'u'), 'https://x/1.mp3')
        self.assertEqual(s.get('tvdb', self.KEY, 60)[1],
                         {'episodes': [{'id': 1}]})
        self.assertEqual(s.get('tvdb', ('theme', 'u'), 60)[1],
                         'https://x/1.mp3')
        self.assertIsNone(s.get('tvdb', ('nothing',), 60))

    def test_survives_a_restart_with_its_age(self):
        s = self.store()
        s.put('tvdb', self.KEY, [1, 2], stored_at=time.time() - 100)
        s.close()
        again = self.store()
        self.assertIsNone(again.get('tvdb', self.KEY, 50))   # too old
        stored_at, value = again.get('tvdb', self.KEY, 200)
        self.assertEqual(value, [1, 2])
        self.assertLess(stored_at, time.time() - 99)

    def test_negative_entries_kept(self):
        s = self.store()
        s.put('tvdb', self.KEY, cache_core.NEGATIVE)
        self.assertIs(s.get('tvdb', self.KEY, 60)[1], cache_core.NEGATIVE)

    def test_namespaces_kept_apart(self):
        s = self.store()
        s.put('tvdb', ('k',), 'tvdb value')
        s.put('fanart', ('k',), 'fanart value')
        self.assertEqual(s.get('tvdb', ('k',), 60)[1], 'tvdb value')
        self.assertEqual(s.get('fanart', ('k',), 60)[1], 'fanart value')
        s.clear('fanart')
        self.assertIsNone(s.get('fanart', ('k',), 60))
        self.assertEqual(s.get('tvdb', ('k',), 60)[1], 'tvdb value')

    def test_value_that_will_not_serialise_is_skipped(self):
        s = self.store()
        s.put('tvdb', ('k',), object())
        self.assertIsNone(s.get('tvdb', ('k',), 60))
        self.assertEqual(s.skipped, 1)
        self.assertTrue(s.enabled)

    @staticmethod
    def noise(n, size=20000):
        """Values that don't compress away, so sizes mean something."""
        import random
        rnd = random.Random(n)
        return ''.join(rnd.choice('abcdefghijklmnop') for _ in range(size))

    def test_size_cap_drops_oldest_and_gives_space_back(self):
        s = self.store(max_bytes=200000)
        for n in range(40):                 # ~12 KB each compressed
            s.put('tvdb', ('k', n), self.noise(n),
                  stored_at=1000000000 + n)
        s.settle()      # the cutting down is on a thread of its own
        stored = s._stored_bytes()
        self.assertLessEqual(stored, 200000)
        self.assertIsNotNone(s.get('tvdb', ('k', 39), 10 ** 10))
        self.assertIsNone(s.get('tvdb', ('k', 0), 10 ** 10))
        s._conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        # The file itself stays near the cap, not at its peak (~480 KB).
        self.assertLess(os.path.getsize(self.path), 330000)

    def test_the_cap_is_on_the_file(self):
        # The cap used to be on the sum of the entries, which a file
        # needs about a fifth more than: 500 MB allowed, 685 MB on disk
        # (the Optiplex's test container, 2026-12-30).
        cap = 400000
        s = self.store(max_bytes=cap)
        for n in range(80):                 # ~12 KB each compressed
            s.put('tvdb', ('k', n), self.noise(n),
                  stored_at=1000000000 + n)
        s.settle()
        with s._lock:
            s._trim()
        self.assertLessEqual(os.path.getsize(self.path), cap)
        self.assertLess(os.path.getsize(self.path + '-wal'), 50000)
        self.assertEqual(
            s._conn.execute('PRAGMA freelist_count').fetchone()[0], 0)
        self.assertIsNotNone(s.get('tvdb', ('k', 79), 10 ** 10))
        self.assertIsNone(s.get('tvdb', ('k', 0), 10 ** 10))
        # Not cut to nothing either: most of what fits is still there.
        self.assertGreater(s.rows(), 15)

    def test_free_pages_go_back_to_the_disk(self):
        # "PRAGMA incremental_vacuum" frees one page per step. It was
        # executed and never read on, so one page went back and the rest
        # stayed in the file for good.
        s = self.store()
        for n in range(40):
            s.put('tvdb', ('k', n), self.noise(n))
        s.clear('tvdb')
        self.assertEqual(
            s._conn.execute('PRAGMA freelist_count').fetchone()[0], 0)
        s._conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        self.assertLess(os.path.getsize(self.path), 60000)

    def test_a_file_already_over_its_cap_is_cut_down_at_startup(self):
        s = self.store(max_bytes=10 * 1024 * 1024)
        for n in range(60):
            s.put('tvdb', ('k', n), self.noise(n),
                  stored_at=time.time() - 60 + n)
        s.close()
        self.assertGreater(os.path.getsize(self.path), 600000)
        again = self.store(max_bytes=300000)
        self.assertTrue(again.enabled)
        again.settle()
        self.assertLessEqual(os.path.getsize(self.path), 300000)
        self.assertIsNotNone(again.get('tvdb', ('k', 59), 10 ** 10))

    def test_nothing_waits_for_the_file_to_be_cut_down(self):
        # Cutting a 650 MB file down took 9 to 23 seconds on an SSD.
        # Startup used to wait for that (gunicorn restarts a worker that
        # takes over 30 to come up), and so did the request whose write
        # set it off. It is on a thread of its own now, a few entries at
        # a time, with reads and writes answered in between.
        s = self.store(max_bytes=10 * 1024 * 1024)
        for n in range(60):
            s.put('tvdb', ('k', n), self.noise(n),
                  stored_at=time.time() - 60 + n)
        s.close()
        with mock.patch.object(self.mod, 'TRIM_BATCH', 1), \
                mock.patch.object(self.mod, 'TRIM_PAUSE', 0.05):
            began = time.time()
            again = self.store(max_bytes=300000)    # 40 rounds: 2 seconds
            self.assertLess(time.time() - began, 1)
            self.assertTrue(again._trimmer.is_alive())
            self.assertEqual(again.get('tvdb', ('k', 59), 10 ** 10)[1],
                             self.noise(59))
            again.put('tvdb', ('new',), 'written meanwhile')
            self.assertLess(time.time() - began, 1.5)
            again.settle()
        self.assertFalse(again._trimmer.is_alive())
        self.assertLessEqual(os.path.getsize(self.path), 300000)
        self.assertEqual(again.get('tvdb', ('new',), 60)[1],
                         'written meanwhile')

    def test_closing_while_it_is_being_cut_down_is_safe(self):
        s = self.store(max_bytes=10 * 1024 * 1024)
        for n in range(60):
            s.put('tvdb', ('k', n), self.noise(n),
                  stored_at=time.time() - 60 + n)
        s.close()
        with mock.patch.object(self.mod, 'TRIM_BATCH', 1), \
                mock.patch.object(self.mod, 'TRIM_PAUSE', 0.05):
            again = self.store(max_bytes=300000)
            again.close()
            again.settle()
        self.assertFalse(again._trimmer.is_alive())
        self.assertIsNone(again.error)
        # What was done stayed done, and the file is still a good one.
        third = self.store(max_bytes=10 * 1024 * 1024)
        self.assertTrue(third.enabled)
        self.assertEqual(third.get('tvdb', ('k', 59), 10 ** 10)[1],
                         self.noise(59))

    def test_entries_are_compressed(self):
        s = self.store()
        value = {'episodes': [{'id': n, 'name': 'Episode %d' % n,
                               'overview': 'Same words again. ' * 10}
                              for n in range(500)]}
        s.put('tvdb', ('k',), value)
        plain = len(json.dumps(value))
        packed = s._stored_bytes()
        self.assertLess(packed * 10, plain)
        self.assertEqual(s.get('tvdb', ('k',), 60)[1], value)

    def test_plain_text_entries_from_format_1_are_not_misread(self):
        s = self.store()
        s.put('tvdb', ('k',), 1)
        s._conn.execute("UPDATE entries SET value=?", ('{"plain": 1}',))
        self.assertIsNone(s.get('tvdb', ('k',), 60))

    def test_startup_drops_what_no_ttl_could_use(self):
        s = self.store()
        s.put('tvdb', ('old',), 1, stored_at=time.time() - 1000)
        s.put('tvdb', ('new',), 2)
        s.close()
        again = self.store(max_age=500)
        self.assertEqual(again.rows(), 1)

    def test_other_format_version_starts_over(self):
        s = self.store()
        s.put('tvdb', ('k',), 1)
        s._conn.execute("UPDATE meta SET value='1' WHERE name='format'")
        s.close()
        again = self.store()
        self.assertTrue(again.enabled)
        self.assertEqual(again.rows(), 0)
        again.put('tvdb', ('k',), 2)
        self.assertEqual(again.get('tvdb', ('k',), 60)[1], 2)
        self.assertEqual(again._conn.execute('PRAGMA auto_vacuum')
                         .fetchone()[0], 2)          # incremental

    def test_damaged_file_is_set_aside(self):
        with open(self.path, 'wb') as fh:
            fh.write(b'this is not a database' * 100)
        with self.assertLogs('tvdb_provider.cache_store', 'WARNING'):
            s = self.store()
        self.assertTrue(s.enabled)
        self.assertTrue(os.path.exists(self.path + '.bad'))
        s.put('tvdb', ('k',), 1)
        self.assertEqual(s.get('tvdb', ('k',), 60)[1], 1)

    def test_unusable_path_means_memory_only(self):
        blocker = os.path.join(self.dir, 'afile')
        with open(blocker, 'w') as fh:
            fh.write('x')
        with self.assertLogs('tvdb_provider.cache_store', 'WARNING'):
            s = self.store(os.path.join(blocker, 'cache.db'))
        self.assertFalse(s.enabled)
        self.assertIn('cannot use', s.error)
        s.put('tvdb', ('k',), 1)            # no exception
        self.assertIsNone(s.get('tvdb', ('k',), 60))
        self.assertFalse(s.stats()['enabled'])

    @unittest.skipIf(os.name == 'nt' or os.geteuid() == 0,
                     'folder permissions mean something only for non-root '
                     'on Linux')
    def test_read_only_folder_says_what_to_fix(self):
        folder = os.path.join(self.dir, 'ro')
        os.mkdir(folder)
        os.chmod(folder, 0o555)
        self.addCleanup(os.chmod, folder, 0o755)
        with self.assertLogs('tvdb_provider.cache_store', 'WARNING'):
            s = self.store(os.path.join(folder, 'cache.db'))
        self.assertFalse(s.enabled)
        self.assertIn('is not writable by uid', s.error)

    def test_failure_while_running_turns_it_off(self):
        s = self.store()
        s._conn.close()                     # anything SQLite might throw
        with self.assertLogs('tvdb_provider.cache_store', 'WARNING'):
            s.put('tvdb', ('k',), 1)
        self.assertFalse(s.enabled)
        self.assertIn('write failed', s.error)
        self.assertIsNone(s.get('tvdb', ('k',), 60))

    def test_threads(self):
        import threading
        s = self.store()
        errors = []

        def work(t):
            try:
                for n in range(200):
                    s.put('tvdb', ('k', t, n), {'n': n})
                    got = s.get('tvdb', ('k', t, n), 60)
                    if got is None or got[1] != {'n': n}:
                        errors.append((t, n, got))
            except Exception as exc:        # pragma: no cover
                errors.append(exc)
        threads = [threading.Thread(target=work, args=(t,))
                   for t in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertTrue(s.enabled)
        self.assertEqual(s.rows(), 1600)

    def test_stats(self):
        s = self.store()
        s.put('tvdb', ('k',), 1)
        s.get('tvdb', ('k',), 60)
        stats = s.stats()
        self.assertEqual((stats['enabled'], stats['entries'],
                          stats['writes'], stats['diskHits']),
                         (True, 1, 1, 1))
        self.assertGreater(stats['bytes'], 0)
        self.assertNotIn('error', stats)


class CacheFileTest(StoreTest.__base__):
    """The memory cache with the file behind it (TVDB_CACHE_FILE)."""

    setUp = StoreTest.setUp
    tearDown = StoreTest.tearDown
    store = StoreTest.store

    def cache(self, store):
        return cache_core.Cache(max_entries=50, store=store)

    def restart(self):
        """What a container restart leaves: the file, nothing in memory."""
        for s in self.stores:
            s.close()
        return self.cache(self.store())

    def test_off_by_default(self):
        from tvdb_provider import cache_store, fanart
        self.assertEqual(tvdb.config.cache_file, '')
        self.assertIsNone(tvdb._cache.store)
        self.assertIsNone(fanart._cache.store)
        self.assertIsNone(cache_store.shared(tvdb.config))

    def test_one_shared_file_two_namespaces(self):
        from tvdb_provider import cache_store, fanart
        self.assertEqual((tvdb._cache.namespace, fanart._cache.namespace),
                         ('tvdb', 'fanart'))
        cfg = mock.Mock(cache_file=self.path, cache_file_max_mb=3,
                        cache_ttl=1, static_cache_ttl=2, episode_cache_ttl=3,
                        negative_cache_ttl=4, fanart_cache_ttl=5)
        with mock.patch.dict(cache_store._shared, clear=True):
            first = cache_store.shared(cfg)
            self.stores.append(first)
            self.assertIs(cache_store.shared(cfg), first)
            self.assertEqual(first.max_age, 5)
            self.assertEqual(first.max_bytes, 3 * 1024 * 1024)

    def test_entry_survives_a_restart(self):
        c = self.cache(self.store())
        c.put(('series/78874', ()), {'name': 'Firefly'})
        c = self.restart()
        self.assertEqual(c.get(('series/78874', ()), 60), {'name': 'Firefly'})
        self.assertEqual((c.hits, c.misses), (1, 0))
        # Now in memory: the second read doesn't touch the file.
        disk = self.stores[-1].disk_hits
        self.assertEqual(c.get(('series/78874', ()), 60), {'name': 'Firefly'})
        self.assertEqual(self.stores[-1].disk_hits, disk)

    def test_restart_does_not_make_anything_younger(self):
        s = self.store()
        s.put('tvdb', ('k',), 'v', stored_at=time.time() - 100)
        c = self.restart()
        self.assertIs(c.get(('k',), 50), cache_core.MISSING)
        self.assertEqual(c.get(('k',), 200), 'v')
        # Copied into memory with its first-stored time, not now.
        self.assertLess(c._data[('k',)][0], time.time() - 99)
        self.assertIs(c.get(('k',), 50), cache_core.MISSING)

    def test_known_missing_survives_a_restart(self):
        c = self.cache(self.store())
        c.put(('series/1', ()), cache_core.NEGATIVE)
        c = self.restart()
        self.assertIs(c.get(('series/1', ()), 60), cache_core.NEGATIVE)
        self.assertEqual(c.negative_hits, 1)

    def test_known_missing_in_the_file_expires_on_the_negative_ttl(self):
        # The file must not resurrect a known-missing entry the memory
        # layer has let expire: after a restart it is read with the
        # caller's day-long episode TTL, not the negative one.
        s = self.store()
        s.put('tvdb', ('series/1', ()), cache_core.NEGATIVE,
              stored_at=time.time() - 600)
        s.put('tvdb', ('series/2', ()), cache_core.NEGATIVE)
        cache = cache_core.Cache(max_entries=50, store=s,
                                 negative_ttl=300)
        self.assertIs(cache.get(('series/1', ()), 86400),
                      cache_core.MISSING)
        self.assertIs(cache.get(('series/2', ()), 86400),
                      cache_core.NEGATIVE)

    def test_clear_empties_the_file_too(self):
        s = self.store()
        s.put('fanart', ('tv/1',), {'x': 1})
        c = self.cache(s)
        c.put(('k',), 1)
        c.clear()
        self.assertIsNone(s.get('tvdb', ('k',), 60))
        self.assertIsNotNone(s.get('fanart', ('tv/1',), 60))

    def test_file_failing_leaves_memory_working(self):
        s = self.store()
        c = self.cache(s)
        s._conn.close()
        with self.assertLogs('tvdb_provider.cache_store', 'WARNING'):
            c.put(('k',), 1)
        self.assertFalse(s.enabled)
        self.assertEqual(c.get(('k',), 60), 1)
        self.assertIs(c.get(('other',), 60), cache_core.MISSING)

    def test_client_skips_thetvdb_after_a_restart(self):
        # Through the real get_json path: fetched once, then a restart,
        # then served from the file with no upstream call.
        class Resp(object):
            status_code = 200

            def json(self):
                return {'data': {'id': 78874, 'name': 'Firefly'}}
        session = mock.Mock()
        session.get.return_value = Resp()
        with mock.patch.object(tvdb, 'login', lambda force=False: 't'), \
                mock.patch.object(tvdb, '_session', lambda: session), \
                mock.patch.object(tvdb, '_cache', self.cache(self.store())):
            self.assertEqual(tvdb.series(78874)['name'], 'Firefly')
            self.assertEqual(session.get.call_count, 1)
            tvdb._cache = self.restart()
            self.assertEqual(tvdb.series(78874)['name'], 'Firefly')
            self.assertEqual(session.get.call_count, 1)
            self.assertEqual(tvdb._cache.upstream_calls, 0)

    def health(self, cache):
        from tvdb_provider import app as app_mod
        with mock.patch.object(tvdb, 'login', lambda force=False: 't'), \
                mock.patch.object(tvdb, '_cache', cache):
            with self.assertLogs('tvdb_provider.app', 'INFO') as logs:
                client = app_mod.create_app().test_client()
            body = client.get('/health').get_json()
        return body['cache']['file'], '\n'.join(logs.output)

    def test_health_says_off_by_default(self):
        info, logs = self.health(cache_core.Cache())
        self.assertEqual(info, {'enabled': False})
        self.assertNotIn('cache file', logs)
        self.assertNotIn('TVDB_CACHE_FILE', logs)

    def test_health_and_startup_with_the_file(self):
        s = self.store()
        s.put('tvdb', ('k',), 1)
        info, logs = self.health(self.cache(s))
        self.assertTrue(info['enabled'])
        self.assertEqual((info['entries'], info['path']), (1, s.path))
        self.assertGreater(info['bytes'], 0)
        self.assertIn('cache file %s: 1 entries' % s.path, logs)

    def test_health_and_startup_say_why_it_is_off(self):
        blocker = os.path.join(self.dir, 'afile')
        with open(blocker, 'w') as fh:
            fh.write('x')
        with self.assertLogs('tvdb_provider.cache_store', 'WARNING'):
            s = self.store(os.path.join(blocker, 'cache.db'))
        info, logs = self.health(self.cache(s))
        self.assertFalse(info['enabled'])
        self.assertIn('cannot use', info['error'])
        self.assertIn('TVDB_CACHE_FILE is set but not in use', logs)

    def test_windows_puts_a_plain_name_next_to_the_exe(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            'launcher', os.path.join(os.path.dirname(__file__), '..',
                                     'windows', 'launcher.py'))
        launcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(launcher)
        exe = os.path.abspath(self.dir)
        elsewhere = os.path.join(exe, 'other', 'c.db')
        for value, want in (('tvdb-cache.db',
                             os.path.join(exe, 'tvdb-cache.db')),
                            (elsewhere, elsewhere), ('', '')):
            with mock.patch.dict(os.environ, {'TVDB_CACHE_FILE': value}):
                launcher.resolve_cache_file(exe)
                self.assertEqual(os.environ['TVDB_CACHE_FILE'], want, value)
        with mock.patch.dict(os.environ, clear=False):
            os.environ.pop('TVDB_CACHE_FILE', None)
            launcher.resolve_cache_file(exe)
            self.assertNotIn('TVDB_CACHE_FILE', os.environ)
        # The template the exe writes mentions the setting once.
        template = os.path.join(self.dir, 'tvdb-provider.env')
        launcher.write_template(template)
        with open(template, encoding='utf-8') as fh:
            self.assertEqual(fh.read().count('#TVDB_CACHE_FILE='), 1)


class ShowSearchTest(unittest.TestCase):
    """Show title search: TheTVDB's search quirks, seen on a 2,101-show
    library on 2026-12-18. Searches are scripted as (query, year) ->
    rows, so each test shows what TheTVDB answered."""

    def setUp(self):
        from tvdb_provider import app as app_mod
        self.answers, self.searched = {}, []

        def search(query, year=None, kind='series'):
            self.searched.append((query, year))
            return [dict(r) for r in self.answers.get((query, year), [])]
        self.dead = set()
        for name, stub in (('login', lambda: True), ('search', search),
                           ('search_remote_id', lambda rid: []),
                           ('series_gone', lambda sid: str(sid) in self.dead)):
            p = mock.patch.object(tvdb, name, stub)
            p.start()
            self.addCleanup(p.stop)
        self.client = app_mod.create_app().test_client()

    @staticmethod
    def row(tvdb_id, name, year):
        return {'tvdb_id': str(tvdb_id), 'name': name, 'year': str(year)}

    def match(self, title, year=None, manual=False):
        hints = {'type': 2, 'title': title}
        if year:
            hints['year'] = year
        if manual:
            hints['manual'] = 1
        resp = self.client.post('/tvdb/library/metadata/matches', json=hints)
        return [(m['ratingKey'], m['score'])
                for m in resp.get_json()['MediaContainer'].get('Metadata', [])]

    def test_a_year_off_by_one_outranks_a_same_name_years_away(self):
        # Avatar - The Last Airbender (2023): TheTVDB has the live-action
        # show as 2024; its year search finds nothing; unfiltered, the
        # 2005 cartoon comes first. Ranking by the exact year capped the
        # 2024 show at 60 behind it.
        self.answers[('Avatar - The Last Airbender', None)] = [
            self.row(74852, 'Avatar: The Last Airbender', 2005),
            self.row(385925, 'Avatar: The Last Airbender (2024)', 2024)]
        got = self.match('Avatar - The Last Airbender', 2023)
        self.assertEqual(got[0][0], 'show-385925')
        self.assertEqual(got[0][1], 100)

    def test_a_leading_article_is_searched_without_it(self):
        # TheTVDB finds nothing for "The Fresh Prince of Bel-Air".
        self.answers[('Fresh Prince of Bel-Air', None)] = [
            self.row(76738, 'The Fresh Prince of Bel-Air', 1990)]
        self.assertEqual(self.match('The Fresh Prince of Bel-Air'),
                         [('show-76738', 100)])

    def test_a_missing_article_still_names_the_show(self):
        self.answers[('Fall Guy', None)] = [
            self.row(71932, 'The Fall Guy', 1981),
            self.row(1, 'Fall Guys', 2020)]
        self.assertEqual(self.match('Fall Guy')[0], ('show-71932', 100))

    def test_a_name_as_written_beats_one_with_an_article_added(self):
        # Ghost Game (2024): TheTVDB has it with no year; "The Ghost Game"
        # (2025) is another film. Neither is sure.
        self.answers[('Ghost Game', '2024')] = [
            self.row(368553, 'The Ghost Game', 2025)]
        self.answers[('Ghost Game', None)] = [
            self.row(368553, 'The Ghost Game', 2025),
            {'tvdb_id': '368318', 'name': 'Ghost Game'}]
        got = self.match('Ghost Game', 2024, manual=True)
        self.assertEqual(got[0], ('show-368318', 75))
        self.assertEqual(self.match('Ghost Game', 2024), [])

    def test_a_written_out_umlaut_is_the_same_name(self):
        # German allows "ae", "oe", "ue" for the umlauts, and file names
        # from ASCII-only days are written that way. The name compared
        # as different, so the show scored as a guess (50) and stayed
        # unmatched.
        self.answers[('Loewenzahn', None)] = [
            self.row(1, 'Löwenzahn', 1981)]
        self.assertEqual(self.match('Loewenzahn'), [('show-1', 100)])
        self.assertEqual(self.searched, [('Loewenzahn', None)])

    def test_a_written_out_umlaut_is_searched_with_the_umlaut(self):
        # Nothing comes back for the two-letter spelling.
        self.answers[('Türkisch für Anfänger', None)] = [
            self.row(2, 'Türkisch für Anfänger', 2006)]
        self.assertEqual(self.match('Tuerkisch fuer Anfaenger', 2006),
                         [('show-2', 100)])

    def test_a_written_out_eszett_is_searched_after_the_umlauts(self):
        # "ss" is more often a real "ss": the umlauts alone go first.
        self.answers[('Großstadtrevier', None)] = [
            self.row(3, 'Großstadtrevier', 1986)]
        self.assertEqual(self.match('Grossstadtrevier'), [('show-3', 100)])
        self.answers[('Schloß Müller', None)] = [
            self.row(4, 'Schloß Müller', 1990)]
        self.searched.clear()
        self.assertEqual(self.match('Schloss Mueller'), [('show-4', 100)])
        self.assertEqual(self.searched[1:], [('Schloss Müller', None),
                                             ('Schloß Müller', None)])

    def test_an_umlaut_search_result_still_has_to_be_named(self):
        # "Duell" has no umlaut. Searched as "Düll" it may find something,
        # which is another show and stays a guess.
        self.answers[('Das Düll', None)] = [self.row(5, 'Dülmen', 1999)]
        self.assertEqual(self.match('Das Duell'), [])
        self.assertEqual(self.match('Das Duell', manual=True), [])

    def test_only_likely_umlauts_are_put_back(self):
        from tvdb_provider.series import umlaut_spellings
        for title in ('Blue Bloods', 'Feuer und Flamme', 'Die Quelle',
                      'Michael', 'Die Mauer', 'Joe', 'Sturm'):
            self.assertEqual(umlaut_spellings(title), [], title)
        self.assertEqual(umlaut_spellings('Maenner'), ['Männer'])
        self.assertEqual(umlaut_spellings('OEDLAND'), ['ÖDLAND'])
        self.assertEqual(umlaut_spellings('Die Strasse'), ['Die Straße'])
        # Some of them only when all of them found nothing.
        self.assertEqual(umlaut_spellings('Duell der Maenner'),
                         ['Düll der Männer', 'Düll der Maenner',
                          'Duell der Männer'])

    def test_an_ampersand_is_searched_as_a_space(self):
        self.answers[('Sex Drugs Rock Roll', None)] = [
            self.row(283345, 'Sex&Drugs&Rock&Roll', 2015)]
        self.assertEqual(self.match('Sex&Drugs&Rock&Roll'),
                         [('show-283345', 100)])

    def test_an_ampersand_is_and(self):
        self.answers[('Captain Caveman & Son', None)] = [
            self.row(131301, 'Captain Caveman and Son', 1986)]
        self.assertEqual(self.match('Captain Caveman & Son')[0],
                         ('show-131301', 100))

    def test_trailing_words_are_dropped_when_nothing_is_named(self):
        self.answers[('Wait Till Your Father', None)] = [
            self.row(77782, 'Wait Till Your Father Gets Home', 1972)]
        self.assertEqual(self.match('Wait Till Your Father Gets Home')[0],
                         ('show-77782', 100))
        # ... but a shorter title found that way is not the show.
        self.answers.clear()
        self.answers[('Wait Till Your Father', None)] = [
            self.row(5, 'Wait Till Your Father', 2001)]
        self.assertEqual(self.match('Wait Till Your Father Gets Home'), [])

    def test_a_title_that_is_a_number_is_not_a_year(self):
        # "1923" (TheTVDB: 2022) was searched as year 1923 and scored 60.
        self.answers[('1923', None)] = [self.row(416491, '1923', 2022)]
        self.assertEqual(self.match('1923'), [('show-416491', 100)])
        self.assertEqual(self.searched[0], ('1923', None))

    def test_crew_photos_are_full_urls(self):
        # Episode crew came with personImgURL as a path on TheTVDB's host.
        out = mapping.people_by_job({'characters': [
            {'personName': 'Vince Gilligan', 'peopleType': 'Writer',
             'personImgURL': '/banners/v4/actor/270259/photo/6a8a.jpg'},
            {'personName': 'Anna Gunn', 'peopleType': 'Actor',
             'name': 'Skyler White',
             'image': 'https://artworks.thetvdb.com/banners/actors/1.jpg'}]})
        self.assertEqual(out['Writer'][0]['thumb'],
                         'https://artworks.thetvdb.com/banners/v4/actor/'
                         '270259/photo/6a8a.jpg')
        self.assertEqual(out['Role'][0]['thumb'],
                         'https://artworks.thetvdb.com/banners/actors/1.jpg')

    def test_episodes_carry_their_own_ids(self):
        from tvdb_provider import series
        ep = {'id': 349232, 'seriesId': 81189, 'seasonNumber': 1, 'number': 1,
              'name': 'Pilot', 'remoteIds': [{'id': 'tt0959621', 'type': 2},
                                             {'id': '62085', 'type': 12}]}
        p = mock.patch.object(tvdb, 'series_extended',
                              lambda sid, short=False: None)
        p.start()
        self.addCleanup(p.stop)
        item = series.episode_to_item(ep, 'tv.plex.agents.custom.tvdb',
                                      'official')
        self.assertEqual(item['Guid'], [{'id': 'imdb://tt0959621'},
                                        {'id': 'tvdb://349232'}])
        bare = series.episode_to_item(dict(ep, remoteIds=None),
                                      'tv.plex.agents.custom.tvdb', 'official')
        self.assertEqual(bare['Guid'], [{'id': 'tvdb://349232'}])

    def test_an_entry_that_no_longer_loads_is_skipped(self):
        # TheTVDB's search listed the merged 465973 first; it answers 404.
        title = 'Smoking Behind the Supermarket with You'
        self.answers[(title, '2026')] = [self.row(465973, title, 2026),
                                         self.row(483430, title, 2026)]
        self.dead.add('465973')
        self.assertEqual(self.match(title, 2026), [('show-483430', 98)])
        self.assertEqual([k for k, _ in self.match(title, 2026, manual=True)],
                         ['show-483430'])

    def test_an_exact_name_beats_one_with_a_tag(self):
        self.answers[('Prison School', '2015')] = [
            dict(self.row(300465, '監獄学園 プリズンスクール', 2015),
                 translations={'eng': 'Prison School (MBS)',
                               'fra': 'Prison School'},
                 aliases=['Prison School']),
            dict(self.row(293267, '監獄学園 プリズンスクール', 2015),
                 translations={'eng': 'Prison School'})]
        self.assertEqual(self.match('Prison School', 2015)[0],
                         ('show-293267', 100))

    def test_a_guess_is_still_not_applied(self):
        self.answers[('Yellow Mirror', None)] = [
            self.row(9, 'The Picture of Dorian Gray', 1984)]
        self.assertEqual(self.match('Yellow Mirror'), [])
        self.assertEqual(self.match('Yellow Mirror', manual=True)[0][1], 50)


class IdentifierTest(unittest.TestCase):

    def test_bad_or_shared_identifiers_are_named(self):
        from tvdb_provider import app as app_mod
        cfg = app_mod.config
        with mock.patch.multiple(cfg, identifier='tv.plex.agents.custom.tvdb',
                                 movies_identifier='tv.plex.agents.custom.tvdb.movies',
                                 movies=True):
            self.assertEqual(app_mod.identifier_problems(), [])
        with mock.patch.multiple(cfg, identifier='com.me.tvdb',
                                 movies_identifier='com.me.tvdb', movies=True):
            problems = app_mod.identifier_problems()
        self.assertEqual(len(problems), 3)
        with mock.patch.multiple(cfg, identifier='tv.plex.agents.custom.my-tvdb',
                                 movies=False):
            self.assertEqual(len(app_mod.identifier_problems()), 1)


class StaleTokenTest(unittest.TestCase):
    """TheTVDB refusing the token (a 401 on a data call).

    The re-login used to go back through get_json while get_json still
    held that path's lock, so the request waited on itself for good, and
    every later request for the same path queued behind it. Eight of
    those and the provider answered nothing at all, /health included.
    """

    def setUp(self):
        self.logins, self.gets, self.answers = [], [], []
        self.old_refused = False
        test = self

        class Resp(object):
            def __init__(self, code, body=None):
                self.status_code, self._body, self.headers = code, body, {}

            def json(self):
                return self._body

        class Session(object):
            def post(self, url, **k):
                test.logins.append(url)
                return test.login_answer(len(test.logins))

            def get(self, url, **k):
                auth = k['headers']['Authorization']
                test.gets.append(auth)
                if test.answers:
                    code = test.answers.pop(0)
                elif test.old_refused and auth == 'Bearer old':
                    code = 401
                else:
                    code = 200
                return Resp(code, test.body)

        self.body = {'data': {'id': 1}}
        self.Resp = Resp
        self.login_answer = lambda n: Resp(
            200, {'data': {'token': 'tok%d' % n}})
        session = Session()
        for p in (mock.patch.object(tvdb, '_session', lambda: session),
                  mock.patch.dict(tvdb._token, {
                      'value': 'old', 'at': time.time() - 3600,
                      'down_until': 0}),
                  mock.patch.dict(tvdb.last_login_failure, {'kind': None})):
            p.start()
            self.addCleanup(p.stop)
        tvdb.cache_clear()
        self.addCleanup(tvdb.cache_clear)

    def call(self, path='series/1'):
        """get_json on its own thread, so a hang fails the test instead of
        stopping the run."""
        import threading
        out = []
        thread = threading.Thread(
            target=lambda: out.append(tvdb.get_json(path)), daemon=True)
        thread.start()
        thread.join(5)
        self.assertFalse(thread.is_alive(), 'get_json never returned')
        return out[0]

    def test_a_refused_token_is_replaced_and_the_call_answers(self):
        self.answers = [401]
        self.assertEqual(self.call(), {'id': 1})
        self.assertEqual(len(self.logins), 1)
        self.assertEqual(self.gets, ['Bearer old', 'Bearer tok1'])
        # And the path isn't left locked for the next request.
        tvdb.cache_clear()
        self.assertEqual(self.call(), {'id': 1})

    def test_refused_again_answers_nothing_and_is_not_remembered(self):
        self.answers = [401, 401]
        self.assertIsNone(self.call())
        self.assertEqual(len(self.logins), 1)
        # A refusal says nothing about the show: it isn't "gone".
        self.assertFalse(tvdb.gone('series/1'))
        # A token only just issued isn't swapped again: the refusal isn't
        # about its age, and a login per request would be a flood.
        self.answers = [401]
        self.assertIsNone(self.call())
        self.assertEqual(len(self.logins), 1)

    def test_requests_sharing_a_stale_token_log_in_once(self):
        import threading
        self.old_refused = True
        out = []
        threads = [threading.Thread(
            target=lambda n=n: out.append(tvdb.get_json('series/%d' % n)),
            daemon=True) for n in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(out, [{'id': 1}] * 8)
        self.assertEqual(len(self.logins), 1)

    def test_a_403_is_not_remembered_as_missing(self):
        # Any refusal used to be cached like a 404, so gone() called the
        # record deleted and a match was dropped with "TheTVDB lists it
        # but answers 404".
        self.answers = [403]
        self.assertIsNone(self.call())
        self.assertFalse(tvdb.gone('series/1'))
        self.assertEqual(self.call(), {'id': 1})
        self.assertEqual(len(self.gets), 2)

    def test_a_404_and_a_400_are_remembered(self):
        # What TheTVDB answers (checked 2026-12-30): 404 for a record,
        # translation, episode or season it doesn't have; 400 for a
        # request it can't read ("series/abc", an empty search). Both
        # will be the same answer next time.
        for code, path in ((404, 'series/9'), (400, 'series/abc')):
            self.answers = [code]
            before = len(self.gets)
            self.assertIsNone(self.call(path))
            self.assertTrue(tvdb.gone(path), code)
            self.assertIsNone(self.call(path))
            self.assertEqual(len(self.gets), before + 1, code)

    def test_a_body_that_is_not_an_object_is_an_error_not_a_crash(self):
        self.body = ['not', 'an', 'object']
        self.assertIsNone(self.call())
        self.assertFalse(tvdb.gone('series/1'))

    def test_an_aged_token_is_kept_when_the_new_login_fails(self):
        # Replaced after a week, but good for a month: TheTVDB's login
        # being down at that moment must not take the provider down too.
        import requests
        tvdb._token['at'] = time.time() - tvdb.config.token_ttl - 1

        def down(n):
            raise requests.ConnectTimeout('timed out')
        self.login_answer = down
        self.assertEqual(tvdb.login(), 'old')
        self.assertEqual(tvdb.login(), 'old')
        self.assertEqual(len(self.logins), 1)
        self.assertEqual(self.call(), {'id': 1})
        self.assertEqual(self.gets, ['Bearer old'])
        # Tried again after the pause, and replaced once that works.
        self.login_answer = lambda n: self.Resp(
            200, {'data': {'token': 'new'}})
        real = time.time
        with mock.patch.object(tvdb.time, 'time',
                               lambda: real() + tvdb.LOGIN_BACKOFF + 1):
            self.assertEqual(tvdb.login(), 'new')
        self.assertEqual(len(self.logins), 2)

    def test_a_rejected_key_is_not_tried_again_at_once(self):
        tvdb._token['value'] = None
        self.login_answer = lambda n: self.Resp(401, {})
        self.assertIsNone(tvdb.login())
        self.assertIsNone(tvdb.login())
        self.assertIsNone(tvdb.login())
        self.assertEqual(len(self.logins), 1)
        self.assertEqual(tvdb.last_login_failure['kind'], 'rejected')
        with mock.patch.object(tvdb.time, 'time',
                               lambda: tvdb._token['down_until'] + 1):
            tvdb.login()
        self.assertEqual(len(self.logins), 2)


class OutageTest(unittest.TestCase):
    """TheTVDB unreachable: answer 503 quickly, never an empty success."""

    def setUp(self):
        import requests
        self.posts = []
        test = self

        class Hanging(object):
            def post(self, *a, **k):
                test.posts.append(a)
                raise requests.ConnectTimeout('timed out')

            def get(self, *a, **k):
                raise requests.ConnectTimeout('timed out')
        for p in (mock.patch.object(tvdb, '_session', lambda: Hanging()),
                  mock.patch.dict(tvdb._token, {'value': None, 'at': 0.0,
                                                'down_until': 0})):
            p.start()
            self.addCleanup(p.stop)

    def test_a_failed_login_is_not_retried_at_once(self):
        self.assertIsNone(tvdb.login())
        self.assertIsNone(tvdb.login())
        self.assertIsNone(tvdb.login())
        self.assertEqual(len(self.posts), 1)
        with mock.patch.object(tvdb.time, 'time',
                               lambda: tvdb._token['down_until'] + 1):
            tvdb.login()
        self.assertEqual(len(self.posts), 2)

    def test_images_answer_503_not_an_empty_list(self):
        from tvdb_provider import app as app_mod
        client = app_mod.create_app().test_client()
        self.assertEqual(
            client.get('/tvdb/library/metadata/show-73739/images').status_code,
            503)
        self.assertEqual(client.post('/tvdb/library/metadata/matches', json={
            'type': 2, 'title': 'Lost'}).status_code, 503)


class UpstreamFailureTest(unittest.TestCase):
    """TheTVDB not answering (a timeout, a 5xx) must never look like
    TheTVDB having nothing. Plex takes "nothing" as final: an empty match
    left a season unmatched for good, a short episode list cut a long
    show off, and an item built without one of its calls was stored as
    if complete. TheTVDB's answers are scripted here by path."""

    SERIES = {'id': 1, 'name': 'Show', 'firstAired': '2020-01-01'}
    OFFICIAL = {'id': 1, 'type': 'official', 'name': 'Aired Order'}
    DVD = {'id': 2, 'type': 'dvd', 'name': 'DVD Order'}
    EPISODES = 'series/1/episodes/official'
    MATCHES = '/tvdb/library/metadata/matches'
    PARENT = 'tv.plex.agents.custom.tvdb://show/show-1'

    def setUp(self):
        import requests
        from tvdb_provider import app as app_mod, series
        self.series = series
        self.timeout = requests.ConnectTimeout('timed out')
        self.asked = []
        self.routes = {
            'series/1': self.SERIES,
            'series/1/extended': dict(self.SERIES, seasons=[
                {'id': 11, 'number': 1, 'type': self.OFFICIAL}]),
            (self.EPISODES, 0): {'episodes': [
                {'id': 100 + n, 'seriesId': 1, 'seasonNumber': 1,
                 'number': n, 'name': 'E%d' % n} for n in (1, 2, 3)]},
            'search': [{'tvdb_id': '1', 'name': 'Show', 'year': '2020'}],
        }
        test = self

        class Resp(object):
            def __init__(self, code, data=None):
                self.status_code, self.headers, self.data = code, {}, data

            def json(self):
                return {'data': self.data}

        class Session(object):
            def get(self, url, params=None, **k):
                path = url.split('/v4/', 1)[1]
                test.asked.append(path)
                page = (params or {}).get('page')
                answer = test.routes.get(
                    (path, page), test.routes.get(path, 404))
                if isinstance(answer, Exception):
                    raise answer
                if isinstance(answer, int):
                    return Resp(answer)
                return Resp(200, answer)

        session = Session()
        for p in (
                mock.patch.object(tvdb, '_session', lambda: session),
                mock.patch.object(tvdb, 'login', lambda *a, **k: 't'),
                mock.patch.object(tvdb.time, 'sleep', lambda s: None),
                mock.patch.multiple(
                    series.config, retries=1, season_titles=False,
                    episode_people=False, theme_music=False, plex_token='',
                    tmdb_key='', metamirror=False, fanart_api_key='',
                    full_orders_only=False,
                    api_base='https://api4.thetvdb.com/v4')):
            p.start()
            self.addCleanup(p.stop)
        tvdb.cache_clear()
        tvdb.clear_failed()
        self.addCleanup(tvdb.cache_clear)
        self.addCleanup(tvdb.clear_failed)
        self.client = app_mod.create_app().test_client()

    def fresh(self, **routes):
        """Nothing cached, and these answers changed."""
        tvdb.cache_clear()
        tvdb.clear_failed()
        self.routes.update(routes)

    def get(self, key, **headers):
        return self.client.get('/tvdb/library/metadata/' + key,
                               headers=headers)

    def match(self, **hints):
        got = self.client.post(self.MATCHES, json=hints)
        found = (got.get_json() or {}).get('MediaContainer', {}).get(
            'Metadata')
        return got.status_code, found

    # -- the client ---------------------------------------------------

    def test_a_later_page_failing_is_no_list_at_all(self):
        # Seen in the code, not in the wild: a show past 500 episodes
        # whose second page timed out was answered with the first 500.
        rows = [{'id': n} for n in range(500)]
        self.fresh()
        self.routes[(self.EPISODES, 0)] = {'episodes': rows}
        self.routes[(self.EPISODES, 1)] = self.timeout
        self.assertIsNone(tvdb.series_episodes('1', 'official'))
        self.assertTrue(tvdb.failed())
        # The same list once TheTVDB ends it the way it does: an empty
        # page (what it answers past the end, checked 2026-12-30).
        tvdb.clear_failed()
        self.routes[(self.EPISODES, 1)] = {'episodes': []}
        self.assertEqual(len(tvdb.series_episodes('1', 'official')), 500)
        self.assertFalse(tvdb.failed())

    def test_missing_is_not_a_failure(self):
        self.assertIsNone(tvdb.get_json('series/9'))
        self.assertFalse(tvdb.failed())
        self.fresh(**{'series/9': 502})
        self.assertIsNone(tvdb.get_json('series/9'))
        self.assertTrue(tvdb.failed())

    def test_an_order_that_did_not_answer_stays_listed(self):
        extended = dict(self.SERIES, seasons=[
            {'id': 11, 'number': 1, 'type': self.OFFICIAL},
            {'id': 12, 'number': 1, 'type': self.DVD}])
        dvd = ('series/1/episodes/dvd', 0)
        self.fresh()
        self.routes[dvd] = self.timeout
        self.assertEqual(
            [slug for slug, _ in self.series.playable_orders('1', extended)],
            ['official', 'dvd'])
        # An order TheTVDB answers with no episodes still isn't listed.
        self.fresh()
        self.routes[dvd] = {'episodes': []}
        self.assertEqual(
            [slug for slug, _ in self.series.playable_orders('1', extended)],
            ['official'])

    def test_a_show_is_not_refused_for_what_it_can_go_without(self):
        # One of its other orders not loading, or TheTVDB's list of
        # country names: the show is whole without them, so it is sent.
        extended = dict(self.SERIES, originalCountry='usa', seasons=[
            {'id': 11, 'number': 1, 'type': self.OFFICIAL},
            {'id': 12, 'number': 1, 'type': self.DVD}])
        dvd = ('series/1/episodes/dvd', 0)
        self.fresh(**{'series/1/extended': extended,
                      'countries': self.timeout})
        self.routes[dvd] = self.timeout
        got = self.get('show-1')
        self.assertEqual(got.status_code, 200)
        show = got.get_json()['MediaContainer']['Metadata'][0]
        self.assertEqual([t['id'] for t in show['SeasonType']],
                         ['tvdbAiring', 'tvdbDvd'])
        self.assertNotIn('Country', show)
        # Asked for in the order that won't load, its seasons are a 503:
        # never "this show has no seasons".
        self.fresh()
        for path in ('show-1/children?episodeOrder=tvdbDvd',
                     'show-1?includeChildren=1&episodeOrder=tvdbDvd',
                     'season-1-dvd-1/children'):
            tvdb.cache_clear()
            self.assertEqual(self.get(path).status_code, 503, path)
        del self.routes[dvd]

    # -- matches ------------------------------------------------------

    def test_a_season_match_is_503_when_thetvdb_did_not_answer(self):
        hints = dict(type=3, index=1, includeChildren=1,
                     parentGuid=self.PARENT)
        status, found = self.match(**hints)
        self.assertEqual((status, len(found)), (200, 1))
        for broken in ('series/1', (self.EPISODES, 0)):
            self.fresh()
            works = self.routes[broken]
            self.routes[broken] = self.timeout
            got = self.client.post(self.MATCHES, json=hints)
            self.assertEqual(got.status_code, 503, broken)
            self.assertEqual(got.headers.get('Retry-After'), '30')
            self.routes[broken] = works
        # TheTVDB answering that it has no such show is still "no match".
        self.fresh(**{'series/1': 404, 'series/1/extended': 404})
        self.assertEqual(self.match(**hints), (200, []))

    def test_a_show_match_is_503_when_the_search_failed(self):
        self.fresh(search=self.timeout)
        self.assertEqual(self.match(type=2, title='Show')[0], 503)
        self.fresh(search=[])
        self.assertEqual(self.match(type=2, title='Show'), (200, []))

    def test_a_search_that_failed_is_not_tried_in_every_spelling(self):
        # Seen against a TheTVDB that was down (2026-12-30): one show
        # match went on to the years either side, no year, and the title
        # without its article and last words, each waiting out its
        # retries: 28 seconds and 12 calls for an answer that is 503
        # whatever they find.
        hints = dict(type=2, title='The Show Tonight', year=2020)
        self.fresh(search=[])
        self.asked.clear()
        self.match(**hints)
        self.assertGreater(self.asked.count('search'), 3)
        self.fresh(search=self.timeout)
        self.asked.clear()
        self.assertEqual(self.match(**hints)[0], 503)
        self.assertEqual(self.asked.count('search'), 1)
        # And a season match that has to search for its show.
        self.asked.clear()
        self.fresh()
        self.assertEqual(self.match(type=3, index=1, parentTitle='Show',
                                    parentYear=2020)[0], 503)
        self.assertEqual(self.asked.count('search'), 1)

    def test_a_sure_match_is_still_a_match(self):
        # One call failing on the way doesn't throw away a found match.
        self.fresh(**{'series/1/extended': self.timeout})
        status, found = self.match(type=2, title='Show', year=2020)
        self.assertEqual(status, 200)
        self.assertEqual([(m['ratingKey'], m['score']) for m in found],
                         [('show-1', 100)])

    # -- items --------------------------------------------------------

    def test_an_item_is_503_not_404_when_thetvdb_did_not_answer(self):
        self.assertEqual(self.get('show-1').status_code, 200)
        self.fresh(**{'series/1': self.timeout,
                      'series/1/extended': self.timeout})
        got = self.get('show-1')
        self.assertEqual(got.status_code, 503)
        self.assertEqual(got.headers.get('Retry-After'), '30')
        # Gone is still gone, and the failure before doesn't follow the
        # thread into the next request.
        self.routes.update({'series/1': 404, 'series/1/extended': 404})
        tvdb.cache_clear()
        self.assertEqual(self.get('show-1').status_code, 404)

    def test_an_item_missing_one_of_its_calls_is_not_sent(self):
        # The base record answered, so the show used to go out without
        # its artwork, cast, ids and orders; or in the wrong language.
        self.fresh(**{'series/1/extended': self.timeout})
        self.assertEqual(self.get('show-1').status_code, 503)
        self.fresh(**{'series/1/extended': self.routes['series/1'],
                      'series/1/translations/deu': self.timeout})
        self.assertEqual(
            self.get('show-1', **{'X-Plex-Language': 'de'}).status_code, 503)
        # A language TheTVDB has no translation in is not a failure.
        self.fresh(**{'series/1/translations/deu': 404})
        self.assertEqual(
            self.get('show-1', **{'X-Plex-Language': 'de'}).status_code, 200)

    def test_seasons_and_episodes_are_503_when_the_list_failed(self):
        keys = ('show-1/children', 'show-1/grandchildren',
                'season-1-official-1', 'season-1-official-1/children')
        for key in keys:
            self.fresh()
            self.assertEqual(self.get(key).status_code, 200, key)
        self.routes[(self.EPISODES, 0)] = self.timeout
        for key in keys:
            self.fresh()
            self.assertEqual(self.get(key).status_code, 503, key)


class TmdbFallbackTest(unittest.TestCase):
    """TMDB as a Fix Match source next to Plex, in TVDB_FALLBACK's order.
    TMDB answers are scripted by path, shaped like TMDB's v3 API."""

    ID = 'tv.plex.agents.custom.tvdb'
    MID = 'tv.plex.agents.custom.tvdb.movies'

    MATRIX = {
        'id': 603, 'title': 'The Matrix', 'original_title': 'The Matrix',
        'overview': 'Neo.', 'tagline': 'Welcome to the Real World.',
        'release_date': '1999-03-30', 'runtime': 136,
        'genres': [{'id': 28, 'name': 'Action'}],
        'production_companies': [{'name': 'Village Roadshow Pictures'}],
        'production_countries': [{'iso_3166_1': 'US',
                                  'name': 'United States of America'}],
        'belongs_to_collection': {'name': 'The Matrix Collection'},
        'imdb_id': 'tt0133093', 'poster_path': '/p.jpg',
        'backdrop_path': '/b.jpg',
        'credits': {'cast': [{'name': 'Keanu Reeves', 'character': 'Neo',
                              'profile_path': '/k.jpg'}],
                    'crew': [{'name': 'Lana Wachowski', 'job': 'Director'},
                             {'name': 'Lilly Wachowski', 'job': 'Screenplay'},
                             {'name': 'Bill Pope', 'job': 'Cinematography'}]},
        'images': {'posters': [{'file_path': '/p.jpg'},
                               {'file_path': '/p2.jpg'}],
                   'backdrops': [{'file_path': '/b.jpg'}],
                   'logos': [{'file_path': '/l.png'}]},
        'release_dates': {'results': [
            {'iso_3166_1': 'US', 'release_dates': [
                {'certification': '', 'type': 1},
                {'certification': 'R', 'type': 3}]},
            {'iso_3166_1': 'DE', 'release_dates': [
                {'certification': '16', 'type': 3}]}]},
        'external_ids': {'imdb_id': 'tt0133093'}}
    BB = {
        'id': 1396, 'name': 'Breaking Bad', 'original_name': 'Breaking Bad',
        'overview': 'Walter.', 'first_air_date': '2008-01-20',
        'episode_run_time': [45], 'networks': [{'name': 'AMC'}],
        'genres': [{'name': 'Drama'}], 'origin_country': ['US'],
        'poster_path': '/bb.jpg', 'backdrop_path': '/bbb.jpg',
        'external_ids': {'imdb_id': 'tt0903747', 'tvdb_id': 81189},
        'content_ratings': {'results': [{'iso_3166_1': 'US',
                                         'rating': 'TV-MA'}]},
        'aggregate_credits': {'cast': [{
            'name': 'Bryan Cranston', 'profile_path': '/bc.jpg',
            'roles': [{'character': 'Walter White'}]}]},
        'credits': {'cast': [], 'crew': []},
        'images': {'posters': [{'file_path': '/bb.jpg'}]},
        'seasons': [{'season_number': 1, 'name': 'Season 1',
                     'episode_count': 2, 'poster_path': '/s1.jpg',
                     'air_date': '2008-01-20'},
                    {'season_number': 0, 'name': 'Specials',
                     'episode_count': 1}]}
    SEASON1 = {'name': 'Season 1', 'poster_path': '/s1.jpg', 'episodes': [
        {'episode_number': 1, 'name': 'Pilot', 'air_date': '2008-01-20',
         'runtime': 58, 'still_path': '/e1.jpg', 'overview': 'Pilot.',
         'crew': [{'job': 'Director', 'name': 'Vince Gilligan'}],
         'guest_stars': [{'name': 'Max Arciniega', 'character': 'Krazy-8'}]},
        {'episode_number': 2, 'name': "Cat's in the Bag...",
         'air_date': '2008-01-27'}],
        'images': {'posters': [{'file_path': '/s1.jpg'},
                               {'file_path': '/s1b.jpg'}]}}

    class Resp(object):
        def __init__(self, status, body):
            self.status_code, self.body = status, body

        def json(self):
            return self.body

    def setUp(self):
        from tvdb_provider import app as app_mod, plexmeta, series, tmdbmeta
        self.tmdbmeta, self.plexmeta = tmdbmeta, plexmeta
        self.calls, self.plex_posts = [], []
        self.paths = {
            'movie/603': self.MATRIX, 'tv/1396': self.BB,
            'tv/1396/season/1': self.SEASON1,
            'tv/1396/season/0': {'name': 'Specials', 'episodes': [
                {'episode_number': 1, 'name': 'Chicks n Guns'}]},
            'search/movie': {'results': [
                {'id': 1729723, 'title': 'Yellow Mirror',
                 'release_date': '2026-03-01'},
                {'id': 555, 'title': 'Yellow Mirrors',
                 'release_date': '2001-01-01'}]},
            'search/tv': {'results': [{'id': 1396, 'name': 'Breaking Bad',
                                       'first_air_date': '2008-01-20'}]},
        }
        test = self

        class Session(object):
            def get(self, url, params=None, headers=None, timeout=None):
                path = url.split('/3/', 1)[1]
                test.calls.append((path, dict(params or {}),
                                   dict(headers or {})))
                if path in test.paths:
                    return test.Resp(200, test.paths[path])
                return test.Resp(404, {})

        class PlexSession(object):
            def post(self, url, params=None, json=None, headers=None,
                     timeout=None):
                test.plex_posts.append(json)
                return test.Resp(200, {'MediaContainer': {'Metadata': [{
                    'ratingKey': '6a556817f2b72cb524f83c4c', 'type': 'movie',
                    'guid': 'plex://movie/6a556817f2b72cb524f83c4c',
                    'title': 'Yellow Mirror', 'year': 2026,
                    'Guid': [{'id': 'tmdb://1729723'}]}]}})
        tmdbmeta._cache.clear()
        patches = [
            mock.patch.dict(tmdbmeta._pause, {'until': 0.0}),
            mock.patch.object(tmdbmeta, '_session', Session()),
            mock.patch.object(plexmeta, '_session', PlexSession()),
            mock.patch.multiple(series.config, tmdb_key='eyJtest',
                                tmdb_base='https://api.themoviedb.org/3',
                                plex_token='', plex_fallback=True,
                                fallback_order=['tmdb', 'plex'], movies=True,
                                match_by_id_hint=True),
            mock.patch.object(tvdb, 'login', lambda: True),
            mock.patch.object(tvdb, 'search',
                              lambda q, year=None, kind='series': []),
            mock.patch.object(tvdb, 'search_remote_id', lambda rid: []),
            mock.patch.object(tvdb, 'series_gone', lambda sid: False),
            mock.patch.object(tvdb, 'movie_gone', lambda mid: False),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.client = app_mod.create_app().test_client()

    def post(self, path='/tvdb/movies', **hints):
        r = self.client.post(path + '/library/metadata/matches', json=hints)
        return r.get_json()['MediaContainer'].get('Metadata', [])

    def get(self, path, country='US'):
        r = self.client.get(path, headers={'X-Plex-Country': country,
                                           'X-Plex-Language': 'en-US'})
        return r.status_code, r.get_json()

    # -- break glass -------------------------------------------------

    def test_fix_match_lists_tmdb_when_thetvdb_has_nothing(self):
        got = self.post(type=1, title='Yellow Mirror', year=2026, manual=1)
        self.assertEqual(got[0]['ratingKey'], 'tmdbm-1729723')
        self.assertEqual(got[0]['score'], 81)
        self.assertTrue(got[0]['summary'].startswith('[From TMDB] '))
        self.assertEqual(got[0]['guid'], self.MID + '://movie/tmdbm-1729723')
        self.assertLessEqual(got[1]['score'], 40)

    def test_automatic_matches_never_ask_tmdb(self):
        self.assertEqual(self.post(type=1, title='Yellow Mirror', year=2026),
                         [])
        self.assertEqual(self.calls, [])

    def test_a_sure_thetvdb_match_keeps_tmdb_out(self):
        with mock.patch.object(tvdb, 'search', lambda q, year=None,
                               kind='series': [{'tvdb_id': '7',
                                                'name': 'Yellow Mirror',
                                                'year': '2026'}]):
            got = self.post(type=1, title='Yellow Mirror', year=2026,
                            manual=1)
        self.assertEqual([i['ratingKey'] for i in got], ['movie-7'])
        self.assertEqual(self.calls, [])

    def test_off_or_no_key_means_no_tmdb(self):
        from tvdb_provider import series
        for change in ({'fallback_order': []}, {'fallback_order': ['plex']},
                       {'tmdb_key': ''}):
            with mock.patch.multiple(series.config, **change):
                got = self.post(type=1, title='Yellow Mirror', year=2026,
                                manual=1)
            self.assertEqual(got, [])
        self.assertEqual(self.calls, [])

    # -- order -------------------------------------------------------

    def test_the_first_source_fills_first(self):
        from tvdb_provider import series
        with mock.patch.multiple(series.config, plex_token='tok',
                                 fallback_order=['tmdb', 'plex']):
            got = self.post(type=1, title='Yellow Mirror', year=2026,
                            manual=1)
        # The same film from both: offered once, from TMDB.
        self.assertEqual([i['ratingKey'] for i in got],
                         ['tmdbm-1729723', 'tmdbm-555'])
        with mock.patch.multiple(series.config, plex_token='tok',
                                 fallback_order=['plex', 'tmdb']):
            got = self.post(type=1, title='Yellow Mirror', year=2026,
                            manual=1)
        self.assertEqual(got[0]['ratingKey'], 'plex-6a556817f2b72cb524f83c4c')
        self.assertEqual(got[0]['score'], 81)
        self.assertEqual([i['ratingKey'] for i in got[1:]], ['tmdbm-555'])
        self.assertLessEqual(got[1]['score'], 39)

    def test_a_second_source_named_result_ranks_below_the_first(self):
        from tvdb_provider import series
        self.paths['search/movie'] = {'results': [
            {'id': 77, 'title': 'Yellow Mirror', 'release_date': '2026-01-01'}]}
        with mock.patch.multiple(series.config, plex_token='tok',
                                 fallback_order=['plex', 'tmdb']):
            got = self.post(type=1, title='Yellow Mirror', year=2026,
                            manual=1)
        self.assertEqual([(i['ratingKey'], i['score']) for i in got],
                         [('plex-6a556817f2b72cb524f83c4c', 81),
                          ('tmdbm-77', 80)])

    def test_setting_parses(self):
        from tvdb_provider import config as cfg
        self.assertEqual(cfg._fallback_order(None), ['tmdb', 'plex'])
        self.assertEqual(cfg._fallback_order(None, False), ['tmdb'])
        self.assertEqual(cfg._fallback_order('Plex, tmdb'), ['plex', 'tmdb'])
        self.assertEqual(cfg._fallback_order('plex,plex,bogus'), ['plex'])
        self.assertEqual(cfg._fallback_order('off'), [])
        self.assertEqual(cfg._fallback_order(''), [])

    # -- serving -----------------------------------------------------

    def test_a_tmdb_movie(self):
        code, js = self.get('/tvdb/movies/library/metadata/tmdbm-603')
        self.assertEqual(code, 200)
        m = js['MediaContainer']['Metadata'][0]
        self.assertEqual((m['title'], m['year'], m['contentRating']),
                         ('The Matrix', 1999, 'R'))
        self.assertEqual(m['duration'], 136 * 60000)
        self.assertEqual(m['studio'], 'Village Roadshow Pictures')
        self.assertEqual(m['Guid'], [{'id': 'imdb://tt0133093'},
                                     {'id': 'tmdb://603'}])
        self.assertEqual(m['Role'][0], {
            'tag': 'Keanu Reeves', 'role': 'Neo', 'order': 1,
            'thumb': 'https://image.tmdb.org/t/p/w300/k.jpg'})
        self.assertEqual([d['tag'] for d in m['Director']], ['Lana Wachowski'])
        self.assertEqual([w['tag'] for w in m['Writer']], ['Lilly Wachowski'])
        self.assertNotIn('Producer', m)
        self.assertEqual(m['thumb'], 'https://image.tmdb.org/t/p/original/p.jpg')
        self.assertEqual(m['Collection'], [{'tag': 'The Matrix Collection'}])
        code, js = self.get('/tvdb/movies/library/metadata/tmdbm-603', 'DE')
        self.assertEqual(js['MediaContainer']['Metadata'][0]['contentRating'],
                         'de/16')
        code, js = self.get('/tvdb/movies/library/metadata/tmdbm-603', 'FR')
        self.assertNotIn('contentRating', js['MediaContainer']['Metadata'][0])

    def test_movie_images(self):
        code, js = self.get('/tvdb/movies/library/metadata/tmdbm-603/images')
        types = [i['type'] for i in js['MediaContainer']['Image']]
        self.assertEqual(types, ['coverPoster', 'coverPoster', 'background',
                                 'clearLogo'])

    def test_a_tmdb_show_its_seasons_and_episodes(self):
        code, js = self.get('/tvdb/library/metadata/tmdbs-1396?'
                            'includeChildren=1')
        show = js['MediaContainer']['Metadata'][0]
        self.assertEqual((show['title'], show['contentRating'],
                          show['studio']), ('Breaking Bad', 'TV-MA', 'AMC'))
        self.assertEqual(show['Guid'], [{'id': 'imdb://tt0903747'},
                                        {'id': 'tmdb://1396'},
                                        {'id': 'tvdb://81189'}])
        self.assertEqual(show['Role'][0]['role'], 'Walter White')
        self.assertEqual([s['index'] for s in show['Children']['Metadata']],
                         [0, 1])
        code, js = self.get('/tvdb/library/metadata/tmdbs-1396-s1/children')
        eps = js['MediaContainer']['Metadata']
        self.assertEqual([(e['ratingKey'], e['index'], e['parentIndex'])
                          for e in eps],
                         [('tmdbs-1396-s1-e1', 1, 1), ('tmdbs-1396-s1-e2', 2, 1)])
        self.assertEqual(eps[0]['grandparentGuid'],
                         self.ID + '://show/tmdbs-1396')
        self.assertEqual(eps[0]['Director'][0]['tag'], 'Vince Gilligan')
        self.assertEqual(eps[0]['Role'][0]['role'], 'Krazy-8')
        self.assertEqual(eps[0]['thumb'],
                         'https://image.tmdb.org/t/p/original/e1.jpg')
        code, js = self.get('/tvdb/library/metadata/tmdbs-1396-s1-e2')
        self.assertEqual(js['MediaContainer']['Metadata'][0]['title'],
                         "Cat's in the Bag...")
        code, js = self.get('/tvdb/library/metadata/tmdbs-1396/grandchildren')
        self.assertEqual(js['MediaContainer']['totalSize'], 3)
        code, js = self.get('/tvdb/library/metadata/tmdbs-1396-s1/images')
        self.assertEqual(len(js['MediaContainer']['Image']), 2)

    def test_seasons_and_episodes_match_under_a_tmdb_show(self):
        parent = self.ID + '://show/tmdbs-1396'
        got = self.post('/tvdb', type=3, index=1, parentGuid=parent)
        self.assertEqual(got[0]['ratingKey'], 'tmdbs-1396-s1')
        got = self.post('/tvdb', type=4, index=2, parentIndex=1,
                        grandparentGuid=parent)
        self.assertEqual(got[0]['ratingKey'], 'tmdbs-1396-s1-e2')

    def test_an_item_on_tmdb_matches_back_to_it(self):
        got = self.post(type=1, title='The Matrix', year=1999,
                        guid=self.MID + '://movie/tmdbm-603')
        self.assertEqual((got[0]['ratingKey'], got[0]['score']),
                         ('tmdbm-603', 100))
        # ... but not when it doesn't fit the item any more.
        got = self.post(type=1, title='Something Else', year=2020,
                        guid=self.MID + '://movie/tmdbm-603')
        self.assertEqual(got, [])

    def test_keys_stay_on_their_own_provider(self):
        self.assertEqual(self.get('/tvdb/library/metadata/tmdbm-603')[0], 404)
        self.assertEqual(
            self.get('/tvdb/movies/library/metadata/tmdbs-1396')[0], 404)
        self.assertEqual(self.get('/tvdb/library/metadata/tmdbs-9')[0], 404)

    def test_tmdb_items_work_while_thetvdb_is_down(self):
        with mock.patch.object(tvdb, 'login', lambda: None):
            code, _ = self.get('/tvdb/movies/library/metadata/tmdbm-603')
        self.assertEqual(code, 200)

    # -- the key -----------------------------------------------------

    def test_a_read_access_token_goes_in_a_header(self):
        self.get('/tvdb/movies/library/metadata/tmdbm-603')
        path, params, headers = self.calls[0]
        self.assertEqual(headers.get('Authorization'), 'Bearer eyJtest')
        self.assertNotIn('api_key', params)

    def test_a_season_that_failed_is_not_left_out_of_the_episodes(self):
        # One season's call timing out used to answer with the other
        # seasons' episodes as if they were the whole show.
        import requests
        inner = self.tmdbmeta._session

        class Flaky(object):
            def get(self, url, **k):
                if url.endswith('/season/1'):
                    raise requests.ConnectTimeout('timed out')
                return inner.get(url, **k)
        path = '/tvdb/library/metadata/tmdbs-1396/grandchildren'
        with mock.patch.object(self.tmdbmeta, '_session', Flaky()):
            self.assertEqual(self.get(path)[0], 503)
        self.tmdbmeta._cache.clear()
        self.tmdbmeta._pause['until'] = 0.0
        status, body = self.get(path)
        self.assertEqual((status, body['MediaContainer']['totalSize']),
                         (200, 3))

    def test_a_season_match_is_503_when_tmdb_did_not_answer(self):
        import requests

        class Down(object):
            def get(self, url, **k):
                raise requests.ConnectTimeout('timed out')
        url = '/tvdb/library/metadata/matches'
        hints = {'type': 3, 'index': 1,
                 'parentGuid': self.ID + '://show/tmdbs-1396'}
        self.tmdbmeta._cache.clear()
        with mock.patch.object(self.tmdbmeta, '_session', Down()):
            self.assertEqual(self.client.post(url, json=hints).status_code,
                             503)
        # TMDB answering that the show has no such season is "no match".
        self.tmdbmeta._cache.clear()
        self.tmdbmeta._pause['until'] = 0.0
        got = self.client.post(url, json=dict(hints, index=9))
        self.assertEqual(got.status_code, 200)
        self.assertEqual(got.get_json()['MediaContainer']['Metadata'], [])

    def test_countries_are_names_the_way_thetvdbs_are(self):
        # Seen on the test container (2026-12-30): Breaking Bad from TMDB
        # tagged "US", where TheTVDB's items say "United States"; TMDB's
        # movies "United States of America". One country, three entries
        # in the library's filter.
        movie = self.tmdbmeta.movie_to_item(self.MATRIX, self.MID)
        self.assertEqual(movie['Country'], [{'tag': 'United States'}])
        made = [{'iso_3166_1': 'GB', 'name': 'United Kingdom'},
                {'iso_3166_1': 'US', 'name': 'United States of America'}]
        show = self.tmdbmeta.show_to_item(
            dict(self.BB, production_countries=made), self.ID)
        # Made in both, a US show: origin_country says which.
        self.assertEqual(show['Country'], [{'tag': 'United States'}])
        show = self.tmdbmeta.show_to_item(
            dict(self.BB, production_countries=made, origin_country=[]),
            self.ID)
        self.assertEqual(show['Country'], [{'tag': 'United Kingdom'},
                                           {'tag': 'United States'}])
        # With only a code to go on, no tag: never the code.
        self.assertNotIn('Country',
                         self.tmdbmeta.show_to_item(self.BB, self.ID))

    def test_tmdb_down_is_asked_once_not_by_every_call(self):
        # Each item asks TMDB several times for its extras (rating,
        # tagline, cast, reviews). With TMDB unreachable every one of
        # those waited out the timeout, on every item.
        import requests
        asked = []

        class Down(object):
            def get(self, url, **k):
                asked.append(url)
                raise requests.ConnectTimeout('timed out')
        self.tmdbmeta._cache.clear()
        with mock.patch.object(self.tmdbmeta, '_session', Down()):
            for path in ('tv/1396', 'tv/1396/season/1', 'movie/603'):
                self.assertIsNone(self.tmdbmeta.get(path))
                self.assertTrue(self.tmdbmeta.failed())
        self.assertEqual(len(asked), 1)
        self.assertGreater(self.tmdbmeta.busy_for(), 0)
        # Asked again once the pause is over, and nothing was remembered
        # as missing meanwhile.
        self.tmdbmeta._pause['until'] = 0.0
        self.assertEqual(self.tmdbmeta.get('movie/603')['title'],
                         'The Matrix')

    def test_cast_photos_come_back_after_tmdb_did_not_answer(self):
        # The cast fill kept "TMDB has no cast for this" for a day when
        # TMDB had only failed to answer.
        import requests
        from tvdb_provider import enrich, series
        waited = []

        class Down(object):
            def get(self, url, **k):
                waited.append(k.get('timeout'))
                raise requests.ConnectTimeout('timed out')
        self.paths['tv/1396/aggregate_credits'] = {'cast': [{
            'id': 17419, 'name': 'Bryan Cranston', 'profile_path': '/bc.jpg',
            'roles': [{'character': 'Walter White'}]}]}
        record = {'remoteIds': [{'id': '1396', 'type': 12}]}
        enrich._cache.clear()
        self.addCleanup(enrich._cache.clear)
        with mock.patch.multiple(series.config, tmdb_cast_fill=True):
            with mock.patch.object(self.tmdbmeta, '_session', Down()):
                roles = enrich.fill_cast('show', record,
                                         [{'tag': 'Bryan Cranston'}])
            self.assertNotIn('thumb', roles[0])
            # An extra: 10 seconds at most, not TVDB_TIMEOUT's 30.
            self.assertEqual(waited, [10])
            self.tmdbmeta._pause['until'] = 0.0
            roles = enrich.fill_cast('show', record,
                                     [{'tag': 'Bryan Cranston'}])
        self.assertEqual(roles[0].get('role'), 'Walter White')
        self.assertTrue(roles[0]['thumb'].endswith('/bc.jpg'))

    def test_a_v3_key_never_reaches_a_log_line(self):
        import logging
        import requests
        from tvdb_provider import series

        class Broken(object):
            def get(self, url, params=None, headers=None, timeout=None):
                full = requests.Request('GET', url, params=params).prepare()
                raise requests.ConnectionError('failed: %s' % full.url)
        with mock.patch.multiple(series.config, tmdb_key='abc123secret'), \
                mock.patch.object(self.tmdbmeta, '_session', Broken()), \
                self.assertLogs('tvdb_provider', level=logging.DEBUG) as logs:
            self.assertIsNone(self.tmdbmeta.get('movie/1'))
        self.assertNotIn('abc123secret', '\n'.join(logs.output))


class MovieTest(unittest.TestCase):
    """Movies from the same provider at the same address (type 1)."""

    # The Matrix as TheTVDB returned it on 2026-12-18, trimmed.
    MATRIX = {
        'id': 169, 'name': 'The Matrix', 'year': '1999', 'runtime': 136,
        'slug': 'the-matrix', 'originalCountry': 'usa',
        'originalLanguage': 'eng',
        'overview': 'Neo learns the truth.',
        'image': 'base-poster',
        'first_release': {'country': 'usa', 'date': '1999-03-31'},
        'releases': [{'country': 'global', 'date': '1999-04-08'},
                     {'country': 'usa', 'date': '1999-03-31'}],
        'contentRatings': [
            {'name': '15', 'country': 'gbr', 'contentType': 'movie'},
            {'name': 'R', 'country': 'usa', 'contentType': 'movie'}],
        'studios': [{'id': 29, 'name': 'Warner Bros. Pictures'}],
        'production_countries': [
            {'country': 'aus', 'name': 'Australia'},
            {'country': 'usa', 'name': 'United States of America'}],
        'genres': [{'name': 'Action'}, {'name': 'Science Fiction'}],
        'remoteIds': [
            {'id': 'tt0133093', 'type': 2, 'sourceName': 'IMDB'},
            {'id': 'http://www.warnerbros.com/matrix', 'type': 4},
            {'id': '603', 'type': 10, 'sourceName': 'TheMovieDB.com'},
            {'id': 'Q83495', 'type': 18, 'sourceName': 'Wikidata'}],
        'characters': [
            {'personName': 'Keanu Reeves', 'name': 'Neo',
             'peopleType': 'Actor', 'image': 'neo.jpg'},
            {'personName': 'Lana Wachowski', 'peopleType': 'Director'},
            {'personName': 'Lilly Wachowski', 'peopleType': 'Writer'}],
        'artworks': [
            {'type': 14, 'image': 'poster-en', 'language': 'eng',
             'score': 5},
            {'type': 14, 'image': 'poster-fr', 'language': 'fra',
             'score': 50},
            {'type': 15, 'image': 'background', 'language': None},
            {'type': 25, 'image': 'logo-en', 'language': 'eng'},
            {'type': 18, 'image': 'icon', 'language': None},
            {'type': 24, 'image': 'clearart', 'language': 'eng'},
            {'type': 13, 'image': 'actor-photo', 'language': None},
            {'type': 16, 'image': 'banner', 'language': 'eng'}],
    }
    ROW = {
        'id': 'movie-169', 'tvdb_id': '169', 'type': 'movie',
        'name': 'The Matrix', 'year': '1999', 'overview': 'Row overview',
        'image_url': 'row-poster',
        'remote_ids': [
            {'id': 'tt0133093', 'type': 2},
            {'id': '603', 'type': 10}],
    }
    OTHER = {'id': 'movie-555', 'tvdb_id': '555', 'type': 'movie',
             'name': 'The Matrix Revisited', 'year': '2001'}

    @classmethod
    def setUpClass(cls):
        cls.saved = {}
        cls.searches = []
        cls.remote = {}

        def search(query, year=None, kind='series'):
            cls.searches.append((query, year, kind))
            if kind != 'movie':
                return []
            if year and year != '1999':
                return []
            return [dict(cls.OTHER), dict(cls.ROW)]

        record = lambda mid: cls.MATRIX if str(mid) == '169' else None
        stubs = {
            'login': lambda: True,
            'search': search,
            'search_remote_id': lambda rid: list(cls.remote.get(rid, [])),
            'movie': record,
            'movie_extended': record,
            'movie_translation': lambda mid, lang:
                {'name': 'Matrix', 'overview': 'Neo erfährt die Wahrheit.'}
                if lang == 'deu' and str(mid) == '169' else None,
        }
        for fn, stub in stubs.items():
            cls.saved[fn] = getattr(tvdb, fn)
            setattr(tvdb, fn, stub)
        from tvdb_provider import app as app_mod, series
        cls.series = series
        cls.client = app_mod.create_app().test_client()

    @classmethod
    def tearDownClass(cls):
        for fn, original in cls.saved.items():
            setattr(tvdb, fn, original)

    def setUp(self):
        del self.searches[:]
        self.remote.clear()
        cfg = self.series.config
        patcher = mock.patch.multiple(
            cfg, movies=True, guid_imdb=True, guid_tmdb=True, guid_tvdb=True,
            match_by_id_hint=True, fanart_api_key='')
        patcher.start()
        self.addCleanup(patcher.stop)

    def match(self, auto=False, **hints):
        """A movie match request. Fix Match (manual) unless auto=True,
        so a test sees every result and its score."""
        hints.setdefault('type', 1)
        if not auto:
            hints.setdefault('manual', 1)
        resp = self.client.post('/tvdb/movies/library/metadata/matches',
                                json=hints)
        self.assertEqual(resp.status_code, 200)
        return resp.get_json()['MediaContainer']['Metadata']

    def movie(self, headers=None):
        resp = self.client.get('/tvdb/movies/library/metadata/movie-169',
                               headers=headers or {})
        self.assertEqual(resp.status_code, 200)
        return resp.get_json()['MediaContainer']['Metadata'][0]

    # ------------------------------------------------------------ manifest

    def test_movies_are_a_provider_of_their_own(self):
        # One provider declaring movies and TV could never be a secondary:
        # Plex refuses one whose types don't fit the primary's (Plex Movie
        # is movies only, Plex Series TV only). Seen 2026-12-18.
        movie = self.client.get('/tvdb/movies').get_json()['MediaProvider']
        self.assertEqual([t['type'] for t in movie['Types']], [1])
        self.assertEqual(movie['identifier'],
                         'tv.plex.agents.custom.tvdb.movies')
        self.assertEqual({t['Scheme'][0]['scheme'] for t in movie['Types']},
                         {'tv.plex.agents.custom.tvdb.movies'})
        tv = self.client.get('/tvdb').get_json()['MediaProvider']
        self.assertEqual([t['type'] for t in tv['Types']], [2, 3, 4])
        self.assertEqual(tv['identifier'], 'tv.plex.agents.custom.tvdb')

    def test_each_provider_answers_only_its_own_types(self):
        r = self.client.post('/tvdb/library/metadata/matches',
                             json={'type': 1, 'title': 'The Matrix',
                                   'manual': 1})
        self.assertEqual(r.get_json()['MediaContainer']['Metadata'], [])
        self.assertEqual(self.searches, [])
        r = self.client.get('/tvdb/library/metadata/movie-169')
        self.assertEqual(r.status_code, 404)
        r = self.client.get('/tvdb/movies/library/metadata/show-78874')
        self.assertEqual(r.status_code, 404)

    def test_movies_off_serves_tv_only(self):
        from tvdb_provider import app as app_mod
        with mock.patch.object(self.series.config, 'movies', False):
            client = app_mod.create_app().test_client()
        self.assertEqual(client.get('/tvdb/movies').status_code, 404)
        tv = client.get('/tvdb').get_json()['MediaProvider']
        self.assertEqual([t['type'] for t in tv['Types']], [2, 3, 4])

    def test_setting_defaults_on(self):
        self.assertTrue(reload_config(TVDB_MOVIES=None).config.movies)
        self.assertFalse(reload_config(TVDB_MOVIES='false').config.movies)

    # ------------------------------------------------------------ matching

    def test_title_search_asks_for_movies_and_ranks_the_exact_name(self):
        found = self.match(title='The Matrix', year=1999)
        self.assertEqual(self.searches[0], ('The Matrix', '1999', 'movie'))
        self.assertEqual(found[0]['ratingKey'], 'movie-169')
        self.assertEqual(found[0]['type'], 'movie')
        self.assertEqual(found[0]['guid'],
                         'tv.plex.agents.custom.tvdb.movies://movie/movie-169')
        self.assertEqual([g['id'] for g in found[0]['Guid']],
                         ['imdb://tt0133093', 'tmdb://603', 'tvdb://169'])
        self.assertEqual(found[0]['year'], 1999)
        self.assertGreater(found[0]['score'], found[1]['score'])

    def test_a_wrong_year_is_dropped_and_the_title_tried_again(self):
        found = self.match(title='The Matrix', year=2005)
        # The asked year, the years either side, then no year; a film
        # six years out is still offered when nothing closer exists.
        self.assertEqual([s[1] for s in self.searches],
                         ['2005', '2004', '2006', None])
        self.assertEqual(found[0]['ratingKey'], 'movie-169')

    def search_table(self, table):
        """tvdb.search answering from {(query, year): rows}."""
        def search(query, year=None, kind='series'):
            self.searches.append((query, year, kind))
            return [dict(r) for r in table.get((query, year), [])]
        patcher = mock.patch.object(tvdb, 'search', search)
        patcher.start()
        self.addCleanup(patcher.stop)

    def row(self, ident, name, year, **extra):
        return dict({'tvdb_id': str(ident), 'id': 'movie-%s' % ident,
                     'type': 'movie', 'name': name, 'year': str(year)},
                    **extra)

    def test_year_one_off_finds_the_named_film_not_the_asked_years_fuzz(self):
        # Seen live: Plex has House as 1985, TheTVDB as 1986, and the
        # 1985 search fills up with other films ("Vegetable House").
        self.search_table({
            ('House', '1985'): [self.row(259350, 'Vegetable House', 1985)],
            ('House', '1984'): [],
            ('House', '1986'): [self.row(4852, 'House', 1986)],
        })
        found = self.match(title='House', year=1985)
        self.assertEqual([m['ratingKey'] for m in found],
                         ['movie-4852', 'movie-259350'])

    def test_year_one_off_by_translation(self):
        # Parasite is "기생충" on TheTVDB, found through its translation.
        self.search_table({
            ('Parasite', '2020'): [self.row(137882, 'Rebuilding Paradise',
                                            2020)],
            ('Parasite', '2019'): [self.row(
                41517, '기생충', 2019, translations={'eng': 'Parasite'})],
        })
        found = self.match(title='Parasite', year=2020)
        self.assertEqual(found[0]['ratingKey'], 'movie-41517')

    def test_the_asked_year_wins_when_it_has_the_film(self):
        self.search_table({
            ('Dune', '1984'): [self.row(1406, 'Dune', 1984)],
        })
        found = self.match(title='Dune', year=1984)
        self.assertEqual(found[0]['ratingKey'], 'movie-1406')
        self.assertEqual(len(self.searches), 1)

    def test_long_title_found_by_its_last_piece(self):
        self.search_table({
            ('The Force Awakens', None): [
                self.row(213, 'Star Wars: The Force Awakens', 2015),
                self.row(999, 'The Force Awakens Documentary', 2009)],
        })
        found = self.match(
            title='Star Wars: Episode VII - The Force Awakens', year=2015)
        self.assertEqual([m['ratingKey'] for m in found], ['movie-213'])
        self.assertNotIn(('Episode VII', None, 'movie'), self.searches)

    def test_pieces_only_when_the_full_title_finds_nothing(self):
        self.search_table({
            ('Alien: Covenant', None): [self.row(5, 'Alien: Covenant', 2017)],
            ('Covenant', None): [self.row(6, 'Covenant', 2017)],
        })
        found = self.match(title='Alien: Covenant')
        self.assertEqual(found[0]['ratingKey'], 'movie-5')
        self.assertEqual([s[0] for s in self.searches], ['Alien: Covenant'])

    def test_full_title_finding_nothing_is_tried_shorter(self):
        # Seen live: TheTVDB has no results for the whole title but finds
        # the film with its last word dropped.
        name = "The Girl Who Kicked the Hornet's Nest"
        self.search_table({
            ("The Girl Who Kicked the Hornet's", None): [
                self.row(1987, name, 2009)],
            ('The Girl Who Kicked the', None): [
                self.row(1987, name, 2009), self.row(5, 'Other', 2009)],
        })
        found = self.match(title=name, year=2009)
        self.assertEqual([m['ratingKey'] for m in found], ['movie-1987'])

    def test_shorter_title_keeps_only_the_whole_name(self):
        self.search_table({
            ('Hornet Nest Movie', None): [],
            ('Hornet Nest', None): [self.row(66449, "Hornet's Nest", 2012)],
        })
        self.assertEqual(self.match(title='Hornet Nest Movie Here'), [])

    def test_no_year_on_tvdb_beats_a_translation_years_off(self):
        self.search_table({
            ('Ghost Game', '2024'): [],
            ('Ghost Game', '2023'): [],
            ('Ghost Game', '2025'): [],
            ('Ghost Game', None): [
                self.row(333862, 'เกมเซ่นผี', 2020,
                         translations={'eng': 'Ghost Game'}),
                self.row(368318, 'Ghost Game', '')],
        })
        found = self.match(title='Ghost Game', year=2024)
        self.assertEqual(found[0]['ratingKey'], 'movie-368318')

    def scores(self, found):
        return [(m['ratingKey'], m['score']) for m in found]

    def test_a_film_tvdb_lacks_is_only_a_guess_below_auto_match(self):
        # Seen live: "Mister Sleep" (2024) isn't on TheTVDB and the search
        # offered Sleepy Hollow at 100, which Plex would have applied.
        self.search_table({
            ('Mister Sleep', '2024'): [],
            ('Mister Sleep', None): [self.row(1403, 'Sleepy Hollow', 1999),
                                     self.row(7, 'Mr. Sleep Tight', 2010)],
        })
        found = self.match(title='Mister Sleep', year=2024)
        # The nearer year first, both guesses.
        self.assertEqual(self.scores(found),
                         [('movie-7', 50), ('movie-1403', 48)])

    def test_same_name_years_off_is_below_auto_match(self):
        # From the Dark (2020) isn't on TheTVDB; the 2014 film is.
        self.search_table({
            ('From the Dark', None): [self.row(15952, 'From the Dark',
                                               2014)],
        })
        found = self.match(title='From the Dark', year=2020)
        self.assertEqual(self.scores(found), [('movie-15952', 60)])

    def test_scores_by_how_sure_the_match_is(self):
        self.search_table({
            ('Ghost Game', '2024'): [self.row(9, 'Ghost Gamer', 2024)],
            ('Ghost Game', '2023'): [],
            ('Ghost Game', '2025'): [],
            ('Ghost Game', None): [self.row(368318, 'Ghost Game', '')],
        })
        found = self.match(title='Ghost Game', year=2024)
        self.assertEqual(self.scores(found),
                         [('movie-368318', 75), ('movie-9', 50)])

    def test_named_within_a_year_is_sure(self):
        found = self.match(title='The Matrix', year=1999)
        self.assertEqual(self.scores(found),
                         [('movie-169', 100), ('movie-555', 50)])

    def test_a_piece_of_a_long_title_is_trusted(self):
        self.search_table({
            ('The Force Awakens', None): [
                self.row(213, 'Star Wars: The Force Awakens', 2015)],
        })
        found = self.match(
            title='Star Wars: Episode VII - The Force Awakens', year=2015)
        self.assertEqual(self.scores(found), [('movie-213', 100)])

    def test_scores_never_rise_down_the_list(self):
        from tvdb_provider.series import match_scores
        rows = [{'name': 'Dune', 'year': str(y)} for y in range(1980, 2000)]
        rows += [{'name': 'Other', 'year': '1990'},
                 {'name': 'Dune', 'year': ''}]
        scores = match_scores(rows, 'Dune', None)
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertEqual(scores[0], 100)
        self.assertTrue(all(sc >= 82 for sc in scores[:20]))
        self.assertLessEqual(scores[20], 50)

    def test_a_slash_in_a_title_is_not_a_path(self):
        # "Self/less" was cut at the slash and searched as "less", which
        # found a film called Less and put it at auto-match level.
        self.search_table({
            ('Self/less', '2015'): [self.row(1262, 'Self/less', 2015)],
            ('less', '2015'): [self.row(1, 'Less', 2015)],
        })
        found = self.match(title='Self/less', year=2015)
        self.assertEqual(self.scores(found), [('movie-1262', 100)])
        self.assertEqual(mapping.clean_title('Self/less'), 'Self/less')
        self.assertEqual(mapping.clean_title('Love/Hate'), 'Love/Hate')
        for path, want in (('/tv/Firefly/Serenity.mkv', 'Serenity'),
                           ('C:\\tv\\Firefly', 'Firefly'),
                           ('Firefly/x.mkv', 'x')):
            self.assertEqual(mapping.clean_title(path), want, path)

    def test_every_piece_must_be_in_the_name(self):
        # "Marine: Earning the Title" searched as "Marine" found Marine
        # Life (2000) and trusted it.
        self.search_table({
            ('Earning the Title', None): [],
            ('Marine', None): [self.row(118476, 'Marine Life', 2000)],
        })
        self.assertEqual(
            self.match(title='Marine: Earning the Title', year=1999), [])

    def test_automatic_match_gets_only_sure_results(self):
        # Seen in a real refresh: Plex applied a 50. "Yellow Mirror" (2026)
        # isn't on TheTVDB and became a 1984 film.
        self.search_table({
            ('Yellow Mirror', None): [self.row(205411, 'Dorian Gray im '
                                               'Spiegel der Boulevardpresse',
                                               1984)],
        })
        self.assertEqual(self.match(auto=True, title='Yellow Mirror',
                                    year=2026), [])
        self.assertEqual(
            self.scores(self.match(title='Yellow Mirror', year=2026)),
            [('movie-205411', 50)])

    def test_automatic_match_drops_the_unsure_keeps_the_sure(self):
        found = self.match(auto=True, title='The Matrix', year=1999)
        self.assertEqual(self.scores(found), [('movie-169', 100)])
        for score in (75, 60):
            self.search_table({
                ('Ghost Game', '2024'): [], ('Ghost Game', '2023'): [],
                ('Ghost Game', '2025'): [],
                ('Ghost Game', None): [self.row(1, 'Ghost Game',
                                                '' if score == 75 else 2010)],
            })
            self.assertEqual(self.match(auto=True, title='Ghost Game',
                                        year=2024), [], score)

    def test_an_id_match_is_sure_either_way(self):
        found = self.match(auto=True, title='The Matrix {tvdb-169}')
        self.assertEqual(self.scores(found), [('movie-169', 100)])

    def test_manual_flag_spellings(self):
        for flag in (1, '1', True, 'true'):
            found = self.match(title='The Matrix', year=1999, manual=flag)
            self.assertEqual(len(found), 2, flag)

    def test_title_from_the_file_when_plex_sends_none(self):
        from tvdb_provider import movies
        cases = {
            '/movies/Blade Runner (1982)/Blade.Runner.1982.1080p.mkv':
                'Blade Runner',
            '/dl/Blade.Runner.1982.1080p.BluRay.x264.mkv': 'Blade Runner',
            '/dl/The.Thing.2011.REPACK.720p.WEB-DL.mkv': 'The Thing',
            '/dl/1917.2019.2160p.UHD.mkv': '1917',
            'Heat.mkv': 'Heat',
        }
        for path, want in cases.items():
            self.assertEqual(movies.query_from_file(path), want, path)

    def test_imdb_guid_picks_the_movie_row_not_the_series_row(self):
        # /search/remoteid answers with series and movies alike.
        self.remote['tt0133093'] = [{'series': {'id': 77013}},
                                    {'movie': {'id': 169}}]
        found = self.match(title='Matrix', year=1999,
                           guid='com.plexapp.agents.imdb://tt0133093?lang=en')
        self.assertEqual([m['ratingKey'] for m in found], ['movie-169'])
        self.assertEqual(found[0]['score'], 100)
        self.assertEqual(self.searches, [])

    def test_tmdb_id_with_only_a_series_row_is_no_id_match(self):
        self.remote['603'] = [{'series': {'id': 77013}}]
        found = self.match(title='The Matrix', guid='tmdb://603')
        self.assertTrue(self.searches)
        self.assertEqual(found[0]['ratingKey'], 'movie-169')

    def test_a_wrong_match_left_on_the_item_does_not_come_back(self):
        # Seen live: "Yellow Mirror" (2026) had been matched to a 1984
        # film. After Unmatch, and after picking the right film under
        # another agent, Plex still sent that film's IMDb id with every
        # match, and it came straight back at 100.
        self.remote['tt0133093'] = [{'movie': {'id': 169}}]
        for hints in ({'guid': 'imdb://tt0133093'},
                      {'guid': 'tv.plex.agents.custom.tvdb.movies://movie/movie-169'},
                      {'guid': 'tvdb://169'}):
            found = self.match(auto=True, title='Yellow Mirror', year=2026,
                               **hints)
            self.assertEqual(found, [], hints)
        self.assertEqual({s[0] for s in self.searches}, {'Yellow Mirror'})

    def test_an_id_on_the_item_fits_by_name_when_plex_has_no_year(self):
        self.remote['tt0133093'] = [{'movie': {'id': 169}}]
        found = self.match(auto=True, title='The Matrix',
                           guid='imdb://tt0133093')
        self.assertEqual(self.scores(found), [('movie-169', 100)])
        self.assertEqual(self.match(auto=True, title='Yellow Mirror',
                                    guid='imdb://tt0133093'), [])

    def test_a_folder_id_is_trusted_whatever_the_year(self):
        found = self.match(auto=True, title='Yellow Mirror {tvdb-169}',
                           year=2026)
        self.assertEqual(self.scores(found), [('movie-169', 100)])

    def test_tvdb_hint_in_the_folder_name(self):
        found = self.match(title='The Matrix {tvdb-169}')
        self.assertEqual([m['ratingKey'] for m in found], ['movie-169'])
        self.assertEqual(self.searches, [])

    def test_own_guid_rematches_by_id(self):
        found = self.match(
            title='The Matrix',
            guid='tv.plex.agents.custom.tvdb.movies://movie/movie-169')
        self.assertEqual([m['ratingKey'] for m in found], ['movie-169'])

    def test_id_hints_off_searches_the_title(self):
        with mock.patch.object(self.series.config, 'match_by_id_hint',
                               False):
            self.match(title='The Matrix {tvdb-169}')
        self.assertEqual(self.searches[0][0], 'The Matrix')

    def test_show_matches_are_unchanged(self):
        # A type 2 match on the TV provider still searches series only.
        self.client.post('/tvdb/library/metadata/matches',
                         json={'type': 2, 'title': 'The Matrix'})
        self.assertEqual({s[2] for s in self.searches}, {'series'})

    # ------------------------------------------------------------ metadata

    def test_movie_document(self):
        m = self.movie()
        self.assertEqual(m['ratingKey'], 'movie-169')
        self.assertEqual(m['type'], 'movie')
        self.assertEqual(m['title'], 'The Matrix')
        self.assertNotIn('originalTitle', m)
        self.assertEqual(m['year'], 1999)
        self.assertEqual(m['originallyAvailableAt'], '1999-03-31')
        self.assertEqual(m['duration'], 136 * 60000)
        self.assertEqual(m['contentRating'], 'R')
        self.assertEqual(m['studio'], 'Warner Bros. Pictures')
        self.assertEqual([g['tag'] for g in m['Genre']],
                         ['Action', 'Science Fiction'])
        self.assertEqual([c['tag'] for c in m['Country']],
                         ['Australia', 'United States'])
        self.assertEqual(m['Role'][0]['tag'], 'Keanu Reeves')
        self.assertEqual(m['Role'][0]['role'], 'Neo')
        self.assertEqual([d['tag'] for d in m['Director']], ['Lana Wachowski'])
        self.assertEqual([w['tag'] for w in m['Writer']], ['Lilly Wachowski'])
        self.assertEqual([g['id'] for g in m['Guid']],
                         ['imdb://tt0133093', 'tmdb://603', 'tvdb://169'])

    def test_movie_art_uses_the_movie_types(self):
        m = self.movie()
        pairs = [(i['type'], i['url']) for i in m['Image']]
        self.assertEqual(pairs[0], ('coverPoster', 'poster-en'))
        self.assertIn(('background', 'background'), pairs)
        self.assertIn(('clearLogo', 'logo-en'), pairs)
        self.assertIn(('backgroundSquare', 'icon'), pairs)
        urls = {u for _, u in pairs}
        for dropped in ('clearart', 'actor-photo', 'banner', 'poster-fr'):
            self.assertNotIn(dropped, urls)
        self.assertEqual(m['thumb'], 'poster-en')
        self.assertEqual(m['art'], 'background')
        resp = self.client.get('/tvdb/movies/library/metadata/movie-169/images')
        self.assertEqual(
            [(i['type'], i['url'])
             for i in resp.get_json()['MediaContainer']['Image']], pairs)

    def test_german_library_gets_the_translation(self):
        m = self.movie({'X-Plex-Language': 'de'})
        self.assertEqual(m['title'], 'Matrix')
        self.assertEqual(m['originalTitle'], 'The Matrix')
        self.assertEqual(m['summary'], 'Neo erfährt die Wahrheit.')

    def test_library_country_picks_the_rating(self):
        m = self.movie({'X-Plex-Country': 'GB'})
        self.assertEqual(m['contentRating'], 'gb/15')

    def test_tmdb_tv_id_is_never_a_movie_guid(self):
        record = dict(self.MATRIX, remoteIds=[{'id': '603', 'type': 12}])
        from tvdb_provider import movies
        self.assertEqual([g['id'] for g in
                          movies.remote_guids(169, record)], ['tvdb://169'])

    def test_unknown_movie_is_404_and_has_no_children(self):
        resp = self.client.get('/tvdb/movies/library/metadata/movie-999')
        self.assertEqual(resp.status_code, 404)
        resp = self.client.get('/tvdb/movies/library/metadata/movie-169/children')
        self.assertEqual(resp.get_json()['MediaContainer']['Metadata'], [])
        resp = self.client.get('/tvdb/movies/library/metadata/movie-abc')
        self.assertEqual(resp.status_code, 404)

    def test_fanart_movie_art_comes_after_tvdb_by_tmdb_id(self):
        from tvdb_provider import fanart
        calls = []

        def get(key):
            calls.append(key)
            return {'movieposter': [{'url': 'fa-poster', 'lang': 'en',
                                     'likes': '3'}],
                    'hdmovielogo': [{'url': 'fa-logo', 'lang': 'en'}]}
        with mock.patch.object(fanart, '_get', get), \
                mock.patch.object(fanart.config, 'fanart_api_key', 'k'):
            m = self.movie()
        self.assertEqual(calls, ['movies/603'])
        posters = [i['url'] for i in m['Image'] if i['type'] == 'coverPoster']
        self.assertEqual(posters[0], 'poster-en')
        self.assertIn('fa-poster', posters)
        self.assertIn(('clearLogo', 'fa-logo'),
                      [(i['type'], i['url']) for i in m['Image']])

    def test_fanart_falls_back_to_the_imdb_id(self):
        from tvdb_provider import fanart
        calls = []

        def get(key):
            calls.append(key)
            return {}
        with mock.patch.object(fanart, '_get', get), \
                mock.patch.object(fanart.config, 'fanart_api_key', 'k'):
            self.movie()
        self.assertEqual(calls, ['movies/603', 'movies/tt0133093'])


class PlexFallbackTest(unittest.TestCase):
    """Fix Match can pick Plex's own data for titles TheTVDB doesn't have,
    and such an item is then served through this provider."""

    ID = 'tv.plex.agents.custom.tvdb'
    MID = 'tv.plex.agents.custom.tvdb.movies'
    MOVIE_KEY = '6a556817f2b72cb524f83c4c'
    SHOW_KEY = '5d9c086c7d06d9001ffd27aa'
    SEASON_KEY = '5d9c09de08fddd001f2afb4c'
    EP_KEY = '5d9c127e4eefaa001f6449c2'

    class Resp(object):
        def __init__(self, status, body):
            self.status_code, self.body = status, body

        def json(self):
            return self.body

    def setUp(self):
        from tvdb_provider import app as app_mod, plexmeta, series
        self.plexmeta = plexmeta
        self.calls, self.headers, self.post_params = [], [], []
        test = self

        class Session(object):
            def get(self, url, params=None, headers=None, timeout=None):
                test.calls.append(('GET', url, dict(params or {})))
                test.headers.append(dict(headers or {}))
                return test.answer_get(url, params or {})

            def post(self, url, params=None, json=None, headers=None,
                     timeout=None):
                test.calls.append(('POST', url, dict(json or {})))
                test.headers.append(dict(headers or {}))
                test.post_params.append(dict(params or {}))
                return test.answer_post(json or {})
        patches = [
            mock.patch.object(plexmeta, '_session', Session()),
            mock.patch.multiple(series.config, plex_token='tok',
                                plex_fallback=True, movies=True,
                                match_by_id_hint=True),
            mock.patch.object(tvdb, 'login', lambda: True),
            mock.patch.object(tvdb, 'search',
                              lambda q, year=None, kind='series': []),
            mock.patch.object(tvdb, 'search_remote_id', lambda rid: []),
            mock.patch.object(tvdb, 'series_gone', lambda sid: False),
            mock.patch.object(tvdb, 'movie_gone', lambda mid: False),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.client = app_mod.create_app().test_client()

    def movie(self):
        return {'ratingKey': self.MOVIE_KEY, 'type': 'movie',
                'key': '/library/metadata/%s' % self.MOVIE_KEY,
                'guid': 'plex://movie/%s' % self.MOVIE_KEY,
                'title': 'Yellow Mirror', 'year': 2026, 'summary': 'Homer.',
                'Guid': [{'id': 'tmdb://1729723'}],
                'Similar': [{'tag': 'x'}], 'userState': True}

    def answer_post(self, body):
        if body.get('type') == 1 and body.get('title') == 'Yellow Mirror':
            return self.Resp(200, {'MediaContainer': {
                'identifier': 'tv.plex.provider.metadata',
                'Metadata': [self.movie()]}})
        if body.get('type') == 3:
            return self.Resp(200, {'MediaContainer': {'Metadata': [{
                'ratingKey': self.SEASON_KEY, 'type': 'season', 'index': 1,
                'guid': 'plex://season/%s' % self.SEASON_KEY,
                'parentRatingKey': self.SHOW_KEY,
                'parentKey': '/library/metadata/%s' % self.SHOW_KEY,
                'parentGuid': 'plex://show/%s' % self.SHOW_KEY,
                'Children': {'size': 1, 'Metadata': [{
                    'ratingKey': self.EP_KEY, 'type': 'episode',
                    'guid': 'plex://episode/%s' % self.EP_KEY,
                    'parentRatingKey': self.SEASON_KEY,
                    'grandparentRatingKey': self.SHOW_KEY,
                    'grandparentKey': '/library/metadata/%s' % self.SHOW_KEY,
                    'index': 1, 'title': 'The Train Job'}]}}]}})
        return self.Resp(200, {'MediaContainer': {'Metadata': []}})

    def answer_get(self, url, params):
        if url.endswith('/library/metadata/%s' % self.MOVIE_KEY):
            return self.Resp(200, {'MediaContainer': {
                'identifier': 'tv.plex.provider.metadata',
                'librarySectionID': 'home', 'Metadata': [self.movie()]}})
        if url.endswith('/images') and 'X-Plex-Token' not in params:
            return self.Resp(401, {})
        if url.endswith('/children'):
            return self.Resp(200, {'MediaContainer': {'size': 1, 'Metadata': [
                {'ratingKey': self.SEASON_KEY,
                 'key': '/library/metadata/%s/children' % self.SEASON_KEY,
                 'parentRatingKey': self.SHOW_KEY}]}})
        return self.Resp(404, {})

    def post(self, **hints):
        path = '/tvdb/movies' if hints.get('type') == 1 else '/tvdb'
        r = self.client.post(path + '/library/metadata/matches', json=hints)
        self.assertEqual(r.status_code, 200)
        return r.get_json()['MediaContainer']['Metadata']

    def test_fix_match_lists_plex_results_after_tvdbs(self):
        found = self.post(type=1, title='Yellow Mirror', year=2026, manual=1)
        self.assertEqual(len(found), 1)
        m = found[0]
        self.assertEqual(m['ratingKey'], 'plex-' + self.MOVIE_KEY)
        self.assertEqual(m['guid'], '%s://movie/plex-%s'
                         % (self.MID, self.MOVIE_KEY))
        self.assertEqual(m['key'], '/library/metadata/plex-' + self.MOVIE_KEY)
        self.assertTrue(m['summary'].startswith('[From Plex]'))
        self.assertEqual(m['score'], 81)
        self.assertNotIn('Similar', m)
        self.assertEqual(m['Guid'], [{'id': 'tmdb://1729723'}])
        body = [c for c in self.calls if c[0] == 'POST'][0][2]
        self.assertEqual(body, {'type': 1, 'title': 'Yellow Mirror',
                                'year': 2026, 'manual': 1})

    def test_plex_named_result_lists_above_tvdbs_guess(self):
        # Seen live: TheTVDB's 1984 guess (50) above Plex's exact "Yellow
        # Mirror" (2026).
        rows = [{'tvdb_id': '205411', 'name': 'Dorian Gray', 'year': '1984'}]
        with mock.patch.object(tvdb, 'search',
                               lambda q, year=None, kind='series': rows):
            found = self.post(type=1, title='Yellow Mirror', year=2026,
                              manual=1)
        self.assertEqual([(m['ratingKey'], m['score']) for m in found],
                         [('plex-' + self.MOVIE_KEY, 81), ('movie-205411', 50)])

    def test_no_plex_results_when_tvdb_has_a_sure_match(self):
        # Seen live: Fix Match for "Code 3" (2025) listed TheTVDB's film at
        # 100 and a different "Code 3" from Plex at 81. A title TheTVDB
        # has is never offered from Plex.
        rows = [{'tvdb_id': '9', 'name': 'Yellow Mirror', 'year': '2026'}]
        with mock.patch.object(tvdb, 'search',
                               lambda q, year=None, kind='series': rows):
            found = self.post(type=1, title='Yellow Mirror', year=2026,
                              manual=1)
        self.assertEqual([m['ratingKey'] for m in found], ['movie-9'])
        self.assertEqual([c for c in self.calls if c[0] == 'POST'], [])

    def test_plex_results_when_tvdb_has_only_unsure_ones(self):
        for year in ('2010', ''):
            rows = [{'tvdb_id': '9', 'name': 'Yellow Mirror', 'year': year}]
            with mock.patch.object(tvdb, 'search',
                                   lambda q, year=None, kind='series': rows):
                found = self.post(type=1, title='Yellow Mirror', year=2026,
                                  manual=1)
            self.assertIn('plex-' + self.MOVIE_KEY,
                          [m['ratingKey'] for m in found], year)

    def test_automatic_match_never_uses_plex(self):
        self.assertEqual(self.post(type=1, title='Yellow Mirror',
                                   year=2026), [])
        self.assertEqual(self.calls, [])

    def test_leftover_ids_are_not_sent_to_plex(self):
        self.post(type=1, title='Yellow Mirror', year=2026, manual=1,
                  guid='imdb://tt0087167')
        body = [c for c in self.calls if c[0] == 'POST'][0][2]
        self.assertNotIn('guid', body)

    def test_no_token_no_plex_results(self):
        with mock.patch.object(self.plexmeta.config, 'plex_token', ''):
            self.assertEqual(self.post(type=1, title='Yellow Mirror',
                                       year=2026, manual=1), [])
        with mock.patch.object(self.plexmeta.config, 'plex_fallback', False):
            self.assertEqual(self.post(type=1, title='Yellow Mirror',
                                       year=2026, manual=1), [])
        self.assertEqual(self.calls, [])

    def test_a_plex_item_is_served_from_plex(self):
        r = self.client.get('/tvdb/library/metadata/plex-%s?X-Plex-Language='
                            'en-US' % self.MOVIE_KEY)
        self.assertEqual(r.status_code, 200)
        mc = r.get_json()['MediaContainer']
        self.assertEqual(mc['identifier'], self.ID)
        self.assertNotIn('librarySectionID', mc)
        self.assertEqual(mc['Metadata'][0]['ratingKey'],
                         'plex-' + self.MOVIE_KEY)
        # The token goes in a header, never in the URL.
        self.assertEqual(self.calls[0][2], {'X-Plex-Language': 'en-US'})
        self.assertEqual(self.headers[0].get('X-Plex-Token'), 'tok')

    def test_children_keys_point_back_here(self):
        r = self.client.get('/tvdb/library/metadata/plex-%s/children'
                            % self.SHOW_KEY)
        season = r.get_json()['MediaContainer']['Metadata'][0]
        self.assertEqual(season['ratingKey'], 'plex-' + self.SEASON_KEY)
        self.assertEqual(season['key'], '/library/metadata/plex-%s/children'
                         % self.SEASON_KEY)
        self.assertEqual(season['parentRatingKey'], 'plex-' + self.SHOW_KEY)

    def test_images_without_a_token_are_empty_not_an_error(self):
        with mock.patch.object(self.plexmeta.config, 'plex_token', ''):
            r = self.client.get('/tvdb/library/metadata/plex-%s/images'
                                % self.MOVIE_KEY)
        self.assertEqual(r.status_code, 200)

    def test_unknown_plex_item_is_404(self):
        r = self.client.get('/tvdb/library/metadata/plex-%s'
                            % ('0' * 24))
        self.assertEqual(r.status_code, 404)

    def test_season_of_a_plex_show_comes_from_plex(self):
        found = self.post(type=3, index=1, includeChildren=1,
                          parentGuid='%s://show/plex-%s'
                          % (self.ID, self.SHOW_KEY))
        body = [c for c in self.calls if c[0] == 'POST'][0][2]
        self.assertEqual(body['parentGuid'], 'plex://show/' + self.SHOW_KEY)
        season = found[0]
        self.assertEqual(season['ratingKey'], 'plex-' + self.SEASON_KEY)
        self.assertEqual(season['parentGuid'], '%s://show/plex-%s'
                         % (self.ID, self.SHOW_KEY))
        ep = season['Children']['Metadata'][0]
        self.assertEqual(ep['guid'], '%s://episode/plex-%s'
                         % (self.ID, self.EP_KEY))
        self.assertEqual(ep['grandparentKey'],
                         '/library/metadata/plex-' + self.SHOW_KEY)

    def test_rematch_by_our_plex_guid_if_it_fits(self):
        guid = '%s://movie/plex-%s' % (self.MID, self.MOVIE_KEY)
        found = self.post(type=1, title='Yellow Mirror', year=2026,
                          guid=guid)
        self.assertEqual([(m['ratingKey'], m['score']) for m in found],
                         [('plex-' + self.MOVIE_KEY, 100)])
        self.assertEqual(self.post(type=1, title='The Matrix', year=1999,
                                   guid=guid), [])

    def test_a_season_match_is_503_when_plex_did_not_answer(self):
        # Plex's service failing used to be an empty match, which left
        # the season of a show matched through Plex unmatched for good.
        self.answer_post = lambda body: self.Resp(500, {})
        got = self.client.post('/tvdb/library/metadata/matches', json={
            'type': 3, 'index': 1,
            'parentGuid': '%s://show/plex-%s' % (self.ID, self.SHOW_KEY)})
        self.assertEqual(got.status_code, 503)
        # Plex answering with no such season is still "no match".
        self.answer_post = lambda body: self.Resp(
            200, {'MediaContainer': {'Metadata': []}})
        self.assertEqual(self.post(
            type=3, index=9,
            parentGuid='%s://show/plex-%s' % (self.ID, self.SHOW_KEY)), [])

    def test_the_token_is_never_in_a_url_or_a_log_line(self):
        import logging
        import requests

        class Broken(object):
            def get(self, url, params=None, headers=None, timeout=None):
                full = requests.Request('GET', url, params=params).prepare()
                raise requests.ConnectionError('failed: %s' % full.url)

            def post(self, url, params=None, json=None, headers=None,
                     timeout=None):
                full = requests.Request('POST', url, params=params).prepare()
                raise requests.ConnectionError('failed: %s' % full.url)
        with mock.patch.object(self.plexmeta, '_session', Broken()), \
                self.assertLogs('tvdb_provider', level=logging.DEBUG) as logs:
            self.assertEqual(self.plexmeta.get('/library/metadata/x',
                                               {'X-Plex-Token': 'other'}),
                             (503, None))
            self.assertEqual(self.plexmeta.match(
                {'type': 1, 'title': 'Yellow Mirror'}, self.MID), [])
        text = '\n'.join(logs.output)
        self.assertNotIn('tok', text.replace('Token', ''))
        self.assertNotIn('other', text)

    def test_a_refused_token_is_a_warning_once(self):
        import logging
        self.plexmeta._warned.clear()
        self.answer_post = lambda body: self.Resp(401, {})
        with self.assertLogs('tvdb_provider.plexmeta', level=logging.INFO) \
                as logs:
            self.plexmeta.match({'type': 1, 'title': 'A'}, self.MID)
            self.plexmeta.match({'type': 1, 'title': 'B'}, self.MID)
        warnings = [line for line in logs.output
                    if line.startswith('WARNING')]
        self.assertEqual(len(warnings), 1)
        self.assertEqual(self.post_params, [{}, {}])


class SeasonTitleTest(unittest.TestCase):
    """Season names and summaries from TheTVDB (TVDB_SEASON_TITLES).

    American Horror Story's shape on 2026-12-27: each season row carries
    its English name, the season record lists the languages it has text
    in (one comma-joined string), and its own overview is empty, so the
    summary is only in the translations.
    """
    SERIES = {
        'id': 250487, 'name': 'American Horror Story',
        'originalLanguage': 'eng', 'firstAired': '2011-10-05',
        'seasons': [
            {'id': 549348, 'number': 0, 'name': None,
             'type': {'id': 1, 'type': 'official', 'name': 'Aired Order'}},
            {'id': 471302, 'number': 1, 'name': 'Murder House',
             'type': {'id': 1, 'type': 'official', 'name': 'Aired Order'}},
            {'id': 497727, 'number': 2, 'name': 'Asylum',
             'type': {'id': 1, 'type': 'official', 'name': 'Aired Order'}},
            {'id': 900003, 'number': 3, 'name': None,
             'type': {'id': 1, 'type': 'official', 'name': 'Aired Order'}},
            {'id': 900101, 'number': 1, 'name': 'DVD One',
             'type': {'id': 2, 'type': 'dvd', 'name': 'DVD Order'}},
        ],
    }
    # A Japanese show: its base season name is in Japanese.
    ANIME = {
        'id': 600, 'name': 'Anime', 'originalLanguage': 'jpn',
        'firstAired': '2020-01-01',
        'seasons': [
            {'id': 601, 'number': 1, 'name': '第一期',
             'type': {'id': 1, 'type': 'official', 'name': 'Aired Order'}},
        ],
    }
    EPISODES = {
        'official': [
            {'id': 1000 + n, 'seriesId': 250487, 'seasonNumber': n,
             'number': 1, 'name': 'Ep %d' % n} for n in (0, 1, 2, 3)],
        'dvd': [{'id': 1001, 'seriesId': 250487, 'seasonNumber': 1,
                 'number': 1, 'name': 'Ep 1'}],
    }
    SEASONS = {
        471302: ['eng,deu'], 497727: ['eng'], 549348: [], 900003: [],
        900101: ['eng'], 601: ['jpn'],
    }
    TEXT = {
        (471302, 'eng'): {'name': 'Murder House',
                          'overview': 'A family moves into a house.'},
        (471302, 'deu'): {'name': 'Murder House (DE)',
                          'overview': 'Eine Familie zieht ein.'},
        (497727, 'eng'): {'name': 'Asylum', 'overview': 'Briarcliff.'},
        (900101, 'eng'): {'name': 'DVD One', 'overview': 'DVD text.'},
        (601, 'jpn'): {'name': '第一期', 'overview': '日本語'},
    }

    @classmethod
    def setUpClass(cls):
        cls.saved = {}
        cls.calls = []
        shows = {'250487': (cls.SERIES, cls.EPISODES),
                 '600': (cls.ANIME, {'official': [
                     {'id': 6001, 'seriesId': 600, 'seasonNumber': 1,
                      'number': 1, 'name': 'One'}]})}
        record = lambda sid: shows.get(str(sid), (None, {}))[0]

        def season_extended(sid):
            cls.calls.append(('season', sid))
            if sid in cls.SEASONS:
                return {'id': sid, 'overview': None,
                        'nameTranslations': cls.SEASONS[sid],
                        'overviewTranslations': cls.SEASONS[sid]}
            return None

        def season_translation(sid, lang):
            cls.calls.append(('translation', sid, lang))
            return cls.TEXT.get((sid, lang))

        stubs = {
            'login': lambda: True,
            'series': record,
            'series_extended': lambda sid, short=False: record(sid),
            'series_translation': lambda sid, lang: None,
            'series_episodes': lambda sid, kind='default', lang=None,
                page=None: list(shows.get(str(sid), (None, {}))[1]
                                .get(kind, [])),
            'episode_extended': lambda eid, ttl=None: None,
            'episode_translation': lambda eid, lang: None,
            'season_extended': season_extended,
            'season_translation': season_translation,
            'series_artworks': lambda *a, **k: None,
            'theme_url': lambda sid: None,
        }
        for fn, stub in stubs.items():
            cls.saved[fn] = getattr(tvdb, fn)
            setattr(tvdb, fn, stub)
        from tvdb_provider import app as app_mod
        cls.client = app_mod.create_app().test_client()

    @classmethod
    def tearDownClass(cls):
        for fn, original in cls.saved.items():
            setattr(tvdb, fn, original)

    def setUp(self):
        self.calls.clear()

    def seasons(self, path='/library/metadata/show-250487/children',
                **headers):
        response = self.client.get('/tvdb' + path, headers=headers)
        self.assertEqual(response.status_code, 200)
        return {m['index']: m for m in
                response.get_json()['MediaContainer']['Metadata']}

    def test_named_seasons_get_their_name_and_summary(self):
        got = self.seasons()
        self.assertEqual(got[1]['title'], 'Murder House')
        self.assertEqual(got[1]['summary'], 'A family moves into a house.')
        self.assertEqual(got[2]['title'], 'Asylum')
        self.assertEqual(got[2]['summary'], 'Briarcliff.')

    def test_an_unnamed_season_stays_season_n_and_zero_is_specials(self):
        got = self.seasons()
        self.assertEqual(got[3]['title'], 'Season 3')
        self.assertNotIn('summary', got[3])
        self.assertEqual(got[0]['title'], 'Specials')

    def test_the_librarys_language_comes_first(self):
        got = self.seasons(**{'X-Plex-Language': 'de'})
        self.assertEqual(got[1]['title'], 'Murder House (DE)')
        self.assertEqual(got[1]['summary'], 'Eine Familie zieht ein.')
        # No German text for Asylum: the English fallback.
        self.assertEqual(got[2]['title'], 'Asylum')

    def test_only_languages_a_season_has_are_fetched(self):
        self.seasons(**{'X-Plex-Language': 'de'})
        fetched = sorted(c[1:] for c in self.calls if c[0] == 'translation')
        self.assertEqual(fetched, [(471302, 'deu'), (497727, 'eng')])

    def test_the_served_order_names_its_own_seasons(self):
        got = self.seasons('/library/metadata/show-250487/children'
                           '?episodeOrder=tvdbDvd')
        self.assertEqual(got[1]['title'], 'DVD One')
        self.assertEqual(got[1]['summary'], 'DVD text.')

    def test_a_season_and_the_show_with_children_carry_it_too(self):
        response = self.client.get(
            '/tvdb/library/metadata/season-250487-official-1')
        self.assertEqual(response.get_json()['MediaContainer']['Metadata']
                         [0]['title'], 'Murder House')
        response = self.client.get(
            '/tvdb/library/metadata/show-250487?includeChildren=1')
        children = response.get_json()['MediaContainer']['Metadata'][0][
            'Children']['Metadata']
        self.assertEqual([c['title'] for c in children],
                         ['Specials', 'Murder House', 'Asylum', 'Season 3'])

    def test_a_base_name_in_another_language_is_not_used(self):
        got = self.seasons('/library/metadata/show-600/children')
        self.assertEqual(got[1]['title'], 'Season 1')
        got = self.seasons('/library/metadata/show-600/children',
                           **{'X-Plex-Language': 'ja'})
        self.assertEqual(got[1]['title'], '第一期')

    def test_switched_off_it_is_season_n_with_no_calls(self):
        # The object series.py holds: other tests re-import config.
        from tvdb_provider import series
        with mock.patch.object(series.config, 'season_titles', False):
            got = self.seasons()
        self.assertEqual([got[n]['title'] for n in sorted(got)],
                         ['Season 0', 'Season 1', 'Season 2', 'Season 3'])
        self.assertFalse(any('summary' in m for m in got.values()))
        self.assertEqual(self.calls, [])

    def test_a_failing_season_lookup_never_fails_the_list(self):
        def broken(sid):
            raise RuntimeError('boom')
        with mock.patch.object(tvdb, 'season_extended', broken), \
                self.assertLogs('tvdb_provider', level='WARNING'):
            got = self.seasons()
        self.assertEqual(got[1]['title'], 'Season 1')
        self.assertEqual(got[0]['title'], 'Specials')

    def test_the_switch_defaults_on(self):
        self.assertTrue(config_mod.Config.season_titles)



class ParityTest(unittest.TestCase):
    """What Plex's own agents show and TheTVDB lacks (1.5.0, enrich.py),
    and the TheTVDB fields that were left out: original titles, country,
    the studio that made a show, season ids, episode main cast.

    Plex's side was tested on PMS 1.43.6 (2026-12-27): it keeps a
    provider's Rating array on shows, episodes and movies, tagline, theme,
    originalTitle, Country, a season's Guid, episode Role and Producer,
    and Review on movies only.
    """
    KLK = {
        'id': 272074, 'name': 'キルラキル', 'originalLanguage': 'jpn',
        'originalCountry': 'jpn',
        'originalNetwork': {'name': 'MBS'},
        'companies': [
            {'name': 'MBS', 'companyType': {'companyTypeId': 1}, 'primaryCompanyType': 1},
            {'name': 'TRIGGER', 'companyType': {'companyTypeId': 2}, 'primaryCompanyType': 3}],
        'remoteIds': [{'id': '46195', 'type': 12}],
        'seasons': [{'id': 507011, 'number': 1, 'type': {'type': 'official'}},
                    {'id': 900001, 'number': 1, 'type': {'type': 'dvd'}}],
        'characters': [
            {'personName': 'Ami Koshimizu', 'name': 'Ryuko Matoi', 'peopleType': 'Actor', 'isFeatured': True, 'sort': 2},
            {'personName': 'Ryoka Yuzuki', 'name': 'Satsuki', 'peopleType': 'Actor', 'isFeatured': True, 'sort': 1},
            {'personName': 'Somebody Else', 'name': 'Extra', 'peopleType': 'Actor', 'isFeatured': False, 'sort': 0},
            {'personName': 'Hiroyuki Imaishi', 'peopleType': 'Director', 'isFeatured': True}],
    }
    BB_COMPANIES = [
        {'name': 'AMC', 'companyType': {'companyTypeId': 1}, 'primaryCompanyType': 1},
        {'name': 'High Bridge Productions', 'companyType': {'companyTypeId': 3}, 'primaryCompanyType': 3},
        {'name': 'Sony Pictures Television', 'companyType': {'companyTypeId': 3}, 'primaryCompanyType': 2}]
    PLEX_SHOW = {'guid': 'plex://show/5d9c', 'Guid': [{'id': 'tvdb://272074'}],
                 'theme': 'https://tvthemes.plexapp.com/5d9c.mp3?verify=1-abc',
                 'tagline': 'Plex tagline',
                 'Rating': [{'image': 'imdb://image.rating', 'type': 'audience', 'value': 7.8},
                            {'image': 'rottentomatoes://image.rating.ripe', 'type': 'critic', 'value': 10.0},
                            {'image': 'trakt://image.rating', 'type': 'audience', 'value': 7.0}]}

    def setUp(self):
        from tvdb_provider import enrich, series
        self.enrich, self.series = enrich, series
        self.tmdb = {}
        self.plex = {}
        patches = [
            mock.patch.object(enrich, '_cache', cache_core.Cache(max_entries=100)),
            mock.patch.object(enrich.config, 'plex_token', 'tok'),
            mock.patch.object(enrich.config, 'tmdb_key', 'key'),
            mock.patch.object(enrich.config, 'rating_sources', ['plex', 'tmdb']),
            mock.patch.object(enrich.config, 'theme_music', True),
            mock.patch.object(enrich.config, 'tmdb_taglines', True),
            mock.patch.object(enrich.config, 'tmdb_reviews', True),
            mock.patch.object(enrich.config, 'tmdb_reviews_max', 5),
            mock.patch.object(enrich.plexmeta, 'record_by_guid', lambda kind, guid: self.plex.get((kind, guid))),
            mock.patch.object(enrich.tmdbmeta, 'get', lambda path, params=None, timeout=None: self.tmdb.get(path)),
            mock.patch.object(tvdb, 'series_extended', lambda sid, short=False: self.KLK if int(sid) == 272074 else None),
            mock.patch.object(tvdb, 'country_names', lambda: {'jpn': 'Japan', 'usa': 'United States of America'}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    # --- TheTVDB fields
    def test_studio_is_who_made_it_and_network_stays_network(self):
        s = self.series
        self.assertEqual(s.show_studio(self.KLK), 'TRIGGER')
        self.assertEqual(s.show_network(self.KLK), 'MBS')
        self.assertEqual(s.show_studio({'companies': self.BB_COMPANIES}), 'Sony Pictures Television')
        self.assertEqual(s.show_studio({'companies': self.BB_COMPANIES[:1]}), '')

    def test_show_original_title_country_studio(self):
        item = self.series.series_to_show(self.KLK, 'tv.plex.agents.custom.tvdb', self.KLK,
                                          {'name': 'Kill la Kill'})
        self.assertEqual(item['title'], 'Kill la Kill')
        self.assertEqual(item['originalTitle'], 'キルラキル')
        self.assertEqual(item['Country'], [{'tag': 'Japan'}])
        self.assertEqual(item['studio'], 'TRIGGER')

    def test_the_us_is_named_as_plex_names_it(self):
        self.assertEqual(self.series.show_country({'originalCountry': 'usa'}), 'United States')
        self.assertEqual(self.series.show_country({'originalCountry': 'jpn'}), 'Japan')
        self.assertEqual(self.series.show_country({}), '')

    def test_no_original_title_when_it_is_the_title(self):
        item = self.series.series_to_show(dict(self.KLK, name='Kill la Kill'),
                                          'tv.plex.agents.custom.tvdb')
        self.assertNotIn('originalTitle', item)

    def test_episode_original_title_from_the_base_list(self):
        rows = [{'id': 1, 'name': '装繍編', 'overview': ''}]
        with mock.patch.object(tvdb, 'series', lambda sid: {'originalLanguage': 'jpn'}), \
                mock.patch.object(tvdb, 'series_episodes',
                                  lambda sid, order, lang=None, page=None: [{'id': 1, 'name': 'If Only I Had Thorns'}]):
            out = self.series.translate_episodes(272074, 'official', rows)
        self.assertEqual(out[0]['name'], 'If Only I Had Thorns')
        self.assertEqual(out[0]['originalName'], '装繍編')
        item = self.series.episode_to_item(dict(out[0], seriesId=272074, seasonNumber=1, number=1),
                                           'tv.plex.agents.custom.tvdb', 'official')
        self.assertEqual(item['originalTitle'], '装繍編')

    def test_episodes_list_the_main_cast_first(self):
        ep = {'id': 5, 'seriesId': 272074, 'seasonNumber': 1, 'number': 1, 'name': 'One',
              'characters': [{'personName': 'Guest Star', 'name': 'Guest', 'peopleType': 'Guest Star'},
                             {'personName': 'Ami Koshimizu', 'name': 'Ryuko Matoi', 'peopleType': 'Actor'}]}
        item = self.series.episode_to_item(ep, 'tv.plex.agents.custom.tvdb', 'official')
        self.assertEqual([(r['tag'], r['order']) for r in item['Role']],
                         [('Ryoka Yuzuki', 1), ('Ami Koshimizu', 2), ('Guest Star', 3)])
        with mock.patch.object(self.series.config, 'episode_main_cast', False):
            item = self.series.episode_to_item(ep, 'tv.plex.agents.custom.tvdb', 'official')
        self.assertEqual([r['tag'] for r in item['Role']], ['Guest Star', 'Ami Koshimizu'])

    def test_season_carries_its_tvdb_id_for_the_served_order(self):
        s = self.series
        self.assertEqual(s.make_season(self.KLK, 1, 'i', series_id=272074, key_order='official')['Guid'],
                         [{'id': 'tvdb://507011'}])
        self.assertEqual(s.make_season(self.KLK, 1, 'i', series_id=272074, key_order='dvd')['Guid'],
                         [{'id': 'tvdb://900001'}])
        self.assertNotIn('Guid', s.make_season(self.KLK, 2, 'i', series_id=272074, key_order='official'))

    # --- ratings
    def test_plex_ratings_first_and_only_ones_plex_draws(self):
        self.plex[('show', 'tvdb://272074')] = self.PLEX_SHOW
        self.tmdb['tv/46195'] = {'vote_average': 8.1, 'vote_count': 900}
        self.assertEqual(self.enrich.ratings('show', 272074, self.KLK),
                         [{'image': 'imdb://image.rating', 'type': 'audience', 'value': 7.8},
                          {'image': 'rottentomatoes://image.rating.ripe', 'type': 'critic', 'value': 10.0}])

    def test_tmdb_rating_when_plex_has_none_or_is_left_out(self):
        self.tmdb['tv/46195'] = {'vote_average': 8.137, 'vote_count': 900}
        want = [{'image': 'themoviedb://image.rating', 'type': 'audience', 'value': 8.1}]
        self.assertEqual(self.enrich.ratings('show', 272074, self.KLK), want)
        self.plex[('show', 'tvdb://272074')] = self.PLEX_SHOW
        with mock.patch.object(self.enrich.config, 'rating_sources', ['tmdb']):
            self.assertEqual(self.enrich.ratings('show', 272074, self.KLK), want)
        with mock.patch.object(self.enrich.config, 'rating_sources', []):
            self.assertEqual(self.enrich.ratings('show', 272074, self.KLK), [])

    def test_no_tmdb_rating_without_votes(self):
        self.tmdb['tv/46195'] = {'vote_average': 0, 'vote_count': 0}
        self.assertEqual(self.enrich.ratings('show', 272074, self.KLK), [])

    def test_show_item_carries_rating_tagline_and_theme(self):
        self.plex[('show', 'tvdb://272074')] = self.PLEX_SHOW
        self.tmdb['tv/46195'] = {'tagline': 'Clothes make the woman.'}
        item = self.series.series_to_show(self.KLK, 'tv.plex.agents.custom.tvdb', self.KLK)
        self.assertEqual(len(item['Rating']), 2)
        self.assertEqual(item['tagline'], 'Clothes make the woman.')
        self.assertEqual(item['theme'], self.PLEX_SHOW['theme'])

    def test_tagline_is_tmdb_only_and_theme_needs_a_token(self):
        # The tagline setting is TMDB_TAGLINES, so it takes nothing from
        # Plex, and nothing without a TMDB key.
        self.plex[('show', 'tvdb://272074')] = self.PLEX_SHOW
        self.assertEqual(self.enrich.tagline('show', self.KLK), '')
        self.tmdb['tv/46195'] = {'tagline': 'Clothes make the woman.'}
        self.assertEqual(self.enrich.tagline('show', self.KLK), 'Clothes make the woman.')
        with mock.patch.object(self.enrich.config, 'tmdb_key', ''):
            self.assertEqual(self.enrich.tagline('show', self.KLK), '')
        with mock.patch.object(self.enrich.config, 'tmdb_taglines', False):
            self.assertEqual(self.enrich.tagline('show', self.KLK), '')
        with mock.patch.object(self.enrich.config, 'plex_token', ''):
            self.assertEqual(self.enrich.theme(272074), '')
        with mock.patch.object(self.enrich.config, 'theme_music', False):
            self.assertEqual(self.enrich.theme(272074), '')

    def test_episode_rating_from_tmdb_in_aired_order_only(self):
        self.tmdb['tv/46195/season/1'] = {'episodes': [{'episode_number': 1, 'vote_average': 8.05, 'vote_count': 20}]}
        ep = {'id': 5, 'seriesId': 272074, 'seasonNumber': 1, 'number': 1, 'name': 'One'}
        item = self.series.episode_to_item(ep, 'i', 'official')
        self.assertEqual(item['Rating'], [{'image': 'themoviedb://image.rating', 'type': 'audience', 'value': 8.1}])
        self.assertNotIn('Rating', self.series.episode_to_item(ep, 'i', 'dvd'))

    def test_a_failing_lookup_never_fails_the_item(self):
        def boom(kind, guid):
            raise RuntimeError('down')
        with mock.patch.object(self.enrich.plexmeta, 'record_by_guid', boom), \
                self.assertLogs('tvdb_provider', level='WARNING'):
            self.assertEqual(self.enrich.theme(272074), '')

    # --- movies
    def test_movie_reviews_plain_newest_first_capped_no_icon(self):
        long_text = 'word ' * 400
        self.tmdb['movie/11307/reviews'] = {'results': [
            {'author': 'Old', 'content': 'An **old** [review](http://x).', 'created_at': '2020-01-01',
             'url': 'https://www.themoviedb.org/review/1'},
            {'author': 'New', 'content': long_text, 'created_at': '2024-01-01', 'url': 'http://insecure'}]}
        record = {'remoteIds': [{'id': '11307', 'type': 10}]}
        out = self.enrich.reviews(record)
        self.assertEqual([r['source'] for r in out], ['New', 'Old'])
        self.assertTrue(out[0]['text'].endswith('...') and len(out[0]['text']) <= 703)
        self.assertNotIn('link', out[0])
        self.assertEqual(out[1], {'tag': 'TMDB', 'source': 'Old', 'text': 'An old review.',
                                  'link': 'https://www.themoviedb.org/review/1'})
        self.assertFalse(any('image' in r for r in out))
        with mock.patch.object(self.enrich.config, 'tmdb_reviews_max', 1):
            self.assertEqual(len(self.enrich.reviews(record)), 1)

    def test_movie_item_gets_rating_tagline_reviews(self):
        from tvdb_provider import movies
        self.plex[('movie', 'tmdb://11307')] = {'Guid': [{'id': 'tmdb://11307'}], 'Rating': [
            {'image': 'imdb://image.rating', 'type': 'audience', 'value': 7.1}]}
        self.tmdb['movie/11307'] = {'tagline': 'We are all terminal cases.'}
        self.tmdb['movie/11307/reviews'] = {'results': [{'author': 'A', 'content': 'Good.', 'created_at': '1'}]}
        item = movies.movie_to_item({'id': 5371, 'name': 'Garp', 'remoteIds': [{'id': '11307', 'type': 10}]}, 'm')
        self.assertEqual(item['Rating'], [{'image': 'imdb://image.rating', 'type': 'audience', 'value': 7.1}])
        self.assertEqual(item['tagline'], 'We are all terminal cases.')
        self.assertEqual(item['Review'], [{'tag': 'TMDB', 'source': 'A', 'text': 'Good.'}])

    def test_movie_country_falls_back_to_its_origin(self):
        from tvdb_provider import movies
        item = movies.movie_to_item({'id': 1, 'name': 'X', 'originalCountry': 'usa'}, 'm')
        self.assertEqual(item['Country'], [{'tag': 'United States'}])

    def test_settings_are_named_for_their_source(self):
        names = ('PLEX_RATINGS', 'TMDB_RATINGS', 'TMDB_TAGLINES', 'TMDB_REVIEWS', 'TMDB_REVIEWS_MAX')
        cfg = reload_config(**{n: None for n in names})
        self.assertEqual(cfg.config.rating_sources, ['plex', 'tmdb'])
        self.assertTrue(cfg.config.tmdb_taglines and cfg.config.tmdb_reviews)
        self.assertEqual(cfg.config.tmdb_reviews_max, 5)
        cfg = reload_config(PLEX_RATINGS='false')
        self.assertEqual(cfg.config.rating_sources, ['tmdb'])
        cfg = reload_config(PLEX_RATINGS=None, TMDB_RATINGS='false')
        self.assertEqual(cfg.config.rating_sources, ['plex'])
        cfg = reload_config(TMDB_RATINGS=None, TMDB_TAGLINES='false', TMDB_REVIEWS='false',
                            TMDB_REVIEWS_MAX='2')
        self.assertFalse(cfg.config.tmdb_taglines or cfg.config.tmdb_reviews)
        self.assertEqual(cfg.config.tmdb_reviews_max, 2)
        reload_config(**{n: None for n in names})


class CastFillTest(unittest.TestCase):
    """TMDB_CAST_FILL: TMDB's photos and character names for the actors
    TheTVDB has none for (Mayday, 2026-12-27: five of seven)."""

    MAYDAY = {
        'id': 358754, 'name': 'Mayday',
        'remoteIds': [{'id': '1234', 'type': 10}],
        'characters': [
            {'personName': 'Ryan Reynolds', 'name': 'Troy Kelly',
             'peopleType': 'Actor', 'image': '/rr.jpg'},
            {'personName': 'Maria Bakalova', 'peopleType': 'Actor'},
            {'personName': 'Marcin Doroci\u0144ski (podkomisarz',
             'peopleType': 'Actor'},
            {'personName': 'Nobody At TMDB', 'peopleType': 'Actor'},
            {'personName': 'Alex Smith', 'peopleType': 'Actor'}]}
    CREDITS = {'cast': [
        {'id': 1, 'name': 'Ryan Reynolds', 'character': 'Someone Else',
         'profile_path': '/tmdb-rr.jpg'},
        {'id': 2, 'name': 'Maria Bakalova', 'character': 'Anna',
         'profile_path': '/mb.jpg'},
        {'id': 3, 'name': 'Marcin Dorocinski', 'character': 'Pavel',
         'profile_path': None},
        {'id': 4, 'name': 'Alex Smith', 'character': 'A',
         'profile_path': '/a1.jpg'},
        {'id': 5, 'name': 'Alex Smith', 'character': 'B',
         'profile_path': '/a2.jpg'}]}

    def setUp(self):
        from tvdb_provider import enrich
        self.enrich, self.calls = enrich, []
        test = self

        def get(path, params=None, timeout=None):
            test.calls.append(path)
            return {'movie/1234/credits': test.CREDITS,
                    'tv/46195/aggregate_credits': {'cast': [
                        {'id': 9, 'name': 'Ryoka Yuzuki',
                         'profile_path': '/ry.jpg', 'roles': [
                             {'character': 'Satsuki Kiryuin'}]}]}}.get(path)
        patches = [
            mock.patch.object(enrich, '_cache',
                              cache_core.Cache(max_entries=100)),
            mock.patch.multiple(enrich.config, tmdb_key='key',
                                tmdb_cast_fill=True, include_cast=True,
                                max_cast=20),
            mock.patch.object(enrich.tmdbmeta, 'get', get),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def roles(self, kind='movie', record=None):
        record = record or self.MAYDAY
        roles = mapping.people_by_job(record)['Role']
        return self.enrich.fill_cast(kind, record, roles)

    def test_missing_photos_and_characters_come_from_tmdb(self):
        got = {r['tag']: r for r in self.roles()}
        self.assertEqual(got['Maria Bakalova']['role'], 'Anna')
        self.assertEqual(got['Maria Bakalova']['thumb'],
                         'https://image.tmdb.org/t/p/w300/mb.jpg')
        # Matched without the accent; TMDB has no photo, so none is made up.
        self.assertEqual(got['Marcin Doroci\u0144ski']['role'], 'Pavel')
        self.assertNotIn('thumb', got['Marcin Doroci\u0144ski'])
        self.assertEqual([r['tag'] for r in self.roles()],
                         ['Ryan Reynolds', 'Maria Bakalova',
                          'Marcin Doroci\u0144ski', 'Nobody At TMDB',
                          'Alex Smith'])

    def test_thetvdb_is_never_replaced(self):
        rr = self.roles()[0]
        self.assertEqual(rr['role'], 'Troy Kelly')
        self.assertTrue(rr['thumb'].startswith('https://artworks.thetvdb'),
                        rr['thumb'])

    def test_no_match_or_two_people_by_one_name_is_left_alone(self):
        got = {r['tag']: r for r in self.roles()}
        self.assertEqual(set(got['Nobody At TMDB']), {'tag', 'order'})
        self.assertEqual(set(got['Alex Smith']), {'tag', 'order'})

    def test_shows_use_every_seasons_roles(self):
        record = {'remoteIds': [{'id': '46195', 'type': 12}],
                  'characters': [{'personName': 'Ryoka Yuzuki',
                                  'peopleType': 'Actor'}]}
        got = self.roles('show', record)[0]
        self.assertEqual(got['role'], 'Satsuki Kiryuin')
        self.assertEqual(self.calls, ['tv/46195/aggregate_credits'])

    def test_switched_off_without_a_tmdb_id_or_when_nothing_is_missing(self):
        with mock.patch.object(self.enrich.config, 'tmdb_cast_fill', False):
            self.assertEqual(len(self.roles()[1]), 2)
        self.roles('movie', dict(self.MAYDAY, remoteIds=[]))
        full = {'remoteIds': self.MAYDAY['remoteIds'], 'characters': [
            self.MAYDAY['characters'][0]]}
        self.roles('movie', full)
        self.assertEqual(self.calls, [])

    def test_once_per_title(self):
        self.roles()
        self.roles()
        self.assertEqual(self.calls, ['movie/1234/credits'])


class SlowPatternTest(unittest.TestCase):
    """GitHub's CodeQL flagged regexes that took time in the square of
    the input's length on text like a long run of spaces (2026-12-27: a
    20,000-space title took 1.2 seconds in the id-hint pattern, so a few
    hundred thousand would tie up a worker for minutes). Each is now
    linear; behaviour was checked unchanged on 363 tricky inputs."""

    N = 200000

    def fast(self, fn, text):
        start = time.time()
        fn(text)
        self.assertLess(time.time() - start, 1.0, fn.__name__)

    def test_hostile_titles_and_reviews_stay_fast(self):
        from tvdb_provider import enrich, series
        spaces = ' ' * self.N + 'x'
        for fn in (mapping.extract_tvdb_id, mapping.extract_remote_id,
                   mapping.clean_title, series.name_forms,
                   series._as_written, series._title_parts):
            self.fast(fn, spaces)
            self.fast(fn, ' ' * self.N + '(a) b')
            self.fast(fn, '{' * self.N)
        self.fast(lambda t: mapping.hint_year({'title': t}), spaces)
        self.fast(lambda t: series._around_ampersand(t, ' and '),
                  ' ' * self.N + '&x')
        for text in ('[a](' * (self.N // 4), '#' * self.N + 'x',
                     '[' * self.N):
            self.fast(lambda t: enrich.plain(t), text)

    def test_hints_still_found(self):
        self.assertEqual(mapping.extract_tvdb_id('Show { tvdb-81189 }'),
                         '81189')
        self.assertEqual(mapping.extract_remote_id('x {imdb tt0903747}'),
                         'tt0903747')
        self.assertEqual(mapping.clean_title('Breaking Bad {tvdb-81189}'),
                         'Breaking Bad')

    def test_trailing_tags_and_ampersands(self):
        from tvdb_provider import series
        cut = series._without_trailing_tag
        self.assertEqual(cut('Doctor Who (2005) '), 'Doctor Who')
        self.assertEqual(cut('A (b) (c)'), 'A (b)')
        self.assertIsNone(cut('Show (a(b))'))
        self.assertIsNone(cut('Kill la Kill'))
        amp = series._around_ampersand
        self.assertEqual(amp('Sex&Drugs&Rock&Roll', ' and '),
                         'Sex and Drugs and Rock and Roll')
        self.assertEqual(amp(' Tom  &  Jerry ', ' '), ' Tom Jerry ')
        self.assertEqual(series._title_parts(
            'Star Wars: Episode VII - The Force Awakens'),
            ['The Force Awakens', 'Star Wars'])

    def test_review_markdown(self):
        from tvdb_provider import enrich
        self.assertEqual(enrich.plain('A [link](http://x) **b** ## c'),
                         'A link b c')
        self.assertEqual(enrich.plain('[a]() x#y [](z)'), '[a]() x#y [](z)')


class PlexRecordTest(unittest.TestCase):
    """plexmeta.record_by_guid: Plex's record for an outside id, only
    when the record lists that same id."""

    def answer(self, guid_in_record):
        from tvdb_provider import plexmeta

        class R:
            def __init__(self, status, data):
                self.status_code, self._data = status, data

            def json(self):
                return self._data
        post = lambda url, json=None, headers=None, timeout=None: R(200, {'MediaContainer': {'Metadata': [
            {'guid': 'plex://show/5d9c083b6c3e37001ecd5a51'}]}})
        record = {'MediaContainer': {'Metadata': [{'title': 'Kill la Kill', 'Guid': [{'id': guid_in_record}]}]}}
        with mock.patch.object(plexmeta.config, 'plex_token', 'tok'), \
                mock.patch.dict(plexmeta._lookup_pause, {'until': 0.0}), \
                mock.patch.object(plexmeta._session, 'post', post), \
                mock.patch.object(plexmeta, 'get', lambda path, args=None, timeout=None: (200, record)):
            return plexmeta.record_by_guid('show', 'tvdb://272074')

    def test_same_id_is_taken(self):
        self.assertEqual(self.answer('tvdb://272074')['title'], 'Kill la Kill')

    def test_a_near_miss_is_not(self):
        self.assertIsNone(self.answer('tvdb://999'))

    def test_no_answer_is_not_remembered_as_no_record(self):
        # Plex's service timing out came back as None, like "Plex has no
        # such title", and enrich kept that for a day: no ratings and no
        # theme for the show until then, across restarts with a cache
        # file. Now it is asked again; but not for every item while the
        # service is down, which would wait out the timeout each time.
        import requests
        from tvdb_provider import enrich, plexmeta
        posts = []
        record = {'MediaContainer': {'Metadata': [{
            'title': 'Kill la Kill', 'theme': 'https://t/1.mp3',
            'Guid': [{'id': 'tvdb://272074'}]}]}}

        class R:
            status_code = 200

            def json(self):
                return {'MediaContainer': {'Metadata': [
                    {'guid': 'plex://show/5d9c083b6c3e37001ecd5a51'}]}}

        def post(url, json=None, headers=None, timeout=None):
            posts.append(timeout)
            if len(posts) == 1:
                raise requests.ConnectTimeout('timed out')
            return R()
        enrich._cache.clear()
        self.addCleanup(enrich._cache.clear)
        with mock.patch.object(plexmeta.config, 'plex_token', 'tok'), \
                mock.patch.object(plexmeta.config, 'theme_music', True), \
                mock.patch.dict(plexmeta._lookup_pause, {'until': 0.0}), \
                mock.patch.object(plexmeta._session, 'post', post), \
                mock.patch.object(plexmeta, 'get', lambda path, args=None, timeout=None: (200, record)):
            self.assertEqual(enrich.theme(272074), '')
            # Paused: the next items don't each wait for it.
            self.assertEqual(enrich.theme(272074), '')
            self.assertEqual(enrich.theme(1), '')
            self.assertEqual(len(posts), 1)
            # An extra never holds a response for the full timeout.
            self.assertLessEqual(posts[0], 10)
            plexmeta._lookup_pause['until'] = 0.0
            self.assertEqual(enrich.theme(272074), 'https://t/1.mp3')


class MetamirrorRouteTest(unittest.TestCase):
    """TMDB's data through metamirror (TVDB_METAMIRROR, no TMDB key).
    metamirror serves TMDB's own API at /api/v1/tmdb/3, so it is scripted
    with TmdbFallbackTest's TMDB answers; its errors are shaped like the
    real ones (checked against Michael's server on 2026-12-27)."""

    ID = 'tv.plex.agents.custom.tvdb'
    MID = 'tv.plex.agents.custom.tvdb.movies'
    KEY = 'mm_test'
    BASE = 'http://mm.example:8090/api/v1/tmdb/3/'
    NOT_FOUND = {'success': False, 'status_code': 34,
                 'status_message': 'The resource you requested could not '
                                   'be found.'}

    class Resp(object):
        def __init__(self, status, body, headers=None):
            self.status_code, self.body = status, body
            self.headers = headers or {}

        def json(self):
            if self.body is None:
                raise ValueError('not JSON')
            return self.body

    def setUp(self):
        from tvdb_provider import app as app_mod, mmtmdb, series, tmdbmeta
        self.mmtmdb, self.tmdbmeta = mmtmdb, tmdbmeta
        self.calls, self.status = [], 200
        self.paths = {
            'movie/603': TmdbFallbackTest.MATRIX,
            'movie/603/reviews': {'results': [{
                'author': 'GeekMasher', 'content': 'A **classic**.',
                'created_at': '2020-01-01', 'url': 'https://www.themoviedb'
                '.org/review/1'}]},
            'tv/1396': dict(TmdbFallbackTest.BB, tagline='Change the '
                            'equation.', vote_average=8.963,
                            vote_count=19417),
            'tv/1396/season/1': TmdbFallbackTest.SEASON1,
            'search/movie': {'results': [
                {'id': 1729723, 'title': 'Yellow Mirror',
                 'release_date': '2026-03-01', 'poster_path': '/y.jpg'}]},
        }
        test = self

        class Session(object):
            def get(self, url, params=None, headers=None, timeout=None):
                test.calls.append((url, dict(params or {}),
                                   dict(headers or {})))
                if test.status != 200:
                    return test.Resp(test.status, {'error': 'slow down'},
                                     {'Retry-After': '7'})
                if not url.startswith(test.BASE):
                    return test.Resp(404, None)       # Flask's HTML page
                path = url[len(test.BASE):]
                if path in test.paths:
                    return test.Resp(200, test.paths[path],
                                     {'X-Metamirror-Cache': 'hit'})
                return test.Resp(404, test.NOT_FOUND)

        tmdbmeta._cache.clear()
        mmtmdb._pause.update(until=0.0)
        patches = [
            mock.patch.object(tmdbmeta, '_session', Session()),
            mock.patch.multiple(series.config, tmdb_key='',
                                metamirror=True,
                                metamirror_url='http://mm.example:8090/',
                                metamirror_key=self.KEY,
                                metamirror_enrich=True,
                                plex_token='', plex_fallback=True,
                                fallback_order=['tmdb', 'plex'], movies=True,
                                match_by_id_hint=True),
            mock.patch.object(tvdb, 'login', lambda: True),
            mock.patch.object(tvdb, 'search',
                              lambda q, year=None, kind='series': []),
            mock.patch.object(tvdb, 'search_remote_id', lambda rid: []),
            mock.patch.object(tvdb, 'series_gone', lambda sid: False),
            mock.patch.object(tvdb, 'movie_gone', lambda mid: False),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(lambda: mmtmdb._pause.update(until=0.0))
        self.client = app_mod.create_app().test_client()

    def post(self, path='/tvdb/movies', **hints):
        r = self.client.post(path + '/library/metadata/matches', json=hints)
        return r.get_json()['MediaContainer'].get('Metadata', [])

    def get(self, path):
        r = self.client.get(path, headers={'X-Plex-Language': 'en-US',
                                           'X-Plex-Country': 'US'})
        return r.status_code, r.get_json()

    def rows(self, body, field='Metadata'):
        return body['MediaContainer'].get(field, [])

    def test_fix_match_lists_tmdb_through_metamirror(self):
        got = self.post(type=1, title='Yellow Mirror', year=2026, manual=1)
        self.assertEqual(got[0]['ratingKey'], 'tmdbm-1729723')
        self.assertEqual(got[0]['guid'], self.MID + '://movie/tmdbm-1729723')
        self.assertEqual(got[0]['score'], 81)
        url, params, headers = self.calls[-1]
        self.assertEqual(url, self.BASE + 'search/movie')
        self.assertEqual(params.get('query'), 'Yellow Mirror')
        self.assertEqual(headers.get('X-Api-Key'), self.KEY)
        self.assertNotIn('api_key', params)
        self.assertNotIn('Authorization', headers)

    def test_automatic_matches_never_ask_metamirror(self):
        self.assertEqual(self.post(type=1, title='Yellow Mirror', year=2026),
                         [])
        self.assertEqual(self.calls, [])

    def test_a_tmdb_key_goes_straight_to_tmdb(self):
        from tvdb_provider import series
        with mock.patch.multiple(series.config, tmdb_key='eyJtest',
                                 tmdb_base='https://api.themoviedb.org/3'):
            self.assertEqual(self.tmdbmeta.route(), 'direct')
            self.post(type=1, title='Yellow Mirror', year=2026, manual=1)
        url, params, headers = self.calls[-1]
        self.assertTrue(url.startswith('https://api.themoviedb.org/3/'))
        self.assertEqual(headers.get('Authorization'), 'Bearer eyJtest')
        self.assertNotIn('X-Api-Key', headers)

    def test_off_means_no_tmdb(self):
        from tvdb_provider import series
        with mock.patch.object(series.config, 'metamirror', False):
            self.assertIsNone(self.tmdbmeta.route())
            self.assertFalse(self.tmdbmeta.searchable())
            self.assertIsNone(self.tmdbmeta.get('movie/603'))
        self.assertEqual(self.calls, [])

    def test_movie_and_show_served_under_our_keys(self):
        status, body = self.get('/tvdb/movies/library/metadata/tmdbm-603')
        self.assertEqual(status, 200)
        item = self.rows(body)[0]
        self.assertEqual(item['ratingKey'], 'tmdbm-603')
        self.assertEqual(item['title'], 'The Matrix')
        self.assertNotIn('metamirror', json.dumps(body))
        status, body = self.get(
            '/tvdb/library/metadata/tmdbs-1396-s1/children')
        eps = self.rows(body)
        self.assertEqual([e['ratingKey'] for e in eps],
                         ['tmdbs-1396-s1-e1', 'tmdbs-1396-s1-e2'])

    def test_tmdb_not_found_is_404_and_cached(self):
        status, _ = self.get('/tvdb/movies/library/metadata/tmdbm-9')
        self.assertEqual(status, 404)
        calls = len(self.calls)
        self.get('/tvdb/movies/library/metadata/tmdbm-9')
        self.assertEqual(len(self.calls), calls)
        self.assertFalse(self.mmtmdb.paused())

    def test_a_metamirror_without_the_api_pauses_and_answers_503(self):
        from tvdb_provider import series
        with mock.patch.object(series.config, 'metamirror_url',
                               'http://old.example'):
            status, _ = self.get('/tvdb/movies/library/metadata/tmdbm-603')
        self.assertEqual(status, 503)
        self.assertTrue(self.mmtmdb.paused())

    def test_rate_limited_pauses_and_answers_503(self):
        self.status = 429
        self.assertEqual(
            self.post(type=1, title='Yellow Mirror', year=2026, manual=1), [])
        self.assertTrue(self.mmtmdb.paused())
        left = self.mmtmdb._pause['until'] - time.time()
        self.assertTrue(5 < left <= 7, left)
        calls = len(self.calls)
        status, _ = self.get('/tvdb/movies/library/metadata/tmdbm-603')
        self.assertEqual(status, 503)
        # Paused: nothing more is sent until the wait is over.
        self.assertEqual(len(self.calls), calls)
        self.status = 200
        self.mmtmdb._pause.update(until=0.0)
        self.assertEqual(
            self.get('/tvdb/movies/library/metadata/tmdbm-603')[0], 200)

    def test_enrichment_ratings_taglines_reviews_and_episodes(self):
        from tvdb_provider import enrich, mapping
        self.assertTrue(enrich.tmdb_available())
        show = {'remoteIds': [{'type': mapping.TMDB_TV, 'id': '1396'}]}
        movie = {'remoteIds': [{'type': mapping.TMDB_MOVIE, 'id': '603'}]}
        self.assertEqual(enrich.tagline('show', show), 'Change the equation.')
        self.assertEqual(enrich.ratings('show', '81189', show)[0]['value'],
                         9.0)
        got = enrich.reviews(movie)
        self.assertEqual(got[0]['source'], 'GeekMasher')
        self.assertEqual(got[0]['text'], 'A classic.')
        self.assertEqual(enrich.episode_rating(show, 1, 1), [])  # no votes
        for url, _, headers in self.calls:
            self.assertTrue(url.startswith(self.BASE), url)
            self.assertEqual(headers.get('X-Api-Key'), self.KEY)

    def test_enrichment_can_be_switched_off_alone(self):
        from tvdb_provider import enrich, mapping, series
        with mock.patch.object(series.config, 'metamirror_enrich', False):
            self.assertFalse(enrich.tmdb_available())
            self.assertIsNone(enrich.tmdb_details('tv', '1396'))
            self.assertEqual(enrich.reviews({'remoteIds': [
                {'type': mapping.TMDB_MOVIE, 'id': '603'}]}), [])
            # Fix Match still lists TMDB.
            self.assertTrue(self.tmdbmeta.searchable())

    def test_the_key_never_reaches_the_log(self):
        from tvdb_provider import series

        class Down(object):
            def get(self, *a, **k):
                raise requests.ConnectionError('https://x/p/mm_test/...')
        with mock.patch.object(series.config, 'metamirror_key',
                               'mm_secret'), \
                mock.patch.object(self.tmdbmeta, '_session', Down()), \
                self.assertLogs('tvdb_provider', 'INFO') as logs:
            self.assertEqual(self.get(
                '/tvdb/movies/library/metadata/tmdbm-603')[0], 503)
        self.assertNotIn('mm_secret', '\n'.join(logs.output))
        self.assertNotIn('mm_test', '\n'.join(logs.output))

    def test_health_names_the_route(self):
        self.get('/tvdb/movies/library/metadata/tmdbm-603')
        r = self.client.get('/health').get_json()
        self.assertEqual(r['tmdbRoute'], 'metamirror')
        self.assertIn('tmdb', r['fallback'])
        self.assertGreaterEqual(r['metamirror']['cached'], 1)
        self.assertNotIn(self.KEY, json.dumps(r))


class HostileRequestTest(unittest.TestCase):
    """GitHub's AI scan, 2027-01-01 (alerts 29 to 35): things a client
    that can reach the port could send to tie up the worker or fill its
    memory, and TMDB's key reaching a DEBUG log. The times and sizes in
    the comments were measured on the code before the fix."""

    def fast(self, fn, *args):
        start = time.time()
        out = fn(*args)
        self.assertLess(time.time() - start, 1.0)
        return out

    def test_a_title_full_of_umlaut_pairs_is_quick(self):
        # 80,000 pairs took 9 seconds.
        from tvdb_provider import series
        out = self.fast(series.umlaut_spellings, 'Maenner ' * 80000)
        self.assertEqual(out[0][:14], 'Männer Männer ')
        self.assertEqual(series.umlaut_spellings('Duell der Maenner'),
                         ['Düll der Männer', 'Düll der Maenner',
                          'Duell der Männer'])
        self.assertEqual(series.umlaut_spellings('GROESSE'),
                         ['GRÖSSE', 'GRÖßE'])

    def test_guids_are_read_once_each_and_ten_at_most(self):
        # 20,000 took 1.5 seconds, and each IMDb or TMDB one is a lookup.
        many = ['imdb://tt%07d' % n for n in range(20000)]
        out = self.fast(mapping.hint_guids, {'guids': many})
        self.assertEqual(out, many[:mapping.MAX_GUIDS])
        self.assertEqual(mapping.MAX_GUIDS, 10)
        self.assertEqual(mapping.hint_guids(
            {'guid': 'tvdb://1', 'guids': [' tvdb://1 ', {'id': 'imdb://tt2'}],
             'Guid': [{'id': 'imdb://tt2'}, {'id': 'tmdb://3'}, None, '']}),
            ['tvdb://1', 'imdb://tt2', 'tmdb://3'])

    def test_a_language_header_has_four_parts_at_most(self):
        # 8,000 parts took 65 MB, growing with the square.
        from tvdb_provider import locale
        self.assertEqual(locale._prefixes('zh-Hant-HK'),
                         ['zh-hant-hk', 'zh-hant', 'zh'])
        self.assertEqual(locale._prefixes('de_DE'), ['de-de', 'de'])
        self.assertEqual(locale._prefixes(None), [])
        out = self.fast(locale._prefixes, 'x-' * 50000)
        self.assertEqual(out, ['x-x-x-x', 'x-x-x', 'x-x', 'x'])

    def test_a_review_of_opening_brackets_is_quick(self):
        # A million "[" before one "]" took 4.4 seconds.
        from tvdb_provider import enrich
        text = '[' * 1000000 + ']x'
        self.assertEqual(self.fast(enrich._unlink, text), text)
        self.assertEqual(enrich._unlink('[[a](b) [c] [d](e)'), '[a [c] d')
        self.assertEqual(enrich._unlink('[x] [y]() [z](u'), '[x] [y]() [z](u')

    def test_a_body_over_the_cap_is_refused(self):
        from tvdb_provider import app as app_mod
        client = app_mod.create_app().test_client()
        resp = client.post('/tvdb/library/metadata/matches',
                           data=b'{"title": "' + b'a' * app_mod.MAX_BODY +
                           b'"}', content_type='application/json')
        self.assertEqual(resp.status_code, 413)

    def test_tmdbs_key_is_not_in_a_debug_log(self):
        from tvdb_provider import app as app_mod
        app_mod.create_app()
        app_mod.create_app()
        logger = logging.getLogger('urllib3.connectionpool')
        self.assertEqual(len([f for f in logger.filters
                              if isinstance(f, app_mod._NoKeysInUrls)]), 1)
        out = io.StringIO()
        handler = logging.StreamHandler(out)
        level = logger.level
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
        try:
            # The line urllib3 writes for every request, as it writes it.
            logger.debug('%s://%s:%s "%s %s %s" %s %s', 'https',
                         'api.themoviedb.org', 443, 'GET',
                         '/3/movie/603?language=en-US&api_key=s3cr3tkey',
                         'HTTP/1.1', 200, None)
            logger.debug('Starting new HTTPS connection (%d): %s:%s', 1,
                         'api4.thetvdb.com', 443)
        finally:
            logger.removeHandler(handler)
            logger.setLevel(level)
        text = out.getvalue()
        self.assertNotIn('s3cr3tkey', text)
        self.assertIn('/3/movie/603?language=en-US&api_key=*** HTTP/1.1', text)
        self.assertIn('Starting new HTTPS connection (1): api4.thetvdb.com:443',
                      text)


if __name__ == '__main__':
    unittest.main(verbosity=2)
