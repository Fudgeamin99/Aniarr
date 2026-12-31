# Aniarr

Search torrent sites by keyword, get whole seasons as packs, then fill in the missing episodes. One container, with qBittorrent built in.

## Start it

You need Docker (Docker Desktop on Windows and Mac). Save this as `docker-compose.yml` in an empty folder and fill in `APP_PASSWORD`:

```yaml
services:
  aniarr:
    image: ghcr.io/fudgeamin99/aniarr:latest
    container_name: aniarr
    restart: unless-stopped
    stop_grace_period: 30s
    environment:
      APP_PASSWORD: ""        # required: the password for the web page
      PUID: 1000              # who owns the files; on Linux, run `id` to see yours
      PGID: 1000
      TZ: UTC
      BT_PORT: 6881
    ports:
      - "8080:8080"           # web page
      - "6881:6881/tcp"       # torrent traffic
      - "6881:6881/udp"
    volumes:
      - ./config:/config
      - ./downloads:/downloads
    # Intel or AMD graphics make converting much faster. Remove the # if your machine has /dev/dri.
    # devices:
    #   - /dev/dri:/dev/dri
```

Then run:

    docker compose up -d

Open http://localhost:8080. Any user name works, with your password.

nekoBT and Nyaa are already set up. nekoBT works without an API key; you can add yours in Settings. Nyaa has none.

To change `BT_PORT`, change it in all three places: the setting and both sides of the two port lines.

### Update

Press **Update now** in Settings. Aniarr downloads the new version from this repository's releases, checks it and restarts. If the new version does not start, it goes back to the previous one.

Some updates change the container itself (qBittorrent, for example). Settings tells you when that is the case. Then run:

    docker compose pull
    docker compose up -d

### Run it from the source code

The `docker-compose.yml` in this repository reads its settings from a `.env` file, so your password stays out of Git.

    git clone https://github.com/Fudgeamin99/Aniarr.git
    cd Aniarr
    cp .env.example .env

Set `APP_PASSWORD` in `.env`, then build and start it:

    docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build

### Publish the image

Every push to `main` runs the tests, publishes `ghcr.io/fudgeamin99/aniarr:latest` for Intel/AMD and ARM computers, and makes the release that the Update button installs. A tag such as `v1.0.0` also publishes that version.

GitHub makes the first image private. To let others pull it, open the package from your GitHub profile, go to Package settings and change the visibility to Public.

## Browse

The home page shows what is on nekoBT now, newest or most shared first. Pick a card to choose its seasons. Movies open a search instead.

## Speed

There are no speed limits and no limit on how many downloads run at once. What you get depends on who is sharing, your disks and your network port. A hard drive writes about 150 to 250 MB/s, and a 1 gigabit port tops out near 115 MB/s. Forward `BT_PORT` (TCP and UDP) on your router: the Downloads page says so if it is not reachable.

## How it picks

It takes the highest quality it can find, then goes down one step at a time. You can set a ceiling in Settings.

Anime comes in English first: packs, then single episodes. What has no English dub comes in Japanese, and the show's page says so. This relies on the audio languages that nekoBT lists; on other sites, on words such as "Dual Audio" in the name.

1. It looks for a pack for every season you selected that has nothing yet. A pack must hold at least 80% of the season's aired episodes.
2. Then it gets the missing episodes one by one. If only a pack has them, it downloads just the files you need.
3. It repeats this on a timer, so new episodes of a selected season arrive as they air.
4. A download that never starts is swapped for another release after a day.

Aniarr opens each torrent's file list to check what is really inside, so a pack that lacks an episode does not count as complete.

## Making files smaller

The Space page lists your biggest folders. Open one with **Choose files** and tick what you want smaller. Aniarr converts only the files you tick, to H.265, one at a time and at low priority. It covers everything in the downloads folder, not only what Aniarr downloaded.

- Surround sound, all languages, subtitles, fonts and chapters stay. Lossless sound up to 5.1 becomes E-AC-3 with every channel. 7.1 and Atmos are not touched.
- A new file replaces the original only if it is at least 20% smaller and its length, picture size, sound channels and subtitles match.
- For a 24 minute episode in 1080p, **Balanced** aims for about 900 MB and **Smallest** for about 450 MB. It stops lowering the quality before it shows.
- Originals are kept for 7 days in the hidden folder `.aniarr-originals`, so the space comes free after that. You can change this in Settings, or put an original back.
- Files that are already small, are in Dolby Vision or are interlaced cannot be ticked. Three short samples are tried first, so a file that would not shrink does not cost hours.
- A converted file can no longer be shared, so its torrent is removed from the list.

A small processor may need an hour or more per episode. A graphics chip is many times faster: see `devices` in the compose file. The Space page names the chip it found and shows how busy it is. NVIDIA cards are not supported.

## Other sites

Nyaa bans visitors who ask too often, so Aniarr asks it slowly, reuses its answers for up to 3 hours and stays away for an hour if it is turned away. If you removed it, add it back with the address `https://nyaa.si/`.

nekoBT and Nyaa only cover anime. For other TV and movies, add any site with a Torznab address in Settings. Prowlarr and Jackett can give you one for most sites. If they run on the same computer, use `host.docker.internal` (Docker Desktop) or the computer's network address instead of `localhost`.

## Files

    downloads/TV/<show>/Season 01/
    downloads/Movies/
    downloads/Other/          magnets and .torrent files you add yourself

## Good to know

- Covers, descriptions and scores for anime come from MyAnimeList (through Jikan). Other shows use TVmaze.
- Episode lists come from TVmaze. If a site numbers seasons differently, some episodes may show as missing. You can still download them from Search.
- If a show is not found on a site, add its other name (such as the Japanese title) on the show's page.
- The page uses plain HTTP. Keep it on your home network, or put it behind an HTTPS proxy.
- For better speeds, forward `BT_PORT` on your router.
- Torrenting uploads as well as downloads, and other people in the swarm can see your IP address. Use it for things you have the right to download and share.

## Tests

    pip install fastapi httpx uvicorn pytest
    python -m pytest
