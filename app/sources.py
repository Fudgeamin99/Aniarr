"""Outside services: Torznab torrent sites, TVmaze episode lists, bundled qBittorrent."""
import asyncio
import base64
import hashlib
import html
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx

from .parser import norm

UA = {"User-Agent": "Aniarr/1.0"}


class SourceError(Exception):
    """Message is safe to show to the user."""


# ---------- torrent files and magnets ----------

def _bskip(b, i):
    """Index just past the bencoded value at i."""
    c = b[i:i + 1]
    if c == b"i":
        return b.index(b"e", i) + 1
    if c in (b"l", b"d"):
        i += 1
        while b[i:i + 1] != b"e":
            i = _bskip(b, i)
        return i + 1
    j = b.index(b":", i)
    n = int(b[i:j])
    if n < 0 or j + 1 + n > len(b):
        raise ValueError("bad length")
    return j + 1 + n


def _bdict(b, i):
    """{key: (start, end)} for the bencoded dict at i."""
    if b[i:i + 1] != b"d":
        raise ValueError("not a dict")
    i += 1
    out = {}
    while b[i:i + 1] != b"e":
        k_end = _bskip(b, i)
        key = b[b.index(b":", i) + 1:k_end]
        v_end = _bskip(b, k_end)
        out[key] = (k_end, v_end)
        i = v_end
    return out


def torrent_info(data: bytes):
    """(infohash, name) of a .torrent file."""
    try:
        s, e = _bdict(data, 0)[b"info"]
        info = _bdict(data, s)
        ns, ne = info[b"name"]
        name = data[data.index(b":", ns) + 1:ne].decode("utf-8", "replace")
        if b"pieces" in info:
            return hashlib.sha1(data[s:e]).hexdigest(), name
        return hashlib.sha256(data[s:e]).hexdigest()[:40], name   # v2-only torrents
    except (ValueError, KeyError, IndexError, RecursionError):
        raise SourceError("That is not a valid .torrent file.")


def magnet_info(uri: str):
    q = parse_qs(urlsplit(uri).query)
    for xt in q.get("xt", []):
        m = re.fullmatch(r"urn:btih:([0-9a-fA-F]{40}|[A-Za-z2-7]{32})", xt)
        if m:
            h = m.group(1)
            if len(h) == 32:
                h = base64.b32decode(h.upper()).hex()
            return h.lower(), (q.get("dn") or [h.lower()])[0]
        m = re.fullmatch(r"urn:btmh:1220([0-9a-fA-F]{64})", xt)
        if m:
            return m.group(1)[:40].lower(), (q.get("dn") or [m.group(1)[:40]])[0]
    raise SourceError("That is not a valid magnet link.")


def is_neko(ix):
    return (urlsplit(ix["url"]).hostname or "").endswith("nekobt.to")


def is_nyaa(ix):
    return (urlsplit(ix["url"]).hostname or "").removeprefix("www.") == "nyaa.si"


# ---------- nekoBT's own API: what is on the site, with artwork ----------

class Neko:
    BASE = os.environ.get("NEKO_URL", "https://nekobt.to/api/v1")
    IMAGES = ("artworks.thetvdb.com", "image.tmdb.org", "s4.anilist.co")

    def __init__(self, transport=None):
        self.http = httpx.AsyncClient(timeout=20, headers=UA, transport=transport)
        self.lock = asyncio.Lock()
        self.last = 0

    async def _get(self, path, **params):
        async with self.lock:          # the site does not publish its limits, so go easy
            wait = self.last + 0.4 - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self.last = time.monotonic()
            try:
                r = await self.http.get(self.BASE + path, params=params, follow_redirects=True)
            except httpx.HTTPError as e:
                raise SourceError(f"Could not reach nekoBT ({type(e).__name__}).")
        if r.status_code == 429:
            raise SourceError("nekoBT says there were too many requests. Try again in a minute.")
        try:
            d = r.json()
        except ValueError:
            d = None
        if r.status_code != 200 or not isinstance(d, dict) or d.get("error"):
            raise SourceError(f"nekoBT could not show its library (answer {r.status_code}).")
        return d.get("data") or {}

    async def torrents(self, sort, offset):
        """(releases, whether there are more)"""
        d = await self._get("/torrents/search", sort_by=sort, limit=100, offset=offset)
        rows = [{"media": str(t["media_id"]), "title": t.get("auto_title") or t.get("title") or ""}
                for t in d.get("results") or [] if t.get("media_id")]
        return rows, bool(d.get("more"))

    async def media(self, mid):
        d = await self._get("/media/" + mid)
        d = d.get("media") or d
        ani = d.get("anilist") if isinstance(d.get("anilist"), dict) else {}
        art = [d.get("banner_url"), ani.get("cover_image")]
        for u in list(art):
            if isinstance(u, dict):    # AniList lists several sizes
                art += [u.get("large"), u.get("medium")]
        img = next((u for u in art if isinstance(u, str) and u.startswith("https://") and urlsplit(u).hostname in self.IMAGES), "")
        return {"title": str(d.get("title") or ""), "year": d.get("year") or "", "tvdb": d.get("tvdbId"), "image": img,
                "text": str(d.get("overview") or "")}


# ---------- MyAnimeList, through the keyless Jikan service ----------

class MAL:
    BASE = os.environ.get("JIKAN_URL", "https://api.jikan.moe/v4")
    IMAGES = ("cdn.myanimelist.net",)

    def __init__(self, transport=None):
        self.http = httpx.AsyncClient(timeout=20, headers=UA, transport=transport)
        self.lock = asyncio.Lock()
        self.last = 0

    async def find(self, names):
        """Cover, description and score of the anime with one of these names, or None."""
        wanted = {norm(n) for n in names if norm(n)}
        async with self.lock:          # 60 requests a minute are allowed
            wait = self.last + 1.1 - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self.last = time.monotonic()
            try:
                r = await self.http.get(self.BASE + "/anime", params={"q": names[0], "limit": 10}, follow_redirects=True)
            except httpx.HTTPError as e:
                raise SourceError(f"Could not reach MyAnimeList ({type(e).__name__}).")
        if r.status_code != 200:
            raise SourceError(f"MyAnimeList answered with error {r.status_code}.")
        try:
            rows = r.json()["data"]
        except (ValueError, KeyError, TypeError):
            raise SourceError("MyAnimeList sent an answer that could not be read.")
        hits = [a for a in rows if any(norm(t.get("title") or "") in wanted for t in a.get("titles") or [])]
        if not hits:
            return None
        a = next((x for x in hits if x.get("type") == "TV"), hits[0])   # not the special of the same name
        jpg = (a.get("images") or {}).get("jpg") or {}
        img = jpg.get("large_image_url") or jpg.get("image_url") or ""
        url = a.get("url") or ""
        return {"image": img if urlsplit(img).hostname in self.IMAGES else "",
                "text": re.sub(r"\s*[\[(](?:Written by|Source:)[^\])]*[\])]\s*$", "", a.get("synopsis") or "").strip(),
                "score": a.get("score"), "genres": [g["name"] for g in a.get("genres") or []][:4],
                "url": url if url.startswith("https://myanimelist.net/") else "", "source": "MyAnimeList"}


# ---------- Torznab ----------

class Torznab:
    def __init__(self, transport=None):
        self.http = httpx.AsyncClient(timeout=30, headers=UA, transport=transport)
        self.last = {}
        self.locks = {}
        self.ping = {}                 # milliseconds, by address
        self.nyaa = {}                 # recent Nyaa answers: search words -> (time, releases)
        self.nyaa_rest = 0             # leave Nyaa alone until then

    async def _get(self, ix, params):
        # One request a second per site, so a big show does not hammer anyone.
        lock = self.locks.setdefault(ix["url"], asyncio.Lock())
        async with lock:
            wait = self.last.get(ix["url"], 0) + (3 if is_nyaa(ix) else 1) - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self.last[ix["url"]] = time.monotonic()
            if ix.get("apikey"):
                params = {**params, "apikey": ix["apikey"]}
            began = time.monotonic()
            try:
                r = await self.http.get(ix["url"], params=params, follow_redirects=True)
            except httpx.InvalidURL:
                raise SourceError("That address is not valid.")
            except httpx.HTTPError as e:
                raise SourceError(f"Could not reach the site ({type(e).__name__}).")
        self.ping[ix["url"]] = round((time.monotonic() - began) * 1000)
        if is_nyaa(ix) and r.status_code in (403, 429):
            self.nyaa_rest = time.time() + 3600
            raise SourceError("Nyaa turned the request away. Aniarr leaves it alone for an hour.")
        if r.status_code in (401, 403):
            raise SourceError(f"The site refused the request ({r.status_code}). Check the API key.")
        if r.status_code == 429:
            raise SourceError("The site says there were too many requests. It will be tried again later.")
        if r.status_code >= 400:
            raise SourceError(f"The site answered with error {r.status_code}.")
        if b"<!DOCTYPE" in r.content[:2000] or b"<!ENTITY" in r.content[:2000]:
            raise SourceError("The site did not answer with a Torznab feed.")
        try:
            root = ET.fromstring(r.content)
        except ET.ParseError:
            raise SourceError("The site did not answer with a Torznab feed.")
        if root.tag == "error":
            raise SourceError(f"The site said: {root.get('description', 'unknown error')}")
        return root

    async def caps(self, ix):
        if is_nyaa(ix):
            return {"cats": [5070, 2000], "tvdb": False}
        root = await self._get(ix, {"t": "caps"})
        if root.tag != "caps":
            raise SourceError("The site did not answer with a Torznab feed.")
        cats = [int(c.get("id")) for tag in ("category", "subcat") for c in root.iter(tag)
                if (c.get("id") or "").isdigit()]
        tv = root.find("./searching/tv-search")
        tvdb = tv is not None and tv.get("available") == "yes" and "tvdbid" in (tv.get("supportedParams") or "")
        return {"cats": cats, "tvdb": tvdb}

    async def _nyaa(self, ix, cats, q, max_age):
        """Nyaa has a plain feed instead of Torznab. It bans busy visitors, so answers are kept and reused."""
        # - | ( ) and quotes are search commands there.
        q = " ".join(re.sub(r'[|"()]|(?<!\w)-', " ", q).split())
        at, rows = self.nyaa.get(q.lower(), (0, []))
        if time.time() - at > max_age:
            if time.time() < self.nyaa_rest:
                raise SourceError("Nyaa turned the last request away. Aniarr is leaving it alone for an hour.")
            root = await self._get({**ix, "apikey": ""}, {"page": "rss", "q": q, "c": "1_2", "f": "0", "s": "seeders", "o": "desc"})
            if root.tag != "rss":
                raise SourceError("Nyaa did not answer with its feed.")
            rows = [x for x in (self._nyaa_item(i, ix) for i in root.iter("item")) if x]
            self.nyaa[q.lower()] = (time.time(), rows)
            while len(self.nyaa) > 500:
                self.nyaa.pop(next(iter(self.nyaa)))
        only_movies = cats and all(c // 1000 == 2 for c in cats)
        return [dict(r) for r in rows if r["movie"] or not only_movies]

    @staticmethod
    def _nyaa_item(item, ix):
        x = {el.tag.rpartition("}")[2]: (el.text or "").strip() for el in item if "nyaa" in el.tag}
        title, link, h = (item.findtext("title") or "").strip(), (item.findtext("link") or "").strip(), x.get("infoHash", "").lower()
        if not title or not re.match(r"(magnet:|https?://)", link) or not re.fullmatch(r"[0-9a-f]{40}", h):
            return None
        m = re.fullmatch(r"([\d.]+)\s*(Bytes?|[KMGT]iB)", x.get("size", ""))
        size = int(float(m.group(1)) * 1024 ** "BKMGT".index(m.group(2)[0])) if m else 0
        return {"title": title, "link": link, "hash": h, "site": ix["name"], "size": size,
                "seeds": int(x["seeders"]) if x.get("seeders", "").isdigit() else None, "anime": True,
                "movie": bool(re.search(r"\b(movie|film|gekijou?ban)\b", title, re.I)) and not re.search(r"\bS\d+|\bseason", title, re.I)}

    async def search(self, ix, cats=None, max_age=300, **params):
        if is_nyaa(ix):
            return await self._nyaa(ix, cats, params.get("q", ""), max_age)
        have = json.loads(ix["caps"] or "{}").get("cats") or []
        if cats:
            use = [c for c in have if any(c == w or (w % 1000 == 0 and c // 1000 == w // 1000) for w in cats)]
            if have and not use:
                return []
            params["cat"] = ",".join(map(str, use or cats))
        params.setdefault("t", "search")
        root = await self._get(ix, {**params, "extended": 1, "limit": 100})
        return [x for x in (self._item(i, ix) for i in root.iter("item")) if x]

    @staticmethod
    def _item(item, ix):
        attrs, cats = {}, []
        for el in item:
            if el.tag.endswith("}attr"):
                n, v = (el.get("name") or "").lower(), el.get("value") or ""
                if n == "category":
                    cats.append(v)
                attrs[n] = v
        enc = item.find("enclosure")
        link = attrs.get("magneturl") or (enc.get("url") if enc is not None else "") or item.findtext("link") or ""
        title = (item.findtext("title") or "").strip()
        if not title or not re.match(r"(magnet:|https?://|/)", link):
            return None
        h = attrs.get("infohash", "").lower()
        if link.startswith("magnet:"):
            try:
                h = magnet_info(link)[0]
            except SourceError:
                return None

        def num(*vals):
            for v in vals:
                if v and str(v).isdigit():
                    return int(v)
            return None
        cats += [c.text or "" for c in item.findall("category")]
        return {
            "title": title, "link": urljoin(ix["url"], link), "hash": h, "site": ix["name"],
            "size": num(item.findtext("size"), attrs.get("size"), enc.get("length") if enc is not None else None) or 0,
            "seeds": num(attrs.get("seeders")), "anime": "5070" in cats or is_neko(ix),
            "movie": any(c.startswith("2") and len(c) >= 4 and c.isdigit() for c in cats),
        }

    async def resolve(self, link):
        """Follow a download link to a magnet string or .torrent bytes."""
        for _ in range(6):
            if link.startswith("magnet:"):
                return link
            try:
                r = await self.http.get(link)
            except (httpx.HTTPError, httpx.InvalidURL) as e:
                raise SourceError(f"Could not fetch the torrent ({type(e).__name__}).")
            if r.is_redirect:
                link = urljoin(link, r.headers.get("location", ""))
                if not re.match(r"(magnet:|https?://)", link):
                    break
                continue
            if r.status_code != 200:
                raise SourceError(f"The site would not hand over the torrent ({r.status_code}).")
            return r.content
        raise SourceError("The download link did not lead to a torrent.")


# ---------- TVmaze ----------

class TVMaze:
    BASE = os.environ.get("TVMAZE_URL", "https://api.tvmaze.com")

    def __init__(self, transport=None):
        self.http = httpx.AsyncClient(timeout=20, headers=UA, transport=transport)

    async def _get(self, path, **params):
        for attempt in range(3):
            try:
                r = await self.http.get(self.BASE + path, params=params)
            except httpx.HTTPError as e:
                raise SourceError(f"Could not reach TVmaze for episode lists ({type(e).__name__}).")
            if r.status_code == 429:
                await asyncio.sleep(3 * (attempt + 1))
                continue
            if r.status_code != 200:
                raise SourceError(f"TVmaze answered with error {r.status_code}.")
            return r.json()
        raise SourceError("TVmaze is busy. Try again in a moment.")

    @staticmethod
    def _brief(s):
        return {"id": s["id"], "name": s["name"], "year": (s.get("premiered") or "")[:4],
                "ended": s.get("status") == "Ended", "image": (s.get("image") or {}).get("medium") or "",
                "tvdb": (s.get("externals") or {}).get("thetvdb"), "url": s.get("url") or "",
                "text": html.unescape(re.sub(r"<[^>]+>", "", s.get("summary") or "")).strip(), "genres": (s.get("genres") or [])[:4],
                "anime": s.get("type") == "Animation" and s.get("language") == "Japanese"}

    async def find(self, q):
        return [self._brief(x["show"]) for x in (await self._get("/search/shows", q=q))[:4]]

    async def by_tvdb(self, tvdb):
        """TVmaze's id for a TheTVDB id, or None."""
        try:
            r = await self.http.get(self.BASE + "/lookup/shows", params={"thetvdb": tvdb}, follow_redirects=True)
            return r.json()["id"] if r.status_code == 200 else None
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return None

    async def show(self, sid):
        s, eps, akas = await asyncio.gather(
            self._get(f"/shows/{sid}"), self._get(f"/shows/{sid}/episodes"), self._get(f"/shows/{sid}/akas"))
        out = self._brief(s)
        out["akas"] = [a["name"] for a in akas if a.get("name")]
        # Names worth sending to a search box: the original-language one, if it is in Latin letters.
        out["search_akas"] = [a["name"] for a in akas if a.get("name", "").isascii()
                              and (a.get("country") is None or a["country"].get("code") == "JP")][:2]
        out["episodes"] = [{"s": e["season"], "e": e["number"], "name": e.get("name") or "", "air": e.get("airstamp") or ""}
                           for e in eps if e.get("number") is not None]
        return out


def aired(ep, now=None):
    if not ep["air"]:
        return False
    try:
        return datetime.fromisoformat(ep["air"].replace("Z", "+00:00")) <= (now or datetime.now(timezone.utc))
    except ValueError:
        return False


# ---------- qBittorrent ----------

class QBit:
    def __init__(self, base="http://127.0.0.1:8081", transport=None):
        self.http = httpx.AsyncClient(base_url=base + "/api/v2", timeout=20, transport=transport, trust_env=False)

    async def _req(self, method, path, **kw):
        try:
            r = await self.http.request(method, path, **kw)
        except httpx.HTTPError:
            raise SourceError("The download engine is still starting. Try again in a few seconds.")
        if r.status_code == 404:
            return None
        if r.status_code >= 400:
            raise SourceError(f"The download engine answered with error {r.status_code}.")
        return r

    async def version(self):
        r = await self._req("GET", "/app/version")
        return r.text if r else ""

    async def full_speed(self):
        """No limits, and enough connections and disk work for multi-gigabit lines."""
        await self._req("POST", "/app/setPreferences", data={"json": json.dumps({
            "dl_limit": 0, "up_limit": 0, "scheduler_enabled": False, "queueing_enabled": False,
            "max_connec": 3000, "max_connec_per_torrent": 300, "max_uploads": -1, "max_uploads_per_torrent": -1,
            "connection_speed": 200, "request_queue_size": 2000, "async_io_threads": 16, "hashing_threads": 4,
            "disk_queue_size": 64 * 1024 * 1024, "file_pool_size": 1000})})

    async def list(self):
        r = await self._req("GET", "/torrents/info")
        return {t["hash"]: t for t in r.json()}

    async def transfer(self):
        return (await self._req("GET", "/transfer/info")).json()

    async def files(self, h):
        r = await self._req("GET", "/torrents/files", params={"hash": h})
        return r.json() if r else []

    async def add(self, payload, savepath, flat):
        data = {"savepath": savepath, "autoTMM": "false", "contentLayout": "NoSubfolder" if flat else "Original"}
        if isinstance(payload, str):
            # Sent as multipart like a file upload, which every version accepts.
            r = await self._req("POST", "/torrents/add", files={"urls": (None, payload), **{k: (None, v) for k, v in data.items()}})
        else:
            r = await self._req("POST", "/torrents/add", data=data,
                                files={"torrents": ("a.torrent", payload, "application/x-bittorrent")})
        if r is None or r.text.strip().startswith("Fail"):
            raise SourceError("The download engine would not take this torrent.")

    async def skip_files(self, h, indexes):
        await self._req("POST", "/torrents/filePrio", data={"hash": h, "id": "|".join(map(str, indexes)), "priority": 0})

    async def act(self, h, action):
        await self._req("POST", f"/torrents/{action}", data={"hashes": h})

    async def delete(self, h, files):
        await self._req("POST", "/torrents/delete", data={"hashes": h, "deleteFiles": "true" if files else "false"})
