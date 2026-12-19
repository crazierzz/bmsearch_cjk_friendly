import json
from datetime import datetime, timezone

from bmsearch import format as fmt
from bmsearch.models import Hit, PageInfo, Term, ParsedQuery

HASH = bytes.fromhex("8fe419f224a23b9732edb2565b797336e982abb8")
NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


def fts_hit() -> Hit:
    return Hit(
        info_hash=HASH,
        name="The.Example.1999.1080p.BluRay.x264-GRP",
        size=1462890496,
        extension="mkv",
        files_count=1,
        files_status="single",
        private=False,
        created_at=NOW,
        updated_at=NOW,
        rank=0.782134,
        content_type="movie",
        content_source="tmdb",
        content_id="603",
        video_resolution="1080p",
        video_source="BluRay",
        video_codec="x264",
        seeders=12,
        leechers=3,
        published_at=NOW,
        languages='["en"]',
    )


def name_hit() -> Hit:
    return Hit(
        info_hash=HASH,
        name="国配[全30集]2160p",
        size=12345,
        extension="mkv",
        files_count=30,
        files_status="multi",
        private=False,
        created_at=NOW,
        updated_at=NOW,
        score=0.77,
        feats={"pack": 1, "season": 0, "episode": 0, "qgrade": 1.0, "tech": 1,
               "len_band": 1.0, "pos_band": 1.0, "junk": 0},
    )


def test_dwidth():
    assert fmt.dwidth("abc") == 3
    assert fmt.dwidth("国配") == 4
    assert fmt.dwidth("国配abc") == 7


def test_separator_matches_width():
    line = fmt.separator(3, 60)
    assert fmt.dwidth(line) == 60
    assert line.startswith(" [3] ─")


def test_detail_layout_alignment():
    lines = fmt.render_hit(fts_hit(), 1, "fts", 80)
    for line in lines[1:]:
        assert fmt.dwidth(line[: fmt.LABEL_W]) == fmt.LABEL_W
        if line.lstrip().startswith("magnet"):
            continue        # the link is deliberately not wrapped (see below)
        assert fmt.dwidth(line) <= 80


def test_detail_fields_include_info_hash():
    lines = fmt.render_hit(fts_hit(), 1, "fts", 80)
    text = "\n".join(lines)
    assert " info_hash    " + HASH.hex() in text
    assert "magnet:?xt=urn:btih:" + HASH.hex() in text
    # unified layout: name, size, content+added, seed/leech, ...
    assert lines[1].startswith(" name         ")
    assert lines[2].startswith(" size         1.36 GiB")
    assert lines[3].startswith(" content      movie / tmdb / 603")
    assert "   added 2026-01-02 03:04" in lines[3]
    assert "rank" not in text
    assert any(ln.startswith(" video        1080p · BluRay · x264   languages en") for ln in lines)
    assert any(ln.startswith(" seed/leech   12 / 3") for ln in lines)


def test_detail_name_mode_fields():
    lines = fmt.render_hit(name_hit(), 1, "name", 80)
    text = "\n".join(lines)
    assert " info_hash    " + HASH.hex() in text
    assert lines[1].startswith(" name         ")
    assert lines[2].startswith(" size         ")
    assert lines[3].startswith(" content      ")
    assert any(ln.startswith(" seed/leech   ") for ln in lines)
    for label in ("name", "size", "content", "seed/leech", "info_hash", "magnet"):
        assert f" {label}" in text


def test_both_modes_share_the_same_row_order():
    def labels(hit, mode):
        out = []
        for ln in fmt.render_hit(hit, 1, mode, 90):
            if ln.startswith(" ["):
                continue
            out.append(ln.split()[0] if not ln.startswith(" ") else ln.split()[0])
        return out
    fts_labels = labels(fts_hit(), "fts")
    name_labels = labels(name_hit(), "name")
    assert fts_labels[:3] == name_labels[:3] == ["name", "size", "content"]
    assert fts_labels[-2:] == name_labels[-2:] == ["info_hash", "magnet"]


def test_optional_video_line_omitted():
    h = fts_hit()
    h.video_resolution = h.video_source = h.video_codec = None
    text = "\n".join(fmt.render_hit(h, 1, "fts", 80))
    assert " video " not in text


def test_magnet_is_never_wrapped():
    """A wrapped magnet breaks copy/paste (it reads as two links)."""
    from bmsearch import magnet as magnet_mod

    want = magnet_mod.build_magnet(HASH, fts_hit().name, fts_hit().size)
    for width in (60, 70, 80):
        lines = fmt.render_hit(fts_hit(), 1, "fts", width)
        magnet_lines = [ln for ln in lines if ln.lstrip().startswith("magnet")]
        assert len(magnet_lines) == 1
        assert magnet_lines[0].endswith(want)
        assert want in magnet_lines[0]
        # the label column and the link are still on that single line
        assert magnet_lines[0].startswith(" magnet       magnet:?xt=urn:btih:")


def test_name_line_still_wraps():
    long_name = "国配" * 40
    h = fts_hit()
    h.name = long_name
    lines = fmt.render_hit(h, 1, "fts", 70)
    name_idx = next(i for i, ln in enumerate(lines) if ln.startswith(" name"))
    assert lines[name_idx + 1].startswith(" " * fmt.LABEL_W)


def test_footer_with_pager():
    info = PageInfo(total=248, shown=10, page_size=10, pool=2000,
                    candidates=248, dropped=3)
    line = fmt.render_footer(info, "name", pager=True)
    assert "page 1/25" in line
    assert "248 rows" in line
    assert "[n]next" in line
    assert "%" not in line


def test_footer_without_pager_reports_the_pool():
    info = PageInfo(total=248, shown=10, page_size=10, pool=2000)
    line = fmt.render_footer(info, "fts", pager=False)
    assert "248 rows" in line
    assert "showing first 10 (--json shows all)" in line


def test_footer_marks_a_truncated_pool():
    """name mode flags the cut; fts cuts silently (relevance order)."""
    info = PageInfo(total=2000, shown=10, page_size=10, pool=2000, page_exhausted=True)
    line = fmt.render_footer(info, "name", pager=False)
    assert "2000+ rows" in line and "incomplete" in line

    info = PageInfo(total=2000, shown=10, page_size=10, pool=2000, page_exhausted=False)
    line = fmt.render_footer(info, "fts", pager=False)
    assert line.startswith("2000 rows") and "incomplete" not in line


def test_results_json_shape():
    parsed = ParsedQuery(terms=[Term("国配", "国配")], original="国配")
    info = PageInfo(total=1, shown=1, page_size=10, pool=2000, candidates=1, dropped=0)
    payload = fmt.results_json("name", parsed, info, [name_hit()])
    assert payload["mode"] == "name"
    assert payload["terms"][0]["text"] == "国配"
    row = payload["results"][0]
    assert row["info_hash"] == HASH.hex()
    assert row["magnet"].startswith("magnet:?xt=urn:btih:" + HASH.hex()) and isinstance(row["magnet"], str)
    assert "\n" not in row["magnet"]
    assert json.loads(json.dumps(payload))  # serialisable


def test_human_size():
    assert fmt.human_size(0) == "0 B"
    assert fmt.human_size(1024) == "1.00 KiB"
    assert fmt.human_size(1462890496) == "1.36 GiB"
    assert fmt.human_size(None) == "-"


def test_wrap_does_not_lose_characters():
    value = "magnet:?xt=urn:btih:" + "ab" * 20 + "&dn=" + "%E4%B8%89" * 20 + "&xl=123456789"
    for width in (60, 65, 70, 80, 100):
        lines = fmt.wrap_value("magnet", value, width)
        joined = "".join(ln[fmt.LABEL_W:] for ln in lines)
        assert joined == value, width
        for ln in lines:
            assert fmt.dwidth(ln) <= width


def test_wrap_never_splits_a_percent_escape():
    value = "magnet:?xt=urn:btih:" + "ab" * 20 + "&dn=" + "%E4%B8%89" * 30
    for width in range(60, 110):
        lines = fmt.wrap_value("magnet", value, width)
        for ln in lines:
            body = ln[fmt.LABEL_W:].rstrip()
            if body.endswith("%"):
                raise AssertionError("split a bare %")
            if len(body) >= 2 and body[-2] == "%":
                raise AssertionError("split a %X escape")


def test_search_blocks_omit_private():
    for mode, h in (("fts", fts_hit()), ("name", name_hit())):
        text = "\n".join(fmt.render_hit(h, 1, mode, 80))
        assert "private" not in text
        assert "ext " in text and "files " in text
    # the JSON keeps the field for scripts
    parsed = ParsedQuery(terms=[Term("国配", "国配")], original="国配")
    info = PageInfo(total=1, shown=1, page_size=10, pool=2000)
    payload = fmt.results_json("name", parsed, info, [name_hit()])
    assert payload["results"][0]["private"] is False


def test_results_json_has_content_types():
    parsed = ParsedQuery(terms=[Term("国配", "国配")], original="国配")
    info = PageInfo(total=1, shown=1, page_size=10, pool=2000)
    h = name_hit()
    h.content_types = ["tv_show"]
    payload = fmt.results_json("name", parsed, info, [h])
    assert payload["results"][0]["content_types"] == ["tv_show"]


def _col(line: str, needle: str) -> int:
    return fmt.dwidth(line[: line.index(needle)])


def test_multi_field_lines_are_column_aligned():
    """Values of different widths must not shift the following sub-column."""
    narrow = fts_hit()
    narrow.size = 1024 * 1024          # "1.00 MiB"
    narrow.extension = "-"
    narrow.files_count = 1
    wide = fts_hit()
    wide.size = 164989537300           # "153.66 GiB"
    wide.extension = "webm"
    wide.files_count = 88561

    a = next(ln for ln in fmt.render_hit(narrow, 1, "fts", 90) if ln.startswith(" size"))
    b = next(ln for ln in fmt.render_hit(wide, 2, "fts", 90) if ln.startswith(" size"))
    for needle in ("ext ", "files "):
        assert _col(a, needle) == _col(b, needle), needle
    assert "153.66 GiB" in b and "1.00 MiB" in a
    # the value itself starts in the label column, like status/added below it
    assert a.startswith(" size         1.00 MiB")
    assert b.startswith(" size         153.66 GiB")


def test_content_line_carries_added_and_optional_updated():
    from datetime import datetime, timezone

    h = name_hit()
    h.content_types = ["tv_show"]
    line = next(ln for ln in fmt.render_hit(h, 1, "name", 90) if ln.startswith(" content"))
    assert line.startswith(" content      tv_show")
    assert "   added 2026-01-02 03:04" in line
    assert "updated" not in line

    h.updated_at = datetime(2026, 2, 3, 4, 5, tzinfo=timezone.utc)
    line = next(ln for ln in fmt.render_hit(h, 1, "name", 90) if ln.startswith(" content"))
    assert line.endswith("   updated 2026-02-03 04:05")


def test_unclassified_content_shows_dash():
    h = name_hit()
    h.content_types = []
    line = next(ln for ln in fmt.render_hit(h, 1, "name", 90) if ln.startswith(" content"))
    assert line.startswith(" content      -")


def test_fit_page_size_shrinks_to_terminal(monkeypatch):
    from bmsearch import cli, config

    hits = [fts_hit() for _ in range(10)]
    info = PageInfo(total=2000, shown=10, page_size=10, pool=2000, page_exhausted=True)
    cfg = config.Config()
    cfg.width = 90

    monkeypatch.setattr(cli.fmt, "terminal_lines", lambda: 40)
    assert cli._fit_page_size("fts", cfg, hits, info, 1, 10) == 4

    monkeypatch.setattr(cli.fmt, "terminal_lines", lambda: 24)
    size = cli._fit_page_size("fts", cfg, hits, info, 1, 10)
    lines, _ = cli._page_lines("fts", cfg, hits, info, 1, size)
    assert len(lines) <= 22 and size >= 1


def test_content_column_pads_so_added_aligns():
    h = fts_hit()
    h.content_type, h.content_source, h.content_id = "movie", "tmdb", "603"
    a = next(ln for ln in fmt.render_hit(h, 1, "fts", 90) if ln.startswith(" content"))
    h2 = name_hit()
    h2.content_types = ["-"]
    b = next(ln for ln in fmt.render_hit(h2, 2, "name", 90) if ln.startswith(" content"))
    assert a.index("added ") == b.index("added ")


def test_json_returns_whole_pool():
    parsed = ParsedQuery(terms=[Term("国配", "国配")], original="国配")
    hits = [name_hit() for _ in range(248)]
    info = PageInfo(total=248, shown=10, page_size=10, pool=2000, candidates=248)
    payload = fmt.results_json("name", parsed, info, hits)
    assert len(payload["results"]) == 248      # --page-size is irrelevant here
    assert payload["returned"] == 248
    assert payload["pool"] == 2000
    assert "page" not in payload               # flat meta, no paging object


def test_pager_footer_matches_the_effective_page_size():
    info = PageInfo(total=40, shown=40, page_size=4, pool=2000)
    line = fmt.render_footer(info, "name", pager=True, page_no=2)
    assert "page 2/10" in line and "4 per page" in line


def test_visual_height_counts_wrapped_rows():
    long_magnet = "magnet:?xt=urn:btih:" + "ab" * 20 + "&dn=" + "x" * 200
    lines = ["short", long_magnet]
    assert fmt.visual_height(lines, 80) > 2          # the magnet wraps
    assert fmt.visual_height(lines, 10_000) == 2
    assert fmt.visual_height([""], 80) == 1


def test_fit_page_size_accounts_for_long_magnets(monkeypatch):
    from bmsearch import cli, config

    hits = []
    for i in range(10):
        h = fts_hit()
        h.info_hash = bytes([i]) * 20
        h.name = "国配" + "x" * 200                  # long name -> wraps
        hits.append(h)

    cfg = config.Config()
    cfg.width = 200                                  # our render width
    info = PageInfo(total=10, shown=10, page_size=10, pool=2000, page_exhausted=False)
    monkeypatch.setattr(cli.fmt, "terminal_lines", lambda: 30)
    monkeypatch.setattr(cli.fmt, "terminal_columns", lambda: 60)   # terminal wraps at 60

    size = cli._fit_page_size("name", cfg, hits, info, 1, 10)
    lines, _ = cli._page_lines("name", cfg, hits, info, 1, size)
    assert fmt.visual_height(lines, 60) <= 28
