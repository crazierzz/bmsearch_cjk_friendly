from bmsearch import parse, verify
from bmsearch.lang import normalize
from bmsearch.models import Hit


def hit(name: str) -> Hit:
    return Hit(info_hash=b"\x00" * 20, name=name, size=1)


def check(query: str, name: str) -> bool:
    q = parse.parse(query)
    kept, dropped, excluded = verify.verify([hit(name)], q)
    assert dropped + excluded <= 1
    return bool(kept)


def test_separator_normalization_does_not_matter():
    assert check("The.Example", "The Example 1999")


def test_substring_semantics_no_word_boundary():
    assert check("xample", "example")


def test_each_word_can_appear_anywhere():
    assert check("example 1999", "1999 remaster of example")
    assert not check("example 2001", "example 1999")


def test_cjk_words_independent():
    assert check("国配 第四季", "我的国配第四季")


def test_dotted_version_is_one_word():
    assert not check("S01E03", "Show.S01.E03")   # s01e03 is not in 's01 e03'
    assert check("S01 E03", "Show.S01.E03")


def test_verify_counts_dropped():
    hits = [hit("example 1999"), hit("example 2001")]
    kept, dropped, excluded = verify.verify(hits, parse.parse("example 1999"))
    assert (len(kept), dropped, excluded) == (1, 1, 0)


def test_verify_excludes_negated_term():
    hits = [hit("example 1999 BluRay"), hit("example 1999 CAM")]
    kept, dropped, excluded = verify.verify(hits, parse.parse("example -cam"))
    assert [h.name for h in kept] == ["example 1999 BluRay"]
    assert (dropped, excluded) == (0, 1)


def test_exclusion_is_a_separate_counter():
    # a row can fail both checks; the positive one is reported first
    hits = [hit("example 2001 CAM")]
    kept, dropped, excluded = verify.verify(hits, parse.parse("example 1999 -cam"))
    assert kept == []
    assert (dropped, excluded) == (1, 0)


def test_exclusion_is_a_substring_match():
    # '-cam' also rejects WebCAM, not just the standalone word
    hits = [hit("example 1999 WebCAM")]
    kept, _, excluded = verify.verify(hits, parse.parse("example -cam"))
    assert kept == [] and excluded == 1


def test_verify_without_negatives():
    kept, dropped, excluded = verify.verify([hit("国配全30集")], parse.parse("国配"))
    assert (len(kept), dropped, excluded) == (1, 0, 0)


def test_normalize_is_idempotent():
    once = normalize("The.Example.1999")
    assert normalize(once) == once
