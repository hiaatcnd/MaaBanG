"""Pure decisions for online rooms; no UI or network dependencies."""
from difflib import SequenceMatcher
from functools import lru_cache
import unicodedata
from chart_policy import ChartSelection
from song_catalog import RECOGNITION_BY_ID, recognition_titles
from song_navigation import title_key

ROOM_TIMEOUT = 180.

class RoomInterrupted(RuntimeError):
    pass


def retry_delay(failures):
    return (3,6,12,24,30)[min(max(failures-1,0),4)]


@lru_cache(maxsize=8192)
def recognition_key(text):
    # OCR often changes the number/style of dots, quotes, dashes and decorations.
    return ''.join(c for c in title_key(text)
                   if not unicodedata.category(c).startswith(('P', 'S')))


def _edit_distance(left, right):
    previous = list(range(len(right)+1))
    for i, a in enumerate(left, 1):
        current = [i]
        for j, b in enumerate(right, 1):
            current.append(min(current[-1]+1, previous[j]+1, previous[j-1]+(a != b)))
        previous = current
    return previous[-1]


def final_song_candidates(title, band=''):
    exact_key=title_key(title)
    matches=[song for song in RECOGNITION_BY_ID.values() if exact_key in
             {title_key(v) for v in recognition_titles(song)}]
    if not matches:
        key = recognition_key(title)
        if key:
            matches = [song for song in RECOGNITION_BY_ID.values()
                       if key in {recognition_key(v) for v in recognition_titles(song)}]
    if len(matches) > 1 and band:
        narrowed = [s for s in matches if recognition_key(band) in
                    {recognition_key(v) for v in (s.get('band',''),*s.get('band_aliases',[]))}]
        if narrowed:
            matches = narrowed
    return matches


def disambiguating_difficulty(candidates, current_difficulty=None):
    """Return a difficulty whose chart level uniquely distinguishes all candidates."""
    order = [d for d in ('hard', 'normal', 'easy', 'expert', 'special') if d != current_difficulty]
    for difficulty in order:
        levels = [song.get('difficulties', {}).get(difficulty, {}).get('level') for song in candidates]
        if all(level is not None for level in levels) and len(set(levels)) == len(candidates):
            return difficulty
    return None


def final_song(title, band='', *, difficulty=None, level=None, special_visible=None):
    error = f'最终歌曲无法唯一识别：{title} / {band}'
    def disambiguate(matches):
        if len(matches)>1 and band:
            matches=[s for s in matches if recognition_key(band) in
                     {recognition_key(v) for v in (s.get('band',''),*s.get('band_aliases',[]))}]
        if len(matches)>1 and special_visible is not None:
            narrowed=[s for s in matches if ('special' in s.get('difficulties',{}))==bool(special_visible)]
            if narrowed:
                matches=narrowed
        if len(matches)>1 and difficulty and level is not None:
            narrowed=[s for s in matches if s.get('difficulties',{}).get(difficulty,{}).get('level')==level]
            if narrowed:
                matches=narrowed
        if len(matches)!=1:
            raise ValueError(error)
        return matches[0]

    exact_key=title_key(title)
    matches=[song for song in RECOGNITION_BY_ID.values() if exact_key in
             {title_key(v) for v in recognition_titles(song)}]
    if matches:
        return disambiguate(matches)
    key = recognition_key(title)
    if not key:
        raise ValueError(error)
    candidates = [(song, {recognition_key(v) for v in recognition_titles(song)})
                  for song in RECOGNITION_BY_ID.values()]
    matches = [song for song, names in candidates if key in names]
    if matches:
        return disambiguate(matches)
    # Missing boundary characters use the same typo scoring as interior errors.
    if len(key)<6:
        raise ValueError(error)
    ranked = []
    for song, names in candidates:
        if band and recognition_key(band) not in {
                recognition_key(v) for v in (song.get('band',''), *song.get('band_aliases',[]))}:
            continue
        scored = [(SequenceMatcher(None, key, name, autojunk=False).ratio(), name)
                  for name in names if name and abs(len(name)-len(key))<=2]
        if scored:
            score, name = max(scored)
            ranked.append((score, song, name))
    ranked.sort(key=lambda row: row[0], reverse=True)
    if not ranked:
        raise ValueError(error)
    score, song, name = ranked[0]
    allowance = 1 if max(len(key),len(name))<12 else 2
    if (score<.82 or _edit_distance(key,name)>allowance or
            (len(ranked)>1 and score-ranked[1][0]<.08)):
        raise ValueError(error)
    return song


def final_selection(song, requested, special_visible):
    actual='expert' if requested=='special' and not special_visible else requested
    return ChartSelection.from_recognized(song,actual)


class RoomClock:
    def __init__(self, now):
        self.entered=now
        self.ready_at=None
        self.started=False

    def begin_ready_wait(self, now):
        """Grant one bounded wait after final verification, never on OCR flicker."""
        if self.ready_at is not None or self.started:
            return False
        if self.expired(now):
            raise RoomInterrupted(self.timeout_reason)
        self.ready_at=now
        return True

    @property
    def timeout_reason(self):
        return ('准备完成后3分钟未开演' if self.ready_at is not None else
                '房间3分钟未开演（匹配及选曲阶段）')

    def expired(self, now):
        since=self.entered if self.ready_at is None else self.ready_at
        return not self.started and now-since>=ROOM_TIMEOUT
