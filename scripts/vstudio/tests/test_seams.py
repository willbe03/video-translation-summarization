"""Joining overlapping windows: no word twice, none lost, times in order."""

from vstudio.asr.base import Word
from vstudio.asr.seams import flatten, merge_seams


def merged(left, right, seam=10.0, overlap=1.0):
    return merge_seams([left, right], [seam], overlap)


def test_unmatched_words_belong_to_the_side_of_the_seam_their_midpoint_is_on():
    left = [Word("before", 9.6, 10.1), Word("padding", 10.2, 10.4)]
    right = [Word("fragment", 9.1, 9.3), Word("after", 10.1, 10.2, repaired=True)]
    assert merged(left, right) == [[left[0]], [right[1]]]


def test_a_word_both_windows_heard_is_kept_once_despite_jitter():
    left = [Word("Wait,", 9.80, 10.08)]
    right = [Word("wait", 9.9, 10.14), Word("here.", 10.2, 10.55)]
    assert merged(left, right) == [left, [right[1]]]


def test_a_shared_word_does_not_replace_the_left_window_core_with_right_padding():
    left = [Word("one", 9.65, 9.8), Word("two", 9.8, 9.95)]
    right = [Word("one", 9.65, 9.8), Word("too", 9.8, 9.95), Word("three", 10.0, 10.1)]
    assert merged(left, right) == [left, [right[2]]]


def test_rapid_repetition_is_matched_in_order():
    left = [Word("不", 9.76, 9.88), Word("不！", 9.88, 10.00)]
    right = [Word("不", 9.86, 9.98), Word("不。", 9.98, 10.10)]
    assert [w.text for w in flatten(merged(left, right))] == ["不", "不！"]


def test_a_word_each_window_puts_across_the_seam_is_not_lost():
    left = [Word("left", 9.0, 9.4), Word("x", 10.0, 10.1)]
    right = [Word("x", 9.9, 10.0), Word("right", 10.5, 10.8)]
    assert [w.text for w in flatten(merged(left, right))] == ["left", "x", "right"]


def test_far_apart_tokens_are_not_treated_as_the_same_word():
    left = [Word("的", 9.1, 9.2)]
    right = [Word("的", 10.7, 10.8)]
    assert [w.text for w in flatten(merged(left, right))] == ["的", "的"]


def test_words_outside_the_overlap_stay_and_a_middle_window_is_trimmed_at_both_ends():
    groups = [
        [Word("a", 1, 2), Word("edge", 10.6, 10.9)],
        [Word("cut", 9.05, 9.2), Word("b", 15, 16), Word("edge2", 20.5, 20.9)],
        [Word("cut2", 19.1, 19.3), Word("c", 25, 26)],
    ]
    assert [[w.text for w in g] for g in merge_seams(groups, [10.0, 20.0], 1.0)] == [
        ["a"], ["b"], ["c"]
    ]


def test_flattening_keeps_start_times_in_order():
    words = flatten([[Word("a", 9.9, 10.05)], [Word("b", 9.85, 10.2)]])
    assert [(w.start, w.end) for w in words] == [(9.9, 10.05), (9.9, 10.2)]


def test_a_word_one_window_split_in_two_is_kept_once_whichever_side_wins():
    pieces = [Word("今", 9.85, 9.95), Word("天", 10.0, 10.2)]
    after = merged([Word("我们", 9.2, 9.5), Word("今天", 9.88, 10.2)],
                   [Word("们", 9.4, 9.5), *pieces, Word("去", 10.6, 10.8)])
    assert "".join(w.text for w in flatten(after)) == "我们今天去"
    before = merged([Word("我们", 9.2, 9.5), *pieces],
                    [Word("今天", 9.8, 10.1), Word("去", 10.6, 10.8)])
    assert "".join(w.text for w in flatten(before)) == "我们今天去"
