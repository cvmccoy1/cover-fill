#!/usr/bin/env python3
"""cover_fill.py - find and embed missing album covers in MP3 files.

    py -m pip install mutagen pillow
    py cover_fill.py --tidy "C:\\path\\to\\Music"   rename cover files to cover.*, remove extras
    py cover_fill.py "C:\\path\\to\\Music"          search, review in browser, apply
    py cover_fill.py --onlynocover "C:\\path\\to\\Music"   same, but only folders with no cover.* file
    py cover_fill.py --match "C:\\path\\to\\Music"  find songs whose art differs from the cover.* file
    py cover_fill.py --undo cover_fill_log_XXXX.json  reverse a run

Neither step changes anything until you approve it.
Only MP3s with NO embedded cover are changed, except by --match, which can
replace art you tell it to. No other tags are ever changed.
cover.jpg/.png is also saved in the album folder if there isn't one already.
Covers come from the public Deezer and iTunes search services; the only thing
sent to them is the artist and album text.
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
    from mutagen.id3 import APIC, ID3, ID3NoHeaderError
    from mutagen import File as AudioFile
    from mutagen.mp3 import MP3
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


def search_deezer(q):
    url = "https://api.deezer.com/search/album?" + urllib.parse.urlencode({"q": q, "limit": 10})
    for r in json.loads(http_get(url)).get("data", []):
        if r.get("cover_xl"):
            yield {"album": r.get("title", ""), "artist": r.get("artist", {}).get("name", ""),
                   "thumb": r.get("cover_medium") or r["cover_xl"], "url": r["cover_xl"],
                   "source": "Deezer"}


def search_itunes(q):
    global _last_itunes
    wait = ITUNES_GAP - (time.monotonic() - _last_itunes)
    if _last_itunes and wait > 0:
        time.sleep(wait)
    _last_itunes = time.monotonic()
    url = "https://itunes.apple.com/search?" + urllib.parse.urlencode(
        {"term": q, "entity": "album", "limit": 10, "country": "US"})
    for r in json.loads(http_get(url)).get("results", []):
        art = r.get("artworkUrl100")
        if art:
            yield {"album": r.get("collectionName", ""), "artist": r.get("artistName", ""),
                   "thumb": art.replace("100x100", "250x250"),
                   "url": art.replace("100x100", "800x800"), "source": "iTunes"}


def find_candidates(album, artist):
    """Return (best candidates first, list of service errors)."""
    found, errors, seen = [], [], set()
    short = strip_extras(album)
    for name, fn in (("Deezer", search_deezer), ("iTunes", search_itunes)):
        queries = [f"{artist} {short}".strip()]
        if artist:
            queries.append(short)
        for q in queries:
            try:
                results = list(fn(q))
            except Exception as e:
                errors.append(f"{name}: {e}")
                break
            for c in results:
                if c["url"] in seen:
                    continue
                seen.add(c["url"])
                al, ar = album_score(album, c["album"]), artist_score(artist, c["artist"])
                c["score"] = 0.65 * al + 0.35 * ar
                c["strong"] = al >= STRONG and ar >= 0.7
                if al >= 0.5:
                    found.append(c)
            if any(c["strong"] for c in found):
                break
        if any(c["strong"] for c in found):
            break
    found.sort(key=lambda c: (c["strong"], c["score"]), reverse=True)
    return found[:5], errors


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


def embed(path, data, mime, replace=False):
    """Add a front cover, or swap it if replace. Returns (changed, old frame)."""
    tags, major = open_tags(path)
    old = front(tags)
    if old is not None:
        if not replace:
            return False, None
        for key in [k for k, v in tags.items() if v is old]:
            del tags[key]
    tags.add(APIC(encoding=0, mime=mime, type=3, desc="", data=data))
    tags.save(path, v2_version=major)
    now = front(ID3(path))
    if now is None or now.data != data:
        raise OSError("cover did not save")
    return True, old


# ---------- apply / undo ----------
def apply_choices(groups, choices, state, log_path):
    log = {"files": [], "covers": [], "moves": [], "replaced": []}
    state.update(total=len(choices), done=0, songs=0, saved=0, errors=[], finished=False)
    for gid, choice in choices.items():
        g = groups[int(gid)]
        state["current"] = g["album"]
        try:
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
                try:
                    changed, old_art = embed(p, data, mime, replace=match)
                    if old_art is not None:
                        log["replaced"].append(save_art(p, old_art, log_path))
                    elif changed:
                        log["files"].append(str(p))
                    state["songs"] += changed
                except Exception as e:
                    state["errors"].append(f"{p}: {e}")
            if g["single"]:
                # a low-quality cover file gives way to the better one just chosen
                old = next((c for c in g["candidates"] if "is_file" in c), None)
                if old and data != old["data"] and (match or not old["strong"]):
                    set_aside(old["is_file"], log_path, log)
                have = {n.lower() for n in os.listdir(g["folder"])}
                if not have & {"cover.jpg", "cover.jpeg", "cover.png"}:
                    out = Path(g["folder"], "cover.png" if mime == "image/png" else "cover.jpg")
                    out.write_bytes(data)
                    log["covers"].append(str(out))
                    state["saved"] += 1
        except Exception as e:
            state["errors"].append(f"{g['album']}: {e}")
        state["done"] += 1
        log_path.write_text(json.dumps(log, indent=1), encoding="utf-8")
        print(f"  [{state['done']}/{state['total']}] {g['album']}")
    state["finished"] = True
    print(f"\nDone: covers added to {state['songs']} songs, {state['saved']} cover files saved. {len(state['errors'])} errors.")
    for e in state["errors"]:
        print("  ERROR", e)
    print(f"Undo log: {log_path}\nYou can close this window.")


def save_art(song, frame, log_path):
    """Keep replaced art so --undo can restore it."""
    base = log_path.with_name(log_path.stem.replace("_log_", "_removed_")) / "song art"
    base.mkdir(parents=True, exist_ok=True)
    out = base / (hashlib.sha1(frame.data).hexdigest()[:16] + ".img")
    if not out.exists():
        out.write_bytes(frame.data)
    return [str(song), str(out), frame.mime, int(frame.type), frame.desc]


def undo(log_file):
    log = json.loads(Path(log_file).read_text(encoding="utf-8"))
    moves = log.get("moves", [])
    n = 0
    for f in log["files"]:
        try:
            t = ID3(f, translate=False)
            t.delall("APIC")
            t.save(f, v2_version=t.version[1])
            n += 1
        except Exception as e:
            print("  ERROR", f, e)
    for f in log["covers"]:
        Path(f).unlink(missing_ok=True)
    for f, img, mime, kind, desc in log.get("replaced", []):
        try:
            t, major = open_tags(f)
            now = front(t)
            for key in [k for k, v in t.items() if v is now]:
                del t[key]
            t.add(APIC(encoding=0 if desc.isascii() else 1, mime=mime, type=kind, desc=desc,
                       data=Path(img).read_bytes()))
            t.save(f, v2_version=major)
        except Exception as e:
            print("  ERROR", f, e)
    if log.get("replaced"):
        print(f"Restored the original art in {len(log['replaced'])} songs.")
    back = 0
    for src, dst, attrs in reversed(moves):
        try:
            if Path(src).exists() and not os.path.samefile(src, dst):
                raise FileExistsError(f"{src} already exists")
            shutil.move(dst, src)
            set_attrs(src, attrs)
            back += 1
        except Exception as e:
            print("  ERROR", e)
    print(f"Removed covers from {n} songs and {len(log['covers'])} folders. Put back {back} image files.")


# ---------- tidy image files ----------
def get_attrs(path):
    return getattr(os.stat(path), "st_file_attributes", None)


def set_attrs(path, attrs):
    """Windows only. Old Media Player marks its images hidden + system."""
    if os.name == "nt" and attrs:
        import ctypes
        ctypes.windll.kernel32.SetFileAttributesW(str(path), attrs)


def move(src, dst, log):
    attrs = get_attrs(src)
    Path(dst).parent.mkdir(parents=True, exist_ok=True)
    set_attrs(src, 0x80)          # normal: visible and writable
    shutil.move(str(src), str(dst))
    log["moves"].append([str(src), str(dst), attrs])


def set_aside(path, log_path, log):
    """Move a file into the removed-files folder next to the log."""
    path = Path(path)
    base = log_path.with_name(log_path.stem.replace("_log_", "_removed_"))
    dst = base / path.parent.relative_to(path.anchor) / path.name
    k = 1
    while dst.exists():
        dst, k = dst.with_name(f"{path.stem}_{k}{path.suffix}"), k + 1
    move(path, dst, log)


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


def run_tidy(plans, log_path):
    log, errors = {"files": [], "covers": [], "moves": []}, 0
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
        log_path.write_text(json.dumps(log, indent=1), encoding="utf-8")
    return log, errors


def tidy(root, log_path):
    print("Looking at image files...\n")
    plans, notes = plan_tidy(root)
    for p in plans:
        k = p["keep"]
        print(p["folder"])
        verb = "keep  " if k["path"] == p["target"] else "rename"
        print(f"   {verb} {k['path'].name} ({k['size'][0]} x {k['size'][1]})"
              + ("" if k["path"] == p["target"] else f"  ->  {p['target'].name}"))
        for x in p["extra"]:
            print(f"   remove {x['path'].name} ({x['size'][0]} x {x['size'][1]})")
    if notes:
        print("\nLEFT ALONE, for you to check:")
        for folder, why in notes:
            print(f"  {folder}\n     {why}")
    if not plans:
        return print("\nNothing to tidy.")
    extra = sum(len(p["extra"]) for p in plans)
    ren = sum(p["keep"]["path"] != p["target"] for p in plans)
    print(f"\n{ren} files to rename and {extra} duplicates to remove, in {len(plans)} folders.")
    if input("Type yes to go ahead: ").strip().lower() != "yes":
        return print("Nothing was changed.")
    log, errors = run_tidy(plans, log_path)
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
btn.onclick=async()=>{btn.disabled=true;document.removeEventListener('input',upd);
const r=await fetch('/apply?t='+T,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(picks())});
if(!r.ok){msg.textContent='Could not start. Check the command window.';return}
const t=setInterval(async()=>{let s;try{s=await(await fetch('/status?t='+T)).json()}catch(e){msg.textContent='Lost contact with the script. Check the command window.';clearInterval(t);return}
msg.textContent=s.finished?'Done. Covers added to '+s.songs+' songs, '+s.saved+' cover files saved.'+(s.errors.length?' '+s.errors.length+' errors, listed in the command window.':''):'Working on '+(s.done+1)+' of '+s.total+': '+(s.current||'');
if(s.finished)clearInterval(t)},500)};
"""


def page(groups, problems, token):
    e = lambda s: html.escape(str(s), quote=True)
    order = sorted(range(len(groups)), key=lambda i: any(c["strong"] for c in groups[i]["candidates"]))
    out = []
    for i in order:
        g = groups[i]
        match = "art" in g
        need = e(g["need"]) if match else (f'{len(g["files"])} of {g["count"]} songs need a cover' if g["files"]
                else "Songs already have covers; the folder needs a cover file")
        strong = next((k for k, c in enumerate(g["candidates"]) if c["strong"]), None)
        cards = []
        for k, c in enumerate(g["candidates"]):
            src = f"/img/{i}/{k}?t={token}" if "data" in c else c["thumb"]
            cards.append(f'<label class=c><input type=radio name=g{i} value={k}{" checked" if k == strong else ""}>'
                         f'<img loading=lazy referrerpolicy=no-referrer src="{e(src)}" alt=""><b>{e(c["album"])}</b><br>'
                         f'{e(c["artist"])}<br><span class=dim>{e(c["source"])}</span></label>')
        cards.append(f'<label class=c><input type=radio name=g{i} value=""{" checked" if strong is None else ""}>'
                     + ('<span class=none>No change</span>Leave as is</label>' if match
                        else '<span class=none>No cover</span>Skip this album</label>'))
        note = "" if strong is not None else (
            '<p class=flag>Most songs disagree with the cover file. Pick the right picture.</p>' if match else
            '<p class=flag>Not sure about this one. Pick a cover or paste one.</p>' if g["candidates"]
            else '<p class=flag>Nothing found. Paste an image address if you have one.</p>')
        out.append(f'<section data-g={i}><h2>{e(g["album"])}</h2><p>{e(g["artist"]) or "Unknown artist"}</p>'
                   f'<p class=dim>{need} &middot; {e(g["folder"])}</p>{note}'
                   f'<div class=row>{"".join(cards)}</div>'
                   f'<input type=url aria-label="Image address" placeholder="Or paste an image address (overrides the choice above)">'
                   '<div class=pv role=status><img alt="Pasted cover"><span></span></div></section>')
    bad = "" if not problems else ("<section><h2>Files skipped</h2>" + "".join(
        f"<p class=dim>{e(p)}: {e(why)}</p>" for p, why in problems) + "</section>")
    return (f'<!DOCTYPE html><html lang=en><meta charset=utf-8><meta name=viewport content="width=device-width">'
            f'<title>Review album covers</title><style>{CSS}</style><h1>Review album covers</h1>'
            f'<p>Albums that need your decision are first. Confident matches are already selected. '
            f'Nothing is written until you click Apply.</p>{"".join(out)}{bad}'
            f'<footer><span id=msg role=status></span><button id=go>Apply covers</button></footer>'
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
                self.send(200, json.dumps(state))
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
            print("\nApplying covers...")
            threading.Thread(target=apply_choices, args=(groups, choices, state, log_path)).start()
            self.send(200, "{}")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/?t={token}", state


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description="Find and embed missing album covers in MP3 files.")
    ap.add_argument("folder", nargs="?", help="music folder to scan, including subfolders")
    ap.add_argument("--undo", metavar="LOG", help="reverse an earlier run")
    ap.add_argument("--tidy", action="store_true",
                    help="rename cover images to cover.* and remove duplicates")
    ap.add_argument("--match", action="store_true",
                    help="find songs whose embedded art differs from the folder's cover.* file")
    ap.add_argument("--onlynocover", action="store_true",
                    help="only look at folders that have no cover.* image file")
    a = ap.parse_args()
    if a.tidy + a.onlynocover + a.match > 1:
        ap.error("use only one of --tidy, --onlynocover and --match at a time")
    if a.undo:
        return undo(a.undo)
    if not a.folder or not Path(a.folder).is_dir():
        ap.error("give the path of your music folder, in quotes")

    a.folder = os.path.abspath(a.folder)
    log_path = Path.cwd() / time.strftime("cover_fill_log_%Y%m%d_%H%M%S.json")
    if a.tidy:
        return tidy(a.folder, log_path)

    print("Scanning...")
    if a.match:
        groups, problems, total = scan_match(a.folder)
        print(f"{len(groups)} albums have songs that don't match their cover file.\n")
    else:
        groups, problems, total = scan(a.folder, a.onlynocover)
        print(f"{total} MP3s found. {len(groups)} albums "
          + ("are in folders with no cover file.\n" if a.onlynocover else "have songs with no cover.\n"))
    for p, why in problems:
        print(f"  SKIPPED {p}: {why}")
    if not groups:
        return
    for i, g in enumerate([] if a.match else groups, 1):
        print(f"[{i}/{len(groups)}] {g['artist']} - {g['album']} ... ", end="", flush=True)
        if any(c["strong"] for c in g["candidates"]):
            print("using your own cover")
            continue
        found, g["errors"] = find_candidates(g["album"], g["artist"])
        g["candidates"] = found + g["candidates"]
        print("found" if any(c["strong"] for c in g["candidates"]) else
              "needs your review" if g["candidates"] else "nothing found",
              *(f"({x})" for x in g["errors"]))

    srv, url, _ = make_server(groups, problems, log_path)
    print(f"\nOpening the review page. If it doesn't open, go to:\n  {url}\n"
          "Keep this window open until you finish. Press Ctrl+C to quit.")
    webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
