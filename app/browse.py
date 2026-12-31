"""The browse cards on the home page: titles that are on nekoBT right now."""
import asyncio
import json
import logging
import re
import time

from .parser import has_dub, norm, parse
from .sources import SourceError

log = logging.getLogger("aniarr")
SORT = {"new": "latest", "popular": "seeders"}
KEEP = 600                 # seconds before the list is read again
KEEP_MEDIA = 14 * 86400    # artwork and names rarely change


def describe(title):
    r = parse(title)
    parts = []
    if r.is_pack:
        parts.append("Season " + "-".join(map(str, sorted({min(r.seasons), max(r.seasons)}))) + " pack" if r.seasons else "Pack")
    elif r.episodes:
        parts.append((f"Season {min(r.seasons)}, " if r.seasons else "") + f"episode {max(r.episodes)}")
    if r.resolution:
        parts.append(f"{r.resolution}p")
    if has_dub(title):
        parts.append("English dub")
    text = ", ".join(parts)
    return text[:1].upper() + text[1:]


class Browse:
    def __init__(self, db, neko, tvmaze, mal):
        self.db, self.neko, self.tv, self.mal = db, neko, tvmaze, mal
        self.lists = {}
        self.locks = {k: asyncio.Lock() for k in SORT}
        self.want, self.failed, self.worker = [], {}, None

    def known(self, mid):
        r = self.db.one("SELECT * FROM media WHERE id=?", mid)
        return json.loads(r["data"]) if r and time.time() - r["at"] < KEEP_MEDIA else None

    async def cards(self, sort, n):
        async with self.locks[sort]:
            ls = self.lists.get(sort)
            if not ls or time.time() - ls["at"] > KEEP:
                try:
                    fresh = {"at": time.time(), "items": {}, "offset": 0, "more": True}
                    await self.grow(fresh, sort, n)
                    ls = self.lists[sort] = fresh
                except SourceError:
                    if not ls:
                        raise
                    ls["at"] = time.time()     # keep showing the old list for now
            else:
                await self.grow(ls, sort, n)
        out, missing = [], []
        for mid, title in list(ls["items"].items())[:n]:
            m = self.known(mid)
            pending = m is None and time.time() - self.failed.get(mid, 0) > KEEP
            if pending:
                missing.append(mid)
            out.append({"id": mid, "title": (m or {}).get("title") or parse(title).title, "image": (m or {}).get("image") or "",
                        "year": (m or {}).get("year") or "", "note": describe(title), "pending": pending})
        self.fetch(missing)
        return {"items": out, "more": ls["more"] or len(ls["items"]) > n}

    async def grow(self, ls, sort, n):
        """Read on until there are n different titles. One title often has many releases in a row."""
        for _ in range(5):
            if len(ls["items"]) >= n or not ls["more"]:
                return
            rows, ls["more"] = await self.neko.torrents(SORT[sort], ls["offset"])
            ls["offset"] += 100
            for r in rows:
                ls["items"].setdefault(r["media"], r["title"])

    def fetch(self, ids):
        """Load names and artwork in the background; the page asks again until they are in."""
        self.want = ids
        if ids and (self.worker is None or self.worker.done()):
            self.worker = asyncio.create_task(self.work())

    async def work(self):
        while self.want:
            mid = self.want.pop(0)
            try:
                await self.load(mid)
            except SourceError as e:
                log.warning("%s: %s", mid, e)
                self.failed[mid] = time.time()
            except Exception:
                log.exception("media %s", mid)
                self.failed[mid] = time.time()

    async def anime(self, names):
        """MyAnimeList details, remembered; an anime it does not know is remembered too."""
        key = "mal:" + norm(names[0])
        r = self.db.one("SELECT * FROM media WHERE id=?", key)
        if r and time.time() - r["at"] < KEEP_MEDIA:
            return json.loads(r["data"])
        d = await self.mal.find(names)
        self.db.run("INSERT OR REPLACE INTO media VALUES(?,?,?)", key, json.dumps(d), time.time())
        return d

    async def about(self, data):
        """Cover and description for a show page. Anime from MyAnimeList, everything else from TVmaze."""
        out = {"image": data["image"], "text": data.get("text", ""), "genres": data.get("genres", []),
               "score": None, "url": "", "source": ""}
        if data.get("anime"):
            try:
                d = await self.anime([data["name"], *data.get("akas", [])])
            except SourceError as e:
                log.warning("%s", e)
                d = None
            if d:
                out = {k: d.get(k) or out[k] for k in out}
        return out

    async def load(self, mid):
        m = self.known(mid)
        if m is None:
            if not re.fullmatch(r"[sm]\d+", mid):
                raise SourceError("Unknown kind of title.")
            m = await self.neko.media(mid)
            if m["title"] and not (m["image"] and m["text"]):
                try:
                    extra = await self.anime([m["title"]]) or {}
                    m["image"], m["text"] = m["image"] or extra.get("image", ""), m["text"] or extra.get("text", "")
                except SourceError as e:
                    log.warning("%s", e)
            self.db.run("INSERT OR REPLACE INTO media VALUES(?,?,?)", mid, json.dumps(m), time.time())
        return m

    async def target(self, mid):
        m = await self.load(mid)
        show = None
        if mid.startswith("s"):
            if m["tvdb"]:
                show = await self.tv.by_tvdb(m["tvdb"])
            if show is None:
                try:
                    show = next((s["id"] for s in await self.tv.find(m["title"]) if norm(s["name"]) == norm(m["title"])), None)
                except SourceError:
                    pass
        return {"show": show, "title": m["title"], "year": m["year"], "image": m["image"], "text": m.get("text", "")}
