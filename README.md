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
| `py cover_fill.py --combine "folder"` | Joins the discs of multi-disc sets into single albums, after you choose each cover on the review page |
| `py cover_fill.py --undo cover_fill_log_XXXX.json` | Reverses an earlier run |

All subfolders are included. Run `--tidy` before the others.

After you click **Apply covers** or **Combine selected**, the script ends by itself when the changes are done. To quit from the review page without changing anything, press Ctrl+C in the command window.

## How it finds covers

It searches by album and artist first. If that isn't conclusive, it searches by the song titles and folder name, then compares song lists to find the album that really contains those songs. The review page shows how many songs matched. Each album also has a link to a Google Images search.

## Combining multi-disc sets

`--combine` finds two kinds of set:

- one folder with songs from every disc, named like `1-01 Song` and `2-01 Song`
- a folder for each disc, side by side, with names ending in `Disc 1`, `[Disc 2]`, `CD 2` and so on. Letters (`Disc A` to `Disc H`), Roman numerals (`Disc I` to `Disc X`) and words (`Disc One` to `Disc Ten`) work too, and the review page shows them as numbers

The review page shows each set's new album name, folder name, file names and track numbers, with the art from every disc. If the discs' art looks the same, a picture is already selected. Otherwise the set is left alone unless you pick one. Choose **Don't combine** to keep a set as it is.

For each set you combine:

- Songs on later discs are numbered on from the disc before, in both the file name and the track number. Folders for later discs are merged into the first one, which loses its disc label.
- `Disc 1` and similar labels are removed from the end of the album and album artist tags, and the disc number tag is removed.
- The picture you choose becomes the folder's `cover` file and the front cover in every song. Other cover images, and Windows files such as `Thumbs.db` in the later discs' folders, are moved to the `cover_fill_removed_...` folder.

`Vol. 1` and `Volume 2` don't count as discs. A set is listed and left alone if anything is unclear: a disc is missing, songs aren't numbered or don't match their track tags, album names differ, a later disc's folder holds other files, or a folder with the combined name already exists. If a set can't be finished, the script puts it back as it was.

## What it changes

- Nothing, until you click **Apply covers** or **Combine selected**, or type `yes` to a tidy.
- Except with `--match` and `--combine`, it adds covers only to MP3s that have none, and leaves all other tags alone.
- `--match` replaces the art in songs that differ from the picture you choose. If you choose the songs' own art, it replaces the `cover` file too.
- It saves a `cover.jpg` or `cover.png` in the album folder if there's no `cover` image of any type. A `.jpg` or `.png` cover file under 300 pixels is replaced if you choose a better image.
- Tidy collapses a folder only when it holds nothing but a folder of the same name. An artist folder with a self-titled album, such as `Boston\Boston`, is left alone. A name ending in a disc label, such as `Greatest Hits CD 1`, is never taken for an artist.
- Tidy moves duplicates to a `cover_fill_removed_...` folder rather than deleting them.

Logs and removed files are written to the folder you run the command from. Undo needs both, so keep them until you're happy with the result. If you did several runs, undo the most recent first.

Each change is logged just before it's made, so a run that was interrupted can still be undone. Undo leaves alone any cover file or song art that you changed after the run, and lists it. Logs from older versions of the script can't show whether a cover file was changed, so undo moves those cover files to the `cover_fill_removed_...` folder instead of deleting them.

## Limits

- MP3 only, except that `--combine` also handles M4A, and `--tidy` handles folders of other audio formats.
- A folder with songs from more than one album never gets a `cover` file.
- Some websites refuse downloads from scripts. If a pasted image address fails, save the image as `cover.jpg` in the album's folder and run the script again.

## Privacy

Music files never leave the computer. Only artist, album, folder and song names are sent to Deezer and iTunes. The review page is served from `127.0.0.1` and can't be reached from other machines.
