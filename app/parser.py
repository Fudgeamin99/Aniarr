"""Read season, episode and quality out of a release or file name."""
import re
import unicodedata
from dataclasses import dataclass, field

VIDEO_EXT = (".mkv", ".mp4", ".avi", ".m4v", ".ts", ".webm", ".mov", ".wmv")

RE_RES = re.compile(r"(?<!\d)(2160|1440|1080|720|576|540|480)[pi]\b|\b(4k|uhd)\b|(?<!\d)\d{3,4}x(2160|1080|720|480)(?!\d)", re.I)
RE_SXXEYY = re.compile(r"(?<![a-z0-9])s(\d{1,4})[ ._-]*e(\d{1,4})(?:v\d)?((?:[ ._]?[-~+&]?[ ._]?e\d{1,4}(?:v\d)?|[-~]\d{1,4}(?![\dpi]))*)", re.I)
RE_NXNN = re.compile(r"(?<![a-z0-9])(\d{1,2})x(\d{2,3})(?!\d)", re.I)
RE_SEASONS = re.compile(
    r"(?<![a-z0-9])(?:s|seasons?[ ._]*)(\d{1,2})[ ._]*(-|~|\+|&|to|,)[ ._]*(?:s|seasons?[ ._]*)?(\d{1,2})(?![\dpiex])(?!\s*[)\]]?\s*bit)", re.I)
RE_SEASON = re.compile(r"(?<![a-z0-9])(?:s(\d{1,4})|seasons?[ ._]*(\d{1,4})|(\d{1,2})(?:st|nd|rd|th)[ ._]season)(?![a-z0-9])", re.I)
RE_RANGE = re.compile(r"(?<![\dа-я.x])(?:e|ep)?(\d{2,4})(?:v\d)?\s?[-~]\s?(?:e|ep)?(\d{2,4})(?:v\d)?(?![\dpi])", re.I)
RE_ABS = re.compile(r"\s-\s(?:e|ep|episode\s?)?(\d{1,4})(?:v\d)?(?=\s|$|\[|\(|\.)", re.I)
RE_EPWORD = re.compile(r"(?<![a-z0-9])(?:ep|episode|e)[ ._]?(\d{1,4})(?:v\d)?(?![a-z0-9])", re.I)
RE_BATCH = re.compile(r"\b(batch|complete|full[ ._]season|integrale?)\b", re.I)
RE_YEAR = re.compile(r"(?<!\d)(19\d\d|20\d\d)(?!\d|p)")
RE_TAGS = re.compile(r"\s*\{Tags:.*?\}\s*$", re.I)


RE_AUDIO = re.compile(r"\{Tags:(?:[^}]*;)?\s*A[=-]([^;}]*)", re.I)
RE_DUB = re.compile(r"\b(?:dual|multi)[ ._-]?audio\b|\beng(?:lish)?[ ._-]?dub|(?<!hindi )(?<!french )(?<!german )(?<!spanish )"
                    r"(?<!italian )(?<!latino )(?<!russian )(?<!tamil )(?<!arabic )(?<!polish )\bdub(?:bed)?\b", re.I)


def audio(title):
    """Audio languages a release says it has, such as {"en", "ja"}. None when it does not say."""
    m = RE_AUDIO.search(title)
    if m:
        return {x.strip().lower()[:2] for x in m.group(1).split(",") if x.strip()} or None
    return {"en"} if RE_DUB.search(re.sub(r"[._-]", " ", title)) else None


def tidy(title):
    """The name without nekoBT's tag block, for showing."""
    return RE_TAGS.sub("", title)


def has_dub(title):
    return "en" in (audio(title) or ())


@dataclass
class Release:
    title: str = ""                       # text in front of the season/episode marker
    seasons: set = field(default_factory=set)
    episodes: set = field(default_factory=set)
    batch: bool = False                   # named batch/complete, or an episode range
    resolution: int = 0
    year: int = 0

    @property
    def is_pack(self):
        if self.episodes:
            return self.batch
        return bool(self.seasons) or self.batch


def _year_like(n):
    return 1900 <= n <= 2099


def parse(name: str) -> Release:
    raw = RE_TAGS.sub("", name).replace("_", " ").strip()
    # Drop leading [Group] tags so numbers in them are not read as episodes.
    body = re.sub(r"^(?:\s*[\[【][^\]】]*[\]】])+\s*", "", raw) or raw
    r = Release()
    m = RE_RES.search(raw)
    if m:
        r.resolution = 2160 if m.group(2) else int(m.group(1) or m.group(3))
    m = RE_YEAR.search(body)
    # A year at the very start is part of the title ("2012").
    if m and m.start() > 0:
        r.year = int(m.group(1))
    r.batch = bool(RE_BATCH.search(body))
    cuts = []

    m = RE_SXXEYY.search(body)
    if m:
        cuts.append(m.start())
        r.seasons = {int(m.group(1))}
        eps = [int(m.group(2))]
        tail = m.group(3) or ""
        more = [int(x) for x in re.findall(r"\d{1,4}", re.sub(r"v\d", "", tail, flags=re.I))]
        if more and re.search(r"[-~]", tail) and more[-1] > eps[0] and more[-1] - eps[0] < 400:
            eps = list(range(eps[0], more[-1] + 1))
            r.batch = r.batch or len(eps) > 3
        else:
            eps += more
        r.episodes = set(eps)
        if len(eps) == 1:
            r.batch = False   # "Complete" may be part of a title; one episode is never a pack
    else:
        m = RE_SEASONS.search(body)
        if m and int(m.group(3)) > int(m.group(1)) and int(m.group(3)) - int(m.group(1)) < 40 \
                and not (m.group(2) in "-~" and re.match(r"\s", body[m.end(1):]) and len(m.group(3)) > 1
                         and "s" not in body[m.end(1):m.end()].lower()):
            # "S1-S3", "Seasons 1-3", "S01+S02"; but not "S2 - 05", which is one episode.
            cuts.append(m.start())
            a, b = int(m.group(1)), int(m.group(3))
            r.seasons = set(range(a, b + 1)) if m.group(2) in ("-", "~", "to", "TO") else {a, b}
        else:
            m = RE_NXNN.search(body)
            if m:
                cuts.append(m.start())
                r.seasons, r.episodes = {int(m.group(1))}, {int(m.group(2))}
            else:
                m = RE_SEASON.search(body)
                if m:
                    cuts.append(m.start())
                    r.seasons = {int(next(g for g in m.groups() if g))}
        if not r.episodes:
            rest = RE_RES.sub(" ", body)
            for m in RE_RANGE.finditer(rest):
                a, b = int(m.group(1)), int(m.group(2))
                if b > a and not _year_like(a) and not _year_like(b):
                    r.episodes = set(range(a, b + 1))
                    r.batch = True
                    cuts.append(body.find(m.group(0)))
                    break
        if not r.episodes and not r.batch:
            m = RE_ABS.search(body) or RE_EPWORD.search(body)
            if m and not _year_like(int(m.group(1))):
                r.episodes = {int(m.group(1))}
                cuts.append(m.start())

    for rx in (RE_BATCH, RE_RES):
        m = rx.search(body)
        if m and m.start() > 0:
            cuts.append(m.start())
    if r.year:
        cuts.append(RE_YEAR.search(body).start())
    cuts = [c for c in cuts if c > 0]
    title = body[: min(cuts)] if cuts else body
    r.title = re.sub(r"[\s._\-\[(~|/]+$", "", title.replace(".", " ")).strip()
    return r


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).lower()
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"['’`´]", "", s).replace("&", " and ")
    return " ".join(re.findall(r"\w+", s))


def title_matches(rel: Release, names) -> bool:
    """True when the release's title is exactly one of the show's names.

    Exact on purpose: "Dragon Ball" must not pick up "Dragon Ball Super".
    """
    wanted = {norm(n) for n in names if norm(n)}
    parts = [rel.title] + re.split(r"\s*[/|()\[\]]\s*", rel.title)
    return any(norm(p) in wanted for p in parts if p)


def parse_file(path: str, default_season=None):
    """(season or None, {episodes}) for one video file inside a torrent."""
    if not path.lower().endswith(VIDEO_EXT):
        return None
    *folders, name = path.replace("\\", "/").split("/")
    stem = name.rsplit(".", 1)[0]
    if re.search(r"(?<![a-z])(ncop|nced|creditless|sample|trailer|menu|preview|pv\d*|extras?|ova|special|sp\d+)(?![a-z])",
                 stem, re.I) or any(re.search(r"\b(extras?|specials?|featurettes?|nc|bonus)\b", f, re.I) for f in folders):
        return None
    r = parse(stem)
    eps = r.episodes
    if not eps:
        m = re.match(r"^(?:\[[^\]]*\]\s*)?(\d{1,3})(?:v\d)?(?=$|[ ._-])", stem)
        if not m:
            tail = re.sub(r"[\[(][^\])]*[\])]", " ", stem).strip()
            m = re.search(r"[ ._](\d{2,3})(?:v\d)?$", tail)
        if not m:
            return None
        eps = {int(m.group(1))}
    season = min(r.seasons) if r.seasons else None
    if season is None:
        for f in reversed(folders):
            fr = parse(f)
            if len(fr.seasons) == 1:
                season = min(fr.seasons)
                break
    return (season if season is not None else default_season, eps)
