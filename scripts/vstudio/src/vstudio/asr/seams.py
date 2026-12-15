"""Join the words of overlapping windows into one transcript.

Neighbouring windows share a little audio on both sides of each seam, so the
words there come back twice. They are aligned as token sequences: a word both
windows heard is kept once, from the window whose core holds it, and a word
only one window heard is kept if it falls on that window's side of the seam.
Words near a window's padded edge are the ones a cut can garble, and they are
always on the far side of the seam, so they are dropped.
"""

from __future__ import annotations

from difflib import SequenceMatcher

from vstudio.asr.base import Word

# Two copies of a word further apart than this are different words.
JITTER = 0.5


def _mid(word: Word) -> float:
    return (word.start + word.end) / 2


def _token(word: Word) -> str:
    return "".join(c for c in word.text.casefold() if c.isalnum()) or word.text


def _join(left: list[Word], right: list[Word], seam: float, overlap: float) -> tuple[set[int], set[int]]:
    """Indices to drop from each side of one seam."""
    a = [i for i, w in enumerate(left) if _mid(w) >= seam - overlap]
    b = [j for j, w in enumerate(right) if _mid(w) < seam + overlap]
    matcher = SequenceMatcher(None, [_token(left[i]) for i in a], [_token(right[j]) for j in b],
                              autojunk=False)
    pairs = [
        (i, j)
        for block in matcher.get_matching_blocks()
        for i, j in zip(range(block.a, block.a + block.size), range(block.b, block.b + block.size))
        if abs(_mid(left[a[i]]) - _mid(right[b[j]])) <= JITTER
    ]
    # Shared words before the seam come from the left, the rest from the right.
    split = next((k for k, (i, j) in enumerate(pairs)
                  if (_mid(left[a[i]]) + _mid(right[b[j]])) / 2 >= seam), len(pairs))
    last_left = pairs[split - 1] if split else (-1, -1)
    first_right = pairs[split] if split < len(pairs) else (len(a), len(b))
    drop_left = {a[i] for i in range(len(a))
                 if i >= first_right[0] or (i > last_left[0] and _mid(left[a[i]]) >= seam)}
    drop_right = {b[j] for j in range(len(b))
                  if j <= last_left[1] or (j < first_right[1] and _mid(right[b[j]]) < seam)}
    gap_left = [a[i] for i in range(last_left[0] + 1, first_right[0])]
    gap_right = [b[j] for j in range(last_left[1] + 1, first_right[1])]
    _resplit(left, gap_left, drop_left, right, gap_right, drop_right, seam)
    _resplit(right, gap_right, drop_right, left, gap_left, drop_left, seam)
    return drop_left, drop_right


def _resplit(words: list[Word], gap: list[int], drop: set[int],
             other: list[Word], other_gap: list[int], other_drop: set[int], seam: float) -> None:
    """A word across the seam that the other window split in pieces, as 今天 and 今 天:
    keep exactly one version, whichever side the whole word fell on."""
    for k in gap:
        word = words[k]
        if not word.start < seam < word.end:
            continue
        pieces = [j for j in other_gap if word.start <= _mid(other[j]) <= word.end]
        if len(pieces) > 1 and "".join(_token(other[j]) for j in pieces) == _token(word):
            if k in drop:
                other_drop.difference_update(pieces)
            else:
                other_drop.update(pieces)


def merge_seams(groups: list[list[Word]], seams: list[float], overlap: float) -> list[list[Word]]:
    """groups are each window's words on the source clock; seams[i] joins i and i+1."""
    drops: list[set[int]] = [set() for _ in groups]
    for i, seam in enumerate(seams):
        left, right = _join(groups[i], groups[i + 1], seam, overlap)
        drops[i] |= left
        drops[i + 1] |= right
    return [[w for k, w in enumerate(group) if k not in drop] for group, drop in zip(groups, drops)]


def flatten(groups: list[list[Word]]) -> list[Word]:
    """One word list whose start times never go backwards across a seam."""
    words: list[Word] = []
    for group in groups:
        for word in group:
            if words and word.start < words[-1].start:
                word = Word(word.text, words[-1].start, max(word.end, words[-1].start), word.repaired)
            words.append(word)
    return words
