# bin

Operator scripts that are run by hand or by a launch agent. Each is a single
file. None contains a personal path or catalog ID: machine paths are read from
a Git-ignored `*.private.json` beside the script, or passed as arguments.

| Script | Purpose | Run by |
|---|---|---|
| `sp_dedupe.py` | Share identical Smart Previews between Classic and Lightroom (Cloud) on disk | hand, after each sync batch |
| `lrc16_watcher.py` | Reapply the Lightroom Classic 16.x runtime fixes after each Classic launch and after they expire | launch agent, every 30 s |
| `lrc16_click_once.py` | Apply the Classic 16.x fixes once, now, and print the receipts | hand |
| `bestshots_export_meta.py`, `bestshots_embed.py`, `bestshots_score.py`, `bestshots_sync.sh` | Rank a catalog's photos and build best-of lists | hand |

Related code elsewhere in this repository: `classic/lrc16/` builds the
Scripts-menu installer that `lrc16_watcher.py` clicks; `cloud/scripts/` holds
the Lightroom (Cloud) index tools.

## sp_dedupe.py: share Smart Previews between Classic and Lightroom (Cloud)

When Classic syncs photos and Lightroom (Cloud) downloads them back as Smart
Previews, the Mac holds two copies of the same bytes: one in Classic's
`<Catalog> Smart Previews.lrdata` and one in the Cloud library's `proxies/`.
This script replaces each Cloud copy that is byte-identical to a Classic
Smart Preview with an APFS clone of the Classic file. Both apps still see
their own file, and the disk stores the data once.

Run it after each sync batch has finished downloading in Cloud.

### Setup

Copy `sp_dedupe.example.json` to `sp_dedupe.private.json` in this folder
(ignored by Git) and fill in the three paths, or point `SP_DEDUPE_CONFIG` at
a config file elsewhere.

| Key | Meaning |
|---|---|
| `classic` | Classic's `<Catalog> Smart Previews.lrdata` folder. Only read. |
| `library` | The Cloud catalog folder inside `Lightroom Library.lrlibrary` (the one that contains `proxies/`). |
| `state` | Folder for `pairs.tsv`, `journal.jsonl` and `retained/`. Keep it for as long as you may want to roll back. |

All three must be on the same APFS volume.

### Commands

Run with the system Python: `/usr/bin/python3 -I bin/sp_dedupe.py <command>`.

| Command | What it does |
|---|---|
| `scan` | Read-only. Finds Cloud previews that equal a Classic preview (same size and SHA-256) and do not share disk blocks yet. Writes `pairs.tsv`. Both apps may be open. |
| `apply [--limit N]` | Swaps the pairs. Each file is hashed again right before its swap. The old Cloud file is moved to `retained/`, so no space is freed yet. |
| `rollback` | Puts every retained file back in place. |
| `purge --yes` | Deletes the retained files. This is the step that frees space. |
| `auto` | One unattended pass: purge swaps that Cloud has already run with, then scan, then apply. Does nothing if Cloud is running. |

`apply`, `rollback`, `purge` and `auto` refuse to run while Lightroom (Cloud)
is running or has its catalog files open. Classic may stay open.

### Usual routine

1. Let Cloud finish downloading, then quit Lightroom (Cloud).
2. Run `auto`. It swaps the new pairs and prints the change in free space.
3. Open Cloud, check that photos open in Edit, and quit it again.
4. The next `auto` (or `purge --yes`) deletes the old files from step 2 and
   frees the space.

`auto` only purges swaps made before Cloud's last run, so every swap gets one
Cloud session in which `rollback` is still possible.

### How a swap works

1. `clonefile` makes a clone of the Classic file beside the Cloud file.
2. The Cloud file's times, owner, mode, flags and extended attributes are
   copied to the clone. macOS may add or change `com.apple.provenance`; that
   one difference is accepted and counted.
3. `renameatx_np(RENAME_SWAP)` exchanges the clone and the Cloud file in one
   step, and the old Cloud file moves to `retained/`.
4. Each swap is appended to `journal.jsonl`.

The script never opens a catalog database and never writes inside the Classic
folder.

### Limits

- The space estimate from `scan` is an upper limit. Measure the real result
  with `df` before and after `purge`.
- If Cloud later rewrites a preview, that file stops sharing blocks. The next
  `scan` only pairs it again if the bytes still match.
- It stops if the volume has less than 20 GiB free.
- Tested on macOS 26 with Lightroom Classic 16.0 and Lightroom (Cloud) 10.0
  on one library. There are no synthetic tests for it yet.

## lrc16_watcher.py: keep the Classic 16.x fixes installed

The three runtime fixes built by `classic/lrc16/build.py` (see
`classic/lrc16/README.md`) last only until Classic quits, and two of them end
on their own after their time bounds. This watcher is meant to run every 30 s
from a launch agent. Once per Classic 16.x process, at least 90 s after
launch, it asks a small Accessibility-authorized helper app to click
**Scripts > Apply verified performance fixes**, then reads that run's
receipts. In a long-lived Classic it clicks again after the `point` or
`mapcount` fix has ended cleanly at its bound.

### Setup

Copy `lrc16_watcher.example.json` to `lrc16_watcher.private.json` (or set
`LRC16_WATCHER_CONFIG`).

| Key | Meaning |
|---|---|
| `state` | Folder with `MANIFEST.json`, `AUTOMATION-AUTHORIZED.json`, `runs/` (receipts written by the installer) and `lifecycle/` (one state file per Classic process). The installer's `--run-root` must be this folder. |
| `helper_root` | Folder where the helper app reads `HELPER-REQUEST.txt` and `Dispatch.applescript` and writes `HELPER-RESPONSE.txt`. |
| `helper_app` | The helper app that has the Accessibility permission. |
| `catalog` | The catalog the installer was built for. Only read: its Sync queue, at most every 5 minutes. |

`MANIFEST.json` in the state folder lists `application_version` and a
`sha256` map of absolute paths to hashes: this watcher, the Scripts-menu
file, the helper's two AppleScripts and its executable. The watcher raises
`Pinned file changed` and does nothing if any hash differs, and exits quietly
if Classic is not that version. `application_version` is a prefix: `16`
accepts every 16.x update, `16.1` only 16.1 and 16.1.x. The installer still
checks Lightroom's own trigger SQL and changes nothing if Adobe altered it;
the process's `lifecycle/<key>/state.json` then says `failed_native` or
`failed_phase` and records the Classic version in `app_version`. **After editing `lrc16_watcher.py`, update
its hash in `MANIFEST.json`.**

Launch agent arguments:

```
/opt/homebrew/bin/uv run --offline --no-project python /path/to/bin/lrc16_watcher.py
```

with `StartInterval` 30 and `RunAtLoad` true. Use `uv`'s Python because the
watcher needs `plistlib`.

### Behaviour

- It does nothing without `AUTOMATION-AUTHORIZED.json` in the state folder.
- A click with no callback is never repeated: the request may still be
  pending inside Classic.
- At most 3 clicks per Classic process, and only to retry "no catalog open
  yet" or a busy transaction.
- If the helper answers that another catalog is open, it stops for that
  Classic process after 3 answers. Other wait answers back off from 60 s to
  30 min and stop after 20 attempts.
- Re-clicks after a clean expiry happen at most once an hour.
- Every 5 minutes it reads the catalog's Sync queue (`AgPendingOzDocs`, read only) for rows in state
  `updating`. It looks up when Lightroom started processing each one in
  `~/Library/Logs/Adobe/Lightroom/LrClassicLogs/LrCatDownloadOperations.log`. If that was before this Classic
  process launched and never ended, it writes the row to `<state>/FINISH-REQUEST.txt` and clicks once, and the
  installer's `finish` phase hands the record back to Lightroom (once per record per process). If processing started
  in this process and has not ended after 30 minutes, it shows a popup asking you to quit and reopen Classic; after the
  restart it finishes the record.
- It shows a popup when a Classic version is first seen (fixes applied, or
  not applied because the version is outside `application_version`), when a
  run fails or gets no answer for 30 minutes, when a fix turns itself off
  after an error or a wrong answer, when Sync is stuck as described above, and when a record is still stuck after
  the launcher asked Lightroom to finish it. Each popup shows once, is recorded in
  `<state>/popups.json`, and closes by itself after 10 minutes.

### Check and stop

- Dry run: add `--dry-run`; it prints what it would do and clicks nothing.
- Is a fix installed? Read the last line of
  `<state>/runs/run-*/{point,mapcount}/native.txt` for the current process.
  `RESTORED` means it is not installed.
- Stop: `launchctl bootout gui/$(id -u)/<agent label>`.

## lrc16_click_once.py: apply the fixes now

`lrc16_click_once.py PID` sends one click for the given Classic process
through the same helper and config, waits up to 10 minutes for that run's
`DONE` line, and prints `UI.txt` and `native.txt`. Use it when the watcher
has stopped for a process and you have checked that no request is pending.

## bestshots_*: rank photos and build best-of lists

A work-in-progress pipeline that scores every photo that has a Smart Preview
and writes top-N and best-per-day, month and year lists. All four scripts
read and write relative paths, so run them from one data folder. That folder
needs a Python environment with `torch`, `open_clip_torch`, `tifffile`,
`pillow`, `numpy`, `pandas`, `pyarrow` and `scikit-learn`.

| Step | Command | Output |
|---|---|---|
| 1 | `bestshots_export_meta.py /path/Catalog.lrcat` | `meta.parquet`: ratings, picks, publishing, crop and Smart Preview path per photo. Opens the catalog read-only. |
| 2 | `bestshots_embed.py [--reverse] [--sp-root DIR] [--batch N] [--fp32] [--check-cpu]` | `emb/chunk-NNNNN.npz`: CLIP ViT-L/14 embeddings of the 256-px render inside each Smart Preview. Resumable. |
| 3 | `bestshots_sync.sh HOST:DIR TOTAL_PHOTOS` | Optional. Shares claims and finished chunks with a second Mac that runs step 2 with `--reverse`. |
| 4 | `bestshots_score.py` | `scores.parquet` and `lists/*.csv`. |

Notes:

- Step 2 also needs `order.parquet` (the processing order, one `image`
  column). No script here creates it yet.
- Step 4 needs `models/aesthetic-l14.pth`, the LAION improved aesthetic
  predictor weights.
- The score is 0.4 × aesthetic + 0.4 × personal taste (a logistic model
  trained on your stars, picks and published photos) + direct bonuses for
  those signals − a penalty for screenshots, documents and similar.
- On an AMD Vega 64, PyTorch 2.2.2 MPS returned wrong embeddings for batches
  of 64 or more. Use `--batch 32 --fp32 --check-cpu` there.
- Step 4 has not been run on a full library yet.
