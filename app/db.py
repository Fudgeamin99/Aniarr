"""Small SQLite store. Every call is short, so it runs on the event loop thread."""
import json
import sqlite3
import time

DEFAULTS = {
    "resolution": 0,          # 0: the highest there is
    "min_seeds": 1,
    "pack_wait_hours": 0,
    "interval_minutes": 30,
    "stall_hours": 24,
    "dub": 1,                 # 1: anime in English first, Japanese only when there is no dub
    "small": 1,               # 1: among equals, prefer releases that take less room
    "convert_quality": 2,     # 1 best looking, 2 balanced, 3 smallest
    "keep_days": 7,           # how long originals stay after converting
    "skip_words": "CAM, HDCAM, TS, HDTS, TELESYNC",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS indexers(id INTEGER PRIMARY KEY, name TEXT, url TEXT, apikey TEXT, caps TEXT, error TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS shows(id INTEGER PRIMARY KEY, name TEXT, data TEXT, seasons TEXT DEFAULT '[]',
  aliases TEXT DEFAULT '[]', first_search TEXT DEFAULT '{}', status TEXT DEFAULT '', refreshed REAL);
CREATE TABLE IF NOT EXISTS grabs(hash TEXT PRIMARY KEY, title TEXT, show_id INTEGER, kind TEXT, season INTEGER,
  coverage TEXT, wanted TEXT, state TEXT DEFAULT 'active', reconciled INTEGER DEFAULT 0, added REAL);
CREATE TABLE IF NOT EXISTS blocked(hash TEXT PRIMARY KEY, title TEXT);
CREATE TABLE IF NOT EXISTS media(id TEXT PRIMARY KEY, data TEXT, at REAL);
CREATE TABLE IF NOT EXISTS videos(path TEXT PRIMARY KEY, size INTEGER, mtime INTEGER, info TEXT);
CREATE TABLE IF NOT EXISTS jobs(path TEXT PRIMARY KEY, state TEXT, note TEXT, before INTEGER, after INTEGER,
  backup TEXT, out TEXT, at REAL);
"""


class DB:
    def __init__(self, path):
        self.c = sqlite3.connect(path, isolation_level=None)
        self.c.row_factory = sqlite3.Row
        self.c.execute("PRAGMA journal_mode=WAL")
        self.c.executescript(SCHEMA)
        if self.c.execute("PRAGMA user_version").fetchone()[0] < 1:
            self.c.execute("ALTER TABLE indexers ADD COLUMN ping INTEGER")
            self.c.execute("ALTER TABLE indexers ADD COLUMN checked REAL")
            # "Highest available" is new. Older installs switch to it once.
            self.c.execute("DELETE FROM settings WHERE k='resolution'")
            self.c.execute("PRAGMA user_version=1")
        if self.c.execute("PRAGMA user_version").fetchone()[0] < 2:
            self.c.execute("ALTER TABLE grabs ADD COLUMN dub INTEGER")   # 0: English was wanted but not found
            self.c.execute("PRAGMA user_version=2")
        nyaa = self.c.execute("PRAGMA user_version").fetchone()[0] < 3
        if not self.c.execute("SELECT 1 FROM settings WHERE k='seeded'").fetchone():
            # nekoBT answers without a key; one can be added in Settings.
            self.c.execute("INSERT INTO indexers(name,url,apikey,caps) VALUES(?,?,?,?)",
                           ("nekoBT", "https://nekobt.to/api/torznab/api", "",
                            json.dumps({"cats": [5070, 2000], "tvdb": True})))
            self.c.execute("INSERT INTO settings VALUES('seeded','1')")
        if nyaa:                       # once, so removing it in Settings sticks
            if not self.c.execute("SELECT 1 FROM indexers WHERE url LIKE '%//nyaa.si%'").fetchone():
                self.c.execute("INSERT INTO indexers(name,url,apikey,caps) VALUES(?,?,?,?)",
                               ("Nyaa", "https://nyaa.si/", "", json.dumps({"cats": [5070, 2000], "tvdb": False})))
            self.c.execute("PRAGMA user_version=3")

    def all(self, sql, *a):
        return [dict(r) for r in self.c.execute(sql, a)]

    def one(self, sql, *a):
        r = self.c.execute(sql, a).fetchone()
        return dict(r) if r else None

    def run(self, sql, *a):
        return self.c.execute(sql, a).lastrowid

    def settings(self):
        out = dict(DEFAULTS)
        for r in self.all("SELECT k,v FROM settings WHERE k!='seeded'"):
            if r["k"] in out:
                out[r["k"]] = json.loads(r["v"])
        return out

    def save_settings(self, d):
        for k, v in d.items():
            if k not in DEFAULTS:
                continue
            v = type(DEFAULTS[k])(v)
            if isinstance(v, int):
                v = max(v, 5 if k == "interval_minutes" else 0)
            self.run("INSERT OR REPLACE INTO settings VALUES(?,?)", k, json.dumps(v))

    def show(self, sid):
        r = self.one("SELECT * FROM shows WHERE id=?", sid)
        if r:
            for k in ("data", "seasons", "aliases", "first_search"):
                r[k] = json.loads(r[k])
        return r

    def shows(self):
        return [self.show(r["id"]) for r in self.all("SELECT id FROM shows ORDER BY name")]

    def grabs(self, show_id=None):
        rows = self.all("SELECT * FROM grabs WHERE show_id=?", show_id) if show_id else self.all("SELECT * FROM grabs")
        for g in rows:
            g["coverage"] = {tuple(x) for x in json.loads(g["coverage"])}
            g["wanted"] = {tuple(x) for x in json.loads(g["wanted"])}
        return rows

    def add_grab(self, h, title, show_id, kind, season, coverage, wanted, dub=None):
        self.run("INSERT OR REPLACE INTO grabs(hash,title,show_id,kind,season,coverage,wanted,state,reconciled,added,dub) "
                 "VALUES(?,?,?,?,?,?,?,'active',0,?,?)", h, title, show_id, kind, season,
                 json.dumps(sorted(coverage)), json.dumps(sorted(wanted)), time.time(), dub)
