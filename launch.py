"""Starts Aniarr: the newest installed update, or the version in the image. Goes back if an update fails."""
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

IMAGE = Path("/opt/aniarr")
UPDATES = Path(os.environ.get("CONFIG_DIR", "/config")) / "update"
START_LIMIT = 60
stopping = False
child = None


def info(folder):
    try:
        d = json.loads((folder / "app" / "build.json").read_text())
        return int(d["build"]), str(d["base"])
    except (OSError, ValueError, KeyError, TypeError):
        return 0, ""


def read(name):
    try:
        return (UPDATES / name).read_text().split()
    except OSError:
        return []


def choose():
    """The highest build that is not known to fail. A newer image wins over an older update."""
    build, base = info(IMAGE)
    bad = read("bad")
    best = IMAGE
    for folder in UPDATES.iterdir() if UPDATES.is_dir() else []:
        n, b = info(folder)
        if folder.name == str(n) and folder.name not in bad and n > build and b == base:
            build, best = n, folder
    return best


def answers():
    try:
        urllib.request.urlopen("http://127.0.0.1:8080/health", timeout=3)
    except urllib.error.HTTPError:
        pass                           # it runs; qBittorrent may still be starting
    except OSError:
        return False
    return True


def stop(*_):
    global stopping
    stopping = True
    if child and child.poll() is None:
        child.terminate()


signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)
while not stopping:
    folder = choose()
    print(f"Starting Aniarr build {info(folder)[0] or 'from source'}", flush=True)
    began = time.monotonic()
    child = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080",
                              "--no-access-log"], cwd=folder)
    ok = folder == IMAGE
    while child.poll() is None:
        if not ok and answers():
            ok = True
        if not ok and time.monotonic() - began > START_LIMIT:
            child.kill()
        try:
            child.wait(1)
        except subprocess.TimeoutExpired:
            pass
    if stopping:
        break
    if not ok:
        print(f"Build {folder.name} did not start. Going back to the previous version.", flush=True)
        with open(UPDATES / "bad", "a") as f:
            f.write(folder.name + "\n")
    elif time.monotonic() - began < 10:
        if folder == IMAGE:
            sys.exit(child.returncode or 1)   # nothing to go back to: let Docker show and retry it
        time.sleep(3)
