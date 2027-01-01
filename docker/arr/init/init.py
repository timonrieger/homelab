# /// script
# requires-python = ">=3.13"
# dependencies = ["httpx==0.29.0", "pydantic==2.14.4"]
# ///
"""Puts Radarr, Sonarr, Prowlarr, Bazarr and qBittorrent into the desired state through their APIs.

Idempotent, runs on every deploy. Existing library folders are adopted without search or rename.
ARR_AUTO=false keeps RSS off, so nothing is grabbed on its own; searches you start still grab.
"""

import json
import os
import re
import time
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

type Json = dict[str, Any]


class Env(BaseModel):
    model_config = ConfigDict(extra="ignore")
    PGID: str
    ARR_AUTO: bool = False
    ARR_USER: str
    ARR_PASSWORD: str
    RADARR_API_KEY: str
    SONARR_API_KEY: str
    PROWLARR_API_KEY: str
    QBIT_HOST: str
    QBIT_PORT: int
    QBIT_USER: str
    QBIT_PASSWORD: str
    INDEXER: str
    OPENSUBTITLES_USER: str = ""
    OPENSUBTITLES_PASSWORD: str = ""
    SUBDL_API_KEY: str = ""


class Model(BaseModel):
    """API object: typed fields we read, everything else kept for writing it back."""

    model_config = ConfigDict(extra="allow", alias_generator=to_camel, populate_by_name=True)

    def dump(self) -> Json:
        return self.model_dump(by_alias=True, exclude_unset=True)


class Quality(Model):
    id: int
    name: str
    resolution: int = 0


class QualityDefinition(Model):
    quality: Quality


class ProfileItem(Model):
    id: int | None = None
    quality: Quality | None = None
    items: list["ProfileItem"] = []
    allowed: bool = False

    def qualities(self) -> list[Quality]:
        return [self.quality] if self.quality else [q for i in self.items for q in i.qualities()]


class Folder(Model):
    name: str
    path: str


class RootFolder(Model):
    path: str
    unmapped_folders: list[Folder] = []


class Media(Model):
    imdb_id: str | None = None
    quality_profile_id: int = 0


E = Env.model_validate(os.environ)


class Api:
    def __init__(self, url: str, key: str, ping: str = "/system/status"):
        self.http = httpx.Client(base_url=url, headers={"X-Api-Key": key}, timeout=60)
        for _ in range(60):
            try:
                self.http.get(ping).raise_for_status()
                return
            except httpx.HTTPError:
                time.sleep(5)
        raise RuntimeError(f"{url} not reachable")

    def __call__(self, method: str, path: str, body: object = None, **kw: Any) -> Any:
        r = self.http.request(method, path, json=body, **kw)
        if r.is_error:
            raise RuntimeError(f"{method} {path}: {r.status_code} {r.text[:500]}")
        return r.json() if r.content.strip() else None

    def config(self, path: str, **want: object) -> None:
        cur = self("GET", path)
        if any(cur.get(k) != v for k, v in want.items()):
            self("PUT", path, cur | want)

    def upsert(self, path: str, item: Json, key: str = "name") -> Json:
        old = next((x for x in self("GET", path) if x.get(key) == item[key]), None)
        return self("POST", path, item) if old is None else self("PUT", f"{path}/{old['id']}", old | item)

    def schema(self, path: str, implementation: str) -> Json:
        schemas = self("GET", f"{path}/schema")
        want = implementation.lower()
        return next(s for s in schemas if want in (s["implementation"].lower(), (s.get("definitionName") or "").lower()))


def fields(schema: Json, **values: object) -> list[Json]:
    return [f | ({"value": values[f["name"]]} if f["name"] in values else {}) for f in schema["fields"]]


def title(name: str, pattern: str) -> Json:
    return {"name": name, "implementation": "ReleaseTitleSpecification", "negate": False, "required": False,
            "fields": [{"name": "value", "value": pattern}]}


def group(resolution: int, qualities: list[Quality]) -> Json:
    """Profile item for one resolution; the API rejects a group with a single quality."""
    items = [{"quality": q.dump(), "items": [], "allowed": True} for q in qualities]
    if len(items) == 1:
        return items[0]
    return {"id": 1000 + resolution, "name": f"{resolution}p", "allowed": True, "items": items}


def encode(q: Quality) -> bool:
    """False for untouched disc copies, which are 20-60 GB."""
    return not any(x in q.name for x in ("Remux", "BR-DISK", "Raw-HD"))


class App(BaseModel):
    name: str
    port: int
    media: str  # API path of the library items
    root: str
    # MB per minute per resolution (1 GB/h = 16.7): (min, preferred, max) from the size tiers.
    # Instance-wide, so all film tiers share the Std values.
    sizes: dict[int, tuple[int, int, int]]
    # profile name -> allowed resolutions, the first one is the cutoff; the first profile is the default
    profiles: dict[str, list[int]]
    extra_formats: dict[str, tuple[int, list[Json]]] = {}
    key: str = Field(exclude=True)


# Size beats the last bit of bitrate: efficient codecs score up, the smaller file wins among equal scores
FORMATS: dict[str, tuple[int, list[Json]]] = {
    "x265": (100, [title("x265", r"\b(x265|hevc|h\.?265)\b")]),
    "AV1": (120, [title("AV1", r"\bav1\b")]),
    "10bit": (20, [title("10bit", r"\b10.?bits?\b|\bhi10p?\b")]),
    "HDR": (50, [title("HDR", r"\b(hdr(10)?(\+|plus)?|dv|dovi|dolby.?vision)\b")]),
    # Dolby sounds better; sma adds an AAC copy for Infuse
    "Dolby": (30, [title("Dolby", r"\b(e-?ac-?3|ac-?3|ddp?\+?\s?\d|dd\+|dolby.?digital)")]),
    "Junk": (-10000, [title("Junk", r"\b(rifftrax|backstroke|fan.?edit|despecialized|complete.saga|trilogy|duology|"
                                    r"quadrilogy|collection|3d|h-?sbs|half-?sbs|cam|hd-?cam|telesync|screener|dvdscr)\b")]),
    "Dub": (-10000, [{"name": "Not original", "implementation": "LanguageSpecification", "negate": True,
                      "required": False, "fields": [{"name": "value", "value": -2}]}]),  # -2: original language
}

RADARR = App(name="radarr", port=7878, media="/movie", root="/data/movies", key=E.RADARR_API_KEY,
             sizes={1080: (10, 22, 55), 2160: (33, 58, 75)},
             profiles={"1080p": [1080], "4K": [2160, 1080]})
SONARR = App(name="sonarr", port=8989, media="/series", root="/data/shows", key=E.SONARR_API_KEY,
             sizes={480: (2, 5, 13), 576: (2, 5, 13), 720: (4, 8, 21), 1080: (7, 15, 38)},
             profiles={"720p": [720, 1080], "1080p": [1080], "SD": [480, 576, 720]},
             extra_formats={"Season pack": (50, [{"name": "Season pack", "implementation": "ReleaseTypeSpecification",
                                                  "negate": False, "required": True,
                                                  "fields": [{"name": "value", "value": 3}]}])})


def setup(app: App) -> None:
    a = Api(f"http://{app.name}:{app.port}/api/v3", app.key)
    a.config("/config/host", authenticationMethod="forms", authenticationRequired="enabled",
             username=E.ARR_USER, password=E.ARR_PASSWORD, passwordConfirmation=E.ARR_PASSWORD)
    # imports are hardlinks of qBittorrent's files; chgrp to family so Jellyfin can read them
    a.config("/config/mediamanagement", importExtraFiles=False, copyUsingHardlinks=True,
             setPermissionsLinux=True, chmodFolder="750", chownGroup=E.PGID,
             downloadPropersAndRepacks="doNotPrefer")  # the format score decides, not the release revision

    # new imports get the default "Title (Year)" names, which Jellyfin parses; existing files keep theirs
    if app.name == "radarr":
        a.config("/config/naming", renameMovies=True)
    else:
        a.config("/config/naming", renameEpisodes=True, seriesFolderFormat="{Series TitleYear}")

    qbit = a.schema("/downloadclient", "QBittorrent")
    category = "movieCategory" if app.name == "radarr" else "tvCategory"
    a.upsert("/downloadclient", qbit | {"name": "qBittorrent", "enable": True, "fields": fields(
        qbit, host=E.QBIT_HOST, port=E.QBIT_PORT, username=E.QBIT_USER, password=E.QBIT_PASSWORD,
        **{category: app.name})})
    # qBittorrent mounts only the downloads dir, as /data
    a.upsert("/remotepathmapping", {"host": E.QBIT_HOST, "remotePath": "/data/", "localPath": "/data/downloads/"},
             key="host")

    defs = [QualityDefinition.model_validate(d) for d in a("GET", "/qualitydefinition")]
    a("PUT", "/qualitydefinition/update", [
        d.dump() | dict(zip(("minSize", "preferredSize", "maxSize"), app.sizes[d.quality.resolution], strict=True))
        for d in defs if d.quality.resolution in app.sizes and encode(d.quality)])

    formats = FORMATS | app.extra_formats
    ids = {n: a.upsert("/customformat", {"name": n, "specifications": s})["id"] for n, (_, s) in formats.items()}
    for cf in a("GET", "/customformat"):
        if cf["name"] not in ids:
            a("DELETE", f"/customformat/{cf['id']}")
    template: Json = a("GET", "/qualityprofile/schema")
    profile_ids: dict[str, int] = {}
    for name, res in app.profiles.items():
        # one group per resolution: within it source (WEB, Bluray) counts nothing, the format score decides
        flat = [q for i in template["items"] for q in ProfileItem.model_validate(i).qualities()]
        wanted = [q for q in flat if q.resolution in res and encode(q)]
        rest = [{"quality": q.dump(), "items": [], "allowed": False} for q in flat if q not in wanted]
        groups = [group(r, [q for q in wanted if q.resolution == r]) for r in reversed(res)]  # last item is preferred
        profile = {k: v for k, v in template.items() if k != "id"} | {
            "name": name, "upgradeAllowed": True, "cutoff": groups[-1].get("id") or groups[-1]["quality"]["id"],
            # upgrades stop at e.g. x265 10bit AAC or AV1 AAC
            "items": rest + groups, "minFormatScore": -50, "cutoffFormatScore": 150,
            "minUpgradeFormatScore": 50,  # a codec step or HDR, not Dolby or 10bit alone
            "formatItems": [{"format": ids[n], "name": n, "score": s} for n, (s, _) in formats.items()]}
        profile_ids[name] = a.upsert("/qualityprofile", profile)["id"]

    media = [Media.model_validate(m) for m in a("GET", app.media)]
    used = {m.quality_profile_id for m in media}
    for p in a("GET", "/qualityprofile"):
        if p["name"] not in profile_ids and p["id"] not in used:
            a("DELETE", f"/qualityprofile/{p['id']}")

    adopt(a, app, profile_ids[next(iter(app.profiles))], {m.imdb_id for m in media})


def best(found: list[Json], folder: str) -> Json | None:
    """The most popular match from the folder's year; a folder name alone also matches making-ofs."""
    year = re.search(r"\((\d{4})\)$", folder)
    same = [f for f in found if year and f.get("year") == int(year[1])] or found
    return max(same, key=lambda f: f.get("popularity") or f.get("ratings", {}).get("votes", 0), default=None)


def adopt(a: Api, app: App, profile: int, have: set[str | None]) -> None:
    """Adds every unmapped folder in the root as it is: monitored for upgrades, no search, no rename."""
    if not any(r["path"] == app.root for r in a("GET", "/rootfolder")):
        a("POST", "/rootfolder", {"path": app.root})
    root = next(RootFolder.model_validate(r) for r in a("GET", "/rootfolder") if r["path"] == app.root)
    for folder in root.unmapped_folders:
        match = best(a("GET", f"{app.media}/lookup", params={"term": folder.name}), folder.name)
        if match is None or match.get("imdbId") in have:
            print(app.name, "? no match" if match is None else "= duplicate", folder.name)
            continue
        item = match | {"path": folder.path, "qualityProfileId": profile, "monitored": True}
        if app.name == "radarr":
            item |= {"minimumAvailability": "released", "addOptions": {"searchForMovie": False}}
        else:  # only episodes on disk, so incomplete shows don't fill up
            item |= {"seasonFolder": True, "addOptions": {"monitor": "existing", "searchForMissingEpisodes": False}}
        a("POST", app.media, item)
        have.add(match.get("imdbId"))
        print(app.name, "+", folder.name, "->", item["title"])


def prowlarr() -> None:
    a = Api("http://prowlarr:9696/api/v1", E.PROWLARR_API_KEY)
    a.config("/config/host", authenticationMethod="forms", authenticationRequired="enabled",
             username=E.ARR_USER, password=E.ARR_PASSWORD, passwordConfirmation=E.ARR_PASSWORD)
    for p in a("GET", "/appprofile"):
        # automatic search is what "Search" / "Start search" use, so it stays on; RSS grabs on its own
        a("PUT", f"/appprofile/{p['id']}", p | {"minimumSeeders": 5, "enableRss": E.ARR_AUTO,
                                                 "enableAutomaticSearch": True, "enableInteractiveSearch": True})
    for name in E.INDEXER.split(","):
        indexer = a.schema("/indexer", name.strip())
        a.upsert("/indexer", indexer | {"enable": True, "appProfileId": 1})
    for app in (RADARR, SONARR):
        s = a.schema("/applications", app.name.capitalize())
        a.upsert("/applications", s | {"name": s["implementation"], "syncLevel": "fullSync", "fields": fields(
            s, prowlarrUrl="http://prowlarr:9696", baseUrl=f"http://{app.name}:{app.port}", apiKey=app.key)})


def qbittorrent() -> None:
    with httpx.Client(base_url=f"http://{E.QBIT_HOST}:{E.QBIT_PORT}/api/v2") as q:
        q.post("/auth/login", data={"username": E.QBIT_USER, "password": E.QBIT_PASSWORD}).raise_for_status()
        if not q.cookies:
            raise RuntimeError("qBittorrent login failed")
        excluded = ["*.txt", "*.nfo", "*.exe", "*.url", "*.lnk", "*.jpg", "*.png", "*sample*", "*trailer*"]
        # max_ratio_act 0: stop at the ratio limit instead of removing, Radarr/Sonarr remove after import
        prefs = {"excluded_file_names_enabled": True, "excluded_file_names": "\n".join(excluded), "max_ratio_act": 0}
        q.post("/app/setPreferences", data={"json": json.dumps(prefs)}).raise_for_status()


def bazarr() -> None:
    key = re.search(r"apikey: (\S+)", Path("/bazarr/config/config.yaml").read_text())
    if not key:
        raise RuntimeError("no Bazarr API key yet")
    a = Api("http://bazarr:6767/api", key[1])
    # every language, each only when the file has audio in it: a sub for whatever we watch, never subs over a dub
    languages = [x["code2"] for x in a("GET", "/system/languages") if x["code2"]]
    profile = [{"profileId": 1, "name": "Audio", "cutoff": None, "mustContain": [], "mustNotContain": [],
                "originalFormat": False, "tag": None,
                "items": [{"id": i, "language": lang, "forced": "False", "hi": "False", "audio_exclude": "False",
                           "audio_only_include": "True"} for i, lang in enumerate(languages, 1)]}]
    providers = ["tvsubtitles", "yifysubtitles"] + (["opensubtitlescom"] if E.OPENSUBTITLES_USER else []) \
        + (["subdl"] if E.SUBDL_API_KEY else [])
    # list settings are repeated form fields; a JSON string would end up as one bogus list item
    a("POST", "/system/settings", data={
        "settings-general-use_radarr": "true", "settings-general-use_sonarr": "true",
        "settings-radarr-ip": "radarr", "settings-radarr-port": "7878", "settings-radarr-apikey": E.RADARR_API_KEY,
        "settings-sonarr-ip": "sonarr", "settings-sonarr-port": "8989", "settings-sonarr-apikey": E.SONARR_API_KEY,
        "languages-enabled": ["en", "de", "es"], "languages-profiles": json.dumps(profile),
        "settings-general-movie_default_enabled": "true", "settings-general-movie_default_profile": "1",
        "settings-general-serie_default_enabled": "true", "settings-general-serie_default_profile": "1",
        "settings-general-enabled_providers": providers,
        "settings-opensubtitlescom-username": E.OPENSUBTITLES_USER,
        "settings-opensubtitlescom-password": E.OPENSUBTITLES_PASSWORD,
        "settings-subdl-api_key": E.SUBDL_API_KEY,
        "settings-auth-type": "form", "settings-auth-username": E.ARR_USER, "settings-auth-password": E.ARR_PASSWORD,
    })


if __name__ == "__main__":
    qbittorrent()
    prowlarr()
    setup(RADARR)
    setup(SONARR)
    bazarr()
    print("done, ARR_AUTO =", E.ARR_AUTO)
