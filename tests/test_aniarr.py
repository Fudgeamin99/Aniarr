import asyncio
import hashlib
import json
import re

import httpx
import pytest

from app.convert import QUALITY, Converter, chip_name, cpu_name, engine_time, command, problem, worth
from app.db import DB
from app.browse import Browse, describe
from app.engine import Engine, EpisodeMap, blocked_word, leanness, res_score
from app.parser import audio, parse, parse_file, title_matches
from app.update import Updater
from app.sources import MAL, Neko, SourceError, Torznab, magnet_info, torrent_info


@pytest.mark.parametrize("name,title,seasons,eps,pack,res", [
    ("[Group] Moon Courier S01 (01-12) [1080p] Batch", "Moon Courier", {1}, range(1, 13), True, 1080),
    ("Moon.Courier.S01.1080p.WEB-DL.x264-GRP", "Moon Courier", {1}, [], True, 1080),
    ("Moon.Courier.S01E05.720p.HDTV.x264-GRP", "Moon Courier", {1}, [5], False, 720),
    ("Moon Courier S01E01-E12 2160p", "Moon Courier", {1}, range(1, 13), True, 2160),
    ("Moon Courier S01E05E06 1080p", "Moon Courier", {1}, [5, 6], False, 1080),
    ("[Group] Moon Courier - 05 [1080p].mkv", "Moon Courier", set(), [5], False, 1080),
    ("[Group] Moon Courier - 05v2 (1080p) [ABCD1234].mkv", "Moon Courier", set(), [5], False, 1080),
    ("[Group] Moon Courier S2 - 05 [720p]", "Moon Courier", {2}, [5], False, 720),
    ("[Group] Moon Courier S2 - 11 [720p]", "Moon Courier", {2}, [11], False, 720),
    ("Moon Courier Season 2 Complete 720p", "Moon Courier", {2}, [], True, 720),
    ("Moon Courier 2nd Season [1080p]", "Moon Courier", {2}, [], True, 1080),
    ("Moon Courier S01-S03 1080p BluRay", "Moon Courier", {1, 2, 3}, [], True, 1080),
    ("Moon Courier Seasons 1-3 1080p", "Moon Courier", {1, 2, 3}, [], True, 1080),
    ("Moon Courier S01+S02 1080p", "Moon Courier", {1, 2}, [], True, 1080),
    ("[Group] Moon Courier (01-24) [BD 1920x1080]", "Moon Courier", set(), range(1, 25), True, 1080),
    ("Moon Courier 1x05 720p", "Moon Courier", {1}, [5], False, 720),
    ("Moon Courier (2023) S01 1080p x265 10bit", "Moon Courier", {1}, [], True, 1080),
    ("The Paper Boat 2019 1080p BluRay x264", "The Paper Boat", set(), [], False, 1080),
    ("Moon Courier S01 1080p {Tags:L2;V9;C2;A=ja;S=en}", "Moon Courier", {1}, [], True, 1080),
])
def test_parse(name, title, seasons, eps, pack, res):
    r = parse(name)
    assert (r.title, r.seasons, r.episodes, r.is_pack, r.resolution) == (title, seasons, set(eps), pack, res)


def test_title_is_exact():
    assert title_matches(parse("[G] Tsuki no Haitatsu / Moon Courier's Tale S01"), ["Moon Couriers Tale"])
    assert not title_matches(parse("Moon Courier Super S01 1080p"), ["Moon Courier"])


@pytest.mark.parametrize("path,want", [
    ("Moon Courier S01/[G] Moon Courier - 03 [1080p].mkv", (1, {3})),
    ("Moon Courier/Season 2/05 - Title.mkv", (2, {5})),
    ("Pack/Moon.Courier.S02E07.mkv", (2, {7})),
    ("Pack/[G] Moon Courier 08 [1080p].mkv", (1, {8})),
    ("Pack/NCOP 01.mkv", None),
    ("Pack/Extras/Interview 01.mkv", None),
    ("Pack/03.ass", None),
])
def test_files(path, want):
    assert parse_file(path, 1) == want


def test_skip_words_are_whole_words():
    assert blocked_word("Film 2020 HDTS x264", "CAM, TS, HDTS")
    assert not blocked_word("Camera Cats S01", "CAM, TS")


def make_torrent(name):
    n = name.encode()
    info = b"d6:lengthi5e4:name" + str(len(n)).encode() + b":" + n + b"12:piece lengthi16384e6:pieces20:" + b"x" * 20 + b"e"
    return b"d8:announce3:foo4:info" + info + b"e", hashlib.sha1(info).hexdigest()


def test_hashes():
    data, h = make_torrent("a")
    assert torrent_info(data) == (h, "a")
    assert magnet_info("magnet:?xt=urn:btih:" + "A" * 32)[0] == "0" * 40
    for bad in (b"", b"<html>", b"d4:infoi1ee", b"l" * 5000):
        with pytest.raises(SourceError):
            torrent_info(bad)
    with pytest.raises(SourceError):
        magnet_info("magnet:?dn=x")


# ---------- the whole plan, against a fake site and fake download engine ----------

def show_data(*counts, unaired=0, anime=False):
    eps = [{"s": s + 1, "e": e + 1, "name": "", "air": "2020-01-01T00:00:00+00:00"} for s, n in enumerate(counts) for e in range(n)]
    eps += [{"s": len(counts), "e": counts[-1] + i + 1, "name": "", "air": "2999-01-01T00:00:00+00:00"} for i in range(unaired)]
    return {"id": 1, "name": "Moon Courier", "year": "2020", "image": "", "url": "", "tvdb": None, "akas": [], "anime": anime, "episodes": eps}


class FakeQB:
    def __init__(self):
        self.t, self.f, self.skipped, self.paths = {}, {}, {}, {}

    async def version(self): return "v5"
    async def list(self): return self.t
    async def files(self, h): return self.f.get(h, [])

    async def add(self, payload, path, flat):
        h, name = magnet_info(payload) if isinstance(payload, str) else torrent_info(payload)
        self.t[h] = {"hash": h, "name": name, "state": "downloading", "progress": 0}
        self.paths[h] = path

    async def skip_files(self, h, idx): self.skipped[h] = idx
    async def delete(self, h, files): self.t.pop(h)


def rig(tmp_path, releases, data, seasons, **settings):
    """releases: [(title, seeds)]"""
    def hsh(t): return hashlib.sha1(t.encode()).hexdigest()

    def site(req):
        words = req.url.params.get("q", "").lower().split()
        rows = [(t, s) for t, s in releases if all(re.search(re.escape(w), t.lower()) for w in words)]
        items = "".join(f'<item><title>{t}</title><size>1000</size><enclosure url="magnet:?xt=urn:btih:{hsh(t)}&amp;dn=x" length="1"/>'
                        f'<torznab:attr name="seeders" value="{s}"/></item>' for t, s in rows)
        return httpx.Response(200, text=f'<rss xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel>{items}</channel></rss>')
    db = DB(tmp_path / "t.db")
    db.run("DELETE FROM indexers WHERE name='Nyaa'")
    db.save_settings(settings)
    db.run("INSERT INTO shows(id,name,data,seasons,refreshed) VALUES(1,?,?,?,9e12)", data["name"], json.dumps(data), json.dumps(seasons))
    tz = Torznab(httpx.MockTransport(site))

    async def nowait(*_): pass
    qb = FakeQB()
    e = Engine(db, tz, None, qb)
    return e, db, qb, hsh


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    real = asyncio.sleep
    monkeypatch.setattr("app.sources.asyncio.sleep", lambda s: real(0))


def titles(db): return {g["title"] for g in db.grabs()}


def test_pack_first_then_gaps(tmp_path):
    rel = [("Moon Courier S01 1080p", 5), ("Moon Courier S01E01 1080p", 900), ("Moon Courier S02E01 1080p", 5),
           ("Moon Courier S02E02 720p", 5), ("Moon Courier S02E02 1080p", 2), ("Moon Courier S02E03 1080p", 0),
           ("Moon Courier Super S02 1080p", 99)]
    e, db, qb, h = rig(tmp_path, rel, show_data(3, 3), [1, 2])
    asyncio.run(e.run_show(1))
    # E03 has no seeds, and the "Super" pack is another show.
    assert titles(db) == {"Moon Courier S01 1080p", "Moon Courier S02E01 1080p", "Moon Courier S02E02 1080p"}
    assert qb.paths[h("Moon Courier S01 1080p")] == "/downloads/TV/Moon Courier/Season 01"
    assert db.show(1)["status"].startswith("1 episode not found")
    asyncio.run(e.run_show(1))
    assert len(qb.t) == 3      # running again adds nothing twice


def test_waits_for_pack(tmp_path):
    e, db, qb, h = rig(tmp_path, [("Moon Courier S01E01 1080p", 5)], show_data(1), [1], pack_wait_hours=24)
    asyncio.run(e.run_show(1))
    assert not titles(db) and "Waiting for a pack" in db.show(1)["status"]


def test_small_range_is_not_a_season_pack(tmp_path):
    e, db, qb, h = rig(tmp_path, [("Moon Courier S01E01-E04 1080p", 50), ("Moon Courier S01 720p", 5)], show_data(12), [1])
    asyncio.run(e.run_show(1))
    assert titles(db) == {"Moon Courier S01 720p"}


def test_multi_season_pack_skips_unwanted_files(tmp_path):
    t = "Moon Courier S01-S02 1080p"
    e, db, qb, h = rig(tmp_path, [(t, 5)], show_data(2, 2), [2])
    asyncio.run(e.run_show(1))
    qb.f[h(t)] = [{"index": i, "name": f"P/Moon Courier S0{s}E0{n}.mkv", "progress": 0} for i, (s, n) in enumerate([(1, 1), (1, 2), (2, 1), (2, 2)])]
    asyncio.run(e.reconcile())
    assert qb.skipped[h(t)] == [0, 1]
    assert db.grabs()[0]["coverage"] == {(2, 1), (2, 2)}


def test_pack_with_a_hole_gets_filled(tmp_path):
    t = "Moon Courier S01 1080p"
    e, db, qb, h = rig(tmp_path, [(t, 5), ("Moon Courier S01E03 1080p", 5)], show_data(3), [1])
    asyncio.run(e.run_show(1))
    qb.f[h(t)] = [{"index": i, "name": f"P/Moon Courier S01E0{i + 1}.mkv", "progress": 0} for i in range(2)]
    asyncio.run(e.reconcile())
    asyncio.run(e.run_show(1))
    assert titles(db) == {t, "Moon Courier S01E03 1080p"}


def test_running_numbers_and_unaired(tmp_path):
    e, db, qb, h = rig(tmp_path, [("[G] Moon Courier - 14 [1080p]", 5), ("[G] Moon Courier - 16 [1080p]", 5)], show_data(12, 2, unaired=2), [2])
    asyncio.run(e.run_show(1))
    assert db.grabs()[0]["coverage"] == {(2, 2)} and len(db.grabs()) == 1
    assert EpisodeMap(show_data(12, 2)).map(2, {13}) == {(2, 1)}


def test_dead_torrent_is_swapped(tmp_path):
    e, db, qb, h = rig(tmp_path, [("Moon Courier S01 1080p", 9), ("Moon Courier S01 720p", 5)], show_data(3), [1])
    asyncio.run(e.run_show(1))
    qb.t[h("Moon Courier S01 1080p")]["state"] = "metaDL"
    db.run("UPDATE grabs SET added=0")
    asyncio.run(e.drop_dead())
    asyncio.run(e.run_show(1))
    assert titles(db) == {"Moon Courier S01 720p"}


def test_removed_is_not_downloaded_again(tmp_path):
    e, db, qb, h = rig(tmp_path, [("Moon Courier S01 1080p", 9), ("Moon Courier S01 720p", 5)], show_data(3), [1])
    asyncio.run(e.run_show(1))
    db.run("UPDATE grabs SET state='removed'")
    qb.t.clear()
    asyncio.run(e.run_show(1))
    assert not qb.t


def test_quality_goes_down_step_by_step(tmp_path):
    assert sorted([0, 480, 2160, 720, 1080], key=lambda r: -res_score(r, 0)) == [2160, 1080, 720, 480, 0]
    assert sorted([2160, 480, 720, 1080], key=lambda r: -res_score(r, 1080)) == [1080, 720, 480, 2160]
    rel = [("Moon Courier S01 720p", 900), ("Moon Courier S01-S02 2160p", 1), ("Moon Courier S01 1080p", 500)]
    e, db, qb, h = rig(tmp_path, rel, show_data(3, 3), [1])
    asyncio.run(e.run_show(1))
    assert titles(db) == {"Moon Courier S01-S02 2160p"}


def test_old_database_is_upgraded(tmp_path):
    import sqlite3
    from app.db import SCHEMA
    c = sqlite3.connect(tmp_path / "o.db")
    c.executescript(SCHEMA + "INSERT INTO settings VALUES('seeded','1'),('resolution','1080'),('min_seeds','3');"
                    "INSERT INTO indexers(name,url,apikey,caps) VALUES('nekoBT','https://nekobt.to/api/torznab/api','k','{}');")
    c.close()
    for _ in range(2):
        db = DB(tmp_path / "o.db")
        assert db.settings()["resolution"] == 0 and db.settings()["min_seeds"] == 3
        assert db.one("SELECT * FROM indexers")["apikey"] == "k"
    db.save_settings({"resolution": 720})
    assert DB(tmp_path / "o.db").settings()["resolution"] == 720


def test_browse(tmp_path):
    asked = []

    def mal(req):
        return httpx.Response(200, json={"data": [{"type": "TV", "titles": [{"title": "Moon Courier"}], "score": 8.1,
                              "synopsis": "A story. [Written by MAL Rewrite]", "url": "https://myanimelist.net/anime/1",
                              "images": {"jpg": {"large_image_url": "https://cdn.myanimelist.net/a.jpg"}}}]})

    def site(req):
        asked.append(str(req.url))
        if "/torrents/search" in req.url.path:
            o = int(req.url.params["offset"])
            ids = ["s1", "s1", None, "m2"] if o == 0 else ["s3", "s1"]
            return httpx.Response(200, json={"error": False, "data": {"more": o == 0, "results": [
                {"media_id": i, "title": "[G] Moon Courier S01E05 1080p"} for i in ids]}})
        if req.url.path.endswith("m2"):
            return httpx.Response(500, text="oops")
        return httpx.Response(200, json={"error": False, "data": {"title": "Moon Courier", "year": 2020, "tvdbId": 5,
                              "banner_url": "https://evil.example/x.jpg" if req.url.path.endswith("s3") else "https://artworks.thetvdb.com/p.jpg"}})

    async def go():
        b = Browse(DB(tmp_path / "b.db"), Neko(httpx.MockTransport(site)), None, MAL(httpx.MockTransport(mal)))
        first = await b.cards("new", 3)
        assert [c["id"] for c in first["items"]] == ["s1", "m2", "s3"] and all(c["pending"] for c in first["items"])
        await b.worker
        got = (await b.cards("new", 3))["items"]
        assert [c["pending"] for c in got] == [False] * 3
        assert [c["image"] for c in got] == ["https://artworks.thetvdb.com/p.jpg", "", "https://cdn.myanimelist.net/a.jpg"]
        assert got[0]["note"] == "Season 1, episode 5, 1080p"
        assert len(asked) == 5
        show = {"name": "Moon Courier", "image": "x", "text": "t", "genres": [], "anime": True}
        assert (await b.about(show))["text"] == "A story."
        assert (await b.about({**show, "anime": False}))["text"] == "t"
    asyncio.run(go())
    assert describe("Moon Courier S01-S03 2160p") == "Season 1-3 pack, 2160p"


@pytest.mark.parametrize("title,langs", [
    ("[G] Moon Courier - 01-16 (WEB 1080p) {Tags:L3;V8;C2;A=ja;F=en;S=en,fr,es;}", {"ja"}),
    ("Moon Courier S01 {Tags:L3;A=ja,en;S=en;}", {"ja", "en"}),
    ("Moon Courier S01 {Tags:A=enus;}", {"en"}),
    ("Moon.Courier.S01.1080p.Dual-Audio.x265", {"en"}), ("Moon Courier S01 English Dub", {"en"}),
    ("Moon Courier S01 (Hindi Dub)", None), ("Moon Courier S01 English Subbed", None), ("Dublin Nights S01", None),
])
def test_audio(title, langs):
    assert audio(title) == langs


JA, EN = " {Tags:A=ja;S=en;}", " {Tags:A=ja,en;S=en;}"


def test_english_first_then_japanese_with_warning(tmp_path):
    rel = [("Moon Courier S01 2160p" + JA, 900), ("Moon Courier S01 1080p" + EN, 2), ("Moon Courier S02 1080p" + JA, 50),
           ("Moon Courier S02E01 720p" + EN, 3), ("Moon Courier S03 1080p" + JA, 9), ("Moon Courier S04E01 1080p", 9)]
    e, db, qb, h = rig(tmp_path, rel, show_data(3, 3, 2, 2, anime=True), [1, 2, 3, 4])
    asyncio.run(e.run_show(1))
    assert titles(db) == {rel[1][0], rel[2][0], rel[3][0], rel[4][0], rel[5][0]}
    s2 = next(g for g in db.grabs() if g["title"] == rel[2][0])
    assert s2["coverage"] == {(2, 2), (2, 3)}
    assert e.dub_warning(db.show(1)) == ("No English dub found for season 2 episodes 2-3; season 3; season 4 episode 1. "
                                         "Switched to Japanese audio.")


def test_dub_can_be_off_and_other_tv_is_untouched(tmp_path):
    rel = [("Moon Courier S01 2160p" + JA, 9), ("Moon Courier S01 1080p" + EN, 9)]
    for i, (anime, dub) in enumerate([(True, 0), (False, 1)]):
        d = tmp_path / str(i)
        d.mkdir()
        e, db, qb, h = rig(d, rel, show_data(3, anime=anime), [1], dub=dub)
        asyncio.run(e.run_show(1))
        assert titles(db) == {rel[0][0]} and not e.dub_warning(db.show(1))


def test_update(tmp_path):
    import io
    import tarfile

    def pack(files):
        b = io.BytesIO()
        with tarfile.open(fileobj=b, mode="w:gz") as t:
            for n, c in files.items():
                i = tarfile.TarInfo(n)
                i.size = len(c)
                t.addfile(i, io.BytesIO(c))
        return b.getvalue()
    good = {"app/build.json": b'{"build": 9, "base": "abc"}', "app/main.py": b"new"}

    def run(data, base="abc", digest=None, bad=None):
        def site(req):
            if req.url.path.endswith("/latest"):
                return httpx.Response(200, json={"tag_name": "build-9", "name": "Better", "assets": [{"name": f"aniarr-app-{base}.tar.gz",
                    "browser_download_url": "https://github.com/x", "digest": digest or "sha256:" + hashlib.sha256(data).hexdigest()}]})
            return httpx.Response(200, content=data)

        async def go():
            u = Updater(tmp_path, httpx.MockTransport(site), {"build": 5, "base": "abc"})
            st = await u.check()
            return st, await u.install()
        return asyncio.run(go())
    for args in ({"data": pack(good), "digest": "sha256:0"}, {"data": pack(good), "base": "def"}, {"data": pack({**good, "../x": b""})},
                 {"data": pack({**good, "app/../../x": b""})}, {"data": b"junk"}, {"data": pack({"app/build.json": b"{}"})}):
        with pytest.raises(SourceError):
            run(**args)
        assert not (tmp_path / "update" / "9").exists() and not (tmp_path / "x").exists()
    st, n = run(pack(good))
    assert st["latest"] == 9 and not st["image"] and n == 9
    assert (tmp_path / "update" / "9" / "app" / "main.py").read_text() == "new"


def nyaa_feed(*rows):
    items = "".join(f"<item><title>{t}</title><link>https://nyaa.si/download/1.torrent</link><nyaa:seeders>{s}</nyaa:seeders>"
                    f"<nyaa:infoHash>{hashlib.sha1(t.encode()).hexdigest()}</nyaa:infoHash><nyaa:size>1.5 GiB</nyaa:size></item>" for t, s in rows)
    return f'<rss xmlns:nyaa="https://nyaa.si/xmlns/nyaa" version="2.0"><channel>{items}</channel></rss>'


def test_nyaa(tmp_path):
    asked, status = [], [200]

    def site(req):
        asked.append(dict(req.url.params))
        return httpx.Response(status[0], text=nyaa_feed(("[G] Moon Courier - 05 (1080p)", 7), ("Moon Courier Movie [Dual-Audio]", 3)))
    ix = next(i for i in DB(tmp_path / "n.db").all("SELECT * FROM indexers") if i["name"] == "Nyaa")

    async def go():
        tz = Torznab(httpx.MockTransport(site))
        rows = await tz.search(ix, cats=[5000], q='Moon - Courier (x) "y"')
        assert asked[0]["q"] == "Moon Courier x y" and asked[0]["page"] == "rss" and asked[0]["c"] == "1_2"
        assert (rows[0]["size"], rows[0]["seeds"], rows[0]["movie"], rows[1]["movie"]) == (1610612736, 7, False, True)
        assert len(await tz.search(ix, cats=[2000], q="moon courier x y")) == 1
        assert len(asked) == 1         # the second answer was a reused one
        status[0] = 429
        for _ in range(2):
            with pytest.raises(SourceError):
                await tz.search(ix, q="other")
        assert len(asked) == 2         # turned away once, then left alone
    asyncio.run(go())


def test_nyaa_is_added_once(tmp_path):
    db = DB(tmp_path / "o.db")
    assert [i["name"] for i in db.all("SELECT * FROM indexers")] == ["nekoBT", "Nyaa"]
    db.run("DELETE FROM indexers WHERE name='Nyaa'")
    assert len(DB(tmp_path / "o.db").all("SELECT * FROM indexers")) == 1


def test_few_episode_questions_for_nyaa(tmp_path):
    asked = []
    e, db, qb, h = rig(tmp_path, [], show_data(30), [1])
    db.run("INSERT INTO indexers(name,url,apikey,caps) VALUES('Nyaa','https://nyaa.si/','','{}')")

    def site(req):
        if req.url.host == "nyaa.si":
            asked.append(req.url.params["q"])
            return httpx.Response(200, text=nyaa_feed())
        return httpx.Response(200, text="<rss><channel/></rss>")
    e.tz = Torznab(httpx.MockTransport(site))
    asyncio.run(e.run_show(1))
    n = len(asked)
    assert n == 2 + 2 * 10
    asyncio.run(e.run_show(1))
    assert len(asked) == n


def test_prefers_smaller_releases(tmp_path):
    assert [leanness(t, s, n) for t, s, n in [("A S01 1080p BD Remux", 0, 0), ("A S01 1080p", 80e9, 12), ("A S01 1080p", 8e9, 12),
                                              ("A S01 1080p x265", 8e9, 12), ("A S01 1080p H.265", 0, 0)]] == [0, 0, 1, 2, 2]
    rel = [("Moon Courier S01 1080p Remux", 900), ("Moon Courier S01 1080p", 500), ("Moon Courier S01 1080p x265", 5), ("Moon Courier S01 720p x265", 5)]
    e, db, qb, h = rig(tmp_path, rel, show_data(3), [1])
    asyncio.run(e.run_show(1))
    assert titles(db) == {"Moon Courier S01 1080p x265"}


def film(**kw):
    return {"length": 1440, "fps": 23.976, "video": 0, "codec": "h264", "height": 1080, "width": 1920, "hdr": False, "transfer": "bt709", "dolby": False,
            "interlaced": False, "audio": [{"codec": "flac", "ch": 6, "ma": False}, {"codec": "ac3", "ch": 6, "ma": False},
                                           {"codec": "truehd", "ch": 8, "ma": False}], "subs": ["ass"], **kw}


def test_what_is_worth_converting():
    assert not worth(film(), 6.6e9) and worth(film(), 0.3e9) == "already small"
    assert worth(film(codec="hevc"), 0.7e9) and not worth(film(codec="hevc"), 6e9)
    assert worth(None, 1) and "Dolby" in worth(film(dolby=True), 6e9)


def test_converting_keeps_surround():
    c = " ".join(command("a.mkv", "b.mkv", film(), "cpu", 20))
    assert "-c copy" in c and "-c:a:0 eac3 -b:a:0 640k" in c and "-c:a:1" not in c and "-c:a:2" not in c
    ok = film(codec="hevc")
    assert not problem(film(), ok)
    assert "sound" in problem(film(), {**ok, "audio": ok["audio"][:2]})
    assert "sound" in problem(film(), {**ok, "audio": [{**ok["audio"][0], "ch": 2}, *ok["audio"][1:]]})
    assert problem(film(), {**ok, "length": 1400}) and problem(film(), {**ok, "subs": []}) and problem(film(), None)


def test_tuning_reaches_the_goal(tmp_path):
    def run(first, picture, halving=6):
        c = Converter(DB(tmp_path / "c.db"), None, tmp_path)
        tried = []

        async def sample(src, info, way, q, out, chip_reads):
            tried.append(q)
            return first / 2 ** ((q - tried[0]) / halving)
        c.sample = sample
        return (*asyncio.run(c.tune(None, film(), "qsv", picture, None)), tried)
    q, size, tried = run(1.4e9, 2)
    assert 23 < q <= 28 and size < 1e9 and len(tried) == 2
    assert run(5e9, 2)[0] == QUALITY["qsv"][2][1]        # never past the worst allowed
    assert run(3e9, 1)[2] == [20]                        # "Best looking" is not traded away
    assert run(0.5e9, 2)[2] == [23]


def test_skipped_file_can_be_tried_with_another_setting(tmp_path):
    db = DB(tmp_path / "c.db")
    c = Converter(db, None, tmp_path)
    f = {"size": 6e9, "info": film()}
    db.run("INSERT INTO jobs VALUES('a','skipped','',1,2,'','',0)")
    assert c.state("a", f, c.jobs(), set(), 2)[0] == "leave" and c.state("a", f, c.jobs(), set(), 3)[0] == "can"


def test_converted_but_still_big_can_go_again(tmp_path):
    db = DB(tmp_path / "c.db")
    c = Converter(db, None, tmp_path)
    db.run("INSERT INTO jobs VALUES('a','done','',5,2,'','a',0),('b','done','',5,2,'kept/b','b',0)")
    big, small = {"size": 2.1e9, "info": film(codec="hevc")}, {"size": 0.9e9, "info": film(codec="hevc")}
    made = c.made(c.jobs())
    assert c.state("a", big, c.jobs(), made, 2)[0] == "can" and c.state("a", small, c.jobs(), made, 2)[0] == "leave"
    assert c.state("b", big, c.jobs(), made, 2)[0] == "leave"


def test_chip_names():
    assert cpu_name("processor : 0\nmodel name\t: Intel(R) Pentium(R) Gold 8505\n") == "Intel Pentium Gold 8505"
    assert cpu_name("model name : 12th Gen Intel(R) Core(TM) i5-1235U\n") == "Intel Core i5-1235U"
    assert cpu_name("model name : AMD Ryzen 5 5600G with Radeon Graphics\n") == "AMD Ryzen 5 5600G" and cpu_name("") == ""
    assert chip_name("0x8086", "0000:00:02.0", "Intel N100") == "Intel graphics built into the Intel N100"
    assert chip_name("0x8086", "0000:03:00.0", "Intel N100") == "Intel graphics card"
    assert chip_name("", "", "") == "Graphics"


def test_chip_load(monkeypatch, tmp_path):
    (tmp_path / "fdinfo").mkdir()
    one = "drm-driver:\ti915\ndrm-client-id:\t7\ndrm-engine-render:\t100 ns\ndrm-engine-video:\t{} ns\n"
    real = __import__("pathlib").Path
    monkeypatch.setattr("app.convert.Path", lambda p: tmp_path / "fdinfo" if str(p).startswith("/proc/") else real(p))
    assert engine_time(5) is None
    for n in "34":
        (tmp_path / "fdinfo" / n).write_text(one.format(1000))     # one client, open twice
    assert engine_time(5) == 1000
    c = Converter(DB(tmp_path / "c.db"), None, tmp_path)
    c.proc = type("P", (), {"pid": 5, "returncode": None})()
    c.current = {"with": "qsv"}
    clock = [100.0]
    monkeypatch.setattr("app.convert.time.monotonic", lambda: clock[0])
    assert c.chip_busy() is None
    clock[0] = 102.0
    for n in "34":
        (tmp_path / "fdinfo" / n).write_text(one.format(1000 + 1_500_000_000))
    assert c.chip_busy() == 75
    c.current = {"with": "cpu"}
    assert c.chip_busy() is None


def test_chip_reads_the_video_too():
    c = command("a.mkv", "b.mkv", film(), "qsv", 23, True)
    assert c.index("-hwaccel") < c.index("-i") and "hevc_qsv" in c
    assert "-hwaccel" not in command("a.mkv", "b.mkv", film(), "vaapi", 23)
