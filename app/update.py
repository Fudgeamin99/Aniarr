"""Updates the app from its GitHub releases, without touching Docker.

Each release holds the app folder as aniarr-app-<base>.tar.gz. <base> stands for the container around
it (Dockerfile and start scripts). If that changed too, only a new image can bring the update.
launch.py starts whatever is installed here and goes back to the image's version if it does not run.
"""
import asyncio
import hashlib
import io
import json
import logging
import os
import re
import shutil
import signal
import tarfile
import time
from pathlib import Path

import httpx

from .sources import UA, SourceError

log = logging.getLogger("aniarr")
CHECK_EVERY = 6 * 3600


def build_info():
    try:
        return json.loads((Path(__file__).parent / "build.json").read_text())
    except (OSError, ValueError):
        return {"build": 0, "base": ""}


class Updater:
    REPO = os.environ.get("ANIARR_REPO", "Fudgeamin99/Aniarr")
    API = os.environ.get("GITHUB_API", "https://api.github.com")

    def __init__(self, config, transport=None, me=None):
        self.dir = Path(config) / "update"
        self.me = me or build_info()
        self.http = httpx.AsyncClient(timeout=60, headers=UA, transport=transport, follow_redirects=True)
        self.latest, self.error, self.checked = None, "", 0
        self.lock = asyncio.Lock()

    def bad(self):
        try:
            return set((self.dir / "bad").read_text().split())
        except OSError:
            return set()

    async def check(self, force=False):
        async with self.lock:
            if self.me["build"] and time.time() - self.checked > (30 if force else CHECK_EVERY):
                self.checked = time.time()
                try:
                    self.latest, self.error = await self._latest(), ""
                except SourceError as e:
                    self.error = str(e)
        return self.status()

    async def _latest(self):
        try:
            r = await self.http.get(f"{self.API}/repos/{self.REPO}/releases/latest")
        except httpx.HTTPError as e:
            raise SourceError(f"Could not reach GitHub ({type(e).__name__}).")
        if r.status_code == 404:
            return None                # nothing released yet
        if r.status_code != 200:
            raise SourceError(f"GitHub answered with error {r.status_code}. Try again later.")
        d = r.json()
        m = re.fullmatch(r"build-(\d+)", d.get("tag_name") or "")
        for a in d.get("assets") or []:
            f = re.fullmatch(r"aniarr-app-([0-9a-f]+)\.tar\.gz", a["name"])
            if m and f:
                return {"build": int(m.group(1)), "base": f.group(1), "notes": (d.get("name") or "")[:300],
                        "url": a["browser_download_url"], "digest": a.get("digest") or ""}
        raise SourceError("The newest release on GitHub is not complete yet. Try again in a few minutes.")

    def status(self):
        new = self.latest and self.latest["build"] > self.me["build"]
        failed = bool(new) and str(self.latest["build"]) in self.bad()
        return {"build": self.me["build"], "source": not self.me["build"], "latest": self.latest["build"] if new else None,
                "notes": self.latest["notes"] if new else "", "image": bool(new) and self.latest["base"] != self.me["base"],
                "failed": failed, "error": self.error, "checked": self.checked}

    async def install(self):
        st = self.status()
        if not st["latest"] or st["image"] or st["failed"]:
            raise SourceError("There is no update to install.")
        async with self.lock:
            new = self.latest
            try:
                r = await self.http.get(new["url"])
            except httpx.HTTPError as e:
                raise SourceError(f"Could not download the update ({type(e).__name__}).")
            if r.status_code != 200:
                raise SourceError(f"Could not download the update (error {r.status_code}).")
            if new["digest"] != "sha256:" + hashlib.sha256(r.content).hexdigest():
                raise SourceError("The downloaded update did not match its checksum, so it was not installed.")
            await asyncio.to_thread(self._unpack, r.content, new)
        return new["build"]

    def _unpack(self, data, new):
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp, dest = self.dir / "tmp", self.dir / str(new["build"])
        for d in (tmp, dest):
            if d.is_dir():
                shutil.rmtree(d)
        try:
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as t:
                if any(m.name != "app" and not m.name.startswith("app/") for m in t.getmembers()):
                    raise ValueError("unexpected file")
                t.extractall(tmp, filter="data")
            if json.loads((tmp / "app" / "build.json").read_text()) != {"build": new["build"], "base": new["base"]}:
                raise ValueError("wrong build")
        except (tarfile.TarError, OSError, ValueError) as e:
            log.error("update not usable: %s", e)
            raise SourceError("The downloaded update is damaged, so it was not installed.")
        tmp.rename(dest)
        for d in self.dir.iterdir():   # keep this one and the one before
            if d.is_dir() and d.name.isdigit() and int(d.name) not in (new["build"], self.me["build"]):
                shutil.rmtree(d, ignore_errors=True)

    @staticmethod
    async def restart():
        await asyncio.sleep(1)         # lets the answer reach the browser first
        os.kill(os.getpid(), signal.SIGTERM)
