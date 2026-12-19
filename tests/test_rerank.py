import pytest

from bmsearch import rerank
from bmsearch.lang import normalize
from bmsearch.models import Hit


def feats(name: str, first: str = "国配"):
    return rerank.features(name, normalize(name), first)


def score(name: str, first: str = "国配") -> float:
    return feats(name, first).score


def hit(name: str, size: int = 1, first: str = "国配") -> Hit:
    f = feats(name, first)
    return Hit(
        info_hash=b"\x00" * 19 + bytes([size % 256]),
        name=name,
        size=size,
        score=f.score,
        feats=f.as_dict(),
    )


# ------------------------------------------------------------------- invariant
def test_rerank_invariant():
    assert rerank.worst_good() == pytest.approx(0.384, abs=1e-9)
    assert rerank.best_bad() == pytest.approx(0.25, abs=1e-9)
    assert rerank.worst_good() > rerank.best_bad()


def test_worst_good_beats_best_episode_in_real_names():
    good = score("国配全集")          # pack, no quality, no tech, short
    bad = score("国配.S01E03.2160p.UHD.BluRay.REMUX.HDR.Atmos.TrueHD.x265-GRP", "国配")
    assert good > bad


# --------------------------------------------------------------- flag handling
def test_pack_flag_and_exclusive():
    f = feats("国配[全30集]")
    assert f.pack == 1
    assert f.season == 0
    assert f.episode == 0


def test_season_flag_not_episode():
    f = feats("Healing.Example.S03.1080p.WEB-DL")
    assert f.season == 1
    assert f.pack == 0
    assert f.episode == 0


def test_episode_flag_cjk():
    f = feats("国配13.mp4")
    assert f.episode == 1
    assert f.pack == 0


def test_episode_flag_dash_number():
    f = feats("我的国配 第四季 - 03 (B-Global 1920x1080 HEVC AAC MKV)")
    assert f.episode == 1


def test_pack_range_counts_as_pack():
    f = feats("Documentary.And.Daughter.S01E05-06.1080p.WEB-DL")
    assert f.pack == 1
    assert f.episode == 0


def test_bare_s01_is_not_pack():
    f = feats("Show.S01.1080p.WEB-DL")
    assert f.pack == 0
    assert f.season == 1


def test_zh_range_is_pack():
    assert feats("国配 第01-30集 1080p").pack == 1


# --------------------------------------------------------------------- qgrade
@pytest.mark.parametrize(
    "name,expected",
    [
        ("国配2160p", 1.0),
        ("国配 4K", 1.0),
        ("国配 UHD", 1.0),
        ("国配1080p", 0.7),
        ("国配720p", 0.4),
        ("国配", 0.0),
    ],
)
def test_rerank_qgrade(name, expected):
    assert rerank.qgrade(name) == expected


def test_rerank_qgrade_orders_same_title():
    a = hit("国配.2160p.BluRay", size=1)
    b = hit("国配.1080p.BluRay", size=100)
    assert a.score > b.score
    assert sorted([b, a], key=rerank.sort_key)[0] is a


def test_rerank_ties_not_flat():
    names = [
        "示例影片.2023.2160p.UHD.BluRay.x265",
        "示例影片.2023.2160p.WEB-DL.HDR",
        "示例影片.2023.1080p.BluRay.x264",
        "示例影片.2023.1080p.WEB-DL",
        "示例影片.2023.720p.WEB-DL",
        "示例影片.2023.HDCAM",
    ]
    scores = {round(score(n, "示例影片"), 4) for n in names}
    assert len(scores) > 1


# ------------------------------------------------------------- good vs episode
def test_rerank_short_title():
    short = hit("国配广播剧", size=2 * 1024**3)
    episode = hit("国配第01集.mp4", size=200)
    assert short.score > episode.score
    assert sorted([episode, short], key=rerank.sort_key)[0] is short


def test_rerank_weights():
    pack = hit("国配 第一季 4K 全26集")
    episode = hit("国配13.mp4")
    sample = hit("国配 预告片")
    assert pack.score > episode.score
    assert sample.score < episode.score


def test_rerank_episode_mild():
    # the episode penalty is -0.12, not -0.40: an episode still keeps ~0.25
    f = feats("国配.S01E03.2160p.UHD.BluRay.REMUX.HDR.Atmos.x265-GRP")
    assert f.episode == 1
    assert f.score >= 0.2


def test_junk_penalty():
    assert feats("国配 sample").junk == 1
    assert feats("国配 预告").junk == 1
    assert feats("国配 花絮").junk == 1
    assert feats("国配 正片").junk == 0


def test_len_band_no_short_penalty():
    assert feats("国配").len_band == 1.0
    long_name = "国配" * 60
    assert feats(long_name).len_band == 0.7


def test_pos_band():
    assert rerank.position_band(normalize("国配 1080p"), "国配") == 1.0
    assert rerank.position_band(normalize("【高清剧集网】国配"), "国配") == 0.5
    assert rerank.position_band(normalize("example"), "国配") == 0.0


def test_sort_key_total_order():
    a = hit("国配 1080p", size=10)
    b = hit("国配 1080p", size=20)
    ordered = sorted([a, b], key=rerank.sort_key)
    assert ordered[0].size == 20  # same score -> larger size first


def test_score_components_are_reported():
    f = feats("国配[全30集]2160p.BluRay")
    d = f.as_dict()
    assert set(d) >= {"pack", "season", "episode", "qgrade", "tech", "len_band", "pos_band", "junk", "score"}
    assert "pack=1" in f.compact() and "0.77" in f.compact()
