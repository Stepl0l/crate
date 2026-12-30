"""Crate: a local music discovery and playlist tool. No Spotify API, no keys.

Deezer's public API supplies similar artists, top tracks and previews.
ListenBrainz Labs maps songs to Spotify track IDs.
Run: python app.py   (Python 3.10+, standard library only)
"""
import base64
import binascii
import csv
import datetime
import http.client
import io
import json
import math
import os
import random
import re
import shutil
import sys
import threading
import time
import traceback
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import zipfile
import zlib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("CRATE_DATA", HERE / "library.json"))
PORT = int(os.environ.get("CRATE_PORT", "8765"))
DEEZER = "https://api.deezer.com"
MATCHER = "https://labs.api.listenbrainz.org/spotify-id-from-metadata/json"
SEEDS_PER_SEARCH = 12
MAX_UPLOAD = 130 * 1024 * 1024
REST_DAYS, REST_DAYS_PLAYED = 56, 180  # how long an artist already shown stays out of the way
MAIN_ARTISTS = 60  # with a big import, search from the most played, not every artist ever heard


NETWORK_ERRORS = (OSError, http.client.HTTPException, ValueError)  # ValueError: a garbled reply


class UserError(Exception):
    """A problem worth showing to the person as is."""


def norm(name):
    text = unicodedata.normalize("NFKD", name or "").casefold()
    text = "".join(c for c in text if not unicodedata.combining(c)).replace("&", "and")
    text = text.replace("$", "s").replace("\u044f", "r")  # A$AP; KoЯn, as Deezer spells it
    return re.sub(r"[\W_]+", "", text) or text.strip()


def words(text):
    """Lowercase words only: "Nu-Metal & more!" becomes "nu metal and more"."""
    return " ".join(re.findall(r"\w+", text.casefold().replace("&", " and ")))


# ---------- remote data ----------

_cache = {}
_cache_lock = threading.Lock()
_slots = threading.Semaphore(6)


def fetch_json(url, body=None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"User-Agent": "crate-local/1.0", "Content-Type": "application/json"}
    req = urllib.request.Request(url, data, headers)
    with urllib.request.urlopen(req, timeout=25) as res:
        return json.load(res)


def deezer(path, ttl=3600, **params):
    url = f"{DEEZER}{path}?{urllib.parse.urlencode(params)}"
    with _cache_lock:
        hit = _cache.get(url)
    if hit and hit[0] > time.time():
        return hit[1]
    for attempt in range(4):
        try:
            with _slots:
                result = fetch_json(url)
        except NETWORK_ERRORS as e:
            if attempt == 3:
                raise UserError("Couldn't reach Deezer for music data. Check your connection and try again.") from e
            time.sleep(1 + attempt)
            continue
        error = result.get("error")
        if not error:
            with _cache_lock:
                _cache[url] = (time.time() + ttl, result)
                if len(_cache) > 1000:
                    for old in sorted(_cache, key=lambda u: _cache[u][0])[:300]:
                        del _cache[old]
            return result
        if error.get("code") != 4:  # 4 = too many requests in 5 seconds
            return {}
        time.sleep(2 + attempt)
    raise UserError("Deezer is rate limiting requests. Wait a few seconds and try again.")


def find_artist(name):
    found = deezer("/search/artist", ttl=86400, q=name, limit=10).get("data", [])
    exact = [a for a in found if norm(a["name"]) == norm(name)]
    if not exact:
        return None
    return max(exact, key=lambda a: a.get("nb_fan", 0))


def split_names(text):
    """One artist per line, or commas; keeps real names that contain commas, like Tyler, The Creator."""
    names = []
    for line in filter(str.strip, re.split(r"[\n;]", text)):
        parts = [p.strip() for p in line.split(",") if p.strip()]
        whole = len(parts) > 1 and find_artist(line.strip())
        names += [line.strip()] if whole else parts
    return names


def related(artist_id):
    return deezer(f"/artist/{int(artist_id)}/related", limit=25).get("data", [])


def top_tracks(artist_id, limit=10):
    data = deezer(f"/artist/{int(artist_id)}/top", ttl=600, limit=limit).get("data", [])
    return [
        {
            "id": t["id"],
            "title": t["title"],
            "artist": t["artist"]["name"],
            "artist_id": t["artist"]["id"],
            "album": t["album"]["title"],
            "cover": t["album"].get("cover_small") or "",
            "duration": t["duration"],
            "preview": bool(t.get("preview")),
        }
        for t in data
    ]


def match_spotify(tracks):
    """Return {track id: Spotify track ID or None}, retrying misses with looser details."""
    out = lookup(tracks)
    missed = [t for t in tracks if not out.get(t["id"])]
    if missed:
        # Drop the album, plus title extras like "(2011 Remaster)" or "(feat. X)"
        extras = (r"\s*[(\[](?![^)\]]*remix)[^)\]]*"
                  r"(?:remaster|feat|bonus|version|edit|mono|stereo|mixed|(?:original|extended|club|radio|album) mix)[^)\]]*[)\]]")
        loose = [{**t, "album": "", "title": re.sub(extras, "", t["title"], flags=re.I) or t["title"]} for t in missed]
        out.update(lookup([new for old, new in zip(missed, loose) if new["title"] != old["title"]]))
    return out


def lookup(tracks):
    chunks = [tracks[i:i + 100] for i in range(0, len(tracks), 100)]
    with ThreadPoolExecutor(6) as pool:
        return {k: v for part in pool.map(lookup_chunk, chunks) for k, v in part.items()}


def lookup_chunk(chunk):
    body = [
        {"artist_name": t["artist"], "release_name": t.get("album", ""), "track_name": t["title"]}
        for t in chunk
    ]
    try:
        rows = fetch_json(MATCHER, body)
    except NETWORK_ERRORS as e:
        raise UserError("The Spotify matching service isn't responding. Try again in a minute.") from e
    by_key = {
        (r["artist_name"], r["track_name"], r["release_name"]): (r.get("spotify_track_ids") or [None])[0]
        for r in rows
    }
    return {t["id"]: by_key.get((t["artist"], t["title"], t.get("album", ""))) for t in chunk}


# ---------- library ----------

_lock = threading.RLock()


def empty_library():
    # artists: normalised name -> {name, weight}; hidden: same keys -> name
    # draft: the unsaved mix, {name, tracks}; settings: small interface choices
    # seen: normalised name -> [day last shown, whether it was played]
    return {"artists": {}, "hidden": {}, "playlists": [], "draft": None, "settings": {}, "seen": {},
            "genres": [], "crates": []}  # genres: last few searched; crates: weekly picks, newest first


BACKUP = DATA.with_suffix(".bak")
notice = None  # something the page should tell the person at startup


def read_library(path):
    for attempt in range(6):
        try:
            text = path.read_text(encoding="utf-8")
            break
        except PermissionError:  # briefly locked by sync or antivirus
            if attempt == 5:
                raise UserError("Crate can't open its saved data right now. Another program may be using it.")
            time.sleep(0.2)
    lib = json.loads(text)
    if not isinstance(lib, dict):
        raise ValueError("not a library")
    if "seen" not in lib:  # from before imports were told apart: these were all chosen by hand
        for artist in lib.get("artists", {}).values():
            artist["liked"] = True
    return {**empty_library(), **lib}


def load():
    """Read the library, falling back to the last good copy if the file is damaged."""
    global notice
    if not DATA.exists():
        return empty_library()
    try:
        return read_library(DATA)
    except ValueError:
        pass
    os.replace(DATA, DATA.with_name("library-damaged.json"))
    try:
        lib = read_library(BACKUP)
        shutil.copyfile(BACKUP, DATA)
        notice = "Your saved data was damaged, so Crate went back to its last good copy."
        return lib
    except (OSError, ValueError):
        notice = "Your saved data was damaged and couldn't be read. Crate kept it as library-damaged.json."
        return empty_library()


def save(lib):
    tmp = DATA.with_suffix(".tmp")
    for attempt in range(6):  # sync and antivirus tools can lock the file for a moment
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(lib, f, ensure_ascii=False, indent=1)
                f.flush()
                os.fsync(f.fileno())
            if DATA.exists():
                shutil.copyfile(DATA, BACKUP)
            os.replace(tmp, DATA)
            return
        except OSError as e:
            if attempt == 5:
                raise UserError("Crate can't save here. Move the Crate folder to Documents and open it again.") from e
            time.sleep(0.2)


def today():
    return int(time.time() // 86400)


def resting(lib):
    """Artists shown recently enough to hold back: {key: day last shown}."""
    now = today()
    return {k: day for k, (day, played) in lib["seen"].items()
            if now - day < (REST_DAYS_PLAYED if played else REST_DAYS)}


def add_artists(lib, counts, liked=False):
    added = 0
    for name, weight in counts.items():
        key = norm(name)
        if not key:
            continue
        lib["hidden"].pop(key, None)
        if key in lib["artists"]:
            lib["artists"][key]["weight"] = max(lib["artists"][key]["weight"], weight)
        else:
            lib["artists"][key] = {"name": name.strip(), "weight": weight}
            added += 1
        if liked:
            lib["artists"][key]["liked"] = True
    return added


def parse_zip(encoded):
    """Read only the listening files from Spotify's data download; it holds other personal data too."""
    problem = UserError("That doesn't look like Spotify's data file. Choose the zip Spotify sent you.")
    counts = Counter()
    try:
        with zipfile.ZipFile(io.BytesIO(base64.b64decode(encoded, validate=True))) as z:
            files = [f for f in z.infolist() if re.match(
                r"(Playlist|YourLibrary|StreamingHistory|Streaming_History_Audio).*\.json$", f.filename.rsplit("/", 1)[-1])]
            if sum(f.file_size for f in files) > 600 * 1024 * 1024:
                raise UserError("That file is too large to read.")
            for f in files:
                try:
                    counts += parse_import(z.read(f).decode("utf-8", "replace"))
                except UserError:
                    pass  # an empty playlist file, say
    except (zipfile.BadZipFile, zlib.error, EOFError, binascii.Error, RuntimeError, NotImplementedError) as e:
        raise problem from e
    if not counts:
        raise problem
    return counts


def parse_import(text):
    """Count artists in an Exportify-style CSV or a Spotify data-download JSON."""
    text = text.lstrip("\ufeff")
    counts = Counter()
    if text.lstrip()[:1] in ("{", "["):
        try:
            doc = json.loads(text)
        except ValueError as e:
            raise UserError("That JSON file is damaged or incomplete.") from e

        def walk(node):
            if isinstance(node, list):
                for item in node:
                    walk(item)
            elif isinstance(node, dict):
                name = (
                    node.get("artistName")
                    or node.get("master_metadata_album_artist_name")
                    or node.get("artist")
                )
                played = node.get("msPlayed", node.get("ms_played"))
                skipped = isinstance(played, (int, float)) and played < 30000
                if isinstance(name, str) and name and not skipped:
                    counts[name] += 1
                for value in node.values():
                    if isinstance(value, (dict, list)):
                        walk(value)

        walk(doc)
        # YourLibrary.json lists followed artists as {"name": ...}
        if isinstance(doc, dict):
            for a in doc.get("artists") or []:
                if isinstance(a, dict) and isinstance(a.get("name"), str):
                    counts[a["name"]] += 3
    else:
        rows = csv.DictReader(io.StringIO(text))
        column = next((c for c in rows.fieldnames or [] if c and "artist" in c.lower()
                       and not re.search(r"\b(uri|id|url|genre)", c.lower())), None)
        if column:
            for row in rows:
                # Only the lead artist: splitting further would break names with commas less often than not
                name = re.split(r"[;,]", row.get(column) or "")[0].strip()
                if name:
                    counts[name] += 1
    if not counts:
        raise UserError("No artists found in that file. Use a playlist CSV or a JSON file from Spotify's data download.")
    return counts


# ---------- discovery ----------

def pick_seeds(artists, focus, rng):
    chosen = [artists[k] for k in focus if k in artists]
    if chosen:
        return chosen[:SEEDS_PER_SEARCH]
    main = sorted(artists.values(), key=lambda a: -a["weight"])[:MAIN_ARTISTS]
    main += [a for a in artists.values() if a.get("liked") and a not in main]
    # Weighted sample without replacement; sqrt keeps one heavy favourite from drowning the rest
    ranked = sorted(main, key=lambda a: rng.random() ** (1 / math.sqrt(a["weight"])), reverse=True)
    return ranked[:SEEDS_PER_SEARCH]


def rank(links, known, depth, rng, limit=24, seen=None):
    """links: (seed name, strength, [related artists]). depth 0 = familiar, 1 = obscure."""
    pool = {}
    for seed, strength, artists in links:
        for position, a in enumerate(artists):
            key = norm(a["name"])
            if key in known:
                continue
            entry = pool.setdefault(key, {"artist": a, "score": 0.0, "because": []})
            entry["score"] += strength * (1 - position / 30)
            if seed not in entry["because"]:
                entry["because"].append(seed)
    return best_of(pool, depth, rng, limit, seen)


def fan_limit(depth):
    """The biggest an artist can be on Deezer and still count as a find."""
    return 40_000 if depth >= 0.8 else 200_000 if depth >= 0.5 else math.inf


def small_enough(artist, depth):
    return artist.get("nb_fan", 0) <= fan_limit(depth)


def best_of(pool, depth, rng, limit=24, seen=None):
    """Choose the artists to show. seen: {key: day last shown} for artists to hold back."""
    seen = seen or {}
    pool = {k: e for k, e in pool.items() if small_enough(e["artist"], depth)}
    for entry in pool.values():
        fans = entry["artist"].get("nb_fan", 0)
        fame = min(1, math.log10(max(fans, 1000)) / 7)  # no extra credit for being tinier than 1,000
        entry["score"] *= math.exp(-5 * depth * fame) * rng.uniform(0.8, 1.2)
        if fans < 300:  # mostly hobby uploads
            entry["score"] *= 0.2
    ranked = sorted(pool.values(), key=lambda e: e["score"], reverse=True)
    # Take turns between starting points, so one artist's scene can't crowd out the others
    turn = Counter()
    for entry in ranked:
        entry["turn"] = turn[entry["because"][0]]
        turn[entry["because"][0]] += 1
    new = [e for e in ranked if norm(e["artist"]["name"]) not in seen]
    old = [e for e in ranked if norm(e["artist"]["name"]) in seen]
    # New artists first; top up with whoever was shown longest ago
    best = sorted(new, key=lambda e: e["turn"])[:limit]
    best += sorted(old, key=lambda e: seen[norm(e["artist"]["name"])])[:limit - len(best)]
    return [
        {
            "id": e["artist"]["id"],
            "name": e["artist"]["name"],
            "picture": e["artist"].get("picture_big") or e["artist"].get("picture_medium", ""),
            "fans": e["artist"].get("nb_fan", 0),
            "because": e["because"][:3],
            "seen": norm(e["artist"]["name"]) in seen,
        }
        for e in best
    ]


def discover(focus, depth, like=None):
    """Find artists near the library's artists, or near just like: {id, name}."""
    rng = random.Random()
    with _lock:
        lib = load()
    if not lib["artists"] and not like:
        raise UserError("Add a few artists you like first.")
    seeds = [like] if like else pick_seeds(lib["artists"], focus, rng)
    seen = resting(lib)
    known = set(lib["artists"]) | set(lib["hidden"]) | ({norm(like["name"])} if like else set())
    with ThreadPoolExecutor(6) as pool:
        resolved = [like] if like else list(pool.map(lambda s: find_artist(s["name"]), seeds))
        # Keep the spelling the person used
        found = [{**a, "name": s["name"]} for s, a in zip(seeds, resolved) if a]
        missing = [s["name"] for s, a in zip(seeds, resolved) if not a]
        links = [(a["name"], 1.0, r) for a, r in zip(found, pool.map(lambda a: related(a["id"]), found))]
        fresh = {norm(a["name"]) for _, _, r in links for a in r} - known - seen.keys()
        if depth >= 0.5 or len(fresh) < 24:  # go a second step out, through the closest finds
            near = rank(links, known, 0, rng, limit=10)
            hops = pool.map(lambda a: related(a["id"]), near)
            links += [(a["because"][0], 0.5, r) for a, r in zip(near, hops)]
        if depth >= 0.8:  # and a third, through the lesser-known artists just found
            near = rank(links, known, depth, rng, limit=14)
            hops = pool.map(lambda a: related(a["id"]), near)
            links += [(a["because"][0], 0.4, r) for a, r in zip(near, hops)]
    return {"artists": rank(links, known, depth, rng, seen=seen), "seeds": [a["name"] for a in found], "missing": missing}


# Names that find better playlists on Deezer; its "trap" playlists, for one, are mostly Brazilian
SEARCH_AS = {
    "trap": "atlanta rap",
    "drum and bass": "dnb",
    "drum n bass": "dnb",
    "lo fi": "lofi hip hop",
    "rap metal": "rap rock",
    "boom bap": "90s rap",
    "west coast rap": "west coast",
}


def genre_pool(genre, depth, workers, skip):
    """Score artists by how many community playlists named after the genre include them,
    then cross-check against artists similar to the most agreed-on names.
    skip: names that won't count as new, so the search goes further when little else is left."""
    label, genre = genre, SEARCH_AS.get(words(genre), genre)
    found = deezer("/search/playlist", q=genre, limit=50).get("data", [])
    found = [p for p in found if p.get("nb_tracks", 0) >= 10
             and ("french" in words(genre) or "french" not in words(p["title"]))]
    # Whole words only, so "rap" doesn't match "trap"
    playlists = [p for p in found if f" {words(genre)} " in f" {words(p['title'])} " or norm(genre) == norm(p["title"])]
    playlists = playlists or [p for p in found if norm(genre) in norm(p["title"])]
    # Deezer's own editors first: listeners' playlists lean towards France, where most of them are
    def by_editor(p):
        return bool(re.search(r"deezer.*editor$", (p.get("user") or {}).get("name", ""), re.I))
    edited = [p for p in playlists if by_editor(p)][:8]
    playlists = edited + [p for p in playlists if not by_editor(p)][:14 - len(edited)]
    rows = workers.map(lambda p: deezer(f"/playlist/{int(p['id'])}/tracks", limit=100).get("data", []), playlists)
    names, votes, kept, trusted = {}, Counter(), [], Counter()
    for playlist, tracks in zip(playlists, rows):
        here = {norm(t["artist"]["name"]): t["artist"] for t in tracks}
        # Many playlists are copies of one another; count each only once
        if not here or any(len(here.keys() & k) > 0.5 * min(len(here), len(k)) and len(here) > 5 for k in kept):
            continue
        kept.append(here.keys())
        names.update(here)
        votes.update(here.keys())
        if playlist in edited:
            trusted.update(here.keys())
    leaders = votes
    if len(trusted) >= 20:
        leaders = Counter({k: trusted[k] * 3 + votes[k] for k in trusted})
    core = [names[k] for k, _ in leaders.most_common(14)]
    if not core:
        return {}

    pool, links = {}, Counter()
    for artists in workers.map(lambda a: related(a["id"]), core):
        for a in artists:
            key = norm(a["name"])
            links[key] += 1
            pool[key] = {"artist": a, "because": [label]}
    if depth >= 0.5 or len(pool.keys() - skip) < 24:  # a second step out, but only through artists with solid support
        near = [pool[k]["artist"] for k, n in links.most_common(10) if n >= 2]
        for artists in workers.map(lambda a: related(a["id"]), near):
            for a in artists:
                key = norm(a["name"])
                links[key] += 0.5
                pool.setdefault(key, {"artist": a, "because": [label]})
    expanded = set()
    for extra_round in range(3):  # then through the lesser-known ones, further each time new names run short
        new = [k for k in pool if k not in skip and small_enough(pool[k]["artist"], depth)]
        if len(new) >= 30 and not (depth >= 0.8 and extra_round == 0):
            break
        near = [k for k, _ in links.most_common() if k not in expanded and small_enough(pool[k]["artist"], depth)][:12]
        expanded.update(near)
        for artists in workers.map(lambda k: related(pool[k]["artist"]["id"]), near):
            for a in artists:
                key = norm(a["name"])
                links[key] += 0.5
                pool.setdefault(key, {"artist": a, "because": [label]})
    # Artists seen only in playlists need two separate ones, and a lookup for their fan count
    extra = [names[k] for k, _ in leaders.most_common(80) if votes[k] >= 2 and k not in pool][:30]
    for a in workers.map(lambda a: deezer(f"/artist/{int(a['id'])}", ttl=86400), extra):
        if a.get("id"):
            pool[norm(a["name"])] = {"artist": a, "because": [label]}
    for key, entry in pool.items():
        entry["score"] = (votes[key] if key in leaders else 0) + links[key]
    pool = {k: e for k, e in pool.items() if small_enough(e["artist"], depth)}
    solid = {k: e for k, e in pool.items() if e["score"] >= 2}
    return solid if len(solid.keys() - skip) >= 24 else pool


def discover_genres(text, depth):
    genres = list(dict.fromkeys(g.strip()[:60] for g in re.split(r"[,;\n]", text) if g.strip()))[:3]
    if not genres:
        raise UserError("Type a genre first.")
    rng = random.Random()
    with _lock:
        lib = load()
    known, seen = set(lib["artists"]) | set(lib["hidden"]), resting(lib)
    lists, missing = [], []
    with ThreadPoolExecutor(6) as workers:
        for genre in genres:
            pool = {k: e for k, e in genre_pool(genre, depth, workers, known | seen.keys()).items() if k not in known}
            if pool:
                lists.append(best_of(pool, depth, rng, seen=seen))
            else:
                missing.append(genre)
    # Take turns between genres
    mixed = {}
    for n in range(24):
        for found in lists:
            if n < len(found):
                mixed.setdefault(found[n]["id"], found[n])
    return {
        "artists": list(mixed.values())[:24],
        "seeds": [g for g in genres if g not in missing],
        "missing": missing,
    }


def try_save(lib):
    """Save bookkeeping that isn't worth losing a finished search over."""
    try:
        save(lib)
    except UserError as e:
        print(e, file=sys.stderr)


def monday():
    now = datetime.date.today()
    return (now - datetime.timedelta(days=now.weekday())).isoformat()


def crate_summary(lib):
    this = next((c for c in lib["crates"] if c["week"] == monday()), None)
    return {
        "source": "likes" if lib["artists"] else "genres" if lib["genres"] else None,
        "opened": bool(this),
        "last": any(c["week"] != monday() for c in lib["crates"]),
    }


def weekly_crate(last):
    """This week's picks, made the first time they're opened; or the most recent earlier ones."""
    with _lock:
        lib = load()
    week = monday()
    crate = next((c for c in lib["crates"] if (c["week"] != week) == last), None)
    if not crate:
        if last:
            raise UserError("There's no earlier crate yet.")
        depth, likes = lib["settings"].get("depth", 0.6), lib["artists"]
        picks, genre_picks = [], []
        if likes:
            newest = [k for k, a in likes.items() if a.get("liked")][-4:]
            others = pick_seeds({k: a for k, a in likes.items() if k not in newest}, [], random.Random())
            keys = newest + [norm(a["name"]) for a in others]
            picks = discover(keys[:SEEDS_PER_SEARCH], depth)["artists"]
        if lib["genres"]:
            genres = lib["genres"][:1] if likes else lib["genres"][:3]
            genre_picks = [{**a, "genre": True} for a in discover_genres(", ".join(genres), depth)["artists"]]
        if not picks and not genre_picks:
            raise UserError("Like a few artists or search a genre first, then try again.")
        # Mostly from likes, with a few from the last genre searched to keep it surprising
        share = 24 if not genre_picks else 20 if len(likes) >= 3 else 12
        mixed = {a["id"]: a for a in picks[:share] + genre_picks + picks[share:]}
        crate = {"week": week, "artists": list(mixed.values())[:24]}
        with _lock:
            lib = load()
            made = next((c for c in lib["crates"] if c["week"] == week), None)
            if made:  # opened twice while it was being packed
                crate = made
            else:
                lib["crates"] = [crate] + lib["crates"][:3]
                try_save(lib)
    shown = [a for a in crate["artists"] if norm(a["name"]) not in lib["hidden"]]
    return {"artists": [{**a, "seen": False} for a in shown], "week": crate["week"], "crate": crate_summary(lib)}


def swap(track, skip_ids, skip_titles):
    """Another song by the same artist, with a Spotify link."""
    artist = track["artist_id"] or (find_artist(track["artist"]) or {}).get("id")
    skip_titles = {norm(t) for t in skip_titles}
    songs = [t for t in (top_tracks(artist, 40) if artist else []) if t["id"] not in skip_ids and norm(t["title"]) not in skip_titles]
    links = match_spotify(songs) if songs else {}
    linked = [{**t, "spotify": links[t["id"]]} for t in songs if links.get(t["id"])]
    if not linked:
        raise UserError(f"No other Spotify songs found for {track['artist']}.")
    return random.choice(linked[:10])


def build(artists, count, per_artist):
    """Pick a mix of songs, taking turns between artists and favouring songs with a Spotify link."""
    linked, unlinked = {}, {}  # artist id -> songs, in random order

    def gather(ids, limit):
        with ThreadPoolExecutor(6) as pool:
            tops = list(pool.map(lambda i: top_tracks(i, limit), ids))
        songs = {}
        for artist, tracks in zip(ids, tops):
            unique = list({norm(t["title"]): t for t in reversed(tracks)}.values())
            songs[artist] = random.sample(unique, len(unique))
        try:
            links = match_spotify([t for tracks in songs.values() for t in tracks])
        except UserError:
            links = {}  # still build the mix; the page reports matching problems itself
        for artist, tracks in songs.items():
            linked[artist] = [{**t, "spotify": links[t["id"]]} for t in tracks if links.get(t["id"])]
            unlinked[artist] = [t for t in tracks if not links.get(t["id"])]
        return bool(links)

    def available():
        return sum(min(per_artist, len(tracks)) for tracks in linked.values())

    first = max(1, math.ceil(count / per_artist) + 6)
    working = gather(artists[:first], 10)
    if working and available() < count:  # some styles have few links, so look further down each artist's songs
        short = [a for a in artists if len(linked.get(a, [])) < per_artist]
        for start in range(0, len(short), 6):
            gather(short[start:start + 6], 30)
            if available() >= count:
                break

    picks = [(linked[a] + unlinked[a])[:per_artist] for a in artists if a in linked]
    turns = [songs[n] for n in range(per_artist) for songs in picks if n < len(songs)]
    turns.sort(key=lambda t: "spotify" not in t)
    return list({t["id"]: t for t in turns}.values())[:count]


# ---------- API ----------

def summary(lib):
    artists = sorted(
        ({"key": k, **v} for k, v in lib["artists"].items()),
        key=lambda a: (-a["weight"], a["name"].casefold()),
    )
    return {
        "artists": artists,
        "hidden": sorted(lib["hidden"].values(), key=str.casefold),
        "playlists": lib["playlists"],
        "draft": lib["draft"],
        "settings": lib["settings"],
        "seen": len(resting(lib)),
        "crate": crate_summary(lib),
    }


def clean_track(t):
    # No "spotify" key means not looked up yet; None means looked up and not found
    found = str(t.get("spotify") or "")
    spotify = {"spotify": found if re.fullmatch(r"[A-Za-z0-9]{22}", found) else None} if "spotify" in t else {}
    return {
        "id": int(t["id"]),
        "artist_id": int(t.get("artist_id") or 0),
        **spotify,
        "preview": bool(t.get("preview")),
        "duration": int(t.get("duration") or 0),
        **{k: str(t.get(k) or "") for k in ("title", "artist", "album", "cover")},
    }


on_focus = None  # set by desktop.py


def handle_api(action, body):
    if action == "focus":
        if on_focus:
            on_focus()
        return {"app": "crate"}
    if action == "discover":
        like = body.get("like")
        like = {"id": int(like["id"]), "name": str(like["name"])[:200]} if like else None
        return discover(list(body.get("focus") or []), min(1, max(0, float(body.get("depth", 0.3)))), like)
    if action == "genre":
        result = discover_genres(str(body["genre"]), min(1, max(0, float(body.get("depth", 0.3)))))
        with _lock:
            lib = load()
            lib["genres"] = list(dict.fromkeys(result["seeds"] + lib["genres"]))[:5]
            try_save(lib)
            return {**result, "crate": crate_summary(lib)}
    if action == "crate":
        return weekly_crate(bool(body.get("last")))
    if action == "level":  # how loud the song was mastered, in dB; nearer zero is louder
        gain = deezer(f"/track/{int(body['id'])}", ttl=300).get("gain")
        return {"gain": gain if isinstance(gain, (int, float)) and -40 < gain < 0 else None}
    if action == "tracks":
        return {"tracks": top_tracks(body["id"])}
    if action == "build":
        ids = [int(i) for i in body["artists"]]
        return {"tracks": build(ids, min(100, max(1, int(body["count"]))), min(5, max(1, int(body["per_artist"]))))}
    if action == "swap":
        return {"track": swap(clean_track(body["track"]), set(body["skip"]), body["titles"])}
    if action == "match":
        ids = match_spotify([clean_track(t) for t in body["tracks"][:200]])
        return {"ids": {str(k): v for k, v in ids.items()}}
    if action == "open_spotify":
        search = str(body.get("search") or "")[:200]
        try:
            os.startfile("spotify:search:" + urllib.parse.quote(search, safe="") if search else "spotify:")
        except OSError as e:
            raise UserError("Couldn't open Spotify. Open it yourself and try there.") from e
        return {}
    if action == "open_privacy":
        webbrowser.open("https://www.spotify.com/account/privacy/")
        return {}
    if action == "import":  # read the file before taking the lock
        counts = parse_zip(body["zip"]) if "zip" in body else parse_import(body["text"])
    if action == "add":
        if re.search(r"open\.spotify\.com|spotify:", str(body["names"])):
            raise UserError("Crate can't read artists from Spotify links. Type a few artist names, or bring in your Spotify data below.")
        names = [str(body["names"])] if body.get("exact") else split_names(str(body["names"]))

    with _lock:
        lib = load()
        extra = {}
        if action == "library":
            return {**summary(lib), "notice": notice}
        if action == "add":
            extra["added"] = add_artists(lib, {n: max(1, int(body.get("weight", 3))) for n in names}, liked=True)
        elif action == "seen":
            for name in body["names"][:200]:
                played = lib["seen"].get(norm(name), [0, False])[1] or bool(body.get("played"))
                lib["seen"][norm(name)] = [today(), played]
            lib["seen"] = {k: v for k, v in lib["seen"].items() if today() - v[0] < REST_DAYS_PLAYED}
        elif action == "forget_seen":
            lib["seen"] = {}
        elif action == "import":
            counts = {n: c for n, c in counts.items() if norm(n) not in lib["hidden"]}
            extra = {"found": len(counts), "added": add_artists(lib, counts)}
        elif action == "remove":
            lib["artists"].pop(body["key"], None)
        elif action == "hide":
            lib["hidden"][norm(body["name"])] = body["name"]
        elif action == "unhide":
            lib["hidden"].pop(norm(body["name"]), None)
        elif action == "draft":
            lib["draft"] = {"name": str(body["name"]), "tracks": [clean_track(t) for t in body["tracks"][:500]],
                            "saved_as": str(body["saved_as"]) if body.get("saved_as") else None}
        elif action == "settings":
            known = {k: body[k] for k in ("volume", "depth", "size", "per") if isinstance(body.get(k), (int, float))}
            lib["settings"].update(known)
        elif action == "unhide_all":
            lib["hidden"] = {}
        elif action == "save_playlist":
            name = str(body["name"]).strip() or "Untitled mix"
            entry = {"name": name, "tracks": [clean_track(t) for t in body["tracks"]]}
            others = [p for p in lib["playlists"] if p["name"] != name]
            lib["playlists"] = [entry] + others
        elif action == "delete_playlist":
            lib["playlists"] = [p for p in lib["playlists"] if p["name"] != body["name"]]
        else:
            raise UserError("Unknown action.")
        save(lib)
        return {**summary(lib), **extra}


class Handler(BaseHTTPRequestHandler):
    def local(self):
        # Blocks other websites from reaching this server through the browser
        return self.headers.get("Host") in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def reply(self, status, body, kind="application/json; charset=utf-8", **headers):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for key, value in headers.items():
            self.send_header(key, value)
        try:
            self.end_headers()
            self.wfile.write(data)
        except ConnectionError:
            pass  # the page moved on, for example to another preview

    def do_GET(self):
        if not self.local():
            return self.reply(403, {"error": "Local use only."})
        preview = re.fullmatch(r"/preview/(\d+)", self.path)
        if preview:  # Deezer preview links expire, so look up a fresh one each time
            try:
                url = deezer(f"/track/{preview[1]}", ttl=300).get("preview")
            except UserError:
                url = None
            if url:
                return self.reply(302, b"", "text/plain", Location=url)
            return self.reply(404, {"error": "No preview."})
        if self.path == "/":
            return self.reply(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        self.reply(404, {"error": "Not found."})

    def do_POST(self):
        # A JSON content type can't be sent cross-site without a preflight, which we never grant
        if not self.local() or "application/json" not in self.headers.get("Content-Type", ""):
            return self.reply(403, {"error": "Local use only."})
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_UPLOAD:
            self.close_connection = True
            return self.reply(413, {"error": "That file is too large."})
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
            self.reply(200, handle_api(self.path.removeprefix("/api/"), body))
        except UserError as e:
            self.reply(400, {"error": str(e)})
        except (KeyError, TypeError, ValueError) as e:
            print("Bad request:", repr(e), file=sys.stderr)
            self.reply(400, {"error": "Something in that request didn't work. Try again."})
        except Exception:
            traceback.print_exc()
            self.reply(500, {"error": "Something went wrong in Crate. Try again."})

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    address = f"http://127.0.0.1:{PORT}"
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        sys.exit(f"Port {PORT} is busy. Crate may already be running at {address}")
    print(f"Crate is running at {address}  (Ctrl+C to stop)", flush=True)
    if "--no-browser" not in sys.argv:
        webbrowser.open(address)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
