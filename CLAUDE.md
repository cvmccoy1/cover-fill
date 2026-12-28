# CLAUDE.md

`cover_fill.py` finds and embeds missing album covers in a folder of MP3s, and tidies cover files and nested folders. It's a single-file Python script run by hand on Windows, against a real, personal music library. User-facing documentation is in `README.md`.

## Commands

```
py -m pip install mutagen pillow
py cover_fill.py --tidy "folder"           preview, then type yes
py cover_fill.py "folder"                  search, review in browser, apply
py cover_fill.py --onlynocover "folder"    only folders with no cover.* file
py cover_fill.py --match "folder"          songs whose art differs from cover.*
py cover_fill.py --combine "folder"        join multi-disc sets, review in browser
py cover_fill.py --undo cover_fill_log_XXXX.json
```

There is no build step, linter config or test suite in the repo.

## Rules that must hold

These protect the user's files. Don't weaken them without asking.

- **Never run the script on the real music library to test a change.** Build a small sample folder in a temp directory.
- **Nothing is written before approval:** Apply (or Combine selected) on the review page, or `yes` for `--tidy`.
- **Never delete a user's file.** Use `set_aside()`, which moves it to `cover_fill_removed_<time>` beside the log.
- **Every change is logged and reversible.** A new kind of change needs a log entry, handling in `undo()`, and a check that undo restores the original state. Log it with `Log.add()` *before* making the change, so an interrupted run can be undone; `undo()` must skip logged changes that never happened, and must still read logs from older versions.
- **Never replace embedded art, except in `--match` and `--combine`.** Never change any tag other than the picture, except that `--combine` changes album, album artist, track and disc numbers.
- **Keep each file's ID3 version.** Load tags with `open_tags()`, which uses `translate=False`, and save with the version it returns. Plain `ID3(path).save()` converts v2.3 tags to v2.4.
- **A folder with songs from more than one album never gets a `cover` file.**
- **When unsure, don't guess.** Leave the item alone and list it, or show it unselected on the review page.

## How it works

One file, in the order of its section comments:

| Section | Purpose |
|---|---|
| network | `http_get()` is the only function that goes online. `fetch_pasted()` handles pasted image addresses |
| matching | `find_candidates()` searches by album and artist, then by song titles, comparing song lists in `verify()` |
| files | `scan()` finds albums needing covers. `embed()` writes the picture and checks that it saved |
| apply / undo | `apply_choices()` runs in a thread and writes the log. `undo()` reverses a log |
| tidy | `plan_tidy()` and `plan_folders()` only plan. `run_tidy()` makes the changes |
| compare | `scan_match()` compares song art with the folder's `cover.*` |
| combine | `scan_combine()` and `plan_set()` only plan, raising `Unclear` for a set to leave alone. `combine_set()` makes the changes as an ordered list of logged `steps`, and `undo_steps()` reverses them, also when a set fails partway. `Song` handles MP3 and M4A tags alike |
| review page | `page()` builds the HTML. `make_server()` serves it on `127.0.0.1` with a random token |

Each album is a "group" dict: `folder`, `files` (songs to change), `count`, `album`, `artist`, `candidates`, `single` (one album in the folder), `errors`. `--match` groups also have `art` and `need`; the presence of `art` is what marks a group as a match group. `--combine` groups have `combine` instead, holding the plan.

Each candidate has `album`, `artist`, `source` and `strong`, plus either `data` (image bytes from the user's files) or `url` and `thumb` (online). `strong` means preselected on the page.

## Things that are easy to break

- **Tidy order:** images are handled before folders are collapsed, because the image plan uses the original paths. `undo()` reverses that, restoring folders first.
- **Self-titled albums:** `Boston\Boston` may be Artist\Album, which Plex needs. `plan_folders()` checks the artist tag before collapsing, except for names ending in a disc label, which can't be artists.
- **`same_picture()` thresholds** are shared by `--tidy` and `--match`. The maximum-difference test is there for mostly black covers.
- **iTunes is limited** to roughly 20 searches a minute, so `get_json()` spaces out the calls. Deezer is tried first because it's faster. Neither needs a key.
- **`JS` and `CSS` are plain strings** inserted into an f-string by `page()`. Don't turn them into f-strings; their braces would break.
- **Escape text from tags, file names and search results** with `html.escape` in `page()`.
- **Windows:** old Media Player marks its images hidden and system, so `move()` clears that first. Paths can contain spaces and apostrophes, and the library may be on a network drive.

## Testing a change

Make short MP3s with `ffmpeg -f lavfi -i sine=d=1`, tag them with mutagen, and replace `cover_fill.http_get` with a fake so nothing goes online. Cover at least:

- ID3 v2.3, v2.4 and untagged files, and a non-MP3 file named `.mp3`
- other tags, and the audio itself, unchanged after saving
- answering `no`, which must change nothing
- undo, which must restore every file and folder

## Known limits

- MP3 only for embedding, except that `--combine` also handles M4A. `--tidy` also handles folders of other audio formats.
- The song-title search is slow and, in real use, did not noticeably improve results. The cause hasn't been diagnosed. Look at real failing albums before changing it further.

## Conventions

- Only `mutagen` and `pillow` beyond the standard library. Keep it a single file.
- Messages are in plain language for a non-programmer.
- Update `README.md` when an option or behavior changes.
- Never commit `cover_fill_log_*.json` or `cover_fill_removed_*`. They hold personal folder paths and copyrighted artwork.
