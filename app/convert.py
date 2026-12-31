"""Makes videos smaller by converting them to H.265, one at a time, in the background.

The original is replaced only after the new file passes its checks, and is kept for a while in a hidden folder.
"""
import asyncio
import hashlib
import json
import logging
import os
import shutil
import time
from pathlib import Path

from .parser import VIDEO_EXT
from .sources import SourceError

log = logging.getLogger("aniarr")
TMP, KEPT = ".aniarr-tmp", ".aniarr-originals"
MIN_SIZE = 50_000_000
MIN_SAVING = 0.10
QUALITY = {1: 18, 2: 20, 3: 23}          # lower is better looking and bigger
LOSSLESS = ("flac", "truehd", "mlp", "alac")
ENCODERS = {
    "qsv": (["-hwaccel", "none"], "format=p010le",
            lambda q: ["hevc_qsv", "-profile:v", "main10", "-preset", "slow", "-global_quality", str(q)]),
    "vaapi": (["-vaapi_device", "/dev/dri/renderD128"], "format=p010le,hwupload",
              lambda q: ["hevc_vaapi", "-profile:v", "main10", "-qp", str(q)]),
    "cpu": ([], "format=yuv420p10le",
            lambda q: ["libx265", "-preset", "medium", "-crf", str(q), "-x265-params", "log-level=error"]),
}


async def run(*cmd, limit=60):
    """(exit code, stdout, stderr)"""
    p = await asyncio.create_subprocess_exec(*cmd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                             stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(p.communicate(), limit)
    except BaseException as e:
        if p.returncode is None:
            p.kill()
        await p.wait()
        if isinstance(e, asyncio.TimeoutError):
            return 1, b"", b"took too long"
        raise
    return p.returncode, out, err


async def probe(path):
    """What is inside a video, or None if it cannot be read."""
    code, out, _ = await run("ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", "file:" + str(path))
    try:
        d = json.loads(out)
        length = float(d["format"]["duration"])
    except (ValueError, KeyError, TypeError):
        return None
    vids = [s for s in d["streams"] if s["codec_type"] == "video"]
    n = next((i for i, s in enumerate(vids) if not s.get("disposition", {}).get("attached_pic")), None)
    if code or n is None or length <= 0:
        return None
    v = vids[n]
    return {
        "length": length, "video": n, "codec": v.get("codec_name", ""), "height": v.get("height") or 0, "width": v.get("width") or 0,
        "hdr": v.get("color_transfer") in ("smpte2084", "arib-std-b67"), "transfer": v.get("color_transfer") or "",
        "dolby": any("DOVI" in x.get("side_data_type", "") for x in v.get("side_data_list", [])),
        "interlaced": v.get("field_order", "progressive") not in ("progressive", "unknown"),
        "audio": [{"codec": s.get("codec_name", ""), "ch": s.get("channels") or 0, "ma": "MA" in str(s.get("profile", ""))}
                  for s in d["streams"] if s["codec_type"] == "audio"],
        "subs": [s.get("codec_name", "") for s in d["streams"] if s["codec_type"] == "subtitle"],
    }


def worth(info, size):
    """'' if converting should make it clearly smaller, else the reason to leave it."""
    if info is None:
        return "cannot be read"
    if info["dolby"]:
        return "Dolby Vision would be lost"
    if info["interlaced"]:
        return "interlaced"
    rate = size * 8 / info["length"] / 1e6                     # Mbit/s
    big = info["width"] > 2000 or info["height"] > 1200
    if info["codec"] in ("hevc", "av1", "vp9"):
        limit = 25 if big else 9
    else:
        limit = 9 if big else 2.5 if info["height"] > 600 else 1.5
    return "" if rate > limit else "already small"


def command(src, out, info, encoder, quality):
    before, filt, enc = ENCODERS[encoder]
    n = info["video"]
    codec, *opts = enc(QUALITY[quality])
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y", *before, "-i", "file:" + str(src),
           "-map", "0", "-map", "-0:d?", "-map_metadata", "0", "-map_chapters", "0", "-c", "copy",
           f"-c:v:{n}", codec, f"-filter:v:{n}", filt]
    cmd += opts
    for i, a in enumerate(info["audio"]):
        # Lossless sound takes a lot of room. Up to 5.1 keeps every channel in E-AC-3; 7.1 and Atmos stay untouched.
        if (a["codec"] in LOSSLESS or a["codec"].startswith("pcm_") or a["ma"]) and 0 < a["ch"] <= 6:
            cmd += [f"-c:a:{i}", "eac3", f"-b:a:{i}", "640k" if a["ch"] > 2 else "256k"]
    for i, s in enumerate(info["subs"]):
        if s == "mov_text":
            cmd += [f"-c:s:{i}", "srt"]
    return cmd + ["-fps_mode:v", "passthrough", "-max_muxing_queue_size", "9999", "-progress", "pipe:1", "-nostats",
                  "-f", "matroska", "file:" + str(out)]


def problem(old, new):
    """Compares a finished file with its original. '' if nothing is missing."""
    if new is None:
        return "The new file could not be read."
    if new["codec"] != "hevc" or (new["width"], new["height"]) != (old["width"], old["height"]):
        return "The picture did not convert properly."
    if abs(new["length"] - old["length"]) > max(2, old["length"] * 0.005):
        return "The new file has a different length."
    if [a["ch"] for a in new["audio"]] != [a["ch"] for a in old["audio"]]:
        return "Some sound channels went missing."
    if len(new["subs"]) != len(old["subs"]):
        return "Some subtitles went missing."
    if old["hdr"] and new["transfer"] != old["transfer"]:
        return "The HDR colors went missing."
    return ""


class Converter:
    def __init__(self, db, qbit, root):
        self.db, self.qb, self.root = db, qbit, Path(root)
        self.files, self.scanned, self.scanning = {}, 0, None
        self.busy = set()                 # files of torrents that are still downloading
        self.current, self.proc, self.stopped = None, None, False
        self.encoder = None
        self.wake = asyncio.Event()

    # ----- finding files -----

    def walk(self):
        out = {}
        for d, dirs, names in os.walk(self.root):
            dirs[:] = [x for x in dirs if not x.startswith((".", "@", "#"))]
            for n in names:
                if not n.lower().endswith(VIDEO_EXT) or n.startswith("."):
                    continue
                p = Path(d, n)
                try:
                    s = p.stat()
                except OSError:
                    continue
                if s.st_size >= MIN_SIZE and not p.is_symlink():
                    out[str(p.relative_to(self.root))] = (s.st_size, int(s.st_mtime))
        return out

    async def scan(self):
        found = await asyncio.to_thread(self.walk)
        await self.see_downloads()
        old = {r["path"]: r for r in self.db.all("SELECT * FROM videos")}
        for p in old.keys() - found.keys():
            self.db.run("DELETE FROM videos WHERE path=?", p)
        files = {}
        self.files = {p: f for p, f in self.files.items() if p in found}
        for p, (size, mtime) in sorted(found.items()):
            r = old.get(p)
            if r and (r["size"], r["mtime"]) == (size, mtime):
                info = json.loads(r["info"])
            else:
                info = await probe(self.root / p)
                if p not in self.busy:
                    self.db.run("INSERT OR REPLACE INTO videos VALUES(?,?,?,?)", p, size, mtime, json.dumps(info))
            files[p] = self.files[p] = {"size": size, "info": info}
        self.files, self.scanned = files, time.time()

    async def see_downloads(self):
        busy = set()
        try:
            for h, t in (await self.qb.list()).items():
                if t["progress"] < 1:
                    busy |= {self.rel(t, f) for f in await self.qb.files(h)}
        except SourceError:
            return
        self.busy = busy

    def rel(self, t, f):
        return os.path.relpath(os.path.join(t["save_path"], f["name"]), self.root)

    def refresh(self, force=False):
        if (self.scanning is None or self.scanning.done()) and (force or time.time() - self.scanned > 600):
            self.scanning = asyncio.create_task(self._scan())

    async def _scan(self):
        try:
            await self.scan()
        except Exception:
            log.exception("scan")
            self.scanned = time.time()

    # ----- what the page shows -----

    def jobs(self):
        return {r["path"]: r for r in self.db.all("SELECT * FROM jobs")}

    def state(self, p, f, jobs, made):
        """(state, note) of one file: can, wait, failed or leave."""
        j = jobs.get(p)
        why = worth(f["info"], f["size"])
        if j and j["state"] in ("queued", "running"):
            return "wait", "converting" if j["state"] == "running" else "waiting"
        if p in self.busy:
            return "leave", "still downloading"
        if p in made:
            return "leave", "converted"
        if why:
            return "leave", why
        if j and j["state"] == "skipped":
            return "leave", "would not get smaller"
        if j and j["state"] == "failed":
            return "failed", j["note"]
        return "can", ""

    @staticmethod
    def made(jobs):
        """Files this converter wrote. Converting them again would only cost quality."""
        return {j["out"] for j in jobs.values() if j["state"] == "done"}

    def view(self, opened=()):
        self.refresh()
        jobs, folders = self.jobs(), {}
        made = self.made(jobs)
        for p, f in self.files.items():
            path = os.path.dirname(p)
            d = folders.setdefault(path, {"path": path, "name": path or "Top folder", "size": 0, "count": 0, "can": 0, "wait": 0, "files": []})
            state, note = self.state(p, f, jobs, made)
            d["size"] += f["size"]
            d["count"] += 1
            d["can"] += state in ("can", "failed")
            d["wait"] += state == "wait"
            if path in opened:
                i = f["info"] or {}
                d["files"].append({"path": p, "name": os.path.basename(p), "size": f["size"], "state": state, "note": note,
                                   "codec": i.get("codec", ""), "height": i.get("height", 0),
                                   "sound": sorted({{8: "7.1", 6: "5.1", 2: "stereo"}.get(a["ch"], f"{a['ch']} channels")
                                                    for a in i.get("audio", [])}, reverse=True)})
        for d in folders.values():
            d["files"].sort(key=lambda f: f["name"])
        done = [j for j in jobs.values() if j["state"] == "done"]
        kept = [j for j in done if j["backup"]]
        return {"folders": sorted(folders.values(), key=lambda d: -d["size"]),
                "scanning": bool(self.scanning and not self.scanning.done()),
                "current": self.current, "queued": sum(j["state"] == "queued" for j in jobs.values()),
                "saved": sum(j["before"] - j["after"] for j in done), "converted": len(done),
                "kept": {"files": len(kept), "size": sum(j["before"] for j in kept)},
                "recent": [{"path": j["path"], "name": os.path.basename(j["out"]), "before": j["before"], "after": j["after"],
                            "kept": bool(j["backup"])} for j in sorted(done, key=lambda j: -j["at"])[:12]],
                "encoder": self.encoder, "free": shutil.disk_usage(self.root).free}

    def add(self, paths):
        """Queues exactly the files that were picked."""
        jobs = self.jobs()
        made = self.made(jobs)
        todo = [p for p in dict.fromkeys(paths) if p in self.files and self.state(p, self.files[p], jobs, made)[0] in ("can", "failed")
                and not (p in jobs and jobs[p]["backup"])]      # never lose track of an original that is still kept
        if not todo:
            raise SourceError("None of these files can be made smaller.")
        for p in todo:
            self.db.run("INSERT OR REPLACE INTO jobs(path,state,note,before,after,backup,out,at) VALUES(?,'queued','',?,0,'','',?)",
                        p, self.files[p]["size"], time.time())
        self.wake.set()

    def cancel(self):
        self.db.run("DELETE FROM jobs WHERE state='queued'")
        self.stopped = True
        if self.proc and self.proc.returncode is None:
            self.proc.kill()

    # ----- originals -----

    def restore(self, path):
        j = self.jobs().get(path)
        if not j or j["state"] != "done" or not j["backup"]:
            raise SourceError("That original is no longer there.")
        src, dest, out = self.root / j["backup"], self.root / j["path"], self.root / j["out"]
        if not src.exists():
            raise SourceError("That original is no longer there.")
        try:
            if dest != out and dest.exists():
                raise SourceError("Another file has taken its place.")
            os.replace(src, dest)
            if dest != out:
                out.unlink(missing_ok=True)
        except OSError as e:
            raise SourceError(f"Could not put it back: {e.strerror}.")
        self.db.run("DELETE FROM jobs WHERE path=?", path)
        self.refresh(True)

    def drop_originals(self, older_than=0):
        for j in self.jobs().values():
            if j["state"] == "done" and j["backup"] and time.time() - j["at"] >= older_than and (self.root / j["out"]).exists():
                try:
                    (self.root / j["backup"]).unlink(missing_ok=True)
                except OSError as e:
                    log.warning("could not delete an original: %s", e)
                    continue
                self.db.run("UPDATE jobs SET backup='' WHERE path=?", j["path"])

    # ----- converting -----

    async def pick_encoder(self):
        """The graphics chip if it really works, else the processor."""
        for name in ("qsv", "vaapi"):
            if not os.path.exists("/dev/dri/renderD128"):
                break
            before, filt, enc = ENCODERS[name]
            code, _, err = await run("ffmpeg", "-hide_banner", "-v", "error", *before, "-f", "lavfi", "-i", "testsrc2=s=1280x720:d=1",
                                     "-vf", filt, "-c:v", *enc(20), "-f", "null", "-")
            if code == 0:
                return name
            log.info("graphics chip not usable through %s: %s", name, err.decode(errors="replace").strip()[-300:])
        return "cpu"

    async def loop(self):
        self.db.run("UPDATE jobs SET state='queued' WHERE state='running'")     # cut off by a restart
        shutil.rmtree(self.root / TMP, ignore_errors=True)
        try:
            while True:
                keep = self.db.settings()["keep_days"]
                self.drop_originals(keep * 86400)
                j = self.db.one("SELECT * FROM jobs WHERE state='queued' ORDER BY at, path LIMIT 1")
                if not j:
                    self.wake.clear()
                    try:
                        await asyncio.wait_for(self.wake.wait(), 600)
                    except asyncio.TimeoutError:
                        pass
                    continue
                self.stopped = False
                self.db.run("UPDATE jobs SET state='running' WHERE path=?", j["path"])
                try:
                    state, note = await self.convert(j)
                except SourceError as e:
                    state, note = "failed", str(e)
                except OSError as e:
                    state, note = "failed", f"{e.strerror or e}. Check that PUID and PGID may write to this folder."
                except Exception:
                    log.exception("convert")
                    state, note = "failed", "Something went wrong. The original was left alone."
                finally:
                    self.current = None
                if self.stopped and state != "done":
                    self.db.run("DELETE FROM jobs WHERE path=?", j["path"])
                    continue
                log.info("convert %s: %s %s", j["path"], state, note)
                self.db.run("UPDATE jobs SET state=?, note=?, at=? WHERE path=?", state, note, time.time(), j["path"])
                self.refresh(True)
        finally:
            if self.proc and self.proc.returncode is None:
                self.proc.kill()

    async def convert(self, j):
        src = self.root / j["path"]
        if not src.is_file():
            return "failed", "The file is gone."
        info, size = await probe(src), src.stat().st_size
        why = worth(info, size)
        if why:
            return "skipped", why
        await self.see_downloads()
        if j["path"] in self.busy:
            return "failed", "It is still downloading."
        if shutil.disk_usage(self.root).free < size + 2e9:
            return "failed", "There is not enough free space to convert it."
        if self.encoder is None:
            self.encoder = await self.pick_encoder()
        tmp = self.root / TMP
        tmp.mkdir(exist_ok=True)
        out = tmp / (hashlib.sha1(j["path"].encode()).hexdigest() + ".mkv")
        quality = self.db.settings()["convert_quality"]
        quality = quality if quality in QUALITY else 2
        try:
            # HDR goes through the processor, which carries its brightness data over.
            ways = ["cpu"] if info["hdr"] or self.encoder == "cpu" else [self.encoder, "cpu"]
            for way in ways:
                if info["length"] > 300 and await self.sample(src, info, way, quality, out) > size * (1 - MIN_SAVING):
                    return "skipped", "would not get smaller"
                if self.stopped:
                    return "failed", "Stopped."
                err = await self.encode(command(src, out, info, way, quality), j, info, way)
                if self.stopped:
                    return "failed", "Stopped."
                if not err:
                    err = problem(info, await probe(out))
                if not err:
                    break
                log.warning("%s with %s: %s", j["path"], way, err)
            if err:
                return "failed", err + " The original was left alone."
            after = out.stat().st_size
            if after > size * (1 - MIN_SAVING):
                return "skipped", "would not get smaller"
            if src.stat().st_size != size:
                return "failed", "The file changed while it was being converted."
            await self.stop_sharing(j["path"])
            self.swap(j, src, out, after)
            return "done", ""
        finally:
            out.unlink(missing_ok=True)

    async def sample(self, src, info, way, quality, out):
        """Rough size of the finished picture, from three short pieces. 0 if that did not work."""
        self.current = {"name": src.name, "part": 0, "left": None, "with": way}
        before, filt, enc = ENCODERS[way]
        total = 0
        for at in (0.2, 0.5, 0.8):
            self.proc = await asyncio.create_subprocess_exec(
                "nice", "-n", "19", "ionice", "-c", "3", "ffmpeg", "-nostdin", "-v", "error", "-y", *before, "-ss", str(info["length"] * at), "-t", "10",
                "-i", "file:" + str(src), "-map", f"0:v:{info['video']}", "-vf", filt, "-c:v", *enc(QUALITY[quality]), "-f", "matroska", "file:" + str(out),
                stdin=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            if await self.proc.wait() or self.stopped:
                return 0
            total += out.stat().st_size
        return total / 30 * info["length"]

    async def encode(self, cmd, j, info, way):
        """'' when it worked, else the last thing ffmpeg said."""
        self.current = {"name": os.path.basename(j["path"]), "part": 0, "left": None, "with": way}
        self.proc = await asyncio.create_subprocess_exec("nice", "-n", "19", "ionice", "-c", "3", *cmd, stdin=asyncio.subprocess.DEVNULL,
                                                         stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        tail, began = [], time.monotonic()

        async def errors():
            async for line in self.proc.stderr:
                tail.append(line.decode(errors="replace").strip())
                del tail[:-5]

        async def progress():
            async for line in self.proc.stdout:
                k, _, v = line.decode().strip().partition("=")
                if k == "out_time_us" and v.isdigit():
                    part = min(int(v) / 1e6 / info["length"], 1)
                    spent = time.monotonic() - began
                    self.current.update(part=part, left=round(spent / part - spent) if part > 0.005 else None)
        try:
            await asyncio.gather(errors(), progress())
            code = await self.proc.wait()
        finally:
            if self.proc.returncode is None:
                self.proc.kill()
        return "" if code == 0 else "The converter stopped: " + (tail[-1] if tail else f"code {code}")[:200] + "."

    async def stop_sharing(self, path):
        """A changed file can no longer be shared, so its torrent leaves the list. Its files stay."""
        for h, t in (await self.qb.list()).items():
            if (self.root / path).is_relative_to(t["save_path"]) and any(self.rel(t, f) == path for f in await self.qb.files(h)):
                await self.qb.delete(h, False)

    def swap(self, j, src, out, after):
        dest = src.with_suffix(".mkv")
        if dest != src and dest.exists():
            raise SourceError("A file with the new name is already there.")
        backup = self.root / KEPT / j["path"]
        backup.parent.mkdir(parents=True, exist_ok=True)
        rel = str(backup.relative_to(self.root))
        self.db.run("UPDATE jobs SET before=?, after=?, backup=?, out=? WHERE path=?", src.stat().st_size, after, rel,
                    str(dest.relative_to(self.root)), j["path"])
        os.replace(src, backup)
        try:
            os.replace(out, dest)
        except OSError:
            os.replace(backup, src)
            self.db.run("UPDATE jobs SET backup='', out='' WHERE path=?", j["path"])
            raise
