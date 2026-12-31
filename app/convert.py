"""Makes videos smaller by converting them to H.265, one at a time, in the background.

The original is replaced only after the new file passes its checks, and is kept for a while in a hidden folder.
"""
import asyncio
import hashlib
import json
import logging
import math
import os
import re
import shutil
import time
from pathlib import Path

from .parser import VIDEO_EXT
from .sources import SourceError

log = logging.getLogger("aniarr")
TMP, KEPT = ".aniarr-tmp", ".aniarr-originals"
MIN_SIZE = 50_000_000
MIN_SAVING = 0.20
# Where each encoder starts and how far it may go, by the "Picture" setting. Lower looks better and is bigger.
QUALITY = {"qsv": {1: (20, 20), 2: (23, 28), 3: (26, 31)}, "vaapi": {1: (20, 20), 2: (24, 29), 3: (27, 32)},
           "cpu": {1: (18, 18), 2: (20, 25), 3: (22, 27)}}
GOAL = {2: 5, 3: 2.5}                     # Mbit/s to aim for at 1080p; "Best looking" has no goal
LOSSLESS = ("flac", "truehd", "mlp", "alac")
CHIP = "/dev/dri/renderD128"
CHIP_READS = ["-hwaccel", "vaapi", "-hwaccel_device", CHIP]     # falls back by itself for formats the chip cannot read
ENCODERS = {
    "qsv": ([], "format=p010le",
            lambda q: ["hevc_qsv", "-profile:v", "main10", "-preset", "medium", "-global_quality", str(q)]),
    "vaapi": (["-vaapi_device", CHIP], "format=p010le,hwupload",
              lambda q: ["hevc_vaapi", "-profile:v", "main10", "-qp", str(q)]),
    "cpu": ([], "format=yuv420p10le",
            lambda q: ["libx265", "-preset", "medium", "-crf", str(q), "-x265-params", "log-level=error"]),
}


def start(way, chip_reads):
    """Options in front of the input: the devices to use."""
    if not chip_reads:
        return ENCODERS[way][0]
    return CHIP_READS


def text(path):
    try:
        return Path(path).read_text(errors="replace").strip()
    except OSError:
        return ""


def cpu_name(info):
    m = re.search(r"^model name\s*:\s*(.+)$", info, re.M)
    name = re.sub(r"\((?:R|TM)\)|\bCPU\b|\bProcessor\b|@.*|\b\d+th Gen\b|\b(?:with|w/) .*", " ", m.group(1)) if m else ""
    return " ".join(name.split())


def chip_name(vendor, address, cpu):
    """What to call the graphics chip. Built-in ones have no name of their own, so the processor's is given."""
    maker = {"0x8086": "Intel", "0x1002": "AMD", "0x10de": "NVIDIA"}.get(vendor, "")
    name = (maker + " graphics").strip()
    name = name[0].upper() + name[1:]
    if maker == "Intel":
        return f"{name} built into the {cpu}" if address.endswith("00:02.0") and cpu else name + " card"
    return f"{name} (processor: {cpu})" if cpu else name


def engine_time(pid):
    """Nanoseconds the graphics chip's video engine has spent on a process, or None if the system does not tell."""
    seen = {}
    try:
        for f in Path(f"/proc/{pid}/fdinfo").iterdir():
            t = text(f)
            if "drm-engine-" not in t:
                continue
            who = re.search(r"drm-client-id:\s*(\d+)", t)
            seen[who.group(1) if who else f.name] = {k: int(v) for k, v in re.findall(r"drm-engine-([\w-]+):\s*(\d+) ns", t)}
    except OSError:
        return None
    if not seen:
        return None
    totals = {}
    for engines in seen.values():
        for k, v in engines.items():
            totals[k] = totals.get(k, 0) + v
    return max(totals.values(), default=0)      # the busiest part of the chip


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
        "length": length, "fps": frames(v), "video": n, "codec": v.get("codec_name", ""), "height": v.get("height") or 0, "width": v.get("width") or 0,
        "hdr": v.get("color_transfer") in ("smpte2084", "arib-std-b67"), "transfer": v.get("color_transfer") or "",
        "dolby": any("DOVI" in x.get("side_data_type", "") for x in v.get("side_data_list", [])),
        "interlaced": v.get("field_order", "progressive") not in ("progressive", "unknown"),
        "audio": [{"codec": s.get("codec_name", ""), "ch": s.get("channels") or 0, "ma": "MA" in str(s.get("profile", ""))}
                  for s in d["streams"] if s["codec_type"] == "audio"],
        "subs": [s.get("codec_name", "") for s in d["streams"] if s["codec_type"] == "subtitle"],
    }


def frames(v):
    """Frames a second, or 0 if the file does not say."""
    a, _, b = (v.get("avg_frame_rate") or "").partition("/")
    return int(a) / int(b) if a.isdigit() and b.isdigit() and int(b) else 0


def goal(info, picture):
    """The picture size to aim for in bytes, or None."""
    if picture not in GOAL:
        return None
    scale = 2.5 if info["width"] > 2000 or info["height"] > 1200 else 1 if info["height"] > 800 else 0.5
    return GOAL[picture] * scale * 1e6 / 8 * info["length"]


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
        limit = 18 if big else 7 if info["height"] > 800 else 4
    else:
        limit = 9 if big else 2.5 if info["height"] > 600 else 1.5
    return "" if rate > limit else "already small"


def command(src, out, info, encoder, quality, chip_reads=False):
    _, filt, enc = ENCODERS[encoder]
    before = start(encoder, chip_reads)
    n = info["video"]
    codec, *opts = enc(quality)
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
        self.encoder, self.chip, self.cpu = None, "", cpu_name(text("/proc/cpuinfo"))
        self.load = None                  # (time, engine time) of the last look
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

    def state(self, p, f, jobs, made, picture):
        """(state, note) of one file: can, wait, failed or leave."""
        j = jobs.get(p)
        why = worth(f["info"], f["size"])
        if j and j["state"] in ("queued", "running"):
            return "wait", "converting" if j["state"] == "running" else "waiting"
        if p in self.busy:
            return "leave", "still downloading"
        if p in made and (why or next(x for x in jobs.values() if x["out"] == p and x["state"] == "done")["backup"]):
            return "leave", "converted"       # with the original still kept, put that back first
        if why:
            return "leave", why
        if j and j["state"] == "skipped" and j["after"] == picture:      # another setting may still help
            return "leave", "would not get much smaller"
        if j and j["state"] == "failed":
            return "failed", j["note"]
        return "can", "converted before, and doing it again costs a little quality" if p in made else ""

    def picture(self):
        n = self.db.settings()["convert_quality"]
        return n if n in (1, 2, 3) else 2

    @staticmethod
    def made(jobs):
        """Files this converter wrote."""
        return {j["out"] for j in jobs.values() if j["state"] == "done"}

    def view(self, opened=()):
        self.refresh()
        jobs, folders = self.jobs(), {}
        made, picture = self.made(jobs), self.picture()
        for p, f in self.files.items():
            path = os.path.dirname(p)
            d = folders.setdefault(path, {"path": path, "name": path or "Top folder", "size": 0, "count": 0, "can": 0, "wait": 0, "files": []})
            state, note = self.state(p, f, jobs, made, picture)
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
                "encoder": self.encoder, "chip": self.chip, "cpu": self.cpu, "busy": self.chip_busy(), "free": shutil.disk_usage(self.root).free}

    def add(self, paths):
        """Queues exactly the files that were picked."""
        jobs = self.jobs()
        made, picture = self.made(jobs), self.picture()
        todo = [p for p in dict.fromkeys(paths) if p in self.files and self.state(p, self.files[p], jobs, made, picture)[0] in ("can", "failed")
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

    def chip_busy(self):
        """How busy the running conversion keeps the chip, in percent since the last look. None if unknown."""
        if not self.proc or self.proc.returncode is not None or not self.current or self.current["with"] == "cpu":
            self.load = None
            return None
        now, spent = time.monotonic(), engine_time(self.proc.pid)
        if spent is None:
            return None
        pid, at, before, last = self.load or (0, 0, 0, None)
        if pid != self.proc.pid:
            self.load = (self.proc.pid, now, spent, None)
            return None
        if now - at < 1:
            return last                   # another open page just asked
        last = max(0, min(100, round((spent - before) / (now - at) / 1e7)))
        self.load = (pid, now, spent, last)
        return last

    async def pick_encoder(self):
        """The graphics chip if it really works, else the processor."""
        for name in ("qsv", "vaapi"):
            if not os.path.exists(CHIP):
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
            self.encoder = await self.pick_encoder()
            if self.encoder != "cpu":
                dev = "/sys/class/drm/renderD128/device"
                self.chip = chip_name(text(dev + "/vendor"), os.path.basename(os.path.realpath(dev)), self.cpu)
            log.info("converting uses %s", f"{self.chip} through {self.encoder}" if self.chip else "the processor")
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
                if state == "skipped":
                    self.db.run("UPDATE jobs SET after=? WHERE path=?", self.picture(), j["path"])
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
        tmp = self.root / TMP
        tmp.mkdir(exist_ok=True)
        out = tmp / (hashlib.sha1(j["path"].encode()).hexdigest() + ".mkv")
        picture = self.picture()
        try:
            # HDR goes through the processor, which carries its brightness data over.
            ways = [("cpu", False)]
            if not info["hdr"] and self.encoder != "cpu":
                ways = [(self.encoder, True), (self.encoder, False), *ways]
            for way, chip_reads in ways:
                q, expect = QUALITY[way][picture][0], 0
                if info["length"] > 300:
                    q, expect = await self.tune(src, info, way, picture, out, chip_reads)
                    if self.stopped:
                        return "failed", "Stopped."
                    if expect > size * (1 - MIN_SAVING):
                        return "skipped", "would not get much smaller"
                log.info("converting %s with %s at %s, about %d MB", j["path"], way, q, expect / 1e6)
                err = await self.encode(command(src, out, info, way, q, chip_reads), j, info, way)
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
                return "skipped", "would not get much smaller"
            if src.stat().st_size != size:
                return "failed", "The file changed while it was being converted."
            await self.stop_sharing(j["path"])
            self.swap(j, src, out, after)
            return "done", ""
        finally:
            out.unlink(missing_ok=True)

    async def tune(self, src, info, way, picture, out, chip_reads=False):
        """(quality number, expected size). Gives up quality in small steps, within limits, to reach the goal."""
        q, worst = QUALITY[way][picture]
        aim, expect = goal(info, picture), 0
        for _ in range(3):
            expect = await self.sample(src, info, way, q, out, chip_reads)
            if self.stopped or not expect or not aim or expect <= aim * 1.1 or q >= worst:
                break
            q = min(worst, q + max(1, math.ceil(6 * math.log2(expect / aim))))    # 6 steps halve the size, roughly
        return q, expect

    async def sample(self, src, info, way, quality, out, chip_reads=False):
        """Rough size of the finished picture, from three short pieces. 0 if that did not work."""
        self.current = {"name": src.name, "part": 0, "left": None, "with": way, "testing": True}
        _, filt, enc = ENCODERS[way]
        before = start(way, chip_reads)
        total = 0
        for at in (0.2, 0.5, 0.8):
            self.proc = await asyncio.create_subprocess_exec(
                "nice", "-n", "19", "ionice", "-c", "3", "ffmpeg", "-nostdin", "-v", "error", "-y", *before, "-ss", str(info["length"] * at), "-t", "10",
                "-i", "file:" + str(src), "-map", f"0:v:{info['video']}", "-vf", filt, "-c:v", *enc(quality), "-f", "matroska", "file:" + str(out),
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
        tail, began, written = [], time.monotonic(), 0
        total = info["length"] * info["fps"]

        async def errors():
            async for line in self.proc.stderr:
                tail.append(line.decode(errors="replace").strip())
                del tail[:-5]

        async def progress():
            nonlocal written
            async for line in self.proc.stdout:
                k, _, v = line.decode().strip().partition("=")
                if k == "total_size" and v.isdigit():
                    written = int(v)
                # Counted in frames: with subtitles in the file, ffmpeg does not say which minute it is at.
                if k == "frame" and v.strip().isdigit() and total:
                    part = min(int(v) / total, 1)
                    spent = time.monotonic() - began
                    self.current.update(part=part, left=round(spent / part - spent) if part > 0.005 else None,
                                        size=round(written / part) if part > 0.05 else None)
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
