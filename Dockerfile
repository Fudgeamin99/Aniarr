ARG BASE=ubuntu:26.04
FROM ${BASE}

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates tini tzdata util-linux \
      python3 python3-fastapi python3-uvicorn python3-httpx \
      qbittorrent-nox ffmpeg \
      $([ "$(dpkg --print-architecture)" = amd64 ] && echo intel-media-va-driver libmfx-gen1.2 mesa-va-drivers) \
 && rm -rf /var/lib/apt/lists/*

COPY app /opt/aniarr/app
COPY launch.py /opt/aniarr/launch.py
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PUID=1000 PGID=1000 BT_PORT=6881
WORKDIR /opt/aniarr
EXPOSE 8080 6881/tcp 6881/udp
VOLUME ["/config", "/downloads"]
HEALTHCHECK --start-period=40s --interval=60s --timeout=10s \
  CMD python3 -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8080/health', timeout=8)"
STOPSIGNAL SIGTERM
ENTRYPOINT ["tini", "--", "/entrypoint.sh"]
