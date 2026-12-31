"""Web server. Also starts qBittorrent and keeps it running."""
import asyncio
import base64
import json
import logging
import os
import re
import secrets
import shutil
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from .browse import Browse
from .convert import Converter
from .db import DB
from .engine import Engine, EpisodeMap, blocked_word, leanness, res_score
from .parser import audio, has_dub, norm, parse, tidy, title_matches
from .sources import MAL, Neko, QBit, SourceError, Torznab, TVMaze, is_neko, is_nyaa
from .update import Updater

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)   # its request lines would log API keys
log = logging.getLogger("aniarr")

CONFIG = Path(os.environ.get("CONFIG_DIR", "/config"))
DOWNLOADS = os.environ.get("DOWNLOADS_DIR", "/downloads")
PASSWORD = os.environ.get("APP_PASSWORD", "")
QB_PORT = 8081
BT_PORT = int(os.environ.get("BT_PORT", "6881"))
STATIC = Path(__file__).parent / "static"

QB_CONF = f"""[LegalNotice]
Accepted=true

[BitTorrent]
Session\\DefaultSavePath={DOWNLOADS}/Other
Session\\Port={BT_PORT}
Session\\QueueingSystemEnabled=false
Session\\Preallocation=false

[Preferences]
WebUI\\Enabled=true
WebUI\\Address=127.0.0.1
WebUI\\Port={QB_PORT}
WebUI\\LocalHostAuth=false
"""


async def full_speed():
    """Set on every start, so installs made by an older version get it too."""
    for _ in range(60):
        try:
            await app.state.engine.qb.full_speed()
            return
        except SourceError:
            await asyncio.sleep(2)


async def keep_qbittorrent():
    """Only this app can reach the engine: it listens on 127.0.0.1 inside the container."""
    conf = CONFIG / "qBittorrent" / "config" / "qBittorrent.conf"
    if not conf.exists():
        conf.parent.mkdir(parents=True, exist_ok=True)
        conf.write_text(QB_CONF)
    proc = None
    try:
        while True:
            proc = await asyncio.create_subprocess_exec(
                "qbittorrent-nox", f"--profile={CONFIG}", f"--webui-port={QB_PORT}",
                stdout=asyncio.subprocess.DEVNULL)
            speed = asyncio.create_task(full_speed())
            code = await proc.wait()
            speed.cancel()
            log.error("qBittorrent stopped (code %s), restarting", code)
            await asyncio.sleep(5)
    finally:
        if proc and proc.returncode is None:
            proc.terminate()       # lets it save resume data
            try:
                await asyncio.wait_for(proc.wait(), 20)
            except asyncio.TimeoutError:
                proc.kill()


@asynccontextmanager
async def lifespan(app):
    if not PASSWORD:
        sys.exit("Set APP_PASSWORD before starting Aniarr (see .env.example).")
    CONFIG.mkdir(parents=True, exist_ok=True)
    db = DB(CONFIG / "aniarr.db")
    app.state.db = db
    app.state.engine = Engine(db, Torznab(), TVMaze(), QBit(f"http://127.0.0.1:{QB_PORT}"), DOWNLOADS)
    app.state.browse = Browse(db, Neko(), app.state.engine.tv, MAL())
    app.state.updater = Updater(CONFIG)
    app.state.space = Converter(db, app.state.engine.qb, DOWNLOADS)
    e = app.state.engine
    tasks = [asyncio.create_task(t) for t in (keep_qbittorrent(), e.loop_quick(), e.loop_slow(), app.state.space.loop())]
    yield
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
background = set()
results = {}      # search results stay here, so links holding API keys never reach the browser


def later(coro):
    t = asyncio.create_task(coro)
    background.add(t)
    t.add_done_callback(background.discard)


@app.middleware("http")
async def guard(req: Request, call_next):
    if req.url.path == "/health":
        return await call_next(req)
    ok = False
    kind, _, val = req.headers.get("authorization", "").partition(" ")
    if kind.lower() == "basic":
        try:
            pw = base64.b64decode(val).decode().partition(":")[2]
            ok = secrets.compare_digest(pw.encode(), PASSWORD.encode())
        except ValueError:
            pass
    if not ok:
        await asyncio.sleep(0.5)
        return Response("Sign in with any user name and your APP_PASSWORD.", 401,
                        {"WWW-Authenticate": 'Basic realm="Aniarr", charset="UTF-8"'})
    # Other websites cannot set this header, so they cannot trigger actions here.
    if req.method != "GET" and req.headers.get("x-aniarr") != "1":
        return Response("Missing header", 403)
    r = await call_next(req)
    r.headers["Content-Security-Policy"] = ("default-src 'self'; img-src 'self' https://static.tvmaze.com " + " ".join("https://" + h for h in Neko.IMAGES + MAL.IMAGES) + "; "
                                            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["Cache-Control"] = "no-cache"
    return r


@app.exception_handler(SourceError)
async def source_error(_, e):
    return JSONResponse({"detail": str(e)}, 502)


def eng() -> Engine:
    return app.state.engine


def db() -> DB:
    return app.state.db


def need_show(sid):
    s = db().show(sid)
    if not s:
        raise HTTPException(404, "That show is not tracked.")
    return s


@app.get("/health")
async def health():
    await eng().qb.version()
    return {"ok": True}


# ---------- search ----------

CATS = {"all": [5000, 2000], "anime": [5070], "tv": [5000], "movies": [2000]}


@app.get("/api/search")
async def search(q: str, type: str = "all"):
    q = q.strip()[:200]
    if not q:
        raise HTTPException(400, "Type something to search for.")

    async def shows():
        if type == "movies":
            return []
        try:
            # "frieren s02" should still find the show.
            return await eng().tv.find(parse(q).title or q)
        except SourceError as e:
            log.warning("%s", e)
            return []
    found, matches = await asyncio.gather(eng().sites(cats=CATS.get(type, CATS["all"]), q=q), shows())
    st, rows, seen = db().settings(), [], set()
    # The same torrent can be on two sites: keep the listing that names its audio.
    for r in sorted(found, key=lambda r: audio(r["title"]) is None):
        key = r["hash"] or r["link"]
        if key in seen or blocked_word(r["title"], st["skip_words"]):
            continue
        seen.add(key)
        rel = parse(r["title"])
        kind = "movie" if r["movie"] else "pack" if rel.is_pack else "episode" if rel.episodes else "other"
        rid = secrets.token_urlsafe(9)
        results[rid] = {**r, "kind": kind}
        langs = audio(r["title"])
        dub_ok = bool(langs and "en" in langs) or not (r["anime"] and st["dub"])
        rows.append({"id": rid, "audio": "" if langs is None else "English dub" if "en" in langs else "Japanese" if "ja" in langs else "Other", "title": tidy(r["title"]), "site": r["site"], "size": r["size"], "seeds": r["seeds"], "kind": kind,
                     "resolution": rel.resolution, "seasons": sorted(rel.seasons),
                     "_k": (dub_ok, res_score(rel.resolution, st["resolution"]),
                            st["small"] and leanness(r["title"], r["size"], len(rel.episodes)), r["seeds"] or 0)})
    while len(results) > 2000:
        results.pop(next(iter(results)))
    # Dead torrents last, then English audio for anime, then quality, then seeds.
    rows.sort(key=lambda r: (r["seeds"] != 0, *r.pop("_k")), reverse=True)
    errors = [f"{i['name']}: {i['error']}" for i in db().all("SELECT name,error FROM indexers WHERE error!=''")]
    return {"shows": matches, "releases": rows, "errors": errors}


@app.post("/api/grab")
async def grab(id: str = Body(embed=True)):
    r = results.get(id)
    if not r:
        raise HTTPException(410, "This search is too old. Search again.")
    rel = parse(r["title"])
    kind = r["kind"]
    no_dub = "This release does not list an English dub." if r["anime"] and db().settings()["dub"] and not has_dub(r["title"]) else ""
    if kind in ("pack", "episode"):
        season = min(rel.seasons) if len(rel.seasons) == 1 else None
        for s in db().shows():
            if title_matches(rel, [s["name"], *s["aliases"], *s["data"].get("akas", [])]):
                cov = EpisodeMap(s["data"]).coverage(rel)
                await eng().grab(r["link"], r["title"], s["id"], kind, season, s["name"], cov, cov)
                return {"ok": True, "warning": no_dub}
        await eng().grab(r["link"], r["title"], None, kind, season, rel.title or r["title"])
    else:
        await eng().grab(r["link"], r["title"], None, kind)
    return {"ok": True, "warning": no_dub}


@app.post("/api/add/magnet")
async def add_magnet(magnet: str = Body(embed=True)):
    magnet = magnet.strip()
    if not magnet.startswith("magnet:"):
        raise HTTPException(400, "Paste a link that starts with magnet:")
    await eng().grab(magnet, "")
    return {"ok": True}


@app.post("/api/add/file")
async def add_file(req: Request):
    data = b""
    async for chunk in req.stream():
        data += chunk
        if len(data) > 20_000_000:
            raise HTTPException(413, "That file is too big to be a .torrent file.")
    await eng().grab(data, "")
    return {"ok": True}


# ---------- what is on nekoBT ----------

@app.get("/api/browse")
async def browse(sort: str = "new", n: int = 10):
    if not any(is_neko(i) for i in db().all("SELECT url FROM indexers")):
        return {"off": True}
    return await app.state.browse.cards(sort if sort in ("new", "popular") else "new", max(1, min(n, 200)))


@app.get("/api/media/{mid}")
async def media(mid: str):
    """Where a card leads: a show page, or a search when there is no episode list for it."""
    if not re.fullmatch(r"[sm]\d+", mid):
        raise HTTPException(404, "That title is gone.")
    return await app.state.browse.target(mid)


# ---------- shows ----------

@app.get("/api/shows")
async def shows():
    out = []
    for s in db().shows():
        em = EpisodeMap(s["data"])
        want = set().union(*(em.season(n) for n in s["seasons"]))
        out.append({"id": s["id"], "name": s["name"], "image": s["data"]["image"], "status": s["status"], "warning": eng().dub_warning(s),
                    "have": len(want & eng().owned(s["id"])), "want": len(want)})
    return out


@app.get("/api/shows/{sid}")
async def show(sid: int):
    s = db().show(sid)
    data = s["data"] if s else await eng().tv.show(sid)
    tracked = s or {"id": sid, "name": data["name"], "data": data, "seasons": None, "aliases": [], "status": ""}
    try:
        states = await eng().episode_states(tracked)
    except SourceError:
        states = {(e["s"], e["e"]): "upcoming" for e in data["episodes"]}
    packs = {}
    for g in db().grabs(sid) if s else []:
        if g["kind"] == "pack" and g["state"] == "active":
            for n in {x[0] for x in g["coverage"]}:
                packs.setdefault(n, []).append(tidy(g["title"]))
    seasons = []
    for n in EpisodeMap(data).seasons:
        eps = sorted((e for e in data["episodes"] if e["s"] == n), key=lambda e: e["e"])
        seasons.append({"n": n, "on": tracked["seasons"] is None or n in tracked["seasons"], "packs": packs.get(n, []),
                        "episodes": [{"e": e["e"], "name": e["name"], "state": states[(n, e["e"])]} for e in eps]})
    return {"id": sid, "name": data["name"], "year": data["year"], "image": data["image"], "url": data["url"], "tracked": bool(s),
            "aliases": tracked["aliases"], "status": tracked["status"], "warning": eng().dub_warning(tracked) if s else "", "busy": sid in eng().running, "seasons": seasons}


@app.get("/api/shows/{sid}/about")
async def about(sid: int):
    s = db().show(sid)
    data = s["data"] if s and "text" in s["data"] else await eng().tv.show(sid)   # older installs stored no description
    return await app.state.browse.about(data)


@app.post("/api/shows/{sid}")
async def track(sid: int, seasons: list[int] = Body(), aliases: list[str] = Body(default=[])):
    aliases = [a.strip()[:200] for a in aliases if norm(a)][:10]
    if not db().show(sid):
        data = await eng().tv.show(sid)
        db().run("INSERT OR IGNORE INTO shows(id,name,data,refreshed) VALUES(?,?,?,?)", sid, data["name"], json.dumps(data), time.time())
    db().run("UPDATE shows SET seasons=?, aliases=?, status=? WHERE id=?",
             json.dumps(sorted(set(seasons))), json.dumps(aliases), "Starting" if seasons else "No seasons selected.", sid)
    # Asking again means: also get back what was removed earlier.
    db().run("DELETE FROM grabs WHERE show_id=? AND state='removed'", sid)
    later(eng().run_show(sid))
    return {"ok": True}


@app.delete("/api/shows/{sid}")
async def untrack(sid: int):
    need_show(sid)
    db().run("DELETE FROM shows WHERE id=?", sid)
    db().run("UPDATE grabs SET show_id=NULL WHERE show_id=?", sid)
    return {"ok": True}


# ---------- downloads ----------

@app.get("/api/downloads")
async def downloads():
    live, tr = await asyncio.gather(eng().qb.list(), eng().qb.transfer())
    known = {g["hash"]: g for g in db().grabs()}
    out = []
    for h, t in sorted(live.items(), key=lambda x: (x[1]["progress"] >= 1, -x[1]["added_on"])):
        g = known.get(h, {})
        out.append({"hash": h, "title": tidy(g.get("title") or t["name"]), "kind": g.get("kind", "other"), "tracked": bool(g.get("show_id")), "no_dub": g.get("dub") == 0,
                    "progress": t["progress"], "size": t["size"], "down": t["dlspeed"], "up": t["upspeed"], "eta": t["eta"],
                    "state": t["state"], "seeds": t["num_seeds"]})
    d = shutil.disk_usage(DOWNLOADS)
    return {"items": out, "down": tr["dl_info_speed"], "up": tr["up_info_speed"], "free": d.free,
            "port": BT_PORT, "open": tr.get("connection_status") == "connected"}


@app.post("/api/downloads/{h}/{action}")
async def download_action(h: str, action: str):
    live = await eng().qb.list()
    if h not in live:
        raise HTTPException(404, "That download is gone.")
    g = next((g for g in db().grabs() if g["hash"] == h), None)
    if action in ("start", "stop"):
        await eng().qb.act(h, action)
    elif action == "another":
        if not g or not g["show_id"]:
            raise HTTPException(400, "Only episodes of a tracked show can be swapped.")
        await eng().reject(g)
        later(eng().run_show(g["show_id"]))
    elif action in ("remove", "delete"):
        finished = live[h]["progress"] >= 1
        await eng().qb.delete(h, action == "delete" or not finished)
        if g and g["show_id"]:
            # Finished and kept on disk still counts as downloaded.
            if action == "delete" or not finished:
                db().run("UPDATE grabs SET state='removed' WHERE hash=?", h)
        else:
            db().run("DELETE FROM grabs WHERE hash=?", h)
    else:
        raise HTTPException(404, "Unknown action.")
    return {"ok": True}


# ---------- settings ----------

@app.get("/api/settings")
async def get_settings():
    ix = [{"id": i["id"], "name": i["name"], "url": i["url"], "key": bool(i["apikey"]), "keyless": is_nyaa(i), "error": i["error"],
           "ping": i["ping"], "checked": i["checked"]}
          for i in db().all("SELECT * FROM indexers ORDER BY id")]
    return {"settings": db().settings(), "sites": ix}


@app.post("/api/settings")
async def put_settings(d: dict = Body()):
    try:
        db().save_settings(d)
    except (TypeError, ValueError):
        raise HTTPException(400, "One of the values is not a number.")
    return {"ok": True}


async def check_site(ix):
    caps = await eng().tz.caps(ix)
    await eng().tz.search({**ix, "caps": json.dumps(caps)}, max_age=0)   # the newest releases; some sites only check the key here
    return json.dumps(caps), eng().tz.ping[ix["url"]], time.time()


@app.post("/api/sites")
async def add_site(name: str = Body(), url: str = Body(), apikey: str = Body(default="")):
    if not url.strip().startswith(("http://", "https://")):
        raise HTTPException(400, "The address must start with http:// or https://")
    ix = {"name": name.strip()[:60] or "Site", "url": url.strip(), "apikey": apikey.strip(), "caps": ""}
    caps, ping, at = await check_site(ix)
    db().run("INSERT INTO indexers(name,url,apikey,caps,ping,checked) VALUES(?,?,?,?,?,?)",
             ix["name"], ix["url"], ix["apikey"], caps, ping, at)
    return {"ok": True}


@app.post("/api/sites/{i}")
async def test_site(i: int, apikey: str | None = Body(default=None, embed=True)):
    ix = db().one("SELECT * FROM indexers WHERE id=?", i)
    if not ix:
        raise HTTPException(404, "That site is gone.")
    if apikey is not None:
        ix["apikey"] = apikey.strip()
    try:
        caps, ping, at = await check_site(ix)
    except SourceError as e:
        db().run("UPDATE indexers SET error=?, checked=? WHERE id=?", str(e), time.time(), i)
        raise
    db().run("UPDATE indexers SET caps=?, apikey=?, error='', ping=?, checked=? WHERE id=?", caps, ix["apikey"], ping, at, i)
    return {"ok": True, "ping": ping}


@app.delete("/api/sites/{i}")
async def del_site(i: int):
    db().run("DELETE FROM indexers WHERE id=?", i)
    return {"ok": True}


# ---------- space: making files smaller ----------

@app.get("/api/space")
async def space(open: list[str] = Query(default=[])):
    return {**app.state.space.view(set(open)), "keep_days": db().settings()["keep_days"]}


@app.post("/api/space/convert")
async def space_convert(paths: list[str] = Body(embed=True)):
    app.state.space.add(paths)
    return {"ok": True}


@app.post("/api/space/cancel")
async def space_cancel():
    app.state.space.cancel()
    return {"ok": True}


@app.post("/api/space/restore")
async def space_restore(path: str = Body(embed=True)):
    app.state.space.restore(path)
    return {"ok": True}


@app.post("/api/space/drop")
async def space_drop():
    app.state.space.drop_originals()
    return {"ok": True}


# ---------- updates ----------

@app.get("/api/update")
async def update_status(force: bool = False):
    return await app.state.updater.check(force)


@app.post("/api/update")
async def update_install():
    build = await app.state.updater.install()
    log.info("installed build %s, restarting", build)
    later(app.state.updater.restart())
    return {"build": build}


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html")

app.mount("/static", StaticFiles(directory=STATIC), name="static")
