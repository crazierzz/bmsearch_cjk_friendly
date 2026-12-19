import pytest

from bmsearch import parse
from bmsearch.models import UsageError


def test_parse_words_are_and():
    q = parse.parse("example 1999")
    assert [t.text for t in q.terms] == ["example", "1999"]
    assert q.positive_words == ["example", "1999"]


def test_quotes_are_not_syntax():
    """A quote is punctuation like '.', not a phrase delimiter (§2.1)."""
    q = parse.parse('"The Example" 1999')
    assert [t.text for t in q.terms] == ["the", "example", "1999"]
    assert q.echo() == "the | example | 1999"


def test_quotes_around_one_word_are_dropped():
    q = parse.parse('"国配"')
    assert [t.text for t in q.terms] == ["国配"]


def test_apostrophe_is_punctuation():
    # the apostrophe splits the token into two pieces; the 1-char one is
    # rejected by the minimum length rule, exactly like any other punctuation
    with pytest.raises(UsageError):
        parse.parse("Don't Stop")


def test_segment_cjk():
    q = parse.parse("国配第四季")
    assert [t.text for t in q.terms] == ["国配", "第四季"]


def test_cjk_token_not_split_when_fragment_too_short():
    q = parse.parse("我的国配")
    assert [t.text for t in q.terms] == ["我的国配"]


def test_min_length():
    for bad in ("C++", "红", "5"):
        with pytest.raises(UsageError):
            parse.parse(bad)


def test_min_length_hint_names_the_mode():
    """mode fts must not blame a 2-gram index it never uses."""
    with pytest.raises(UsageError) as e:
        parse.parse("EXAMPLE TITLE 7", "fts")
    assert "2-gram" not in str(e.value)
    assert "1-character" in str(e.value)

    with pytest.raises(UsageError) as e:
        parse.parse("EXAMPLE TITLE 7", "name")
    assert "2-gram index" in str(e.value)


def test_empty_query():
    for bad in ("", "   ", '"', "''"):
        with pytest.raises(UsageError):
            parse.parse(bad)


def test_minus_prefix_is_negation():
    q = parse.parse("example -1999")
    assert [(t.text, t.negated) for t in q.terms] == [("example", False), ("1999", True)]
    assert q.positive_words == ["example"]
    assert q.negative_words == ["1999"]
    assert q.echo() == "example | -1999"


def test_negated_cjk():
    q = parse.parse("国配 -预告")
    assert q.negative_words == ["预告"]


def test_only_negative_is_rejected():
    with pytest.raises(UsageError) as err:
        parse.parse("-sample -cam")
    assert "no positive term" in str(err.value)


def test_negated_term_min_length():
    with pytest.raises(UsageError):
        parse.parse("example -5")


def test_plus_prefix_rejected():
    with pytest.raises(UsageError) as err:
        parse.parse("example +1999")
    assert "operator prefix" in str(err.value)


def test_lone_minus_is_not_negation():
    with pytest.raises(UsageError):
        parse.parse("example -")


def test_echo_is_normalized():
    q = parse.parse("The.Example 1999")
    assert q.echo() == "the | example | 1999"


def test_mixed_latin_cjk_token():
    q = parse.parse("国配S01E01")
    texts = [t.text for t in q.terms]
    assert "国配" in texts
    assert "s01e01" in texts


def test_leading_dash_name_is_not_searchable():
    """Documented limitation: '-RARBG' is an exclusion of 'RARBG'."""
    q = parse.parse("example -RARBG")
    assert q.negative_words == ["rarbg"]
