# Fotofold

A small tool I built for my own use, to sort my photos when I back them up.

You give it a folder full of photos and videos, for example from your phone. It copies them into a tidy library: one folder per year, plus folders for trips, day trips and events. It works out where and when each photo was taken from the photo itself, and it runs fully offline. Your original files are only copied, never moved or changed.

```
DEC 2026/                    your photos, as they came off the phone (never changed)
DEC 2026_folded/             the sorted copy, made next to it
  2025/                      photos taken at home that year
    videos/  screenshots/  messenger/
    salzburg_2025-08-02/     a day trip
    event_2025-06-14/        a day at home with lots of photos (a party)
  mallorca_2025/             a trip
  barcelona_2025/
  _unsorted/                 no date found
  _review/                   possible duplicates, for you to check
```

## Features

- **Year, trip and event folders**, based on each photo's date and GPS. Trips are named after the place, using place data that comes with the tool.
- **A preview before anything is copied.** You can rename, merge or split trips there, or say one isn't a trip.
- **Duplicates.**
  - Exact copies are skipped.
  - Resized or recompressed copies and burst shots go to `_review/`, with a side-by-side comparison image.
  - Go through them with `/review`. Anything you delete goes to the Trash.
- **Screenshots, messenger files** (WhatsApp, Telegram, Signal) **and videos** get their own folders. Live Photos stay together.
- **Change trips later.** Rename, merge or split trips that are already sorted, or put a trip back into its year folder (`/untrip`). Fotofold remembers that, so the next sort doesn't make it a trip again.
- **Safe to stop.**
  - `/undo` takes back the last sort or trip change.
  - If copying stops (full drive, unplugged drive, Ctrl-C), `/resume` carries on where it stopped.
- **A web version.** `/web` shows the preview or your library in your browser, with your photos: rename, merge and split trips (or click *not a trip*), copy, and go through duplicates on their own tab.
- **Delete on the page.** Hover a photo and click ✕, or click *delete* on a folder. In the preview it just isn't copied (your originals stay, and *Bring them back* undoes it); in your library it goes to the Trash.
- **Fast on Mac drives (APFS).** Copies on the same drive take no extra space.

## Setup

Fotofold is made for macOS. You need:

- **Python 3.11 or newer.** The `python3` that comes with macOS is too old; get a newer one from [python.org](https://www.python.org) or with `brew install python`.
- **exiftool**, which reads the dates and GPS positions:

  ```bash
  brew install exiftool
  ```

Then download or clone this repository, and in its folder run:

```bash
python3 -m pip install .
```

Start it with:

```bash
photosorter
```

First, tell it where home is: photos taken at home go into the year folder instead of a trip. Add one or more homes:

```
/home add Berlin
```

## Using it

1. Drag a folder into the terminal window (or type `/sort <folder>`). Fotofold scans it and shows a preview of where everything will go, with **From** (your folder) and **Into** (where the sorted copies go).
2. Change trips in the preview if you like: `/rename 2 ibiza`, `/merge 2 3 spain`, `/split 2 2025-07-20` or `/untrip 2`.
3. Type `/go` to copy.

Prefer clicking? `cd` into the folder with the photos, start `photosorter` there and type `/web` (or type `/web` in the preview). The preview opens in your browser, with your photos. Started somewhere without photos, `/web` shows your library instead: your trips and the duplicates (each on its own tab) and Undo. Ctrl-C in the terminal, or **Back to terminal** on the page, closes it. It runs only on your own computer.

**Where the copies go.** The first time, into a new folder next to the one you sort: `DEC 2026` → `DEC 2026_folded`. That's your library from then on. When you sort another folder later, Fotofold asks: a new `<folder>_folded` next to it, or add to your library? Adding means one archive: photos you already have are skipped, and new photos from a trip you already have join that trip's folder. Sorting the same folder again only copies what's new.

**Combine sorted folders.** `/merge <folder>` adds everything in another `_folded` folder to your library: photos you already have are skipped, the rest join your years and trips, and trips keep their names. The other folder isn't changed; delete it yourself once you've checked. `/undo` takes the merge back.

Starting Fotofold inside a `_folded` folder (or `/library <folder>`) opens that one as your library.

| Command | What it does |
|---|---|
| `/sort <folder>` | Sort a folder (or just drag it in) |
| `/review` | Go through possible duplicates: keep or delete |
| `/restore <n\|all>` | Sort what's left in a review group into the right folders |
| `/trips` | List the trips in your library |
| `/rename`, `/merge`, `/split` | Change trips, in the preview or afterwards |
| `/untrip` | Not a trip: its photos go into the year folder, and later sorts remember it |
| `/merge <folder>` | Add another sorted folder to your library |
| `/library [folder]` | Show your library, or switch to another sorted folder |
| `/undo` | Undo the last sort or trip change |
| `/resume` | Finish a sort that stopped partway |
| `/web` | The preview or your library in your browser, with your photos |
| `/stats` | Overview of your library |
| `/reindex` | Add photos you put in the library by hand |
| `/settings`, `/set <name> <value>` | Show or change settings |
| `/home`, `/alias` | Homes, and names for places |
| `/help`, `/quit` | All commands, leave |

## Settings

See them with `/settings` and change them with `/set <name> <value>`, e.g. `/set trip_min_days 2`. They're saved in `~/.config/photosorter/settings.toml`.

| Setting | Default | What it does |
|---|---|---|
| `output_folder` | none | Your library (set when you sort, or with `/library`) |
| `trip_min_days` | 3 | Days away in a row for a trip folder |
| `trip_max_gap_days` | 3 | Days without photos that end a trip |
| `day_trip_min_photos` | 10 | Photos a shorter outing needs for its own folder inside the year |
| `split_trips_by_region` | on | Split a trip when you stayed `trip_min_days` in two regions (e.g. Mallorca, then Barcelona) |
| `event_min_photos` | 30 | Photos in one day at home for an event folder (0 = off) |
| `trips_inside_year` | off | Put trip folders inside the year folder |
| `videos_separate_in_year` | on | Videos in a `videos` folder inside the year |
| `videos_separate_in_trips` | off | Videos in a `videos` folder inside trips |
| `screenshots_folder` | on | Screenshots in a `screenshots` folder |
| `messenger_folder` | on | WhatsApp, Telegram and Signal files in a `messenger` folder |
| `rename_by_date` | off | Rename copies to their date, like `2025-07-14_15-32-10.jpg` |
| `skip_identical_copies` | on | Skip exact copies of the same file |
| `find_similar_shots` | on | Also put burst shots in review |
| `similar_shot_seconds` | 10 | Max seconds between burst shots |

**Homes:** `/home add <city> [radius km]` (40 km by default), `/home remove <name>`.

**Place names:** `/alias <place> = <name>` names trips differently, e.g. `/alias Balearic Islands = Mallorca`.

## License

MIT, see [LICENSE](LICENSE).

The place names (the files in `photosorter/data/` except `web.html`) come from [GeoNames](https://www.geonames.org) and are licensed under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/), not MIT.
