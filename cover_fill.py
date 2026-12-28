#!/usr/bin/env python3
"""cover_fill.py - find and embed missing album covers in MP3 files.

    py -m pip install mutagen pillow
    py cover_fill.py --tidy "C:\\path\\to\\Music"   rename cover files to cover.*, remove extras,
                                                 and collapse Album\\Album folders
    py cover_fill.py "C:\\path\\to\\Music"          search, review in browser, apply
    py cover_fill.py --onlynocover "C:\\path\\to\\Music"   same, but only folders with no cover.* file
    py cover_fill.py --match "C:\\path\\to\\Music"  find songs whose art differs from the cover.* file
    py cover_fill.py --combine "C:\\path\\to\\Music"  join multi-disc sets into single albums
    py cover_fill.py --undo cover_fill_log_XXXX.json  reverse a run

Neither step changes anything until you approve it.
Only MP3s with NO embedded cover are changed, except by --match, which can
replace art you tell it to, and --combine, which also renumbers songs and
changes their album tags. No other tags are ever changed.
cover.jpg/.png is also saved in the album folder if there isn't one already.
Covers come from the public Deezer and iTunes search services; the only thing
sent to them is artist, album, folder and song names.
"""
import argparse
import difflib
import hashlib
import html
import io
import json
import os
import re
import secrets
import shutil
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections import Counter, defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    from mutagen.id3 import APIC, ID3, Frames, ID3NoHeaderError
    from mutagen import File as AudioFile
    from mutagen.mp3 import MP3
    from mutagen.mp4 import MP4, MP4Cover
    from PIL import Image
except ImportError as e:
    sys.exit(f"A library is missing ({e.name}). Run:  py -m pip install mutagen pillow")

MAX_IMAGE = 10 * 1024 * 1024
STRONG = 0.85
SMALL = 300               # covers under this many pixels are treated as low quality
AUDIO = {".mp3", ".m4a", ".flac", ".wma", ".wav", ".ogg", ".opus", ".aac"}
IMAGES = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp"}
EXT = {"JPEG": ".jpg", "MPO": ".jpg", "PNG": ".png", "GIF": ".gif", "BMP": ".bmp", "WEBP": ".webp"}
COVER_NAME = re.compile(r"(cover|folder|front|albumart(small|large)?|albumart_\{.*\}.*|albumart_.*)( ?\(\d+\))?", re.I)
ITUNES_GAP = 3.1          # iTunes allows roughly 20 searches a minute
_last_itunes = 0.0


# ---------- network ----------
def http_get(url, limit=MAX_IMAGE):
    req = urllib.request.Request(url, headers={"User-Agent": "cover_fill/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = r.read(limit + 1)
    if len(data) > limit:
        raise ValueError("image is larger than 10 MB")
    return data


def image_mime(data):
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    return None


def usable(data):
    """JPEG and PNG pass through; WebP and others are converted to JPEG."""
    if image_mime(data):
        return data
    buf = io.BytesIO()
    Image.open(io.BytesIO(data)).convert("RGB").save(buf, "JPEG", quality=92)
    return buf.getvalue()


_pasted = {}


def fetch_pasted(url):
    """Download a pasted address; used for both the preview and Apply."""
    if url in _pasted:
        return _pasted[url]
    if not re.match(r"https?://", url, re.I):
        raise ValueError("The address must start with http. Open the full-size image and copy again.")
    try:
        data = http_get(url)
    except urllib.error.HTTPError as e:
        raise ValueError(f"That site refused the download (error {e.code}). Try another image.")
    except (OSError, ValueError) as e:
        raise ValueError(f"Couldn't download that image ({e}).")
    try:
        data = usable(data)
    except Exception:
        raise ValueError("That address is a web page or something else, not an image.")
    _pasted[url] = data
    return data


# ---------- matching ----------
def norm(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).casefold()
    s = s.replace("&", " and ")
    s = re.sub(r"['\u2018\u2019`]", "", s)
    return " ".join(re.sub(r"[^\w]+", " ", s).split())


def strip_extras(s):
    out = re.sub(r"[\(\[][^)\]]*[\)\]]", " ", s or "")
    out = re.sub(r"\b(disc|disk|cd)\s*\d+\b", " ", out, flags=re.I)
    return " ".join(out.split()) or (s or "")


def ratio(a, b):
    return difflib.SequenceMatcher(None, a, b).ratio() if a and b else 0.0


def album_score(want, got):
    a, b = norm(want), norm(got)
    sa, sb = norm(strip_extras(want)), norm(strip_extras(got))
    score = max(ratio(a, b), ratio(sa, sb) - 0.05)
    if set(re.findall(r"\d+", sa)) != set(re.findall(r"\d+", sb)):
        score -= 0.2          # "Vol 1" must not match "Vol 2"
    return max(score, 0.0)


def artist_score(want, got):
    a, b = norm(want), norm(got)
    if not a or not b:
        return 0.0
    if f" {a} " in f" {b} " or f" {b} " in f" {a} ":
        return 1.0
    return ratio(a, b)


def get_json(url):
    global _last_itunes
    if "itunes.apple.com" in url:
        wait = ITUNES_GAP - (time.monotonic() - _last_itunes)
        if _last_itunes and wait > 0:
            time.sleep(wait)
        _last_itunes = time.monotonic()
    data = json.loads(http_get(url))
    if data.get("error"):
        raise ValueError(data["error"].get("message", "service error"))
    return data


def deezer_album(r, artist=""):
    return {"id": r.get("id"), "album": r.get("title", ""),
            "artist": r.get("artist", {}).get("name", "") or artist,
            "thumb": r.get("cover_medium") or r["cover_xl"], "url": r["cover_xl"], "source": "Deezer"}


def itunes_album(r):
    art = r["artworkUrl100"]
    return {"id": r.get("collectionId"), "album": r.get("collectionName", ""),
            "artist": r.get("collectionArtistName") or r.get("artistName", ""),
            "thumb": art.replace("100x100", "250x250"),
            "url": art.replace("100x100", "800x800"), "source": "iTunes"}


def search_deezer(q, songs=False):
    kind = "track" if songs else "album"
    url = f"https://api.deezer.com/search/{kind}?" + urllib.parse.urlencode({"q": q, "limit": 25 if songs else 10})
    for r in get_json(url).get("data", []):
        al = r.get("album", {}) if songs else r
        if al.get("cover_xl"):
            yield deezer_album(al, r.get("artist", {}).get("name", ""))


def search_itunes(q, songs=False):
    url = "https://itunes.apple.com/search?" + urllib.parse.urlencode(
        {"term": q, "entity": "song" if songs else "album", "limit": 25 if songs else 10, "country": "US"})
    for r in get_json(url).get("results", []):
        if r.get("artworkUrl100") and r.get("collectionId"):
            yield itunes_album(r)


def track_list(c):
    """Song titles on a candidate album."""
    if c["source"] == "Deezer":
        d = get_json(f"https://api.deezer.com/album/{c['id']}")
        c["artist"] = d.get("artist", {}).get("name", "") or c["artist"]
        return [t.get("title", "") for t in d.get("tracks", {}).get("data", [])]
    d = get_json(f"https://itunes.apple.com/lookup?id={c['id']}&entity=song&limit=200&country=US")
    return [t.get("trackName", "") for t in d.get("results", []) if t.get("wrapperType") == "track"]


def title_forms(t):
    return {f for f in (norm(t), norm(strip_extras(t))) if f}


def songs_in_common(mine, theirs):
    pool, hits = [title_forms(t) for t in theirs], 0
    for t in mine:
        forms = title_forms(t)
        k = next((i for i, p in enumerate(pool) if forms & p), None)
        if k is None:
            k = next((i for i, p in enumerate(pool) if any(ratio(x, y) >= 0.88 for x in forms for y in p)), None)
        if k is not None:
            hits += 1
            pool.pop(k)
    return hits


def folder_name(folder):
    """Folder name without years and track-style numbering."""
    n = re.sub(r"[\(\[]?\b(19|20)\d\d\b[\)\]]?", " ", Path(folder).name).replace("_", " ")
    n = " ".join(n.split()).strip(" -")
    return "" if re.fullmatch(r"(disc|disk|cd)?\s*\d*", n, re.I) else n


def find_candidates(album, artist, titles=(), folder=""):
    """Return (best candidates first, list of service errors)."""
    found, errors, down = {}, [], set()
    names = [album] + ([folder] if folder and norm(folder) != norm(album) else [])
    if folder and " - " in folder:
        names.append(folder.split(" - ", 1)[1])          # "Artist - Album" folders
    services = {"Deezer": search_deezer, "iTunes": search_itunes}

    def ask(name, fn, *args):
        if name in down:
            return []
        try:
            got = fn(*args)
            return got if isinstance(got, list) else list(got)
        except Exception as e:
            down.add(name)
            errors.append(f"{name}: {e}")
            return []

    def add(c, seen_songs=0):
        k = found.setdefault(c["url"], c)
        if k is c:
            c["al"] = max(album_score(n, c["album"]) for n in names)
            c["ar"] = artist_score(artist, c["artist"])
            c["score"] = 0.65 * c["al"] + 0.35 * c["ar"]
            c["strong"] = c["al"] >= STRONG and c["ar"] >= 0.7
            c["seen"] = 0
        k["seen"] += seen_songs

    def verify(name, limit):
        """Compare song lists; the surest way to tell albums apart."""
        todo = [c for c in found.values() if c["source"] == name and "hits" not in c]
        todo.sort(key=lambda c: (c["seen"], c["score"]), reverse=True)
        for c in todo[:limit]:
            theirs = ask(name, track_list, c)
            if not theirs:
                continue
            c["hits"] = hits = songs_in_common(titles, theirs)
            mine, whole = hits / len(titles), hits / len(theirs)
            c["score"] = 0.6 * mine + 0.25 * whole + 0.15 * c["al"]
            c["strong"] = hits >= 4 and mine >= 0.8 and (whole >= 0.8 or c["al"] >= 0.7)
            c["source"] += f", {hits} of {len(titles)} songs match"
            if name == "iTunes" and c["strong"] and whole >= 0.8:   # slow service
                return

    done = lambda: any(c["strong"] for c in found.values())
    for name, fn in services.items():                    # 1. by album and artist
        short = strip_extras(album)
        for q in dict.fromkeys(x for x in (f"{artist} {short}".strip(), short, strip_extras(names[-1])) if x):
            for c in ask(name, fn, q):
                add(c)
            if done():
                break
        if done():
            break
    if not done() and len(titles) >= 2:                  # 2. by the songs themselves
        for name, fn in services.items():
            for t in titles[:4 if name == "Deezer" else 2]:
                got = []
                for extra in dict.fromkeys((artist, strip_extras(names[-1]))):
                    got = ask(name, fn, f"{strip_extras(t)} {extra}".strip(), True)
                    if got:
                        break
                for url, c in {c["url"]: c for c in got}.items():
                    add(c, 1)
            verify(name, 8 if name == "Deezer" else 3)
            if done():
                break
    keep = [c for c in found.values() if c["strong"] or c.get("hits")
            or ("hits" not in c and c["al"] >= 0.5)]     # drop albums sharing no songs
    keep.sort(key=lambda c: (c["strong"], "hits" in c, c["score"]), reverse=True)
    return keep[:6], errors


# ---------- files ----------
def read_tags(path):
    """Raises if the file isn't really an MP3."""
    MP3(path)
    try:
        return ID3(path)
    except ID3NoHeaderError:
        return ID3()


def text(tags, key):
    f = tags.get(key)
    return str(f.text[0]).strip() if f is not None and getattr(f, "text", None) else ""


def has_cover_file(names):
    return any(Path(n).stem.casefold() == "cover" and Path(n).suffix.lower() in IMAGES for n in names)


def song_titles(items):
    """Titles from tags, or from file names; ignores ones like 'Track 01'."""
    out = []
    for p, tags in items:
        for t in (text(tags, "TIT2"), re.sub(r"^\s*(\d+[-.])?\d{1,3}[\s._-]+", "", p.stem).split(" - ")[-1]):
            if t and not re.fullmatch(r"(audio\s*)?(track|title|unknown|untitled)?[\s_-]*\d*", t, re.I):
                out.append(t)
                break
    return out


def scan(root, only_no_cover=False):
    """Return (albums needing covers, problem files, total mp3 count).

    only_no_cover: skip folders that have a cover.* file, and include folders
    without one even if every song already has embedded art.
    """
    groups, problems, total = [], [], 0
    for folder, dirs, names in os.walk(root):
        dirs.sort()
        if only_no_cover and has_cover_file(names):
            continue
        by_album = defaultdict(list)
        for n in sorted(names):
            if not n.lower().endswith(".mp3") or n.startswith("._"):
                continue
            total += 1
            p = Path(folder, n)
            try:
                tags = read_tags(p)
            except Exception as e:
                problems.append((str(p), f"not readable as an MP3 ({type(e).__name__})"))
                continue
            by_album[norm(text(tags, "TALB"))].append((p, tags))
        for items in by_album.values():
            missing = [p for p, t in items if not t.getall("APIC")]
            if not missing and not (only_no_cover and len(by_album) == 1):
                continue
            pick = lambda *keys: next((Counter(v).most_common(1)[0][0] for v in
                ([text(t, k) for _, t in items if text(t, k)] for k in keys) if v), "")
            have = next((t.getall("APIC")[0] for _, t in items if t.getall("APIC")), None)
            cands = []
            if len(by_album) == 1:
                for n in ("cover.jpg", "cover.jpeg", "cover.png"):
                    f = Path(folder, n)
                    if f.is_file() and f.stat().st_size <= MAX_IMAGE:
                        data = f.read_bytes()
                        if image_mime(data):
                            cands.append(local(data, f"{n} already in this folder"))
                            cands[-1]["is_file"] = str(f)
                            break
            if have is not None and image_mime(have.data):
                cands.append(local(have.data, "Cover already in this album's songs"))
            groups.append({
                "folder": folder, "files": missing, "count": len(items),
                "album": pick("TALB") or Path(folder).name,
                "artist": pick("TPE2", "TPE1") or (
                    Path(folder).parent.name if Path(folder) != Path(root) else ""),
                "titles": song_titles(items),
                "candidates": cands, "single": len(by_album) == 1, "errors": []})
    return groups, problems, total


def local(data, label):
    try:
        w, h = Image.open(io.BytesIO(data)).size
    except Exception:
        w = h = 0
    small = min(w, h) < SMALL
    return {"data": data, "album": label, "artist": f"{w} x {h}" + (" (low quality)" if small else ""),
            "source": "Your files", "strong": not small, "score": 0}


def open_tags(path):
    """Return (tags, ID3 minor version), unconverted so other tags stay as they are."""
    try:
        tags = ID3(path, translate=False)
    except ID3NoHeaderError:
        return ID3(), 3
    if tags.version[1] == 2:             # very old tags: must be converted
        tags = ID3(path)
        tags.update_to_v23()
        return tags, 3
    return tags, tags.version[1]


def front(tags):
    """The front cover frame, or the first picture if none is marked as front."""
    pics = tags.getall("APIC")
    return next((p for p in pics if p.type == 3), pics[0] if pics else None)


def embed(path, data, mime, replace=False, before_save=None):
    """Add a front cover, or swap it if replace. Returns True if the song was changed.

    before_save(old frame or None) is called just before the song is written.
    """
    tags, major = open_tags(path)
    old, desc = front(tags), ""
    if old is not None:
        if not replace:
            return False
        # Pictures are stored by description, so reusing the old one's can't
        # overwrite another picture in the song, such as a back cover.
        desc = old.desc
        for key in [k for k, v in tags.items() if v is old]:
            del tags[key]
    tags.add(APIC(encoding=0 if desc.isascii() else 1, mime=mime, type=3, desc=desc, data=data))
    if before_save:
        before_save(old)
    tags.save(path, v2_version=major)
    if not any(p.type == 3 and p.data == data for p in ID3(path).getall("APIC")):
        raise OSError("cover did not save")
    return True


# ---------- apply / undo ----------
def retry(action, *args):
    """Windows can refuse for a moment while a virus scanner or indexer has the file or folder open."""
    for wait in (0.1, 0.3, 1, 2, None):
        try:
            return action(*args)
        except PermissionError:
            if wait is None:
                raise
            time.sleep(wait)


def relocate(src, dst):
    """Move a file, copying only if it's going to another drive. Never overwrites on Windows."""
    try:
        retry(os.rename, src, dst)
    except (PermissionError, FileExistsError, FileNotFoundError):
        raise
    except OSError:
        shutil.move(str(src), str(dst))


class Log(dict):
    """The undo log. Each change is saved here before it is made, so a run that is
    cut short can still be undone; undo() skips changes that never happened."""

    def __init__(self, path, *kinds):
        super().__init__((k, []) for k in kinds)
        self.path = path

    def save(self):
        """Write a new copy, then swap it in, so the log is never half written."""
        temp = self.path.with_name(self.path.name + ".tmp")
        temp.write_text(json.dumps(self, indent=1), encoding="utf-8")
        retry(os.replace, temp, self.path)

    def add(self, kind, entry):
        self[kind].append(entry)
        self.save()


def digest(data):
    return hashlib.sha1(data).hexdigest()


def apply_choices(groups, choices, state, log_path):
    log = Log(log_path, "files", "covers", "moves", "replaced")
    state.update(total=len(choices), done=0, songs=0, saved=0, errors=[], finished=False)
    for gid, choice in choices.items():
        g = groups[int(gid)]
        state["current"] = g["album"]
        try:
            log.save()                       # if the log can't be written, change nothing
            if isinstance(choice, int):
                c = g["candidates"][choice]
                data = c.get("data") or http_get(c["url"])
            else:
                data = fetch_pasted(choice)
            mime = image_mime(data)
            if not mime:
                raise ValueError("that address isn't a JPEG or PNG image")
            match = "art" in g
            songs = [p for p, k in g["art"] if k is None or k != choice] if match else g["files"]
            for p in songs:
                def record(old_art, p=p):
                    if old_art is None:
                        log.add("files", [str(p), digest(data)])
                    else:
                        log.add("replaced", save_art(p, old_art, log_path) + [digest(data)])
                try:
                    state["songs"] += embed(p, data, mime, replace=match, before_save=record)
                except Exception as e:
                    state["errors"].append(f"{p}: {e}")
            if g["single"]:
                # a low-quality cover file gives way to the better one just chosen
                old = next((c for c in g["candidates"] if "is_file" in c), None)
                if old and data != old["data"] and (match or not old["strong"]):
                    set_aside(old["is_file"], log_path, log)
                if not has_cover_file(os.listdir(g["folder"])):
                    out = Path(g["folder"], "cover.png" if mime == "image/png" else "cover.jpg")
                    log.add("covers", [str(out), digest(data)])
                    out.write_bytes(data)
                    state["saved"] += 1
        except Exception as e:
            state["errors"].append(f"{g['album']}: {e}")
        state["done"] += 1
        print(f"  [{state['done']}/{state['total']}] {g['album']}")
    state["finished"] = True
    print(f"\nDone: covers added to {state['songs']} songs, {state['saved']} cover files saved. {len(state['errors'])} errors.")
    for e in state["errors"]:
        print("  ERROR", e)
    print(f"Undo log: {log_path}")


def keep_art(data, log_path):
    """Keep replaced art so --undo can restore it. Returns the file it's in."""
    base = log_path.with_name(log_path.stem.replace("_log_", "_removed_")) / "song art"
    base.mkdir(parents=True, exist_ok=True)
    out = base / (digest(data)[:16] + ".img")
    if not out.exists():
        out.write_bytes(data)
    return str(out)


def save_art(song, frame, log_path):
    return [str(song), keep_art(frame.data, log_path), frame.mime, int(frame.type), frame.desc]


def undo(log_file):
    log = json.loads(Path(log_file).read_text(encoding="utf-8"))
    if "steps" in log:                       # from --combine
        errors = undo_steps(log["steps"])
        return print(f"Put the separate discs back, with {errors} errors.")
    moves = log.get("moves", [])
    for entry in reversed(log.get("flattened", [])):
        try:
            if unflatten(*entry):
                print("Restored nested folder:", entry[0])
        except Exception as e:
            print("  ERROR", entry[0], e)
    # Logs from older versions hold only the path, with no digest of what was written.
    n = 0
    for entry in log["files"]:
        f, sha = (entry, None) if isinstance(entry, str) else entry
        try:
            t, major = open_tags(f)
            pics = t.getall("APIC")
            ours = [k for k, v in t.items() if k.startswith("APIC") and sha in (None, digest(v.data))]
            if not ours:
                if pics:
                    print("  LEFT ALONE, its art was changed after that run:", f)
                continue
            for key in ours:
                del t[key]
            t.save(f, v2_version=major)
            n += 1
        except Exception as e:
            print("  ERROR", f, e)
    gone = 0
    for entry in log["covers"]:
        f, sha = (entry, None) if isinstance(entry, str) else entry
        try:
            if not Path(f).exists():
                continue
            if sha is None:                  # can't tell whose it is, so keep a copy
                set_aside(f, Path(log_file).absolute(), None)
            elif digest(Path(f).read_bytes()) == sha:
                Path(f).unlink()
            else:
                print("  LEFT ALONE, this file was changed after that run:", f)
                continue
            gone += 1
        except Exception as e:
            print("  ERROR", f, e)
    restored = 0
    for f, img, mime, kind, desc, *sha in log.get("replaced", []):
        try:
            t, major = open_tags(f)
            now = front(t)
            if sha:
                same = [p for p in t.getall("APIC") if digest(p.data) == sha[0]]
                now = next((p for p in same if p.desc == desc), same[0] if same else None)
            old = Path(img).read_bytes()
            if sha and now is None:
                if not any(p.data == old for p in t.getall("APIC")):
                    print("  LEFT ALONE, its art was changed after that run:", f)
                continue
            for key in [k for k, v in t.items() if v is now]:
                del t[key]
            t.add(APIC(encoding=0 if desc.isascii() else 1, mime=mime, type=kind, desc=desc, data=old))
            t.save(f, v2_version=major)
            restored += 1
        except Exception as e:
            print("  ERROR", f, e)
    if log.get("replaced"):
        print(f"Restored the original art in {restored} songs.")
    back = 0
    for entry in reversed(moves):
        try:
            back += move_back(*entry)
        except Exception as e:
            print("  ERROR", e)
    print(f"Removed covers from {n} songs and {gone} folders. Put back {back} image files.")


# ---------- tidy image files ----------
def get_attrs(path):
    return getattr(os.stat(path), "st_file_attributes", None)


def set_attrs(path, attrs):
    """Windows only. Old Media Player marks its images hidden + system."""
    if os.name == "nt" and attrs:
        import ctypes
        ctypes.windll.kernel32.SetFileAttributesW(str(path), attrs)


def move(src, dst, log, moves=None):
    """Move a file, recording it in log["moves"], or in moves if that's given."""
    attrs = get_attrs(src)
    Path(dst).parent.mkdir(parents=True, exist_ok=True)
    if log is not None:
        (log["moves"] if moves is None else moves).append([str(src), str(dst), attrs])
        log.save()
    set_attrs(src, 0x80)          # normal: visible and writable
    relocate(src, dst)


def move_back(src, dst, attrs):
    """Reverse one logged move. Returns False if it never happened."""
    if Path(src).exists() and not Path(dst).exists():
        set_attrs(src, attrs)
        return False
    if Path(src).exists() and not os.path.samefile(src, dst):
        raise FileExistsError(f"{src} already exists")
    relocate(dst, src)
    set_attrs(src, attrs)
    return True


def aside_path(path, log_path):
    """A free name for a file in the removed-files folder next to the log."""
    path = Path(path)
    base = log_path.with_name(log_path.stem.replace("_log_", "_removed_"))
    dst = base / path.parent.relative_to(path.anchor) / path.name
    k = 1
    while dst.exists():
        dst, k = dst.with_name(f"{path.stem}_{k}{path.suffix}"), k + 1
    return dst


def set_aside(path, log_path, log, moves=None):
    """Move a file into the removed-files folder next to the log."""
    move(path, aside_path(path, log_path), log, moves)


def look(path):
    """Size, true format and a small grey thumbnail for comparing pictures."""
    with Image.open(path) as im:
        fmt, size = im.format, im.size
        px = list(im.convert("RGB").resize((16, 16), Image.Resampling.BOX).tobytes())
    if fmt not in EXT:
        raise ValueError(f"unsupported image type {fmt}")
    return {"path": None if isinstance(path, io.BytesIO) else Path(path), "ext": EXT[fmt],
            "size": size, "px": px,
            "bytes": 0 if isinstance(path, io.BytesIO) else os.path.getsize(path)}


def same_picture(a, b):
    ra, rb = a["size"][0] / a["size"][1], b["size"][0] / b["size"][1]
    diffs = [abs(x - y) for x, y in zip(a["px"], b["px"])]
    # the second test catches mostly-black covers that differ only in one spot
    return abs(ra - rb) < 0.12 and sum(diffs) / len(diffs) < 12 and max(diffs) < 70


def plan_tidy(root):
    """Return (plans, notes). Each plan: keep one image as cover.*, set aside the rest."""
    plans, notes = [], []
    for folder, dirs, names in os.walk(root):
        dirs.sort()
        songs = [n for n in names if Path(n).suffix.lower() in AUDIO and not n.startswith("._")]
        images = [n for n in sorted(names) if Path(n).suffix.lower() in IMAGES and not n.startswith("._")]
        if not songs or not images:
            continue
        known = [n for n in images if COVER_NAME.fullmatch(Path(n).stem)]
        other = [n for n in images if n not in known]
        if not known:
            if len(other) > 1:
                notes.append((folder, "several images and none is named like a cover: " + ", ".join(other)))
                continue
            known, other = other, []       # a lone image is taken as the cover
        pics = []
        for n in known:
            try:
                pics.append(look(Path(folder, n)))
            except Exception as e:
                notes.append((folder, f"can't read {n} ({type(e).__name__}); left alone"))
        if not pics:
            continue
        is_cover = lambda p: p["path"].stem.casefold() == "cover"
        ok_ext = lambda p: p["path"].suffix.lower() == p["ext"] or (
            p["ext"] == ".jpg" and p["path"].suffix.lower() == ".jpeg")
        if len(pics) == 1 and is_cover(pics[0]) and ok_ext(pics[0]):
            continue
        albums = set()
        for n in songs:
            try:
                t = AudioFile(Path(folder, n), easy=True)
                albums.add(norm((t.get("album") or [""])[0]) if t is not None else "")
            except Exception:
                pass
        if len(albums - {""}) > 1:
            notes.append((folder, "songs from more than one album here; images left alone"))
            continue
        best = max(pics, key=lambda p: (p["size"][0] * p["size"][1], is_cover(p), p["bytes"]))
        odd = [p for p in pics if p is not best and not same_picture(p, best)]
        if odd:
            notes.append((folder, "these are different pictures, so you need to choose: "
                          + ", ".join(p["path"].name for p in pics)))
            continue
        target = best["path"] if is_cover(best) and ok_ext(best) else Path(folder, "cover" + best["ext"])
        blocked = {n.casefold() for n in names} - {p["path"].name.casefold() for p in pics}
        if target.name.casefold() in blocked:
            notes.append((folder, f"{target.name} exists but can't be read; left alone"))
            continue
        plans.append({"folder": folder, "keep": best, "target": target,
                      "extra": [p for p in pics if p is not best]})
        if other:
            notes.append((folder, "other images left alone: " + ", ".join(other)))
    return plans, notes


JUNK = {"thumbs.db", "desktop.ini", ".ds_store"}


def is_dir(p):
    return p.is_dir() and not p.is_symlink()


def same_name(a, b):
    return a.casefold() == b.casefold() or (norm(a) != "" and norm(a) == norm(b))


def folder_artist(folder):
    """Artist from the first tagged song at or below a folder; None if there are no songs."""
    found = None
    for here, dirs, names in os.walk(folder):
        dirs.sort()
        for n in sorted(names):
            if Path(n).suffix.lower() in AUDIO and not n.startswith("._"):
                found = found or ""
                try:
                    t = AudioFile(Path(here, n), easy=True) or {}
                    who = (t.get("albumartist") or t.get("artist") or [""])[0]
                except Exception:
                    who = ""
                if who:
                    return who
    return found


def plan_folders(root):
    """Find Album\\Album chains. Returns ([(outer, [inner names])], notes), deepest first."""
    plans, notes = [], []

    def visit(folder):
        for child in sorted(p for p in folder.iterdir() if is_dir(p)):
            chain, last = [], child
            while True:
                inside = [p for p in last.iterdir() if p.name.casefold() not in JUNK]
                if len(inside) == 1 and is_dir(inside[0]) and same_name(inside[0].name, last.name):
                    last = inside[0]
                    chain.append(last.name)
                    continue
                twin = [p for p in inside if is_dir(p) and same_name(p.name, last.name)]
                if twin:
                    notes.append((str(last), f"has a folder of the same name inside, but also other items: "
                                  f"{', '.join(sorted(p.name for p in inside if p != twin[0])[:3])}"))
                break
            outer = child
            if chain:
                artist = folder_artist(last)
                bare = lambda x: re.sub(r"^the ", "", norm(x))
                if artist is None:
                    chain = []                       # no songs in there: not ours to judge
                elif (artist and bare(artist) == bare(child.name) and not same_name(folder.name, child.name)
                      and split_disc(child.name)[1] is None):        # no artist is named "... CD 1"
                    # Artist\\Album with a self-titled album: keep two levels
                    outer, chain = child / chain[0], chain[1:]
                    if not chain:
                        notes.append((str(child), "looks like an artist folder with a self-titled album; left alone"))
            visit(last)
            if chain:
                plans.append((outer, chain))

    visit(Path(root))
    return plans, notes


def flatten(outer, chain, log_path, log):
    """Turn outer\\inner\\songs into outer\\songs by renaming, so no files are copied."""
    outer = Path(outer)
    levels = [outer]
    for n in chain:
        levels.append(levels[-1] / n)
    temp = outer.with_name(f"_cover_fill_{secrets.token_hex(4)}")
    junk = []
    entry = [str(outer), chain, junk, str(temp), False]      # False: not finished yet
    log.add("flattened", entry)
    try:
        retry(levels[-1].rename, temp)
        for level in reversed(levels[:-1]):
            for p in list(level.iterdir()):
                if p.name.casefold() in JUNK:
                    set_aside(p, log_path, log, junk)
            retry(level.rmdir)                            # only works on an empty folder
        retry(temp.rename, outer)
    except OSError:
        if temp.exists():
            levels[-2].mkdir(parents=True, exist_ok=True)
            retry(temp.rename, levels[-1])
        for m in reversed(junk):
            move_back(*m)
        log["flattened"].remove(entry)
        log.save()
        raise
    entry[-1] = True
    log.save()


def still_nested(outer, chain):
    """True if each folder holds only the next one in the chain. It isn't enough for the
    inner folder to exist: a collapsed album can contain a folder of its own name."""
    here = Path(outer)
    for name in chain:
        if not is_dir(here) or [p.name for p in here.iterdir() if p.name.casefold() not in JUNK] != [name]:
            return False
        here = here / name
    return is_dir(here)


def unflatten(outer, chain, junk, temp=None, finished=True):
    """Reverse flatten(), including one that was cut short. Returns False if there was nothing to do."""
    outer = Path(outer)
    inner = outer.joinpath(*chain)
    stopped = not finished and Path(temp).exists()   # the songs are still in the temporary folder
    if not stopped and still_nested(outer, chain):   # never collapsed, or already restored
        for m in reversed(junk):
            move_back(*m)
        return False
    if stopped:
        temp = Path(temp)
    else:
        temp = outer.with_name(f"_cover_fill_{secrets.token_hex(4)}")
        retry(outer.rename, temp)
    inner.parent.mkdir(parents=True, exist_ok=stopped)
    try:
        retry(temp.rename, inner)
    except OSError:                                  # don't leave the songs in the temporary folder
        if not stopped:
            for i in range(len(chain) - 1, -1, -1):
                retry(outer.joinpath(*chain[:i]).rmdir)
            retry(temp.rename, outer)
        raise
    for m in reversed(junk):
        move_back(*m)
    return True


def run_tidy(plans, folders, log_path):
    log, errors = Log(log_path, "files", "covers", "moves", "flattened"), 0
    log.save()                                       # if the log can't be written, change nothing
    for p in plans:
        try:
            for x in p["extra"]:
                set_aside(x["path"], log_path, log)
            if p["keep"]["path"] != p["target"]:
                move(p["keep"]["path"], p["target"], log)
            else:
                set_attrs(p["target"], 0x80)
        except Exception as e:
            errors += 1
            print(f"  ERROR {p['folder']}: {e}")
    for outer, chain in folders:                     # last, so the paths above stay valid
        try:
            flatten(outer, chain, log_path, log)
        except Exception as e:
            errors += 1
            print(f"  ERROR {outer}: {e}")
    return log, errors


def tidy(root, log_path):
    print("Looking at folders and image files...\n")
    folders, folder_notes = plan_folders(root)
    plans, notes = plan_tidy(root)
    notes = folder_notes + notes
    for p in plans:
        k = p["keep"]
        print(p["folder"])
        verb = "keep  " if k["path"] == p["target"] else "rename"
        print(f"   {verb} {k['path'].name} ({k['size'][0]} x {k['size'][1]})"
              + ("" if k["path"] == p["target"] else f"  ->  {p['target'].name}"))
        for x in p["extra"]:
            print(f"   remove {x['path'].name} ({x['size'][0]} x {x['size'][1]})")
    if folders:
        print("\nNESTED FOLDERS to collapse:")
        for outer, chain in folders:
            print(f"  {os.path.join(outer, *chain)}\n     ->  {outer}")
    if notes:
        print("\nLEFT ALONE, for you to check:")
        for folder, why in notes:
            print(f"  {folder}\n     {why}")
    if not plans and not folders:
        return print("\nNothing to tidy.")
    extra = sum(len(p["extra"]) for p in plans)
    ren = sum(p["keep"]["path"] != p["target"] for p in plans)
    print(f"\n{ren} images to rename, {extra} duplicate images to remove, "
          f"{len(folders)} nested folders to collapse.")
    if input("Type yes to go ahead: ").strip().lower() != "yes":
        return print("Nothing was changed.")
    log, errors = run_tidy(plans, folders, log_path)
    print(f"\nDone, with {errors} errors.\nUndo log: {log_path}")
    if extra:
        print("Duplicates were moved to:\n  "
              f"{log_path.with_name(log_path.stem.replace('_log_', '_removed_'))}\n"
              "Delete that folder when you're happy with the result.")


# ---------- compare song art with the cover file ----------
def scan_match(root):
    """Return (albums whose songs don't all match cover.*, notes, folders checked)."""
    groups, notes, checked = [], [], 0
    for folder, dirs, names in os.walk(root):
        dirs.sort()
        songs = [n for n in sorted(names) if n.lower().endswith(".mp3") and not n.startswith("._")]
        covers = [n for n in names if has_cover_file([n])]
        if not songs or not covers:
            continue
        if len(covers) > 1:
            notes.append((folder, "more than one cover file; run --tidy first"))
            continue
        cover = Path(folder, covers[0])
        try:
            pics = [look(cover)]
            cands = [local(usable(cover.read_bytes()), "")]
        except Exception as e:
            notes.append((folder, f"can't read {cover.name} ({type(e).__name__})"))
            continue
        checked += 1
        print(f"\r  {checked} folders checked", end="", flush=True)
        art, tagged, users = [], [], defaultdict(list)
        missing = unreadable = 0
        for n in songs:
            p = Path(folder, n)
            try:
                tags = read_tags(p)
            except Exception as e:
                notes.append((str(p), f"not readable as an MP3 ({type(e).__name__})"))
                continue
            tagged.append(tags)
            f, k = front(tags), None
            if f is None:
                missing += 1
            else:
                try:
                    pic = look(io.BytesIO(f.data))
                    k = next((i for i, q in enumerate(pics) if same_picture(pic, q)), None)
                    if k is None:
                        cands.append(local(usable(f.data), ""))
                        pics.append(pic)
                        k = len(pics) - 1
                    users[k].append(n)
                except Exception:
                    unreadable += 1
            art.append((p, k))
        if all(k == 0 for _, k in art):
            continue
        albums = {norm(text(t, "TALB")) for t in tagged} - {""}
        if len(albums) > 1:
            notes.append((folder, "songs from more than one album here; left alone"))
            continue
        pick = lambda *keys: next((text(t, k) for k in keys for t in tagged if text(t, k)), "")
        for k, c in enumerate(cands):
            who = users[k]
            c["album"] = f"The folder's {cover.name}" if k == 0 else "Art in: " + ", ".join(who[:3]) + (
                f" and {len(who) - 3} more" if len(who) > 3 else "")
            c["artist"] += f", {len(who)} song{'' if len(who) == 1 else 's'}"
            # preselect the cover file only if at least half the songs with art agree with it
            c["strong"] = k == 0 and 2 * len(who) >= len(art) - missing - unreadable
        cands[0]["is_file"] = str(cover)
        different = sum(len(v) for k, v in users.items() if k)
        parts = [f"{different} with different art"] * bool(different) + [
            f"{missing} with no art"] * bool(missing) + [f"{unreadable} with unreadable art"] * bool(unreadable)
        groups.append({"folder": folder, "files": [p for p, k in art if k != 0], "count": len(art),
                       "art": art, "need": f"{len(art)} songs: " + ", ".join(parts),
                       "album": pick("TALB") or Path(folder).name, "artist": pick("TPE2", "TPE1"),
                       "candidates": cands, "single": True, "errors": []})
    print()
    return groups, notes, checked


# ---------- combine multi-disc sets ----------
DISC_WORDS = "one two three four five six seven eight nine ten".split()
DISC_ROMAN = "i ii iii iv v vi vii viii ix x".split()
DISC_LETTERS = list("abcdefgh")                          # stops before I, which is taken as a Roman numeral
DISC_LABELS = {x: n for kind in (DISC_WORDS, DISC_ROMAN, DISC_LETTERS) for n, x in enumerate(kind, 1)}
DISC = re.compile(r"[\s,:;-]*[\(\[]?\s*\b(?:disc|disk|cd)(?:\s*#?\s*(\d{1,2})(?:\s*of\s*\d+)?|\s+("
                  + "|".join(DISC_LABELS) + r"))\s*[\)\]]?\s*$", re.I)
DISC_SONG = re.compile(r"(\d{1,2})-(\d{1,3})(?!\d)")      # "2-01 Mass"
NUMBERED = re.compile(r"(\d{1,3})(?!\d)")                 # "01 Mass"


class Unclear(Exception):
    """This set can't be combined safely; the message says why."""


def split_disc(name):
    """"Album [Disc 2]", "Album Disc B", "Album Disc II" and "Album Disc Two" give ("Album", 2).
    A name with no disc label gives (name, None)."""
    m = DISC.search(name or "")
    if not m:
        return name or "", None
    return name[:m.start()].strip(), int(m[1]) if m[1] else DISC_LABELS[m[2].lower()]


class Song:
    """The tags --combine changes, handled the same way for MP3 and M4A."""
    KEYS = {"album": ("TALB", "\xa9alb"), "albumartist": ("TPE2", "aART"),
            "track": ("TRCK", "trkn"), "disc": ("TPOS", "disk")}

    def __init__(self, path):
        self.path, self.mp3 = Path(path), Path(path).suffix.lower() == ".mp3"
        if self.mp3:
            MP3(path)                        # raises if it isn't really an MP3
            self.tags, self.major = open_tags(path)
        else:
            self.file = MP4(path)
            if self.file.tags is None:
                self.file.add_tags()
            self.tags = self.file.tags

    def get(self, name):
        """The tag in a form that can go in the log, or None. MP3: [encoding, [texts]]."""
        key = self.KEYS[name][not self.mp3]
        if key not in self.tags:
            return None
        if self.mp3:
            return [int(self.tags[key].encoding), [str(x) for x in self.tags[key].text]]
        return [list(x) if isinstance(x, tuple) else x for x in self.tags[key]]

    def put(self, name, value):
        key = self.KEYS[name][not self.mp3]
        if key in self.tags:
            del self.tags[key]
        if value is not None and self.mp3:
            self.tags.add(Frames[key](encoding=value[0], text=value[1]))
        elif value is not None:
            self.tags[key] = [tuple(x) if isinstance(x, list) else x for x in value]

    def same(self, a, b):
        """Compare two values from get(), ignoring how an MP3 encodes the text."""
        return (a and a[1]) == (b and b[1]) if self.mp3 else a == b

    def text(self, name):
        v = self.get(name)
        v = v[1] if v and self.mp3 else v
        return str(v[0]).strip() if v else ""

    def as_text(self, name, words):
        """words in the form get() returns, keeping the tag's encoding if it can hold them."""
        if not self.mp3:
            return [words]
        enc = (self.get(name) or [1])[0]
        return [1 if enc == 0 and any(ord(c) > 255 for c in words) else enc, [words]]

    def number(self, name):
        """(number, total) from the track or disc tag; 0 where there is none."""
        v = self.get(name)
        if not v:
            return 0, 0
        if not self.mp3:
            return tuple(v[0])
        m = re.fullmatch(r"\s*(\d+)\s*(?:/\s*(\d*)\s*)?", v[1][0] if v[1] else "")
        if not m:
            raise Unclear(f"{self.path.name} has a {name} number that isn't a number")
        return int(m[1]), int(m[2] or 0)

    def new_track(self, n, last):
        """The track tag for song n, with the total updated only if there is one."""
        old, total = self.number("track")
        if old == n and total in (0, last):
            return self.get("track")
        if not self.mp3:
            return [[n, last if total else 0]]
        digits = len(self.get("track")[1][0].split("/")[0].strip()) if old else 1
        return self.as_text("track", f"{n:0{digits}}" + (f"/{last}" if total else ""))

    def pictures(self):
        return self.tags.getall("APIC") if self.mp3 else list(self.tags.get("covr", []))

    def art(self, sha=None):
        """The front cover, or the picture with this digest, as (data, mime, type, description)."""
        pics = self.pictures()
        if sha:
            pics = [p for p in pics if digest(self.data(p)) == sha]
        elif self.mp3 and pics:
            pics = [front(self.tags)]
        if not pics:
            return None
        p = pics[0]
        return (p.data, p.mime, int(p.type), p.desc) if self.mp3 else (bytes(p), "", int(p.imageformat), "")

    def data(self, picture):
        return picture.data if self.mp3 else bytes(picture)

    def put_art(self, new, sha=None):
        """Swap the front cover, or the picture with this digest, for new. None removes it."""
        now = self.art(sha)
        pics = self.pictures()
        at = next((i for i, p in enumerate(pics) if now and self.data(p) == now[0]
                   and (not self.mp3 or p.desc == now[3])), None)
        if self.mp3:
            for key in [k for k, v in self.tags.items() if at is not None and v is pics[at]]:
                del self.tags[key]
            if new:
                data, mime, kind, desc = new
                self.tags.add(APIC(encoding=0 if desc.isascii() else 1, mime=mime, type=kind, desc=desc, data=data))
            return
        pics[slice(0, 0) if at is None else slice(at, at + 1)] = [MP4Cover(new[0], new[2])] if new else []
        if pics:
            self.tags["covr"] = pics
        elif "covr" in self.tags:
            del self.tags["covr"]

    def front_like(self, data):
        """data as a front cover for this song, ready for put_art()."""
        mime, now = image_mime(data), self.art()
        if self.mp3:                         # same description, so no other picture is overwritten
            return data, mime, 3, now[3] if now else ""
        return data, "", int(MP4Cover.FORMAT_PNG if mime == "image/png" else MP4Cover.FORMAT_JPEG), ""

    def save(self):
        self.tags.save(self.path, v2_version=self.major) if self.mp3 else self.file.save()


def numbered_songs(names, disc):
    """[(name, song number, rest of the name)] for one disc; names are "2-01 x" or "01 x"."""
    both = [DISC_SONG.match(n) for n in names]
    if all(m and int(m[1]) == disc for m in both):
        out = [(n, int(m[2]), n[m.end():], True) for n, m in zip(names, both)]
    else:
        plain = [NUMBERED.match(n) for n in names]
        bad = [n for n, m in zip(names, plain) if not m]
        if bad:
            raise Unclear(f"no song number at the start of {bad[0]}")
        out = [(n, int(m[1]), n[m.end():], False) for n, m in zip(names, plain)]
    twice = [k for k, c in Counter(x[1] for x in out).items() if c > 1]
    if twice or any(x[1] < 1 for x in out):
        raise Unclear(f"disc {disc} has " + (f"more than one song number {twice[0]}" if twice else "a song number 0"))
    return sorted(out, key=lambda x: x[1])


def is_song(name):
    return Path(name).suffix.lower() in AUDIO and not name.startswith("._")


def is_cover_image(name):
    return Path(name).suffix.lower() in IMAGES and COVER_NAME.fullmatch(Path(name).stem) is not None


def plan_set(discs, target):
    """Work out one set. discs: {number: (folder, song file names)}. Returns a group for the review page."""
    want = list(range(1, max(discs) + 1))
    if sorted(discs) != want or len(discs) < 2:
        have = ", ".join(map(str, sorted(discs)))
        raise Unclear(f"only disc {have} of this set is here" if len(discs) == 1 else
                      f"a disc seems to be missing; found discs {have}")
    home = Path(discs[1][0])
    folders = list(dict.fromkeys(Path(discs[n][0]) for n in want))
    songs, last = [], 0
    for n in want:
        folder, names = discs[n]
        rows = numbered_songs(names, n)
        if n > 1 and rows[0][1] == last + 1:
            raise Unclear(f"disc {n} already seems to be numbered on from disc {n - 1}")
        for name, k, rest, prefixed in rows:
            songs.append({"path": Path(folder, name), "disc": n, "old": k, "track": last + k,
                          "rest": rest, "keep": n == 1 and not prefixed})
        last += rows[-1][1]
    for folder in folders[1:]:
        other = [n for n in sorted(os.listdir(folder))
                 if not is_song(n) and not is_cover_image(n) and n.casefold() not in JUNK]
        if other:
            raise Unclear(f"{folder.name} also holds other items: {', '.join(other[:3])}")
    if target != home and target.exists():
        raise Unclear(f"there is already a folder named {target.name}")
    albums, pics, seen, artist = [], {}, {}, ""

    def add_pic(data, disc, what):
        """Group identical pictures, even if their files differ, as iTunes art does from song to song."""
        sha = digest(data)
        if sha not in seen:
            try:
                im = Image.open(io.BytesIO(data)).convert("RGB")
                seen[sha] = f"{im.size} {digest(im.tobytes())}"
            except Exception:
                seen[sha] = sha
        pics.setdefault(seen[sha], (data, defaultdict(Counter)))[1][disc][what] += 1

    for folder in folders:
        for n in sorted(os.listdir(folder)):
            if is_cover_image(n):
                try:
                    data = Path(folder, n).read_bytes()
                    look(io.BytesIO(data))
                except Exception as e:
                    raise Unclear(f"can't read {n} in {folder.name} ({type(e).__name__})")
                add_pic(data, 0 if len(folders) == 1 else next(d for d in want if Path(discs[d][0]) == folder), n)
    for s in songs:
        p = s["path"]
        if p.suffix.lower() not in (".mp3", ".m4a"):
            raise Unclear(f"{p.name} isn't an MP3 or M4A, so its tags can't be changed")
        try:
            song = Song(p)
        except Exception as e:
            raise Unclear(f"can't read {p.name} ({type(e).__name__})")
        track, total = song.number("track")
        if track and track != s["old"]:
            raise Unclear(f"{p.name} has track number {track} in its tags")
        if song.number("disc")[1] > len(discs):
            raise Unclear(f"the tags say this set has {song.number('disc')[1]} discs, but {len(discs)} are here")
        s["album"], label = split_disc(song.text("album"))
        if label not in (None, s["disc"]):
            raise Unclear(f"{p.name} is tagged as disc {label} but looks like disc {s['disc']}")
        s["old_album"] = song.text("album")
        albums.append(s["album"])
        artist = artist or split_disc(song.text("albumartist"))[0]
        width = max(2, len(str(last)))
        s["name"] = p.name if s["keep"] and width == 2 else f"{s['track']:0{width}}{s['rest']}"
        if song.art():
            add_pic(song.art()[0], s["disc"], "songs")
    if len({norm(a) for a in albums if a}) > 1:
        raise Unclear("the songs have different album names: " + ", ".join(sorted({a for a in albums if a})[:3]))
    album = next((a for a in albums if a), "") or target.name
    names = Counter(s["name"].casefold() for s in songs)
    taken = {n.casefold() for n in os.listdir(home)}
    for s in songs:
        own = s["path"].parent == home and s["path"].name.casefold() == s["name"].casefold()
        if names[s["name"].casefold()] > 1 or (s["name"].casefold() in taken and not own):
            raise Unclear(f"{s['name']} would be used twice")

    cands, looks = [], []
    for data, where in pics.values():
        try:
            c = local(usable(data), "; ".join(
                (f"Disc {d}: " if d else "") + ", ".join(f"{k} song{'' if k == 1 else 's'}" if w == "songs" else w
                                                          for w, k in what.items()) for d, what in sorted(where.items())))
            looks.append(look(io.BytesIO(c["data"])))
        except Exception:
            continue                             # damaged art inside a song
        c["strong"] = False
        cands.append(c)
    if cands and all(same_picture(looks[0], x) for x in looks[1:]):
        max(zip(cands, looks), key=lambda x: x[1]["size"][0] * x[1]["size"][1])[0]["strong"] = True
    return {"folder": str(home), "files": [], "count": len(songs), "album": album, "artist": artist,
            "candidates": cands, "single": True, "errors": [],
            "combine": {"songs": songs, "folders": folders, "target": target, "last": last}}


def scan_combine(root):
    """Return (sets that can be combined, notes about ones that can't)."""
    groups, notes, sets = [], [], defaultdict(list)

    def attempt(where, discs, target):
        try:
            groups.append(plan_set(discs, target))
            print(f"  Found: {groups[-1]['album']}")
        except (Unclear, OSError) as e:
            notes.append((str(where), str(e)))

    for folder, dirs, names in os.walk(root):
        dirs.sort()
        here = Path(folder)
        songs = [n for n in sorted(names) if is_song(n)]
        if not songs:
            continue
        by_disc = defaultdict(list)
        for n in songs:
            m = DISC_SONG.match(n)
            by_disc[int(m[1]) if m else None].append(n)
        base, disc = split_disc(here.name)
        if len(set(by_disc) - {None}) > 1:       # both discs in one folder: 1-01, 2-01
            if None in by_disc:
                notes.append((folder, f"some songs are numbered like 1-01, but not {by_disc[None][0]}"))
            else:
                attempt(here, {d: (here, n) for d, n in by_disc.items()}, here)
        elif disc is not None:                   # a folder for each disc
            if same_name(here.parent.name, here.name):
                notes.append((folder, "this disc is inside a second folder of the same name; run --tidy first"))
            elif not norm(base):
                notes.append((folder, "the folder is named only by its disc number, so it's left alone"))
            else:
                sets[here.parent, norm(base)].append((disc, here, songs))
    for (parent, _), found in sets.items():
        discs = {d: (f, n) for d, f, n in sorted(found, key=lambda x: x[0])}
        first = min(found, key=lambda x: x[0])[1]
        if len(discs) < len(found):
            notes.append((str(first), "more than one folder has the same disc number"))
        else:
            attempt(first, discs, parent / split_disc(first.name)[0].rstrip(". "))
    return groups, notes


def combine_set(g, data, log_path, log):
    """Make the changes for one set. Every step is logged first, in order."""
    plan = g["combine"]
    home, target = plan["folders"][0], plan["target"]

    def shift(src, dst):
        if Path(dst).exists():
            raise FileExistsError(f"{dst} already exists")
        log.add("steps", ["move", str(src), str(dst), get_attrs(src)])
        move(src, dst, None)

    for s in plan["songs"]:
        song = Song(s["path"])
        who, label = split_disc(song.text("albumartist"))
        wanted = {"album": song.get("album") if song.text("album") == g["album"] else song.as_text("album", g["album"]),
                  "track": song.new_track(s["track"], plan["last"]), "disc": None,
                  "albumartist": song.as_text("albumartist", who) if label and who else song.get("albumartist")}
        tags = {k: [song.get(k), v] for k, v in wanted.items() if song.get(k) != v}
        art, old = None, song.art()
        if data and (old is None or old[0] != data):
            art = [old and [keep_art(old[0], log_path), *old[1:]], digest(data)]
            song.put_art(song.front_like(data))
        if not tags and not art:
            continue
        for k, (_, new) in tags.items():
            song.put(k, new)
        log.add("steps", ["tags", str(s["path"]), tags, art])
        song.save()
        now = Song(s["path"])
        if not all(now.same(now.get(k), new) for k, (_, new) in tags.items()) or (art and not now.art(art[1])):
            raise OSError(f"the changes to {s['path'].name} did not save")
    kept = False
    for folder in plan["folders"]:
        for n in sorted(os.listdir(folder)):
            p = Path(folder, n)
            if data and is_cover_image(n):
                if folder == home and not kept and has_cover_file([n]) and p.read_bytes() == data:
                    kept = True
                else:
                    shift(p, aside_path(p, log_path))
            elif folder != home and n.casefold() in JUNK:
                shift(p, aside_path(p, log_path))
    for s in plan["songs"]:
        if s["path"] != home / s["name"]:
            shift(s["path"], home / s["name"])
    if data and not kept:
        out = home / ("cover.png" if image_mime(data) == "image/png" else "cover.jpg")
        log.add("steps", ["cover", str(out), digest(data)])
        out.write_bytes(data)
    for folder in plan["folders"][1:]:
        attrs = get_attrs(folder)
        log.add("steps", ["rmdir", str(folder), attrs])
        set_attrs(folder, 0x80)                      # Windows won't remove a read-only folder
        retry(folder.rmdir)                               # only works on an empty folder
    if target != home:
        if target.exists():
            raise FileExistsError(f"{target} already exists")
        log.add("steps", ["rename", str(home), str(target)])
        retry(home.rename, target)


def undo_steps(steps):
    """Reverse --combine steps, last first, skipping any that never happened. Returns the error count."""
    errors = 0
    for kind, path, *rest in reversed(steps):
        try:
            if kind == "rename":
                if Path(rest[0]).exists():
                    if Path(path).exists():
                        raise FileExistsError(f"{path} already exists")
                    retry(Path(rest[0]).rename, path)
            elif kind == "rmdir":
                Path(path).mkdir(exist_ok=True)
                set_attrs(path, (rest[0] or 0) & 0x27)       # read-only, hidden, system, archive
            elif kind == "cover":
                if Path(path).exists():
                    if digest(Path(path).read_bytes()) == rest[0]:
                        Path(path).unlink()
                    else:
                        print("  LEFT ALONE, not the file that run saved:", path)
            elif kind == "move":
                move_back(path, *rest)
            elif kind == "tags":
                undo_tags(path, *rest)
        except Exception as e:
            errors += 1
            print("  ERROR", path, e)
    return errors


def undo_tags(path, tags, art):
    song, touched, changed = Song(path), False, False
    for name, (old, new) in tags.items():
        now = song.get(name)
        if song.same(now, new):
            song.put(name, old)
            touched = True
        elif not song.same(now, old):
            changed = True
    if art:
        old, sha = art
        data = Path(old[0]).read_bytes() if old else None
        if song.art(sha):
            song.put_art(old and (data, *old[1:]), sha)
            touched = True
        elif (song.art() or [None])[0] != data:
            changed = True
    if touched:
        song.save()
    if changed:
        print("  LEFT ALONE, some tags were changed after that run:", path)


def apply_combine(groups, choices, state, log_path):
    log = Log(log_path, "files", "covers", "moves", "steps")
    state.update(total=len(choices), done=0, songs=0, saved=0, errors=[], finished=False)
    for gid, choice in choices.items():
        g, start = groups[int(gid)], len(log["steps"])
        state["current"] = g["album"]
        try:
            log.save()                       # if the log can't be written, change nothing
            if isinstance(choice, int):      # -1: combine without a cover
                data = g["candidates"][choice]["data"] if choice >= 0 else None
            else:
                data = fetch_pasted(choice)
            combine_set(g, data, log_path, log)
            state["songs"] += g["count"]
            state["saved"] += 1
        except Exception as e:               # never leave a set half combined
            bad = undo_steps(log["steps"][start:])
            if not bad:
                del log["steps"][start:]
            state["errors"].append(f"{g['album']}: {e}. " + (
                "Some changes couldn't be put back; run --undo with the log below." if bad else "It was put back as it was."))
            try:
                log.save()
            except OSError:
                pass                         # the log on disk still lists the steps, which undo will skip
        state["done"] += 1
        print(f"  [{state['done']}/{state['total']}] {g['album']}")
    state["message"] = f"Done. {state['saved']} albums combined, {state['songs']} songs."
    state["finished"] = True
    print(f"\n{state['message']} {len(state['errors'])} errors.")
    for e in state["errors"]:
        print("  ERROR", e)
    print(f"Undo log: {log_path}")


def combine_summary(g):
    """HTML describing what will happen to one set."""
    e = lambda s: html.escape(str(s), quote=True)
    plan, by_disc = g["combine"], defaultdict(list)
    for s in plan["songs"]:
        by_disc[s["disc"]].append(s)
    old = list(dict.fromkeys(s["old_album"] or "(none)" for s in plan["songs"]))
    lines = [f"<b>Album name:</b> {e(' + '.join(old))} &rarr; {e(g['album'])}"]
    names = " + ".join(f.name for f in plan["folders"])
    lines.append("<b>Folder:</b> keeps its name" if plan["target"] == plan["folders"][0] else
                 f"<b>Folder:</b> {e(names)} &rarr; {e(plan['target'].name)}")
    for d, songs in by_disc.items():
        a, b = songs[0], songs[-1]
        lines.append(f"<b>Disc {d}:</b> songs {a['old']}&ndash;{b['old']} " + (
            f"become {a['track']}&ndash;{b['track']}" if a["old"] != a["track"] else "keep their numbers"))
    rows = "".join(f"<tr><td>{e(s['path'].name)}<td>{e(s['name'])}<td>{s['track']}" for s in plan["songs"])
    return ("".join(f"<p>{x}</p>" for x in lines) + "<details><summary>Show every song</summary><table>"
            f"<tr><th>File now<th>New file name<th>Track{rows}</table></details>")


# ---------- review page ----------
CSS = """
:root{color-scheme:light dark}*{box-sizing:border-box}
body{font:16px/1.45 'Segoe UI',system-ui,sans-serif;margin:0 auto;max-width:1100px;padding:24px 20px 110px}
h1{font-size:24px;margin:0 0 4px}h2{font-size:18px;margin:0}p{margin:4px 0}.dim{opacity:.72;font-size:14px}
section{border-top:1px solid #8885;padding:18px 0}
.row{display:flex;flex-wrap:wrap;gap:12px;margin-top:12px}
label.c{width:150px;font-size:13px;cursor:pointer;border:3px solid transparent;border-radius:8px;padding:5px}
label.c:has(:checked){border-color:#1a73d9;background:#1a73d922}
label.c:focus-within{outline:2px solid #1a73d9;outline-offset:2px}
label.c img,.none{width:134px;height:134px;object-fit:cover;display:grid;place-items:center;background:#8883;border-radius:4px;margin-bottom:5px}
label.c input{position:absolute;opacity:0}
.flag{color:#b35c00;font-weight:600}@media(prefers-color-scheme:dark){.flag{color:#ffb35c}}
input[type=url]{width:min(460px,100%);padding:7px;margin-top:8px;font:inherit;font-size:14px}
.pv{display:none;gap:12px;align-items:center;margin-top:10px;max-width:460px;border:3px solid #1a73d9;background:#1a73d922;border-radius:8px;padding:8px}
.pv.on{display:flex}.pv.bad{border-color:#b35c00;background:none}.pv img{width:134px;height:134px;object-fit:contain;background:#8883;border-radius:4px}
.pv.bad img,.pv.wait img{display:none}section.pasted label.c:has(:checked){border-color:transparent;background:none}
footer{position:fixed;inset:auto 0 0 0;background:Canvas;border-top:1px solid #8886;padding:14px 20px;display:flex;gap:18px;align-items:center;justify-content:center}
.whole label.c img{object-fit:contain}
details{margin-top:8px;font-size:14px}summary{cursor:pointer}td,th{text-align:left;padding:2px 18px 2px 0;overflow-wrap:anywhere}
button{font:inherit;font-weight:600;padding:10px 22px;border:0;border-radius:6px;background:#1a73d9;color:#fff;cursor:pointer}button:disabled{opacity:.5}
"""
JS = """
const $=s=>[...document.querySelectorAll(s)],btn=document.getElementById('go'),msg=document.getElementById('msg');
function picks(){const o={};$('section[data-g]').forEach(s=>{const u=s.querySelector('[type=url]').value.trim(),
r=s.querySelector('input[type=radio]:checked');if(u&&!s.dataset.bad)o[s.dataset.g]=u;else if(r&&r.value!=='')o[s.dataset.g]=+r.value});return o}
function upd(){const n=Object.keys(picks()).length;msg.textContent=n+' of '+$('section[data-g]').length+' albums selected';btn.disabled=!n}
document.addEventListener('input',upd);upd();
$('section[data-g]').forEach(s=>{const inp=s.querySelector('[type=url]'),pv=s.querySelector('.pv'),im=pv.querySelector('img'),tx=pv.querySelector('span');let timer,n=0;
const show=(c,t)=>{pv.className='pv '+c;tx.textContent=t;s.classList.toggle('pasted',c.startsWith('on')&&!c.includes('bad'))};
inp.addEventListener('input',()=>{clearTimeout(timer);const id=++n,u=inp.value.trim();delete s.dataset.bad;
if(!u){show('','');return}show('on wait','Loading preview...');
timer=setTimeout(async()=>{let r,b;try{r=await fetch('/preview?t='+T+'&u='+encodeURIComponent(u));b=r.ok?await r.blob():await r.text()}catch(e){r={};b='Lost contact with the script. Check the command window.'}
if(id!==n)return;if(!r.ok){s.dataset.bad=1;show('on bad',b+' It will be ignored, and the choice above will be used.');upd();return}
im.onload=()=>show('on','This image will be used ('+im.naturalWidth+' x '+im.naturalHeight+'). Clear the box to go back to the choice above.');
im.src=URL.createObjectURL(b)},400)})});
btn.onclick=async()=>{btn.disabled=true;$('img').forEach(i=>i.loading='eager');document.removeEventListener('input',upd);
const r=await fetch('/apply?t='+T,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(picks())});
if(!r.ok){msg.textContent='Could not start. Check the command window.';return}
const t=setInterval(async()=>{let s;try{s=await(await fetch('/status?t='+T)).json()}catch(e){msg.textContent='The script has stopped. Check the command window for the result.';clearInterval(t);return}
msg.textContent=s.finished?(s.message||'Done. Covers added to '+s.songs+' songs, '+s.saved+' cover files saved.')+(s.errors.length?' '+s.errors.length+' errors, listed in the command window.':'')+' You can close this page.':'Working on '+(s.done+1)+' of '+s.total+': '+(s.current||'');
if(s.finished)clearInterval(t)},500)};
"""


def page(groups, problems, token):
    e = lambda s: html.escape(str(s), quote=True)
    order = sorted(range(len(groups)), key=lambda i: any(c["strong"] for c in groups[i]["candidates"]))
    out = []
    for i in order:
        g = groups[i]
        match, combine = "art" in g, "combine" in g
        need = f'{g["count"]} songs on {max(s["disc"] for s in g["combine"]["songs"])} discs' if combine else e(g["need"]) if match else (f'{len(g["files"])} of {g["count"]} songs need a cover' if g["files"]
                else "Songs already have covers; the folder needs a cover file")
        strong = next((k for k, c in enumerate(g["candidates"]) if c["strong"]), None)
        cards = []
        for k, c in enumerate(g["candidates"]):
            src = f"/img/{i}/{k}?t={token}" if "data" in c else c["thumb"]
            cards.append(f'<label class=c><input type=radio name=g{i} value={k}{" checked" if k == strong else ""}>'
                         f'<img loading=lazy referrerpolicy=no-referrer src="{e(src)}" alt=""><b>{e(c["album"])}</b><br>'
                         f'{e(c["artist"])}<br><span class=dim>{e(c["source"])}</span></label>')
        if combine and not cards:
            cards.append(f'<label class=c><input type=radio name=g{i} value=-1>'
                         '<span class=none>No cover</span>Combine without a cover</label>')
        cards.append(f'<label class=c><input type=radio name=g{i} value=""{" checked" if strong is None else ""}>'
                     + ("<span class=none>No change</span>Don't combine</label>" if combine else "")
                     + ('' if combine else '<span class=none>No change</span>Leave as is</label>' if match
                        else '<span class=none>No cover</span>Skip this album</label>'))
        note = "" if strong is not None else (
            '<p class=flag>There is more than one picture for this set. Pick the cover to use, or it will not be combined.</p>'
            if combine and g["candidates"] else
            '<p class=flag>These songs have no art. This set will not be combined unless you choose to.</p>' if combine else
            '<p class=flag>Most songs disagree with the cover file. Pick the right picture.</p>' if match else
            '<p class=flag>Not sure about this one. Pick a cover or paste one.</p>' if g["candidates"]
            else '<p class=flag>Nothing found. Paste an image address if you have one.</p>')
        words = " ".join(dict.fromkeys(x for x in (
            g["artist"], "" if combine else folder_name(g["folder"]), "" if not combine and folder_name(g["folder"]) else g["album"]) if x))
        look_up = "https://www.google.com/search?" + urllib.parse.urlencode({"udm": 2, "q": words + " album cover"})
        out.append(f'<section data-g={i}{" class=whole" if combine else ""}><h2>{e(g["album"])}</h2><p>{e(g["artist"]) or "Unknown artist"}</p>'
                   f'<p class=dim>{need} &middot; {e(g["folder"])}</p>{combine_summary(g) if combine else ""}{note}'
                   f'<div class=row>{"".join(cards)}</div>'
                   f'<p><a href="{e(look_up)}" target=_blank rel=noreferrer>Search Google Images for this album</a></p>'
                   f'<input type=url aria-label="Image address" placeholder="Or paste an image address ({"combines the set using that picture" if combine else "overrides the choice above"})">'
                   '<div class=pv role=status><img alt="Pasted cover"><span></span></div></section>')
    joining = any("combine" in g for g in groups)
    title = "Review discs to combine" if joining else "Review album covers"
    intro = ("Choose the cover for each combined album, or Don't combine to leave it alone." if joining else
             "Albums that need your decision are first. Confident matches are already selected.")
    bad = "" if not problems else (f"<section><h2>{'Left alone, for you to check' if joining else 'Files skipped'}</h2>" + "".join(
        f"<p class=dim>{e(p)}: {e(why)}</p>" for p, why in problems) + "</section>")
    return (f'<!DOCTYPE html><html lang=en><meta charset=utf-8><meta name=viewport content="width=device-width">'
            f'<title>{title}</title><style>{CSS}</style><h1>{title}</h1>'
            f'<p>{intro} '
            f'Nothing is written until you click {"Combine selected" if joining else "Apply"}.</p>{"".join(out)}{bad}'
            f'<footer><span id=msg role=status></span><button id=go>{"Combine selected" if joining else "Apply covers"}</button></footer>'
            f'<script>const T="{token}";{JS}</script></html>')


def make_server(groups, problems, log_path):
    token, state, lock = secrets.token_urlsafe(16), {"finished": False}, threading.Lock()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code, body, ctype="application/json"):
            body = body if isinstance(body, bytes) else body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def route(self):
            u = urllib.parse.urlparse(self.path)
            ok = urllib.parse.parse_qs(u.query).get("t", [""])[0] == token
            return u.path if ok else None

        def do_GET(self):
            path = self.route()
            m = re.fullmatch(r"/img/(\d+)/(\d+)", path or "")
            if path == "/":
                self.send(200, page(groups, problems, token), "text/html; charset=utf-8")
            elif path == "/preview":
                u = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("u", [""])[0]
                try:
                    data = fetch_pasted(u)
                    self.send(200, data, image_mime(data))
                except Exception as e:
                    self.send(400, str(e), "text/plain; charset=utf-8")
            elif path == "/status":
                done = state["finished"]
                self.send(200, json.dumps(state))
                if done:                     # the page has the result, so the script can end
                    quit_after(1)
            elif m:
                try:
                    data = groups[int(m[1])]["candidates"][int(m[2])]["data"]
                    self.send(200, data, image_mime(data))
                except (IndexError, KeyError):
                    self.send(404, "{}")
            else:
                self.send(404, "{}")

        def do_POST(self):
            if self.route() != "/apply":
                return self.send(404, "{}")
            choices = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            with lock:
                if "total" in state:
                    return self.send(409, "{}")
                state["total"], state["done"] = len(choices), 0
                state["songs"], state["saved"], state["errors"] = 0, 0, []
            joining = any("combine" in g for g in groups)
            print("\nCombining albums..." if joining else "\nApplying covers...")
            threading.Thread(target=work, args=(apply_combine if joining else apply_choices, choices)).start()
            self.send(200, "{}")

    def quit_after(seconds):
        t = threading.Timer(seconds, srv.shutdown)
        t.daemon = True
        t.start()

    def work(apply, choices):
        try:
            apply(groups, choices, state, log_path)
        finally:
            quit_after(15)                   # in case the page was closed and never asks for the result

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/?t={token}", state


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description="Find and embed missing album covers in MP3 files.")
    ap.add_argument("folder", nargs="?", help="music folder to scan, including subfolders")
    ap.add_argument("--undo", metavar="LOG", help="reverse an earlier run")
    ap.add_argument("--tidy", action="store_true",
                    help="rename cover images to cover.*, remove duplicates, collapse Album/Album folders")
    ap.add_argument("--match", action="store_true",
                    help="find songs whose embedded art differs from the folder's cover.* file")
    ap.add_argument("--combine", action="store_true",
                    help="join the discs of multi-disc sets into single albums")
    ap.add_argument("--onlynocover", action="store_true",
                    help="only look at folders that have no cover.* image file")
    a = ap.parse_args()
    if a.tidy + a.onlynocover + a.match + a.combine > 1:
        ap.error("use only one of --tidy, --onlynocover, --match and --combine at a time")
    if a.undo:
        return undo(a.undo)
    if not a.folder or not Path(a.folder).is_dir():
        ap.error("give the path of your music folder, in quotes")

    a.folder = os.path.abspath(a.folder)
    log_path = Path.cwd() / time.strftime("cover_fill_log_%Y%m%d_%H%M%S.json")
    if a.tidy:
        return tidy(a.folder, log_path)

    print("Scanning...")
    if a.combine:
        groups, problems = scan_combine(a.folder)
        print(f"{len(groups)} multi-disc sets can be combined.\n")
    elif a.match:
        groups, problems, total = scan_match(a.folder)
        print(f"{len(groups)} albums have songs that don't match their cover file.\n")
    else:
        groups, problems, total = scan(a.folder, a.onlynocover)
        print(f"{total} MP3s found. {len(groups)} albums "
          + ("are in folders with no cover file.\n" if a.onlynocover else "have songs with no cover.\n"))
    for p, why in problems:
        print(f"  {'LEFT ALONE' if a.combine else 'SKIPPED'} {p}: {why}")
    if not groups:
        return
    for i, g in enumerate([] if a.match or a.combine else groups, 1):
        print(f"[{i}/{len(groups)}] {g['artist']} - {g['album']} ... ", end="", flush=True)
        if any(c["strong"] for c in g["candidates"]):
            print("using your own cover")
            continue
        found, g["errors"] = find_candidates(g["album"], g["artist"], g["titles"], folder_name(g["folder"]))
        g["candidates"] = found + g["candidates"]
        print("found" if any(c["strong"] for c in g["candidates"]) else
              "needs your review" if g["candidates"] else "nothing found",
              *(f"({x})" for x in g["errors"]))

    srv, url, _ = make_server(groups, problems, log_path)
    print(f"\nOpening the review page. If it doesn't open, go to:\n  {url}\n"
          "Keep this window open. The script ends by itself when the changes are done.\n"
          "To quit without changing anything, press Ctrl+C.")
    webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    srv.server_close()


if __name__ == "__main__":
    main()
