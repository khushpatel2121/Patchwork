from wordwrap import wrap


def test_empty():
    assert wrap("", 5) == []


def test_fits_exactly():
    assert wrap("the quick brown fox", 9) == ["the quick", "brown fox"]


def test_one_over_the_limit():
    assert wrap("aaaa bbbbb", 9) == ["aaaa", "bbbbb"]


def test_long_word_stays_whole():
    assert wrap("supercalifragilistic", 5) == ["supercalifragilistic"]
