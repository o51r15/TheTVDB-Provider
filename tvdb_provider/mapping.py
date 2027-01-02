"""TheTVDB records -> Plex metadata documents.

Every coercion in here exists because of something Plex does that is not
in its documentation. The three that cost the most time on the ThePornDB
provider, carried over:

* **Hint keys are not consistent.** The same field arrives as `title` or
  `name`, `filename` or `file`, depending on library type. Reading one
  spelling only makes every lookup answer an empty container, and Plex
  then logs 'Primary provider failed to return a result, skipping item'
  and silently reverts the library to its built-in agent.
* **Nested containers must be objects**, never arrays.
* **Values are not reliably strings.** A field that is usually text
  arrives as a number or None often enough that `.strip()` on it is a
  500; text_of/date_of exist so no caller has to care.
"""
import re

from . import locale
from .config import config

# Plex's own spellings, in the order they are preferred.
TITLE_KEYS = ('title', 'name', 'showTitle', 'parentTitle')
FILE_KEYS = ('filename', 'file', 'path', 'originalFilename')
YEAR_KEYS = ('year', 'releaseYear', 'originallyAvailableAt')

# {tvdb-121361} in a folder or file name, and the bare tvdb-121361 form
# Plex itself writes into the Fix Match field.
# Each starts at the "{" or the word itself, never at a space, so a long
# run of spaces can't make a search take time in the square of its length.
ID_HINT_RE = re.compile(r'(?:\{\s*)?tvdb[-_: ]+(\d+)(?:\s*\})?', re.I)
IMDB_HINT_RE = re.compile(r'(?:\{\s*)?imdb[-_: ]+(tt\d+)(?:\s*\})?', re.I)
TMDB_HINT_RE = re.compile(r'(?:\{\s*)?tmdb[-_: ]+(\d+)(?:\s*\})?', re.I)
YEAR_RE = re.compile(r'(?<!\d)(19\d{2}|20\d{2})(?!\d)')
RATING_KEY_SAFE_RE = re.compile(r'[^a-zA-Z0-9_-]')

SHOW, SEASON, EPISODE = 2, 3, 4


# ------------------------------------------------------------------ coercion

def text_of(value):
    """Whatever came back, as a string. Never raises."""
    if isinstance(value, str):
        return value
    if value is None:
        return ''
    return '%s' % value


def date_of(record):
    """An ISO date string, or ''.

    TheTVDB uses several field names depending on the record type, and any
    of them can be null on an unaired episode.
    """
    if not hasattr(record, 'get'):
        return ''
    for key in ('aired', 'firstAired', 'first_air_time', 'date',
                'firstAiredDate'):
        value = record.get(key)
        if isinstance(value, str) and value:
            return value[:10]
    return ''


def year_of(record):
    date = date_of(record)
    if date[:4].isdigit():
        return int(date[:4])
    raw = text_of(record.get('year') if hasattr(record, 'get') else '')
    return int(raw) if raw.isdigit() else None


def safe_rating_key(value):
    """Plex accepts only [a-zA-Z0-9_-] in a ratingKey.

    Anything else and the GUID it builds from the key is rejected, which
    surfaces as the item simply never matching, with nothing in the log to
    say why.
    """
    return RATING_KEY_SAFE_RE.sub('-', text_of(value))


def hint(hints, keys):
    """First populated value among Plex's several spellings."""
    if not hasattr(hints, 'get'):
        return ''
    for key in keys:
        value = hints.get(key)
        if value not in (None, '', [], {}):
            return value
    return ''


# -------------------------------------------------------------------- lookups

def extract_tvdb_id(text):
    found = ID_HINT_RE.search(text_of(text))
    return found.group(1) if found else None


def extract_remote_id(text):
    """An IMDb or TMDB id from a hint, for /search/remoteid.

    Worth trying because Sonarr-managed folders routinely carry
    {imdb-tt0903747} or {tmdb-1396} but no TVDB id, and TheTVDB can
    resolve either to its own series.
    """
    text = text_of(text)
    found = IMDB_HINT_RE.search(text)
    if found:
        return found.group(1)
    found = TMDB_HINT_RE.search(text)
    if found:
        return found.group(1)
    return None


# GUIDs other agents leave on an item. Plex sends the library's previous
# agent GUID in the match request's guid field (seen from the built-in
# TheTVDB agent as com.plexapp.agents.thetvdb://354020?lang=de), so a show
# switched over to this provider can be matched by id instead of by title.
# plex:// GUIDs are never sent, and carry no outside id anyway.
_TVDB_GUID_RE = re.compile(
    r'^(?:com\.plexapp\.agents\.thetvdb|tvdb)://(\d+)', re.I)
# HAMA writes tvdb-, and tvdb2- to tvdb4- for its alternate numbering
# modes; the series id is the same in all of them.
_HAMA_GUID_RE = re.compile(
    r'^com\.plexapp\.agents\.hama://tvdb[2-4]?-(\d+)', re.I)
_IMDB_GUID_RE = re.compile(
    r'^(?:com\.plexapp\.agents\.imdb|imdb)://(tt\d+)', re.I)
_TMDB_GUID_RE = re.compile(
    r'^(?:com\.plexapp\.agents\.themoviedb|tmdb)://(\d+)', re.I)
_OWN_SERIES_TAIL_RE = re.compile(r'^(?:show|season)-(\d+)')


def parse_guid(value, identifier):
    """(kind, id) for a GUID this provider can use, else None.

    kind is 'own' (one of our show or season GUIDs), 'tvdb', 'imdb' or
    'tmdb'. Our own episode GUIDs carry an episode id, not a series id,
    so they return None here.
    """
    value = text_of(value).strip()
    if not value:
        return None
    if identifier and value.startswith(identifier + '://'):
        tail = value.split('?', 1)[0].rstrip('/').rsplit('/', 1)[-1]
        found = _OWN_SERIES_TAIL_RE.match(tail)
        return ('own', found.group(1)) if found else None
    for kind, pattern in (('tvdb', _TVDB_GUID_RE), ('tvdb', _HAMA_GUID_RE),
                          ('imdb', _IMDB_GUID_RE), ('tmdb', _TMDB_GUID_RE)):
        found = pattern.match(value)
        if found:
            return (kind, found.group(1))
    return None


# The most GUIDs read from one match request. Plex has only been seen
# sending one, and an item has three or four ids at most (TheTVDB, IMDb,
# TMDB, our own). Each IMDb or TMDB one can cost a TheTVDB lookup, so a
# request listing thousands would spend the account's calls on nothing.
MAX_GUIDS = 10


def hint_guids(hints):
    """The GUID strings in a match request, in the order sent, each
    once, and MAX_GUIDS of them at most.

    Plex has only been seen sending a single guid string. The list forms
    (guids, Guid, and {"id": ...} entries) are read in case that changes.
    """
    if not hasattr(hints, 'get'):
        return []
    out, seen = [], set()
    for key in ('guid', 'guids', 'Guid'):
        raw = hints.get(key)
        items = raw if isinstance(raw, (list, tuple)) else [raw]
        for item in items:
            value = text_of(item.get('id') if hasattr(item, 'get') else item)
            value = value.strip()
            if value and value not in seen:
                if len(out) >= MAX_GUIDS:
                    return out
                seen.add(value)
                out.append(value)
    return out


def guid_tvdb_id(hints, identifier):
    """A series id from an own or TheTVDB GUID in the hints, else None."""
    for value in hint_guids(hints):
        parsed = parse_guid(value, identifier)
        if parsed and parsed[0] in ('own', 'tvdb'):
            return parsed[1]
        # A bare tvdb-78874 with no scheme, which the old code accepted.
        if '://' not in value:
            found = extract_tvdb_id(value)
            if found:
                return found
    return None


# Two or more single letters each followed by a dot: S.H.I.E.L.D., M.O.D.O.K.
ACRONYM_RE = re.compile(r'(?<![A-Za-z0-9])(?:[A-Za-z]\.){2,}')


_FILE_EXT_RE = re.compile(r'\.[A-Za-z0-9]{2,4}$')


def looks_like_path(text):
    """A file path rather than a title with a slash in it.

    "Self/less" and "Love/Hate" are titles: cutting them at the slash
    searched for "less" and found a film called Less. A backslash, two or
    more slashes, or a slash and a file extension make it a path.
    """
    text = text_of(text)
    if '\\' in text or text.count('/') >= 2:
        return True
    return '/' in text and bool(_FILE_EXT_RE.search(text))


def clean_title(text):
    """A searchable show title out of a title or filename hint."""
    text = text_of(text)
    if config.strip_path and looks_like_path(text):
        text = re.split(r'[\\/]', text)[-1]
    text = re.sub(r'\.(mkv|mp4|avi|m4v|ts|mov|wmv|flv|mpg)$', '', text,
                  flags=re.I)
    # Drop id hints so they are not searched for as words.
    text = ID_HINT_RE.sub(' ', text)
    text = IMDB_HINT_RE.sub(' ', text)
    text = TMDB_HINT_RE.sub(' ', text)
    text = re.sub(r'\((19\d{2}|20\d{2})\)', ' ', text)
    text = text.replace('_', ' ')
    if ' ' not in text.strip():
        # A dot-separated name (Mr.Robot.S01E01): dots are word breaks,
        # except inside a letter-dot acronym like S.H.I.E.L.D., which
        # TheTVDB only finds with its dots. A title that already has
        # spaces keeps every dot: "Mr. Robot", "Agents of S.H.I.E.L.D."
        # searched as "S H I E L D" found nothing.
        text = ACRONYM_RE.sub(lambda m: m.group(0).replace('.', '\x00'),
                              text)
        text = re.sub(r'\.+', ' ', text).replace('\x00', '.')
    # Season/episode markers, so a filename hint does not search for S03E07
    text = re.sub(r'\bS\d{1,2}\s*E\d{1,3}\b', ' ', text, flags=re.I)
    text = re.sub(r'\bseason\s*\d{1,2}\b', ' ', text, flags=re.I)
    return re.sub(r'\s{2,}', ' ', text).strip(' -')


BRACKET_YEAR_RE = re.compile(r'[(\[]((?:19|20)\d{2})[)\]]')
_RELEASE_TAG_RE = re.compile(
    r'^(?:\d{3,4}p|4k|uhd|bluray|blu-ray|bdrip|brrip|web-?dl|webrip|web|'
    r'hdtv|dvdrip|remux|hdr|x26[45]|h\.?26[45]|hevc|proper|repack|extended|'
    r'unrated|remastered|s\d{1,2}e\d{1,3})$', re.I)


def file_title_year(path):
    """(title words, year) from a release-style file name, year or None.

    The year is the last year-like word before the first release tag, so
    Blade.Runner.2049.2017.1080p.mkv is "Blade Runner 2049" from 2017 and
    1917.2019.mkv is "1917" from 2019; a name that is only a year
    (1917.mkv) is a title with no year.
    """
    name = re.split(r'[\\/]', text_of(path))[-1]
    name = re.sub(r'\.[A-Za-z0-9]{2,4}$', '', name)
    words = [w for w in re.split(r'[\s._]+', name) if w]
    for i, word in enumerate(words):
        if i and _RELEASE_TAG_RE.match(word.strip('()[]')):
            words = words[:i]
            break
    year = None
    if len(words) > 1 and YEAR_RE.fullmatch(words[-1].strip('()[]')):
        year = words.pop().strip('()[]')
    return ' '.join(words), year


def hint_year(hints):
    """The year Plex sent, else one written in brackets in the title or
    folder ("Firefly (2002)"), else a release-style file name's year.

    A bare number in a title is part of it: "1923", "Blade Runner 2049",
    "Space: 1999". Taking those as the year left 1923 unmatched (TheTVDB
    has it as 2022) once only sure matches were applied.
    """
    for key in YEAR_KEYS:
        found = YEAR_RE.search(text_of(hints.get(key)
                                       if hasattr(hints, 'get') else ''))
        if found:
            return found.group(1)
    # The RAW title, not the cleaned one: clean_title strips '(2002)' on
    # purpose, and that is the only year most folder names carry.
    for keys in (TITLE_KEYS, FILE_KEYS):
        raw = text_of(hint(hints, keys))
        for pattern in (ID_HINT_RE, IMDB_HINT_RE, TMDB_HINT_RE):
            raw = pattern.sub(' ', raw)
        found = BRACKET_YEAR_RE.search(raw)
        if found:
            return found.group(1)
    raw = text_of(hint(hints, FILE_KEYS))
    if raw:
        return file_title_year(raw)[1]
    return None


# ------------------------------------------------------------------- imagery

ARTWORK_HOST = 'https://artworks.thetvdb.com'


def _absolute(url):
    """TheTVDB gives some images as a path on its artwork host
    (personImgURL: "/banners/v4/actor/270259/photo/....jpg"). Plex fetches
    images itself and, from PMS 1.43.5, only from public URLs, so a path
    has to become a full URL."""
    if url.startswith('/') and not url.startswith('//'):
        return ARTWORK_HOST + url
    if url.startswith('banners/'):
        return '%s/%s' % (ARTWORK_HOST, url)
    return url


def _image_url(value):
    """TheTVDB image fields are sometimes a URL, sometimes an object,
    sometimes a path on its artwork host."""
    if isinstance(value, str) and value:
        return _absolute(value)
    if isinstance(value, dict):
        for key in ('image', 'url', 'fileName', 'thumbnail'):
            if isinstance(value.get(key), str) and value[key]:
                return _absolute(value[key])
    return None


# TheTVDB artwork type ids -> Plex image types, read from /artwork/types
# rather than assumed. Getting these wrong is not a cosmetic problem: an
# earlier guess had 1 ('series Banner') and 7 ('season Poster') both
# mapped to 'background', so season posters were served as backdrops.
#
#   1 series Banner      2 series Poster      3 series Background
#   5 series Icon        6 season Banner      7 season Poster
#   8 season Background 10 season Icon       11 episode 16:9 Screencap
#  12 episode 4:3 Screencap                  13 actor Photo
#  14 movie Poster      15 movie Background  16 movie Banner
#  20/21 Cinemagraph    22/24 ClearArt       23/25 ClearLogo
ART_TYPE_MAP = {
    2: 'coverPoster', 7: 'coverPoster', 14: 'coverPoster', 27: 'coverPoster',
    3: 'background', 8: 'background', 15: 'background',
    11: 'snapshot', 12: 'snapshot',
    # Plex's Logo and Square Art. The provider spec lists clearLogo and
    # backgroundSquare and recommends both for shows; TheTVDB's series
    # ClearLogo and its square series Icon are the matching art.
    23: 'clearLogo', 5: 'backgroundSquare',
}
# Cinemagraphs, clear art, season icons and actor photos have no slot in a
# Plex Image array, so they are dropped rather than mislabelled as a
# poster - which is what a permissive default did.
# Banners too: 'banner' isn't an image type Plex accepts from a provider,
# and Plex was seen to drop every one it was sent.
ART_TYPE_SKIP = {1, 6, 10, 13, 16, 18, 19, 20, 21, 22, 24, 25, 26}

# Poster first: Plex takes the first entry of a type as the primary.
TYPE_ORDER = {'coverPoster': 0, 'background': 1, 'snapshot': 2,
              'clearLogo': 3, 'backgroundSquare': 4}

# Art that is text: a logo in the wrong language is worse than none, so
# the "keep the best anyway" rule for posters doesn't apply to it.
TEXT_ONLY_TYPES = {'clearLogo'}


def _lang_rank(lang, prefer):
    """Lower is better. Textless art outranks a wrong-language poster.

    Michael's first test library pulled Arabic and Bulgarian posters for
    shows that had 27 English ones, because the base record's `image` was
    emitted first with no language check at all and Plex takes the first
    poster it is given.
    """
    if lang in prefer:
        return prefer.index(lang)
    if not lang:
        # Language-neutral (textless) art is always acceptable.
        return len(prefer)
    return len(prefer) + 1


# Movie artwork has its own type numbers (TheTVDB's /artwork/types,
# recordType movie): 14 Poster, 15 Background, 16 Banner, 18 Icon,
# 21 Cinemagraph, 24 ClearArt, 25 ClearLogo. Only these reach a movie;
# anything else on a movie record (actor photos, 13, say) is dropped.
MOVIE_ART_TYPE_MAP = {14: 'coverPoster', 15: 'background', 25: 'clearLogo',
                      18: 'backgroundSquare'}


def images_for(record, title='', type_map=None):
    """A Plex Image array, best-language-first.

    Entries whose language is neither wanted nor neutral are dropped when
    TVDB_ARTWORK_LANGUAGE_FILTER is on - unless that would leave a type
    with no art at all, in which case the best available is kept. A show
    with only Japanese posters should still have a poster.
    """
    prefer = locale.request_languages()
    wrong = len(prefer) + 1
    cand = []
    seen = set()

    def add(kind, url, lang, score=0):
        if not url or not kind or url in seen:
            return
        seen.add(url)
        cand.append({
            'type': kind, 'url': url, 'alt': title,
            '_lang': _lang_rank(lang, prefer),
            '_score': score if isinstance(score, (int, float)) else 0,
        })

    artworks = record.get('artworks')
    if isinstance(artworks, list):
        for art in artworks:
            if not isinstance(art, dict):
                continue
            art_type = art.get('type')
            if type_map is not None:
                kind = type_map.get(art_type)
            elif art_type in ART_TYPE_SKIP:
                continue
            else:
                kind = ART_TYPE_MAP.get(art_type)
            if not kind:
                continue
            add(kind, _image_url(art.get('image')) or _image_url(art),
                art.get('language'), art.get('score'))

    # The base record's single image carries no language, so it ranks with
    # textless art - behind a real match, ahead of a wrong-language one.
    add('coverPoster', _image_url(record.get('image')), None)
    add('coverPoster', _image_url(record.get('poster')), None)
    add('background', _image_url(record.get('fanart')), None)

    if config.artwork_language_filter:
        kept = [c for c in cand if c['_lang'] < wrong]
        # Keep a last-resort entry for any type the filter emptied.
        for kind in {c['type'] for c in cand} - TEXT_ONLY_TYPES:
            if not any(c['type'] == kind for c in kept):
                rest = [c for c in cand if c['type'] == kind]
                rest.sort(key=lambda c: (c['_lang'], -c['_score']))
                kept.append(rest[0])
        cand = kept

    cand.sort(key=lambda c: (TYPE_ORDER.get(c['type'], 9), c['_lang'],
                             -c['_score']))
    return [{'type': c['type'], 'url': c['url'], 'alt': c['alt']}
            for c in cand]


# ---------------------------------------------------------------- translation

def translated(record, translations, field):
    """Prefer a translation for name/overview, else the base record.

    TheTVDB returns the series' original-language text on the base record,
    so a library set to English on a Japanese show gets romaji unless the
    translation is fetched and preferred.
    """
    if isinstance(translations, dict):
        value = translations.get(field)
        if isinstance(value, str) and value.strip():
            return value
    value = record.get(field) if hasattr(record, 'get') else None
    return text_of(value)


def in_language(by_language, languages, default=''):
    """The first non-empty value of a {language: text} map, else default.

    Search rows carry their names and overviews this way, in
    `translations` and `overviews`.
    """
    if isinstance(by_language, dict):
        for lang in languages:
            value = by_language.get(lang)
            if isinstance(value, str) and value.strip():
                return value
    return default


def merged_translation(fetch, ident, languages):
    """name and overview from the first language that has each, else None.

    A show with a German title but no German overview gets the English
    overview rather than the base record's, which is in the original
    language: Japanese for an anime, say. Stops fetching once both fields
    are found, so a fully translated show costs one call.
    """
    merged = {}
    for lang in languages:
        found = fetch(ident, lang)
        if isinstance(found, dict):
            for field in ('name', 'overview'):
                value = found.get(field)
                if not merged.get(field) and isinstance(value, str) and \
                        value.strip():
                    merged[field] = value
        if merged.get('name') and merged.get('overview'):
            break
    return merged or None


# TheTVDB people types -> Plex people arrays. Anything not listed (Crew,
# Host, Musical Guest, ...) has no Plex heading and is left out.
JOB_ARRAYS = {
    'Actor': 'Role', 'Guest Star': 'Role',
    'Director': 'Director',
    'Writer': 'Writer', 'Creator': 'Writer',
    'Producer': 'Producer', 'Executive Producer': 'Producer',
    'Showrunner': 'Producer',
}


def person_name(value):
    """A person's name from TheTVDB, cut at a bracket that never closes.

    Some people records carry a role pasted into the name and left
    unfinished ("Marcin Dorociński (podkomisarz Sławomir Desperski", in
    Mayday's cast). Plex Web doesn't wrap cast names, so a name like that
    runs over its neighbours. A name with a closed bracket ("John Smith
    (II)") is kept as it is."""
    name = text_of(value).strip()
    cut = name.rfind('(')
    if cut > 0 and ')' not in name[cut:]:
        name = name[:cut].rstrip(' ,-')
    return name


# Where an actor without a usable "sort" number goes: behind everyone who
# has one. Far above any real cast size, so it never collides.
UNBILLED = 10 ** 6


def _billing_order(char):
    """Sort key that puts a record's cast in TheTVDB's own cast order.

    TheTVDB's editors arrange the cast by hand ("Edit Cast Order" on a
    title's Cast & Crew page) and the API passes that position on as the
    character's "sort" number, 1 for top billing. The "characters" list
    itself arrives in no such order: for The Great Escape (movie 2411) the
    site lists Steve McQueen first, while the API's list ended with him.

    The order matters beyond looks. Plex shows the cast in the order it is
    given, fills its actor filter from the top of that list, and
    TVDB_MAX_CAST cuts it off at the end. So with the API's order a lead actor
    could be shown last, be missing from the filter, or be cut altogether.

    How the key works:
      * An actor or guest star sorts by "sort", lowest first.
      * A number that is missing, zero, negative or not a number counts as
        "not arranged": those follow the arranged ones (UNBILLED).
      * Crew (directors, writers, producers) and anything that is not a
        character get the same key, (0, 0). They have no cast order, and
        their arrays are separate from Role, so where they fall among the
        actors makes no difference.

    sorted() is stable, so entries with equal keys keep the API's order.
    A record whose cast was never arranged therefore comes out exactly as
    it did before.
    """
    if not isinstance(char, dict) or \
            JOB_ARRAYS.get(char.get('peopleType') or 'Actor') != 'Role':
        return (0, 0)
    number = char.get('sort')
    if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        number = UNBILLED
    return (1, number)


def people_by_job(record):
    """Plex Role, Director, Writer and Producer arrays from a record's
    characters (a show's or an episode's extended record).

    Before 1.3.0 every person went into Role, so a show's director or
    creator appeared in the cast list as an actor (Clamp, the manga group,
    as cast of Magic Knight Rayearth). Actors and guest stars are the cast,
    with their character name and photo; crew go under their own heading.
    TVDB_MAX_CAST caps the cast only, TVDB_INCLUDE_CAST and
    TVDB_INCLUDE_CREW switch each side off.

    The cast comes out in TheTVDB's cast order (see _billing_order), not
    in the order the API happens to list the characters.
    """
    out = {}
    chars = record.get('characters') if hasattr(record, 'get') else None
    if not isinstance(chars, list):
        return out
    use_person_photo = config.cast_image_type.strip().lower() == 'person'
    seen = {}
    # Billing order first, so that TVDB_MAX_CAST cuts the list at its end
    # rather than dropping the lead, and "order" below counts from the top
    # of the bill. See _billing_order.
    for char in sorted(chars, key=_billing_order):
        if not isinstance(char, dict):
            continue
        name = person_name(char.get('personName'))
        if not name:
            continue
        people_type = char.get('peopleType') or 'Actor'
        array = JOB_ARRAYS.get(people_type)
        if array is None:
            continue
        if array == 'Role' and not config.include_cast:
            continue
        if array != 'Role' and not config.include_crew:
            continue
        role = text_of(char.get('name')).strip() if array == 'Role' else ''
        if (array, name) in seen:
            # One person, one entry. An actor credited for two characters
            # keeps both, as "A / B", rather than losing the second.
            entry = seen[(array, name)]
            if role and role not in entry.get('role', '').split(' / '):
                entry['role'] = (entry['role'] + ' / ' + role
                                 if entry.get('role') else role)
            continue
        entries = out.setdefault(array, [])
        if array == 'Role' and len(entries) >= config.max_cast:
            continue
        entry = {'tag': name, 'order': len(entries) + 1}
        seen[(array, name)] = entry
        if array == 'Role':
            if role:
                entry['role'] = role
            if use_person_photo:
                thumb = _image_url(char.get('personImgURL') or
                                   char.get('image'))
            else:
                # The character's image. TheTVDB has one for few film
                # roles (2 of The Great Escape's 26), and without it the
                # field is empty, so Plex shows initials. With
                # TVDB_CAST_IMAGE_FALLBACK the actor's own photo stands in
                # for a missing character image; an existing one is never
                # replaced. Off by default.
                thumb = _image_url(char.get('image'))
                if not thumb and config.cast_image_fallback:
                    thumb = _image_url(char.get('personImgURL'))
        else:
            thumb = _image_url(char.get('personImgURL'))
        if thumb:
            entry['thumb'] = thumb
        entries.append(entry)
    return out


def people_from(record):
    """The cast (Plex Role array) from an extended record."""
    return people_by_job(record).get('Role', [])


# Outside ids for a Guid list. Seerr reads ids only from this list, never
# from the combined guid string, and Kometa, Tautulli and the like read it
# too. #21
#
# TheTVDB's remoteIds are picked by their numeric type, never by
# sourceName: four types are all called "TheMovieDB.com" (10 movie, 12 TV,
# 15 person, 28 collection), and a TMDB id of the wrong kind would point
# Seerr at another title. IMDb titles are type 2 (16 and 17 are people and
# companies).
TMDB_TV, TMDB_MOVIE = 12, 10
_IMDB_ID_RE = re.compile(r'^tt\d+$')
_TMDB_ID_RE = re.compile(r'^\d+$')


def outside_guids(ident, record=None, tmdb_type=TMDB_TV, settings=None):
    """[{'id': 'imdb://tt...'}, {'id': 'tmdb://...'}, {'id': 'tvdb://...'}]

    `record` is an extended record (remoteIds) or a search row
    (remote_ids); a base record carries neither, so it gives TheTVDB's own
    id only. A source listed twice with different ids is left out rather
    than guessed. Each source has its own TVDB_GUID_* switch, read from
    `settings` (the caller's config) when given.
    """
    settings = settings or config
    rows = []
    if isinstance(record, dict):
        rows = record.get('remoteIds') or record.get('remote_ids') or []
    sources = (('imdb', 2, _IMDB_ID_RE, settings.guid_imdb),
               ('tmdb', tmdb_type, _TMDB_ID_RE, settings.guid_tmdb))
    out = []
    for scheme, kind, valid, wanted in sources:
        if not wanted:
            continue
        found = set()
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and row.get('type') == kind:
                value = text_of(row.get('id')).strip()
                if valid.match(value):
                    found.add(value)
        if len(found) == 1:
            out.append({'id': '%s://%s' % (scheme, found.pop())})
    if settings.guid_tvdb and ident:
        out.append({'id': 'tvdb://%s' % ident})
    return out


# Plex's own agents tag the US as "United States"; TheTVDB names it in
# full, which would give the same country two filter entries in a library.
COUNTRY_ALIASES = {'United States of America': 'United States'}


def country_tag(name):
    name = text_of(name).strip()
    return COUNTRY_ALIASES.get(name, name)


def tags_from(record, key, limit=None):
    """A Plex tag array (Genre, Country, ...) from a TVDB list field."""
    values = record.get(key)
    if not isinstance(values, list):
        return []
    out = []
    for item in values:
        name = item.get('name') if isinstance(item, dict) else item
        name = text_of(name).strip()
        if name and {'tag': name} not in out:
            out.append({'tag': name})
        if limit and len(out) >= limit:
            break
    return out
