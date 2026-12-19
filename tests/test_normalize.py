from bmsearch.lang import has_cjk, normalize, split_latin_cjk

from bmsearch import magnet


def test_normalize_basic():
    assert normalize("The.Example.1999.1080p") == "the example 1999 1080p"


def test_normalize_s01e03_neq_s01_e03():
    assert normalize("S01E03") == "s01e03"
    assert normalize("S01.E03") == "s01 e03"
    assert normalize("S01E03") != normalize("S01.E03")


def test_normalize_nfkc_and_cjk():
    assert normalize("［国配］　第四季") == "国配 第四季"
    assert normalize("Ｔｈｅ　Ｅｘａｍｐｌｅ") == "the example"


def test_normalize_symbols():
    assert normalize("C++") == "c"
    assert normalize("   ") == ""


def test_has_cjk():
    assert has_cjk("国配")
    assert not has_cjk("example 1999")


def test_split_latin_cjk():
    assert split_latin_cjk("s01e01") == ["s01e01"]


def test_magnet_encoding():
    link = magnet.build_magnet(
        bytes.fromhex("8fe419f224a23b9732edb2565b797336e982abb8"),
        "A B+C 国配",
        1462890496,
    )
    assert link.startswith("magnet:?xt=urn:btih:8fe419f224a23b9732edb2565b797336e982abb8&dn=")
    dn = link.split("&dn=")[1].split("&xl=")[0]
    assert " " not in dn
    assert "+" not in dn
    assert "%20" in dn
    assert "%2B" in dn
    assert dn.endswith("%E5%9B%BD%E9%85%8D")
    assert link.endswith("&xl=1462890496")


def test_magnet_size_zero_omits_xl():
    link = magnet.build_magnet(b"\x00" * 20, "x", 0)
    assert "xl=" not in link


def test_magnet_order_is_fixed():
    link = magnet.build_magnet(b"\x00" * 20, "x", 10, ["udp://t.example:1/announce"])
    assert link.index("xt=") < link.index("dn=") < link.index("xl=") < link.index("tr=")
