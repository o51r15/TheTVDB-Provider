"""The language and country Plex asks for, as TheTVDB codes.

Plex sends the library's language (its General settings) and certification
country (its Advanced settings) on every request: as query parameters on a
GET, and as headers on a match POST. Language arrives as an ISO 639-1 tag,
`de` or `de-DE`; country as an ISO 3166 alpha-2 code, `DE`. TheTVDB wants
three-letter codes, and its own /languages and /countries lists can't do
the conversion: their shortCode fields are empty.

So the tables here come from the ISO standards, checked against the ids
TheTVDB returned on 2026-11-30 (THETVDB_LANGUAGES and THETVDB_COUNTRIES
below; the tests fail if a table points anywhere outside them). A code
TheTVDB doesn't know would only cost a translation, which falls back to
the base record, never a broken response.

TVDB_LANGUAGE, when set, is a global override: every library gets that
language whatever Plex sends. It has no say over the country.
"""

from flask import has_request_context, request

from .config import config

DEFAULT_LANGUAGE = 'eng'
DEFAULT_COUNTRY = 'usa'

# TheTVDB's language and country ids as of 2026-11-30.
THETVDB_LANGUAGES = frozenset('''
    aar abk afr aka amh ara arg asm ava ave aym aze bak bam bel ben bih bis
    bod bos bre bul cat ces cha che chu chv cor cos cre cym dan deu div dzo
    ell eng epo est eus ewe fao fas fij fin fra fry ful gla gle glg glv grn
    guj hat hau heb her hin hmo hrv hun hye ibo ido iii iku ile ina ind ipk
    isl ita jav jpn kal kan kas kat kau kaz khm kik kin kir kom kon kor kua
    kur lao lat lav lim lin lit ltz lub lug mah mal mar mkd mlg mlt mon mri
    msa mya nau nav nbl nde ndo nep nld nor nya oci oji ori orm oss pan pli
    pol por pt pus que roh ron run rus sag san sin slk slv sme smo sna snd som
    sot spa sqi srd srp ssw sun swa swe tah tam tat tel tgk tgl tha tir ton
    tsn tso tuk tur twi uig ukr urd uzb ven vie vol wln wol xho yid yor yue
    zha zho zhtw zul
'''.split())

THETVDB_COUNTRIES = frozenset('''
    abw afg ago aia ala alb and are arg arm asm ata atf atg aus aut aze bdi
    bel ben bes bfa bgd bgr bhr bhs bih blm blr blz bmu bol bra brb brn btn
    bvt bwa caf can cck che chl chn civ cmr cod cog cok col com cpv cri cub
    cuw cxr cym cyp cze deu dji dma dnk dom dza ecu egy eri esh esp est eth
    fin fji flk fra fro fsm gab gbr geo ggy gha gib gin glp gmb gnb gnq grc
    grd grl gtm guf gum guy hkg hmd hnd hrv hti hun idn imn ind iot irl irn
    irq isl isr ita jam jey jor jpn kaz ken kgz khm kir kna kor kwt lao lbn
    lbr lby lca lie lka lso ltu lux lva mac maf mar mco mda mdg mdv mex mhl
    mkd mli mlt mmr mne mng mnp moz mrt msr mtq mus mwi mys myt nam ncl ner
    nfk nga nic niu nld nor npl nru nzl omn pak pan pcn per phl plw png pol
    pri prk prt pry pse pyf qat reu rou rus rwa sau sdn sen sgp sgs shn sjm
    slb sle slv smr som spm srb ssd stp sur svk svn swe swz sxm syc syr tca
    tcd tgo tha tjk tkl tkm tls ton tto tun tur tuv twn tza uga ukr umi unk
    ury usa uzb vat vct ven vgb vir vnm vut wlf wsm yem yug zaf zmb zwe
'''.split())

# ISO 639-1 to ISO 639-2/T, which is what TheTVDB uses for everything but
# its regional entries.
LANGUAGES = {
    'aa': 'aar', 'ab': 'abk', 'ae': 'ave', 'af': 'afr', 'ak': 'aka',
    'am': 'amh', 'an': 'arg', 'ar': 'ara', 'as': 'asm', 'av': 'ava',
    'ay': 'aym', 'az': 'aze', 'ba': 'bak', 'be': 'bel', 'bg': 'bul',
    'bi': 'bis', 'bm': 'bam', 'bn': 'ben', 'bo': 'bod', 'br': 'bre',
    'bs': 'bos', 'ca': 'cat', 'ce': 'che', 'ch': 'cha', 'co': 'cos',
    'cr': 'cre', 'cs': 'ces', 'cu': 'chu', 'cv': 'chv', 'cy': 'cym',
    'da': 'dan', 'de': 'deu', 'dv': 'div', 'dz': 'dzo', 'ee': 'ewe',
    'el': 'ell', 'en': 'eng', 'eo': 'epo', 'es': 'spa', 'et': 'est',
    'eu': 'eus', 'fa': 'fas', 'ff': 'ful', 'fi': 'fin', 'fj': 'fij',
    'fo': 'fao', 'fr': 'fra', 'fy': 'fry', 'ga': 'gle', 'gd': 'gla',
    'gl': 'glg', 'gn': 'grn', 'gu': 'guj', 'gv': 'glv', 'ha': 'hau',
    'he': 'heb', 'hi': 'hin', 'ho': 'hmo', 'hr': 'hrv', 'ht': 'hat',
    'hu': 'hun', 'hy': 'hye', 'hz': 'her', 'ia': 'ina', 'id': 'ind',
    'ie': 'ile', 'ig': 'ibo', 'ii': 'iii', 'ik': 'ipk', 'io': 'ido',
    'is': 'isl', 'it': 'ita', 'iu': 'iku', 'ja': 'jpn', 'jv': 'jav',
    'ka': 'kat', 'kg': 'kon', 'ki': 'kik', 'kj': 'kua', 'kk': 'kaz',
    'kl': 'kal', 'km': 'khm', 'kn': 'kan', 'ko': 'kor', 'kr': 'kau',
    'ks': 'kas', 'ku': 'kur', 'kv': 'kom', 'kw': 'cor', 'ky': 'kir',
    'la': 'lat', 'lb': 'ltz', 'lg': 'lug', 'li': 'lim', 'ln': 'lin',
    'lo': 'lao', 'lt': 'lit', 'lu': 'lub', 'lv': 'lav', 'mg': 'mlg',
    'mh': 'mah', 'mi': 'mri', 'mk': 'mkd', 'ml': 'mal', 'mn': 'mon',
    'mr': 'mar', 'ms': 'msa', 'mt': 'mlt', 'my': 'mya', 'na': 'nau',
    'nd': 'nde', 'ne': 'nep', 'ng': 'ndo', 'nl': 'nld', 'no': 'nor',
    'nr': 'nbl', 'nv': 'nav', 'ny': 'nya', 'oc': 'oci', 'oj': 'oji',
    'om': 'orm', 'or': 'ori', 'os': 'oss', 'pa': 'pan', 'pi': 'pli',
    'pl': 'pol', 'ps': 'pus', 'pt': 'por', 'qu': 'que', 'rm': 'roh',
    'rn': 'run', 'ro': 'ron', 'ru': 'rus', 'rw': 'kin', 'sa': 'san',
    'sc': 'srd', 'sd': 'snd', 'se': 'sme', 'sg': 'sag', 'si': 'sin',
    'sk': 'slk', 'sl': 'slv', 'sm': 'smo', 'sn': 'sna', 'so': 'som',
    'sq': 'sqi', 'sr': 'srp', 'ss': 'ssw', 'st': 'sot', 'su': 'sun',
    'sv': 'swe', 'sw': 'swa', 'ta': 'tam', 'te': 'tel', 'tg': 'tgk',
    'th': 'tha', 'ti': 'tir', 'tk': 'tuk', 'tl': 'tgl', 'tn': 'tsn',
    'to': 'ton', 'tr': 'tur', 'ts': 'tso', 'tt': 'tat', 'tw': 'twi',
    'ty': 'tah', 'ug': 'uig', 'uk': 'ukr', 'ur': 'urd', 'uz': 'uzb',
    've': 'ven', 'vi': 'vie', 'vo': 'vol', 'wa': 'wln', 'wo': 'wol',
    'xh': 'xho', 'yi': 'yid', 'yo': 'yor', 'za': 'zha', 'zh': 'zho',
    'zu': 'zul',
    # TheTVDB has one Norwegian; Plex may send either written form.
    'nb': 'nor', 'nn': 'nor',
    # Retired codes some clients still send.
    'bh': 'bih', 'in': 'ind', 'iw': 'heb', 'ji': 'yid',
}

# Regional variants TheTVDB keeps apart. Checked before the base language,
# so pt-BR gets Brazilian Portuguese and plain pt gets Portugal's.
LANGUAGE_REGIONS = {
    'pt-br': 'pt', 'pt-pt': 'por',
    'zh-tw': 'zhtw', 'zh-hant': 'zhtw',
    'zh-hk': 'yue', 'zh-mo': 'yue',
    'zh-cn': 'zho', 'zh-sg': 'zho', 'zh-hans': 'zho',
}

# ISO 3166 alpha-2 to alpha-3.
COUNTRIES = {
    'ad': 'and', 'ae': 'are', 'af': 'afg', 'ag': 'atg', 'ai': 'aia', 'al': 'alb',
    'am': 'arm', 'ao': 'ago', 'aq': 'ata', 'ar': 'arg', 'as': 'asm', 'at': 'aut',
    'au': 'aus', 'aw': 'abw', 'ax': 'ala', 'az': 'aze', 'ba': 'bih', 'bb': 'brb',
    'bd': 'bgd', 'be': 'bel', 'bf': 'bfa', 'bg': 'bgr', 'bh': 'bhr', 'bi': 'bdi',
    'bj': 'ben', 'bl': 'blm', 'bm': 'bmu', 'bn': 'brn', 'bo': 'bol', 'bq': 'bes',
    'br': 'bra', 'bs': 'bhs', 'bt': 'btn', 'bv': 'bvt', 'bw': 'bwa', 'by': 'blr',
    'bz': 'blz', 'ca': 'can', 'cc': 'cck', 'cd': 'cod', 'cf': 'caf', 'cg': 'cog',
    'ch': 'che', 'ci': 'civ', 'ck': 'cok', 'cl': 'chl', 'cm': 'cmr', 'cn': 'chn',
    'co': 'col', 'cr': 'cri', 'cu': 'cub', 'cv': 'cpv', 'cw': 'cuw', 'cx': 'cxr',
    'cy': 'cyp', 'cz': 'cze', 'de': 'deu', 'dj': 'dji', 'dk': 'dnk', 'dm': 'dma',
    'do': 'dom', 'dz': 'dza', 'ec': 'ecu', 'ee': 'est', 'eg': 'egy', 'eh': 'esh',
    'er': 'eri', 'es': 'esp', 'et': 'eth', 'fi': 'fin', 'fj': 'fji', 'fk': 'flk',
    'fm': 'fsm', 'fo': 'fro', 'fr': 'fra', 'ga': 'gab', 'gb': 'gbr', 'gd': 'grd',
    'ge': 'geo', 'gf': 'guf', 'gg': 'ggy', 'gh': 'gha', 'gi': 'gib', 'gl': 'grl',
    'gm': 'gmb', 'gn': 'gin', 'gp': 'glp', 'gq': 'gnq', 'gr': 'grc', 'gs': 'sgs',
    'gt': 'gtm', 'gu': 'gum', 'gw': 'gnb', 'gy': 'guy', 'hk': 'hkg', 'hm': 'hmd',
    'hn': 'hnd', 'hr': 'hrv', 'ht': 'hti', 'hu': 'hun', 'id': 'idn', 'ie': 'irl',
    'il': 'isr', 'im': 'imn', 'in': 'ind', 'io': 'iot', 'iq': 'irq', 'ir': 'irn',
    'is': 'isl', 'it': 'ita', 'je': 'jey', 'jm': 'jam', 'jo': 'jor', 'jp': 'jpn',
    'ke': 'ken', 'kg': 'kgz', 'kh': 'khm', 'ki': 'kir', 'km': 'com', 'kn': 'kna',
    'kp': 'prk', 'kr': 'kor', 'kw': 'kwt', 'ky': 'cym', 'kz': 'kaz', 'la': 'lao',
    'lb': 'lbn', 'lc': 'lca', 'li': 'lie', 'lk': 'lka', 'lr': 'lbr', 'ls': 'lso',
    'lt': 'ltu', 'lu': 'lux', 'lv': 'lva', 'ly': 'lby', 'ma': 'mar', 'mc': 'mco',
    'md': 'mda', 'me': 'mne', 'mf': 'maf', 'mg': 'mdg', 'mh': 'mhl', 'mk': 'mkd',
    'ml': 'mli', 'mm': 'mmr', 'mn': 'mng', 'mo': 'mac', 'mp': 'mnp', 'mq': 'mtq',
    'mr': 'mrt', 'ms': 'msr', 'mt': 'mlt', 'mu': 'mus', 'mv': 'mdv', 'mw': 'mwi',
    'mx': 'mex', 'my': 'mys', 'mz': 'moz', 'na': 'nam', 'nc': 'ncl', 'ne': 'ner',
    'nf': 'nfk', 'ng': 'nga', 'ni': 'nic', 'nl': 'nld', 'no': 'nor', 'np': 'npl',
    'nr': 'nru', 'nu': 'niu', 'nz': 'nzl', 'om': 'omn', 'pa': 'pan', 'pe': 'per',
    'pf': 'pyf', 'pg': 'png', 'ph': 'phl', 'pk': 'pak', 'pl': 'pol', 'pm': 'spm',
    'pn': 'pcn', 'pr': 'pri', 'ps': 'pse', 'pt': 'prt', 'pw': 'plw', 'py': 'pry',
    'qa': 'qat', 're': 'reu', 'ro': 'rou', 'rs': 'srb', 'ru': 'rus', 'rw': 'rwa',
    'sa': 'sau', 'sb': 'slb', 'sc': 'syc', 'sd': 'sdn', 'se': 'swe', 'sg': 'sgp',
    'sh': 'shn', 'si': 'svn', 'sj': 'sjm', 'sk': 'svk', 'sl': 'sle', 'sm': 'smr',
    'sn': 'sen', 'so': 'som', 'sr': 'sur', 'ss': 'ssd', 'st': 'stp', 'sv': 'slv',
    'sx': 'sxm', 'sy': 'syr', 'sz': 'swz', 'tc': 'tca', 'td': 'tcd', 'tf': 'atf',
    'tg': 'tgo', 'th': 'tha', 'tj': 'tjk', 'tk': 'tkl', 'tl': 'tls', 'tm': 'tkm',
    'tn': 'tun', 'to': 'ton', 'tr': 'tur', 'tt': 'tto', 'tv': 'tuv', 'tw': 'twn',
    'tz': 'tza', 'ua': 'ukr', 'ug': 'uga', 'um': 'umi', 'us': 'usa', 'uy': 'ury',
    'uz': 'uzb', 'va': 'vat', 'vc': 'vct', 've': 'ven', 'vg': 'vgb', 'vi': 'vir',
    'vn': 'vnm', 'vu': 'vut', 'wf': 'wlf', 'ws': 'wsm', 'ye': 'yem', 'yt': 'myt',
    'za': 'zaf', 'zm': 'zmb', 'zw': 'zwe',
    # Not in ISO 3166, but TheTVDB has them.
    'xk': 'unk', 'yu': 'yug',
    'uk': 'gbr',
}


# alpha-3 back to alpha-2, for Plex's country-prefixed ratings (gb/18).
# Built from the ISO entries only, so gbr gives gb, not the uk alias.
COUNTRY_ALPHA2 = {code: tag for tag, code in COUNTRIES.items() if tag != 'uk'}


def _prefixes(raw):
    """zh-Hant-HK -> zh-hant-hk, zh-hant, zh."""
    tag = (raw or '').strip().lower().replace('_', '-')
    # Four parts is more than any tag Plex sends (language, script,
    # region). The header is the client's to write, and every part used to
    # get a prefix of its own: 8,000 parts took 65 MB.
    parts = [p for p in tag.split('-', 8) if p][:4]
    return ['-'.join(parts[:n]) for n in range(len(parts), 0, -1)]


def tvdb_language(raw, tvdb_first=False):
    """A TheTVDB language id for a Plex language tag, else None.

    tvdb_first is for TVDB_LANGUAGE, which has always taken TheTVDB's own
    ids: there `pt` keeps meaning Brazilian Portuguese, as it did in 1.0.
    """
    if tvdb_first:
        code = (raw or '').strip().lower()
        if code in THETVDB_LANGUAGES:
            return code
    for tag in _prefixes(raw):
        found = LANGUAGE_REGIONS.get(tag) or LANGUAGES.get(tag)
        if found:
            return found
        if tag in THETVDB_LANGUAGES:
            return tag
    return None


def tvdb_country(raw):
    """A TheTVDB country id for a Plex country code, else None."""
    code = (raw or '').strip().lower()
    if code in COUNTRIES:
        return COUNTRIES[code]
    if code in THETVDB_COUNTRIES:
        return code
    return None


def plex_value(name):
    """A value Plex sent as a query parameter or a header, else ''."""
    if not has_request_context():
        return ''
    return (request.args.get(name) or request.headers.get(name) or '').strip()


def request_language():
    """TheTVDB language for this request.

    TVDB_LANGUAGE if set, else the library's language, else English.
    """
    if config.language:
        return tvdb_language(config.language, tvdb_first=True) or \
            config.language
    return tvdb_language(plex_value('X-Plex-Language')) or DEFAULT_LANGUAGE


def request_languages():
    """This request's language, then TVDB_LANGUAGE_FALLBACKS, no repeats.

    The order translations and artwork are tried in.
    """
    out = [request_language()]
    for code in config.language_fallbacks:
        code = tvdb_language(code, tvdb_first=True) or code
        if code and code not in out:
            out.append(code)
    return out


def request_country():
    """TheTVDB country for this request: the library's, else the US."""
    return tvdb_country(plex_value('X-Plex-Country')) or DEFAULT_COUNTRY
