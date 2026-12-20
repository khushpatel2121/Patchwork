from intervals import merge_intervals


def test_empty():
    assert merge_intervals([]) == []


def test_overlapping():
    assert merge_intervals([(1, 3), (2, 6), (8, 10)]) == [(1, 6), (8, 10)]


def test_unsorted():
    assert merge_intervals([(5, 7), (1, 2)]) == [(1, 2), (5, 7)]


def test_touching():
    assert merge_intervals([(1, 3), (3, 5)]) == [(1, 5)]
