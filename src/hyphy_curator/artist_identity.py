"""Resolve conservative public artist-name corrections for native verification."""

from dataclasses import dataclass
import json
from threading import Lock
from time import monotonic
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from hyphy_curator.catalog import normalized
from hyphy_curator.musicbrainz import PROCESS_PACER
from hyphy_curator.sources import MBID, MUSICBRAINZ_ARTISTS


RESULT_LIMIT = 12
REQUEST_TIMEOUT = 2.0
MAX_RESPONSE_BYTES = 250_000
ITUNES_RESULT_LIMIT = 24
_itunes_admission = Lock()
_itunes_next = float('-inf')


@dataclass(frozen=True)
class ArtistNameEvidence:
    name: str
    artist_id: str
    source: str
    basis: str
    recording_leads: tuple[tuple[tuple[str,str],str], ...] = ()


def _get_document(url):
    request = Request(url, headers={'User-Agent': 'hyphy-curator/0.1 (https://github.com/robertschultz/hyphy-curator)',
                                    'Accept': 'application/json'})
    with urlopen(request, timeout=REQUEST_TIMEOUT) as response:
        raw = response.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError('Artist search response exceeded its bounded size.')
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise ValueError('Artist search did not return a metadata document.')
    return result


def _get_itunes(url):
    global _itunes_next
    with _itunes_admission:
        now = monotonic()
        if now < _itunes_next:
            return {}
        _itunes_next = now + 3.1
    return _get_document(url)


def _repeated_letter_variant(left, right):
    left_words, right_words = left.split(), right.split()
    if len(left_words) != len(right_words) or len(left_words) < 2:
        return False
    differences = [(a,b) for a,b in zip(left_words,right_words) if a != b]
    if len(differences) != 1:
        return False
    shorter, longer = sorted(differences[0],key=len)
    if len(longer) != len(shorter)+1 or len(shorter)<3:
        return False
    return any(longer[i].isalpha() and longer[i]==longer[i-1] and longer[:i]+longer[i+1:]==shorter
               for i in range(1,len(longer)))


def suggest_artist_name(name, *, fetch=_get_document, pacer=PROCESS_PACER):
    """Offer at most one spelling proposal, never authority to load a recording.

    A separate client must confirm the exact corrected artist in its present
    playback catalog. An exact literal artist identity keeps precedence even
    when a similarly named result is more popular.
    """
    if not isinstance(name,str) or len(name)>120:
        return None
    needle = normalized(name)
    words = needle.split()
    if not words or len(words)>6 or any(not word.isalnum() for word in words):
        return None
    approximate = ' AND '.join(f'artist:{word}~1' if len(word)>=3 else f'artist:{word}' for word in words)
    query = f'artist:"{needle}" OR alias:"{needle}" OR ({approximate})'
    url = MUSICBRAINZ_ARTISTS+'?'+urlencode({'query':query,'fmt':'json','limit':RESULT_LIMIT})
    document = pacer.fetch(fetch,url)
    rows = document.get('artists') if isinstance(document,dict) else None
    if not isinstance(rows,list):
        raise ValueError('Artist search did not return an artist index page.')
    total = document.get('count',len(rows))
    if type(total) is not int or total!=len(rows) or total>RESULT_LIMIT:
        return None  # A truncated or inconsistent page cannot establish uniqueness.
    proposed = {}
    for row in rows[:RESULT_LIMIT]:
        if not isinstance(row,dict):
            continue
        artist_id, display = row.get('id'), row.get('name')
        if (not isinstance(artist_id,str) or not MBID.fullmatch(artist_id)
                or not isinstance(display,str) or not 2<=len(display)<=120 or not display.isprintable()):
            continue
        key = normalized(display)
        if key == needle:
            return None
        names = row.get('aliases')
        aliases = (normalized(alias['name']) for alias in names if isinstance(alias,dict)
                   and isinstance(alias.get('name'),str)) if isinstance(names,list) else ()
        basis = 'source-alias' if needle in aliases else 'repeated-letter' if _repeated_letter_variant(needle,key) else None
        if basis:
            previous = proposed.get(artist_id)
            if previous and normalized(previous.name)!=key:
                return None
            proposed[artist_id]=ArtistNameEvidence(display,artist_id,'musicbrainz',basis)
    return next(iter(proposed.values())) if len(proposed)==1 else None


def itunes_artist_evidence(name, *, fetch=_get_itunes):
    """Bind a named spelling proposal to explicitly credited public song IDs."""
    if not isinstance(name,str) or len(name)>120:
        return None
    needle = normalized(name)
    if not 2<=len(needle.split())<=6:
        return None
    url = 'https://itunes.apple.com/search?'+urlencode({'term':needle,'country':'US','media':'music',
                              'entity':'song','attribute':'artistTerm','limit':ITUNES_RESULT_LIMIT})
    document = fetch(url)
    rows = document.get('results') if isinstance(document,dict) else None
    if not isinstance(rows,list):
        return None
    groups = {}
    for row in rows[:ITUNES_RESULT_LIMIT]:
        if not isinstance(row,dict) or row.get('kind')!='song':
            continue
        display, artist_id = row.get('artistName'), row.get('artistId')
        if (not isinstance(display,str) or not 2<=len(display)<=120 or not display.isprintable()
                or type(artist_id) is not int or artist_id<=0):
            continue
        key=normalized(display)
        if key==needle:
            return None
        if not _repeated_letter_variant(needle,key):
            continue
        group=groups.setdefault(artist_id,(display,{}))
        if normalized(group[0])!=key:
            return None
        track_id, source_url = row.get('trackId'), row.get('trackViewUrl')
        if type(track_id) is int and track_id>0 and isinstance(source_url,str) and len(source_url)<=512:
            group[1][track_id]=source_url
    if len(groups)!=1:
        return None
    artist_id, (display, tracks) = next(iter(groups.items()))
    if len(tracks)<2:
        return None
    leads=tuple((('itunes-store',str(track_id)),url) for track_id,url in tracks.items())
    return ArtistNameEvidence(display,str(artist_id),'itunes-store','recording-backed-repeat',leads)


def opening_artist_evidence(name, *, primary=suggest_artist_name, backup=itunes_artist_evidence):
    """Use a second source only when the primary could not answer."""
    try:
        return primary(name)
    except OSError:
        return backup(name)
