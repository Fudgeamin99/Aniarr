#!/bin/sh
set -e
mkdir -p /config /downloads
chown -R "$PUID:$PGID" /config
# Only the top folder: a big library would take minutes to walk on every start.
chown "$PUID:$PGID" /downloads 2>/dev/null || true
export HOME=/config
umask 002
ulimit -n 65535 2>/dev/null || true   # many peers and files at once
exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups \
  python3 /opt/aniarr/launch.py
