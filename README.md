# cover_fill

Finds and embeds missing album covers in a folder of MP3s. It searches Deezer and iTunes, shows every proposed cover on one local web page for review, and applies the ones you approve.

Written because Windows Media Player's "Update album info online" stopped working in December 2025.

## Setup

Requires Python 3.9 or later.

```
py -m pip install mutagen pillow
```

## Use

Back up your music first. Quote any path that contains spaces.

```
py cover_fill.py --tidy "C:\path\to\Music"
py cover_fill.py "C:\path\to\Music"
```

| Command | What it does |
|---|---|
| `py cover_fill.py "folder"` | Finds albums with songs that have no embedded cover, then opens the review page |
| `py cover_fill.py --onlynocover "folder"` | Same, but only looks at folders with no `cover.*` image file, even if the songs already have art |
| `py cover_fill.py --match "folder"` | Finds songs whose embedded art is missing or differs from the folder's `cover.*` file, and lets you choose which picture is right |
| `py cover_fill.py --tidy "folder"` | Renames cover images (`Folder.jpg`, `AlbumArt_*.jpg` and so on) to `cover.*`, sets duplicates aside, and collapses `Album\Album` folders into one |
| `py cover_fill.py --undo cover_fill_log_XXXX.json` | Reverses an earlier run |

All subfolders are included. Run `--tidy` before the others.

## How it finds covers

It searches by album and artist first. If that isn't conclusive, it searches by the song titles and folder name, then compares song lists to find the album that really contains those songs. The review page shows how many songs matched. Each album also has a link to a Google Images search.

## What it changes

- Nothing, until you click **Apply covers** or type `yes` to a tidy.
- It adds covers only to MP3s that have none, and leaves all other tags alone.
- `--match` is the exception: it replaces the art in songs that differ from the picture you choose. If you choose the songs' own art, it replaces the `cover` file too.
- It saves a `cover.jpg` or `cover.png` in the album folder if there's no `cover` image of any type. A `.jpg` or `.png` cover file under 300 pixels is replaced if you choose a better image.
- Tidy collapses a folder only when it holds nothing but a folder of the same name. An artist folder with a self-titled album, such as `Boston\Boston`, is left alone.
- Tidy moves duplicates to a `cover_fill_removed_...` folder rather than deleting them.

Logs and removed files are written to the folder you run the command from. Undo needs both, so keep them until you're happy with the result. If you did several runs, undo the most recent first.

Each change is logged just before it's made, so a run that was interrupted can still be undone. Undo leaves alone any cover file or song art that you changed after the run, and lists it. Logs from older versions of the script can't show whether a cover file was changed, so undo moves those cover files to the `cover_fill_removed_...` folder instead of deleting them.

## Limits

- MP3 only. `--tidy` also handles folders of other audio formats.
- A folder with songs from more than one album never gets a `cover` file.
- Some websites refuse downloads from scripts. If a pasted image address fails, save the image as `cover.jpg` in the album's folder and run the script again.

## Privacy

Music files never leave the computer. Only artist, album, folder and song names are sent to Deezer and iTunes. The review page is served from `127.0.0.1` and can't be reached from other machines.
