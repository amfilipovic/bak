# bak

## Overview

`bak` is a Python CLI tool that backs up single files or entire directory trees. It stores a backup as a timestamped snapshot in a backup location, as a copy next to each file, as a single archive, or as an up-to-date mirror in another folder. On the same disk it uses copy-on-write clones, which are instant and take no extra space; on another disk it copies only what is new or changed. Snapshots can be listed, compared with the folder, verified byte by byte, restored as a whole or one file at a time, and pruned. Snapshots, copies, and mirrors are ordinary files and folders, and archives are standard `.zip` and `.tar` files, so the results work with Finder and standard tools.

## Files

1. `bak.py`: The main script containing all logic and the built-in help reference.
2. `~/Backups/<folder>/`: Created automatically when a snapshot is made. Holds one subfolder per snapshot (e.g., `2026-12-08_14-30-05`), a `latest` link to the newest one, and a `.bak` folder with bookkeeping.
3. `<mirror>/.bak/`: Created automatically inside a mirror directory. Records which source each mirrored folder belongs to.

## Dependencies

- **Python** 3.8 or later
- **rich**: Terminal output. Install with:

  ```sh
  pip3 install rich
  ```

  If `pip3` refuses with `externally-managed-environment` (e.g., Homebrew Python), install into a virtual environment instead:

  ```sh
  python3 -m venv ~/.venvs/bak
  ~/.venvs/bak/bin/pip install rich
  ```

## Installation

Run the script directly:

```sh
python3 bak.py
```

Or add an alias to your `.zshrc` to call it from anywhere:

```zsh
alias bak="python3 /path/to/bak.py"
```

When using a virtual environment, point the alias at its Python:

```zsh
alias bak="~/.venvs/bak/bin/python /path/to/bak.py"
```

## Usage

```text
python3 bak.py [options] [files or directories...]
python3 bak.py list [options] [directory]
python3 bak.py restore [options] [path]
python3 bak.py diff [options] [directory]
python3 bak.py verify [options] [directory]
python3 bak.py prune [options] [directory]
```

If no target is given, the current directory is used. Subdirectories are included only with `-r`.

Without a command, `bak` backs up the given files and directories into a snapshot. With `-s` it writes a copy next to each file instead, with `-a` one archive, and with `-m` a mirror; one of these forms is used per run. `list` shows the snapshots of a folder. `restore` brings back a file or folder from a snapshot. `diff` shows what was added, changed, or removed since a snapshot. `verify` compares a snapshot with the folder byte by byte. `prune` deletes old snapshots.

A snapshot is chosen with `-n` by its name, by the start of its name (`2026-12-08`), by number (`1` is the newest), or as `latest`. Without `-n`, `diff` and `verify` use the newest snapshot, and `restore` uses the newest one that holds the path.

### Options

| Option | Description |
| --- | --- |
| `-r, --recursive` | Include subdirectories |
| `-d, --depth N` | Include subdirectories down to N levels (`2` = one level of subdirectories) |
| `-s, --sidecar` | Write a copy next to each file (e.g., `report.docx.bak`) |
| `-a, --archive FILE` | Write one archive; the extension sets the type (`.zip`, `.tar`, `.tar.gz`, `.tgz`, `.tar.bz2`, `.tbz2`, `.tar.xz`, `.txz`) |
| `-m, --mirror DIR` | Keep an up-to-date copy of each target in DIR, without history |
| `-o, --output DIR` | Where snapshots are stored (default: `~/Backups`) |
| `-k, --keep N` | Keep only the newest N snapshots after the backup (`prune`: keep the newest N) |
| `-f, --force` | Overwrite existing sidecar, archive, and JSON files |
| `-t, --timestamp` | Add a timestamp to sidecar and archive names |
| `-p, --print` | Print a line for every stored file |
| `-q, --quiet` | Suppress the header and summary (`diff`, `verify`: suppress per-file lines) |
| `-j, --jobs N` | Run N parallel workers (default: CPU count) |
| `-L, --follow` | Follow symbolic links instead of storing them as links |
| `--delete` | With `-m`: delete what no longer exists in the source |
| `--no-junk` | Leave out macOS and Windows junk files |
| `--no-dev` | Leave out development directories |
| `--no-hidden` | Leave out hidden files and directories |
| `--ext LIST` | Only back up files with these comma-separated extensions |
| `--include LIST` | Only back up files matching these comma-separated glob patterns |
| `--ignore LIST` | Leave out files and directories matching these comma-separated glob patterns |
| `--min-size SIZE` | Skip files smaller than SIZE (e.g., `500k`, `10M`, `2G`) |
| `--max-size SIZE` | Skip files larger than SIZE |
| `--json FILE` | Export the result as JSON (`-` writes to stdout) |
| `--dry-run` | Preview what would be backed up, restored, or deleted without writing anything |
| `-n, --snapshot NAME` | With `restore`, `diff`, `verify`: the snapshot to use (default: the newest; for `restore`, the newest that holds the path) |
| `--to PATH` | With `restore`: restore to PATH |
| `-v, --verbose` | With `diff` and `verify`: list every file (`verify`: files that are OK too) |
| `--no-new` | With `verify`: do not report files that are missing from the snapshot |
| `--strict` | With `verify`: treat new files as a failure |
| `--older-than AGE` | With `prune`: delete snapshots older than AGE (e.g., `12h`, `30d`, `8w`, `6m`, `1y`) |
| `-y, --yes` | With `prune`: delete without asking |
| `--version` | Print version and exit |
| `-h, --help` | Show help |

Override the default backup location by setting the `BAK_DEST` environment variable. Setting `BAK_KEEP` to a number has the same effect as passing `-k` on every snapshot.

### Default scope

Everything in the given targets is backed up, including hidden files. These groups can be left out:

| Group | Contents | Leave out with |
| --- | --- | --- |
| Junk | `.DS_Store`, `._*`, `.Spotlight-V100`, `.Trashes`, `.fseventsd`, `Thumbs.db`, `desktop.ini`, and similar | `--no-junk` |
| Dev | `.git`, `.svn`, `node_modules`, `__pycache__`, `venv`, `.venv`, `.idea`, `.vscode`, `*.pyc`, and similar | `--no-dev` |
| Hidden | Files and directories starting with a dot | `--no-hidden` |
| Patterns | Anything matching the given glob patterns | `--ignore` |
| Backup copies | `*.bak` | always left out with `-s` |

A `.bakignore` file in a backed-up folder is read automatically. It holds one glob pattern per line, and lines starting with `#` are comments.

### Examples

Back up the files in the current directory:

```sh
python3 bak.py
```

Back up a folder and everything below it:

```sh
python3 bak.py -r ~/Projects/app
```

Back up a folder to an external drive:

```sh
python3 bak.py -r ~/Projects/app -o /Volumes/T7
```

Back up two files and a folder in one run:

```sh
python3 bak.py -r report.docx budget.xlsx ./figures
```

Make a quick copy of a file before editing it:

```sh
python3 bak.py -s report.docx
```

Make a timestamped copy of every Word file in a folder:

```sh
python3 bak.py -s -t --ext docx ./thesis
```

Pack a folder into one archive:

```sh
python3 bak.py -r -a app.tar.gz ~/Projects/app
```

Keep an up-to-date copy of two folders on an external drive:

```sh
python3 bak.py -r -m /Volumes/T7/mirror ~/Projects/app ~/Documents/thesis
```

Mirror a folder and remove what was deleted from it:

```sh
python3 bak.py -r -m /Volumes/T7/mirror --delete ~/Projects/app
```

Back up without dev directories and log files, and keep the ten newest snapshots:

```sh
python3 bak.py -r --no-dev --ignore "*.log,tmp" -k 10
```

Dry-run to preview what would be backed up:

```sh
python3 bak.py -r --dry-run ./documents
```

List the snapshots of the current directory:

```sh
python3 bak.py list
```

Show what changed since the newest snapshot:

```sh
python3 bak.py diff
```

Restore a single file from the newest snapshot that holds it:

```sh
python3 bak.py restore notes/todo.md
```

Restore a folder as it was in an older snapshot, to a chosen place:

```sh
python3 bak.py restore ~/Projects/app -n 2026-12-01 --to ~/Desktop/app-last-week
```

Verify the newest snapshot against the folder:

```sh
python3 bak.py verify ~/Projects/app
```

Delete all but the five newest snapshots:

```sh
python3 bak.py prune --keep 5
```

Delete snapshots older than 30 days, but always keep the five newest:

```sh
python3 bak.py prune --older-than 30d --keep 5
```

Use the result in a script:

```sh
snapshot=$(python3 bak.py -r ~/Projects/app) && echo "Saved to $snapshot"
```

## Output

**Per-file lines** (shown with `-p`):

```text
✓ Cloned: /Users/me/Projects/app/main.py
✓ Copied: /Users/me/Projects/app/data/big.csv
```

**Diff lines**:

- Green `→ Added`: file exists now but not in the snapshot
- Yellow `→ Changed`: size or modification time differs from the snapshot
- Red `→ Removed`: file is in the snapshot but no longer exists

**Verify lines**:

- Green `✓ OK`: file content matches the snapshot (shown with `-v`)
- Red `✗ Changed`: file content differs from the snapshot
- Yellow `→ Missing`: file is in the snapshot but no longer exists
- Cyan `→ New`: file exists but is not in the snapshot

**Summary** (printed after every backup):

```text
╭─ bak · snapshot ───────────────────────────────────────────────────╮
│                                                                    │
│   Files          12,431                                            │
│   Cloned         12,431 copy-on-write, no extra space              │
│   Folders        1,203                                             │
│   Symlinks       12                                                │
│   Failed         0                                                 │
│   Size           3.21 GB                                           │
│   Time           1.4s                                              │
│   Speed          8,879 files/s                                     │
│   Snapshot       ~/Backups/app/2026-12-08_14-30-05                 │
│                                                                    │
╰────────────────────────────────────────────────────────────────────╯
```

The exit code is `0` on a clean run, `1` when `diff` finds differences or `verify` finds changed or missing files, and `2` on errors or unreadable files, making it safe to use in scripts.

**Output file naming**: snapshots are named after the local date and time they were started (`2026-12-08_14-30-05`) and stored in a folder named after the backed-up folder. When two different folders share a name, the second one gets a short suffix (e.g., `app-3fa9c1`). If the clock was set back (e.g., at the end of daylight saving time), a new snapshot takes the name of the newest one with a number added (e.g., `2026-10-25_02-50-00-2`), so snapshots always sort in the order they were made. Sidecar copies append `.bak` to the original filename (e.g., `report.docx` → `report.docx.bak`). With `-t`, a timestamp is added to sidecar and archive names (e.g., `report.docx_20261208-143022.bak`, `app_20261208-143022.zip`). Inside a mirror and an archive, each target keeps its own name.

## Notes

- The default location `~/Backups` is on the same disk as most folders. That protects against accidental edits and deletions, not against losing the disk. Use `-o` or `BAK_DEST` with an external drive for that.
- The summary shows how files were stored. `Cloned` files are copy-on-write clones, made when the backup is on the same APFS volume (or the same Btrfs or XFS filesystem on Linux). `Reused` files are unchanged since the previous snapshot on another disk and share its data. `Unchanged` files are already up to date in a mirror. `Copied` files were read and written in full.
- A folder given as a target gets its own set of snapshots. A file given as a target is stored in the snapshots of the folder it is in, and such a snapshot holds only the files that were named.
- Each snapshot remembers what it covered: the named files, the depth, and the filters. `diff` and `verify` compare only that, so a snapshot of two files does not report the rest of the folder as new. `list` shows it in the `Scope` column.
- `list`, `diff`, `verify`, and `prune` use the snapshots of the given folder. If it has none, the nearest folder above it that has some is used.
- `restore` looks for the path in the snapshots of its own folder and then of the folders above it, and takes the newest snapshot that holds it. A folder is restored from the newest snapshot that covers all of it; newer snapshots that hold only part of it (a few named files, no subdirectories, or only selected files) are skipped and mentioned, and `-n` selects one of them. It never overwrites: a file or folder that no longer exists is restored to its original place, and one that still exists is restored next to it with the snapshot name added (e.g., `todo.restored-2026-12-08_14-30-05.md`).
- `list`, `restore`, `diff`, `verify`, and `prune` work on snapshots only, and `-o` only sets where snapshots are stored. Sidecar copies, archives, and mirrors are plain files and folders.
- Treat snapshots as read-only. On disks without copy-on-write, unchanged files are hard links shared between snapshots, so editing a file inside one snapshot changes it in the others. Use `restore` or copy files out instead.
- A snapshot appears only when it is complete, and two snapshots of the same folder cannot be made at the same time. A sidecar copy, a file in a mirror, and an archive get their final name only once they are complete, and an existing one is replaced only then. An interrupted run leaves nothing half-written behind.
- Changes are detected by size, modification time, and permissions, as `rsync` does. A file rewritten with identical size and timestamp is treated as unchanged in snapshots on another disk and in mirrors. `verify` reads the content and catches this for snapshots.
- Existing sidecar, archive, and JSON files are never overwritten without `-f`. An existing sidecar copy is reported as kept.
- Inside a mirror, each target is stored under its own name, so two targets with the same name cannot share a mirror or an archive. Without `--delete` nothing is ever removed from a mirror.
- A `.bak` folder inside the mirror directory records which source each mirrored folder belongs to. `--delete` is refused for a folder that already exists and was not made by `bak`, so a folder that is not a backup is never emptied by mistake; run once without `--delete` to adopt it. A different source with the same name cannot use the same mirror, and a mirror cannot be the source folder itself or a folder that holds it.
- `--delete` only looks at folders that were searched: a subfolder that was not searched because `-r` is missing, and a file that was left out by a filter, stay in the mirror. If the source folder is empty, nothing is deleted, in case a drive is simply not connected.
- Permissions, modification times, and extended attributes are preserved in snapshots, sidecar copies, and mirrors. Access control lists are not copied, so folders that macOS protects against deletion (e.g., Downloads) can still be pruned from the backup. Archives keep permissions and modification times to the second.
- Symbolic links are stored as links unless `-L` is given; `-s` skips them. With `-L`, a link to a folder is stored as a copy of that folder, and a link that leads back to a folder it is inside of is left out. Sockets, pipes, and devices are skipped. All of these are counted in the `Skipped` line of the summary, together with subdirectories that were not searched.
- Files named on the command line are always backed up as they are. Filters such as `--ext`, `--ignore`, and `--min-size` apply to what a search of a folder finds.
- `prune` never deletes the newest snapshot, nor the newest one with the widest scope, so a later snapshot of a few files cannot push out the last complete one. A snapshot limited with `--ext`, `--include`, `--min-size`, or `--max-size` counts as narrower than one without, and `list` marks it as `filtered`. The same holds for `-k` and `BAK_KEEP`. With both `--keep` and `--older-than`, only snapshots that are older than the given age and not among the newest N are deleted. It asks before deleting unless `-y` is given.
- Folders with 5,000 or more files are spread over worker processes, because threads do not speed up very small files in Python. Smaller folders are handled by one process, with files of 8 MB and larger copied by parallel threads. Archives are written by a single process and are the slowest form.
- When the output is piped, only the resulting paths are written to stdout: the snapshot, the archive, the mirror, or the sidecar copies (or the plain `diff` and `verify` lines). The header, progress bar, and summary go to the terminal and do not end up in the pipe.
- Online-only files in cloud folders (e.g., Dropbox, iCloud Drive) may be downloaded when they are backed up, because their content has to be read.
- If the backup location, the mirror, or the archive is inside a backed-up folder, it is left out of the backup.
- Ignore and include patterns are matched against both the filename and the path relative to the backed-up folder. Matching is case-insensitive.
- A target whose name starts with a dash is given after `--` or with a leading `./` (e.g., `python3 bak.py -- -notes.txt`).

## Contributions

Contributions are welcome! Feel free to submit issues or pull requests to improve the tool.
