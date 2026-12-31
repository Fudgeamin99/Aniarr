import asyncio
import hashlib
import json
import re

import httpx
import pytest

from app.db import DB
from app.engine import Engine, EpisodeMap, blocked_word
from app.parser import parse, parse_file, title_matches
from app.sources import SourceError, Torznab, magnet_info, torrent_info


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

def show_data(*counts, unaired=0):
    eps = [{"s": s + 1, "e": e + 1, "name": "", "air": "2020-01-01T00:00:00+00:00"} for s, n in enumerate(counts) for e in range(n)]
    eps += [{"s": len(counts), "e": counts[-1] + i + 1, "name": "", "air": "2999-01-01T00:00:00+00:00"} for i in range(unaired)]
    return {"id": 1, "name": "Moon Courier", "year": "2020", "image": "", "url": "", "tvdb": None, "akas": [], "episodes": eps}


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
