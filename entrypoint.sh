#!/bin/sh
set -e
mkdir -p /config /downloads
chown -R "$PUID:$PGID" /config
# Only the top folder: a big library would take minutes to walk on every start.
chown "$PUID:$PGID" /downloads 2>/dev/null || true
export HOME=/config
umask 002
ulimit -n 65535 2>/dev/null || true   # many peers and files at once
# Lets the app use the graphics chip for converting, if it was passed in.
video=$(stat -c %g /dev/dri/renderD* 2>/dev/null | sort -u | paste -sd, -)
if [ -n "$video" ]; then groups="--groups $video"; else groups="--clear-groups"; fi
exec setpriv --reuid="$PUID" --regid="$PGID" $groups \
  python3 /opt/aniarr/launch.py
