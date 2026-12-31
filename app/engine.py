"""Decides what to download: season packs first, then the episodes still missing."""
import asyncio
import json
import logging
import math
import re
import time

from .parser import has_dub, norm, parse, parse_file, title_matches
from .sources import SourceError, aired, is_neko, is_nyaa, magnet_info, torrent_info

log = logging.getLogger("aniarr")
RES = [480, 720, 1080, 2160]
PACK_MIN = 0.8            # a pack must hold at least this share of a season's aired episodes
NYAA_EPISODES = 10         # of those, how many Nyaa gets
REUSE = 3 * 3600           # automatic runs may use Nyaa answers this old
MAX_EPISODE_QUERIES = 100  # per show and run; the rest follow on the next run


def safe_name(s):
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", s)
    return re.sub(r"\s+", " ", s).strip(" .")[:120] or "Unknown"


def res_score(found, limit):
    """Higher is better. The best quality wins, then the next one down, and so on.

    With a limit (such as 1080), anything above it is a last resort.
    """
    if not found:
        return 0.5
    near = lambda r: min(range(len(RES)), key=lambda i: abs(RES[i] - r))
    if limit and near(found) > near(limit):
        return 0.25
    return near(found) + 1


def leanness(title, size=0, episodes=0):
    """2: an efficient format, 1: ordinary, 0: needlessly big (a straight disc copy, or huge episodes)."""
    limit = 7e9 if (parse(title).resolution or 0) > 1200 else 2.5e9
    if re.search(r"(?<![a-z])(bd)?remux(?![a-z])", title, re.I) or (episodes and size / episodes > limit):
        return 0
    return 2 if re.search(r"(?<![a-z0-9])(x265|h[ .]?265|hevc|av1)(?![a-z0-9])", title, re.I) else 1


def blocked_word(title, words):
    for w in (w.strip() for w in words.split(",")):
        if w and re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", title, re.I):
            return True
    return False


class EpisodeMap:
    """A show's episode list, with lookups by season and by running number."""

    def __init__(self, data):
        eps = [(e["s"], e["e"], aired(e)) for e in data["episodes"]]
        self.all = {(s, e) for s, e, _ in eps}
        self.aired = {(s, e) for s, e, a in eps if a}
        self.abs = {i + 1: (s, e) for i, (s, e) in enumerate(sorted(x for x in self.all if x[0] > 0))}
        self.seasons = sorted({s for s, _ in self.all if s > 0})

    def season(self, s):
        return {x for x in self.aired if x[0] == s}

    def map(self, season, episodes):
        """Numbers as written in a release -> real episodes of this show."""
        out = set()
        for e in episodes:
            if season is not None and (season, e) in self.all:
                out.add((season, e))
            elif season is None or season in self.seasons:
                hit = self.abs.get(e)
                if hit and (season is None or hit[0] == season):
                    out.add(hit)
        return out

    def coverage(self, rel):
        if rel.episodes:
            s = min(rel.seasons) if len(rel.seasons) == 1 else None
            return self.map(s, rel.episodes) & self.aired
        if rel.seasons:
            return {x for x in self.aired if x[0] in rel.seasons}
        if rel.batch and len(self.seasons) == 1:
            return self.season(self.seasons[0])
        return set()   # no way to tell which season this is


class Engine:
    def __init__(self, db, torznab, tvmaze, qbit, downloads="/downloads"):
        self.db, self.tz, self.tv, self.qb, self.root = db, torznab, tvmaze, qbit, downloads
        self.lock = asyncio.Lock()
        self.running = set()

    # ----- searching -----

    async def sites(self, cats=None, skip_nyaa=False, **params):
        """Ask every site. One failing site never stops the others."""
        ixs = [i for i in self.db.all("SELECT * FROM indexers") if not (skip_nyaa and is_nyaa(i))]

        async def one(ix):
            try:
                res = await self.tz.search(ix, cats=cats, **params)
                self.db.run("UPDATE indexers SET error='' WHERE id=?", ix["id"])
                return res
            except SourceError as e:
                self.db.run("UPDATE indexers SET error=? WHERE id=?", str(e), ix["id"])
                return []
        return [r for rs in await asyncio.gather(*(one(ix) for ix in ixs)) for r in rs]

    async def by_tvdb(self, tvdb, season, **extra):
        out = []
        for ix in self.db.all("SELECT * FROM indexers"):
            if tvdb and json.loads(ix["caps"] or "{}").get("tvdb"):
                try:
                    for r in await self.tz.search(ix, t="search" if is_neko(ix) else "tvsearch", tvdbid=tvdb, season=season, **(extra if is_neko(ix) else {})):
                        out.append({**r, "trusted": True})   # the site matched the show for us
                except SourceError as e:
                    self.db.run("UPDATE indexers SET error=? WHERE id=?", str(e), ix["id"])
        return out

    def ok(self, r, st, seen):
        if r["hash"] and r["hash"] in seen:
            return False
        if r["seeds"] is not None and r["seeds"] < st["min_seeds"]:
            return False
        return not blocked_word(r["title"], st["skip_words"])

    # ----- downloading -----

    def folder(self, kind, title, season):
        if kind == "movie":
            return f"{self.root}/Movies", False
        base = f"{self.root}/TV/{safe_name(title)}"
        return (f"{base}/Season {season:02d}", True) if season is not None else (base, False)

    async def grab(self, link, title, show_id=None, kind="other", season=None, name=None, coverage=(), wanted=(), dub=None):
        payload = await self.tz.resolve(link) if isinstance(link, str) else link
        h, own = magnet_info(payload) if isinstance(payload, str) else torrent_info(payload)
        if h in await self.qb.list():
            raise SourceError("This torrent is already in your downloads.")
        path, flat = self.folder(kind, name or title or own, season) if kind != "other" else (f"{self.root}/Other", False)
        await self.qb.add(payload, path, flat)
        self.db.add_grab(h, title or own, show_id, kind, season, coverage, wanted, dub)
        self.db.run("DELETE FROM blocked WHERE hash=?", h)
        log.info("added %s", title or own)
        return h

    async def _take(self, ranked, show, cov_wanted, dub):
        """Add the first candidate that works. Returns its coverage, or None."""
        for r in ranked:
            cov = r["cov"] & cov_wanted
            seasons = {s for s, _ in r["cov"]}
            try:
                await self.grab(r["link"], r["title"], show["id"], "pack" if r["rel"].is_pack else "episode",
                                min(seasons) if len(seasons) == 1 else None, show["name"], cov, cov_wanted, int(r["dub"]) if dub else None)
                return cov
            except SourceError as e:
                log.warning("skipped %s: %s", r["title"], e)
                if r["hash"]:
                    self.db.run("INSERT OR IGNORE INTO blocked VALUES(?,?)", r["hash"], r["title"])
        return None

    # ----- the plan for one show -----

    def owned(self, show_id):
        out = set()
        for g in self.db.grabs(show_id):
            out |= g["coverage"]      # includes removed ones: removing must not trigger a new download
        return out

    async def run_show(self, sid):
        if sid in self.running:
            return
        self.running.add(sid)
        try:
            async with self.lock:
                await self._run_show(sid)
        except SourceError as e:
            self.status(sid, str(e))
        except Exception:
            log.exception("run failed for show %s", sid)
            self.status(sid, "Something went wrong while searching. It will be tried again.")
        finally:
            self.running.discard(sid)

    def status(self, sid, text):
        self.db.run("UPDATE shows SET status=? WHERE id=?", text, sid)

    async def _run_show(self, sid):
        show = self.db.show(sid)
        if not show or not show["seasons"]:
            return
        await self.qb.version()    # raises early if the engine is not up yet
        if time.time() - (show["refreshed"] or 0) > 12 * 3600 or "anime" not in show["data"]:
            try:
                show["data"] = await self.tv.show(sid)
                self.db.run("UPDATE shows SET data=?, refreshed=? WHERE id=?", json.dumps(show["data"]), time.time(), sid)
            except SourceError:
                pass               # the stored list still works
        st, em = self.db.settings(), EpisodeMap(show["data"])
        names = [show["name"], *show["aliases"], *show["data"].get("akas", [])]
        ask = list({norm(n): n for n in [show["name"], *show["aliases"], *show["data"].get("search_akas", [])]}.values())[:4]
        want = set().union(*(em.season(s) for s in show["seasons"]))
        need = want - self.owned(sid)
        if not need:
            return self.status(sid, "Everything that has aired is here or on its way.")

        want_dub = bool(st["dub"] and show["data"].get("anime"))
        seen = {r["hash"] for r in self.db.all("SELECT hash FROM blocked UNION SELECT hash FROM grabs")}
        pool = {}

        def collect(results):
            for r in results:
                key = r["hash"] or r["link"]
                if key in pool:        # the same torrent on another site, which may say more about it
                    pool[key]["dub"] |= has_dub(r["title"])
                    continue
                if not self.ok(r, st, seen):
                    continue
                rel = parse(r["title"])
                if not r.get("trusted") and not title_matches(rel, names):
                    continue
                cov = em.coverage(rel)
                if cov:
                    pool[key] = {**r, "rel": rel, "cov": cov, "dub": has_dub(r["title"])}

        def rank(cands, target):
            """Best first: English audio if that matters, quality, less room, then nothing extra to download, then how much it fills, then seeds."""
            return sorted(cands, key=lambda r: (want_dub and r["dub"], res_score(r["rel"].resolution, st["resolution"]),
                                                st["small"] and leanness(r["title"], r["size"], len(r["cov"])), r["cov"] <= target,
                                                len(r["cov"] & target), math.log2((r["seeds"] or 0) + 1)), reverse=True)

        def drop(ranked_hashes):
            for k in [k for k, r in pool.items() if (r["hash"] or r["link"]) in ranked_hashes]:
                pool.pop(k)

        if any(em.season(s) and em.season(s) <= need for s in show["seasons"]):
            self.status(sid, "Looking for season packs")
        for n in ask:
            collect(await self.sites(cats=[5000], q=n, max_age=REUSE))
        for s in sorted({s for s, _ in need}):
            collect(await self.by_tvdb(show["data"].get("tvdb"), s))
            if want_dub:
                collect(await self.by_tvdb(show["data"].get("tvdb"), s, audio_lang="en"))
            for n in ask[:2]:
                collect(await self.sites(cats=[5000], q=f"{n} S{s:02d}", max_age=REUSE))
        first, now = show["first_search"], time.time()
        for s in show["seasons"]:
            first.setdefault(str(s), now)
        self.db.run("UPDATE shows SET first_search=? WHERE id=?", json.dumps(first), sid)
        back = {v: k for k, v in em.abs.items()}
        asked = set()
        waiting = []

        # Anime goes round twice: everything that exists in English, then the rest in Japanese.
        for only_dub in ([True, False] if want_dub else [False]):
            def usable():
                return [r for r in pool.values() if r["dub"] or not only_dub]

            # Packs first.
            empty = [s for s in show["seasons"] if em.season(s) and em.season(s) <= need]
            while empty:
                target = set().union(*(em.season(s) for s in empty))

                def fills(r):
                    return [s for s in empty if len(r["cov"] & em.season(s)) >= PACK_MIN * len(em.season(s))]
                ranked = rank([r for r in usable() if r["rel"].is_pack and fills(r)], target)
                if not ranked:
                    break
                got = await self._take(ranked, show, target, want_dub)
                if got is None:
                    drop({r["hash"] or r["link"] for r in ranked})
                    break
                need -= got
                drop({g["hash"] for g in self.db.grabs(sid)})
                empty = [s for s in empty if em.season(s) <= need]

            # Then single episodes for whatever is left.
            waiting = [s for s in empty if now - first[str(s)] < st["pack_wait_hours"] * 3600]
            todo = {x for x in need if x[0] not in waiting}
            if todo:
                self.status(sid, "Looking for missing episodes" + (" in English" if only_dub else ""))
            for ep in sorted(todo):
                if ep not in todo:
                    continue

                def cands():
                    return [r for r in usable() if ep in r["cov"]]
                if not cands() and ep not in asked and len(asked) < MAX_EPISODE_QUERIES:
                    asked.add(ep)
                    more = {"max_age": REUSE, "skip_nyaa": len(asked) > NYAA_EPISODES}
                    collect(await self.sites(cats=[5000], q=f"{ask[0]} S{ep[0]:02d}E{ep[1]:02d}", **more))
                    if not cands() and ep in back:
                        collect(await self.sites(cats=[5070], q=f"{ask[0]} {back[ep]:02d}", **more))
                if cands():
                    ranked = rank(cands(), todo)
                    got = await self._take(ranked, show, todo, want_dub)
                    need -= got or set()
                    todo -= got or set()
                    drop({r["hash"] or r["link"] for r in ranked} if got is None else {g["hash"] for g in self.db.grabs(sid)})

        left = len(want - self.owned(sid))
        if not left:
            self.status(sid, "Everything that has aired is here or on its way.")
        elif waiting:
            self.status(sid, "Waiting for a pack of season " + ", ".join(map(str, waiting)) + f". {left} episodes missing.")
        else:
            self.status(sid, f"{left} {'episode' if left == 1 else 'episodes'} not found yet. Checking again automatically.")

    # ----- keeping track of what is really inside the torrents -----

    async def reconcile(self):
        """Swap what a title promised for what the file list shows, and skip files nobody asked for."""
        live, short = await self.qb.list(), set()
        for g in self.db.grabs():
            if g["state"] != "active" or g["reconciled"] or not g["show_id"] or g["hash"] not in live:
                continue
            files = await self.qb.files(g["hash"])
            show = self.db.show(g["show_id"])
            if not files or not show:
                continue           # a magnet has no file list until peers send it
            found = self.file_episodes(files, g, show)
            eps = set().union(*found.values()) if found else set()
            if eps and g["wanted"]:
                have = eps & g["wanted"]
                if not have:
                    log.info("nothing useful inside %s, dropping it", g["title"])
                    await self.reject(g)
                    short.add(g["show_id"])
                    continue
                if g["coverage"] - have:
                    short.add(g["show_id"])
                extra = [i for i, e in found.items() if e and not e & g["wanted"]]
                if extra:
                    await self.qb.skip_files(g["hash"], extra)
                self.db.run("UPDATE grabs SET coverage=? WHERE hash=?", json.dumps(sorted(have)), g["hash"])
            self.db.run("UPDATE grabs SET reconciled=1 WHERE hash=?", g["hash"])
        return short               # shows that turned out to have gaps

    @staticmethod
    def file_episodes(files, g, show):
        em, out = EpisodeMap(show["data"]), {}
        for i, f in enumerate(files):
            p = parse_file(f["name"], g["season"])
            if p:
                out[f.get("index", i)] = em.map(p[0], p[1])
        return {i: e for i, e in out.items() if e}

    async def reject(self, g):
        """Remove a torrent for good and never pick that release again."""
        await self.qb.delete(g["hash"], True)
        self.db.run("INSERT OR IGNORE INTO blocked VALUES(?,?)", g["hash"], g["title"])
        self.db.run("DELETE FROM grabs WHERE hash=?", g["hash"])

    async def drop_dead(self):
        """Give up on torrents that never got going, so another release can be tried."""
        hours = self.db.settings()["stall_hours"]
        if not hours:
            return
        live = await self.qb.list()
        for g in self.db.grabs():
            t = live.get(g["hash"])
            if t and g["show_id"] and g["state"] == "active" and t["state"] in ("metaDL", "stalledDL") \
                    and t["progress"] < 0.01 and time.time() - g["added"] > hours * 3600:
                log.info("dead torrent, trying another: %s", g["title"])
                await self.reject(g)

    def dub_warning(self, show):
        """Says which episodes came in Japanese because no English dub turned up. Empty if none did."""
        eps = set()
        for g in self.db.grabs(show["id"]):
            if g["dub"] == 0 and g["state"] == "active":
                eps |= g["coverage"]
        if not eps:
            return ""
        em, parts = EpisodeMap(show["data"]), []
        for s in sorted({s for s, _ in eps}):
            mine = sorted(e for x, e in eps if x == s)
            if {(s, e) for e in mine} >= em.season(s):
                parts.append(f"season {s}")
                continue
            runs = []
            for e in mine:
                if runs and e == runs[-1][1] + 1:
                    runs[-1][1] = e
                else:
                    runs.append([e, e])
            parts.append(f"season {s} episode{'s' if len(mine) > 1 else ''} "
                         + ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in runs))
        return "No English dub found for " + "; ".join(parts) + ". Switched to Japanese audio."

    async def episode_states(self, show):
        """{(s, e): state} for the show page."""
        em, live, out = EpisodeMap(show["data"]), await self.qb.list(), {}
        for x in em.all:
            out[x] = "missing" if x in em.aired else "upcoming"
        for g in self.db.grabs(show["id"]):
            t = live.get(g["hash"])
            if g["state"] == "removed":
                state = "removed"
            elif t is None or t["progress"] >= 1:
                state = "done"
            else:
                state = "getting"
            done = set()
            if state == "getting" and g["reconciled"]:
                files = await self.qb.files(g["hash"])
                found = self.file_episodes(files, g, show)
                for i, f in enumerate(files):
                    if f["progress"] >= 1:
                        done |= found.get(f.get("index", i), set())
            for x in g["coverage"]:
                out[x] = "done" if x in done else state
        return out

    # ----- background loops -----

    async def loop_quick(self):
        while True:
            await asyncio.sleep(10)
            try:
                for sid in await self.reconcile():
                    await self.run_show(sid)
            except SourceError:
                pass
            except Exception:
                log.exception("reconcile")

    async def loop_slow(self):
        await asyncio.sleep(20)
        while True:
            try:
                await self.drop_dead()
            except SourceError:
                pass
            except Exception:
                log.exception("drop_dead")
            for s in self.db.all("SELECT id FROM shows"):
                await self.run_show(s["id"])
            await asyncio.sleep(self.db.settings()["interval_minutes"] * 60)
