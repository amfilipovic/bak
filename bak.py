import argparse
import ctypes
import errno
import fnmatch
import hashlib
import json
import multiprocessing
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import threading
import time
import types
import unicodedata
import zipfile
from collections import defaultdict
from contextlib import nullcontext
from datetime import datetime, timezone

from rich import box
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.progress import BarColumn, DownloadColumn, Progress, SpinnerColumn, TextColumn, TimeRemainingColumn, TransferSpeedColumn
from rich.table import Table
from rich.text import Text

OUT_TTY = sys.stdout.isatty()
c = Console(highlight=False) if OUT_TTY else Console(stderr=True, highlight=False)
VERSION = "1.0"

CHUNK_SIZE = 1024 * 1024
RANGE_SIZE = 64 * 1024 * 1024
TINY_SIZE = 16 * 1024
BIG_SIZE = 8 * 1024 * 1024
BATCH_SIZE = 256
POOL_MIN_FILES = 5000
CLONE_TRIES = 8
LIST_LIMIT = 20
PANEL_WIDTH = 70

EXIT_SUCCESS = 0
EXIT_FAILED = 1
EXIT_ERROR = 2

META_DIR = ".bak"
PARTIAL = ".partial"
SIDECAR = ".bak"
STAMP = "%Y-%m-%d_%H-%M-%S"
SNAPSHOT_NAME = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}(-\d+)?$")
ARCHIVE_TYPES = {
    ".zip": "zip", ".tar": "w", ".tar.gz": "w:gz", ".tgz": "w:gz",
    ".tar.bz2": "w:bz2", ".tbz2": "w:bz2", ".tar.xz": "w:xz", ".txz": "w:xz",
}

JUNK_NAMES = {
    ".DS_Store", ".localized", ".Spotlight-V100", ".Trashes", ".fseventsd",
    ".TemporaryItems", ".DocumentRevisions-V100", ".VolumeIcon.icns",
    ".AppleDouble", ".AppleDB", ".AppleDesktop", ".apdisk",
    ".com.apple.timemachine.donotpresent", "Icon\r",
    "Thumbs.db", "ehthumbs.db", "desktop.ini", "$RECYCLE.BIN",
}
DEV_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    ".tox", ".nox", ".mypy_cache", ".pytest_cache", ".ruff_cache",
    ".idea", ".vscode", ".gradle", ".terraform", ".next", ".nuxt", ".cache", ".eggs",
}

IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")
OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_CLOEXEC", 0)
WRITE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_CLOEXEC", 0)
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
HAS_READV = hasattr(os, "readv")
HAS_RANGE = IS_LINUX and hasattr(os, "copy_file_range")
HAS_XATTR = hasattr(os, "listxattr")

CLONE_NOFOLLOW = 0x0001
COPYFILE_XATTR = 0x0004
COPYFILE_NOFOLLOW = 0x000C0000
FICLONE = 0x40049409
NO_CLONE = {errno.EXDEV, errno.ENOTSUP, errno.ENOSYS, errno.ENOTTY, getattr(errno, "EOPNOTSUPP", errno.ENOTSUP)} | ({errno.EINVAL} if IS_LINUX else set())

LIBC = None
if IS_MAC:
    try:
        LIBC = ctypes.CDLL(None, use_errno=True)
        LIBC.clonefile.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
        LIBC.clonefile.restype = ctypes.c_int
        LIBC.copyfile.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_uint32]
        LIBC.copyfile.restype = ctypes.c_int
    except (OSError, AttributeError):
        LIBC = None
if IS_LINUX:
    try:
        import fcntl
    except ImportError:
        fcntl = None
CAN_CLONE = LIBC is not None if IS_MAC else IS_LINUX and fcntl is not None
WORKER = None


def fail(msg):
    c.print(f"[red]Error:[/red] {msg}", soft_wrap=True)
    sys.exit(EXIT_ERROR)


def print_header(title, subtitle=""):
    body = f"[bold cyan]{title}[/bold cyan] [dim]v{VERSION}[/dim]"
    if subtitle:
        body += f"\n[dim]{subtitle}[/dim]"
    # The panel widens for a long path, so the line under the title stays in one piece.
    width = min(max(PANEL_WIDTH, len(Text.from_markup(subtitle).plain) + 4), max(PANEL_WIDTH, c.width))
    c.print(Panel(body, border_style="cyan", width=width, padding=(0, 1)))


def print_summary(title, rows):
    summary = Table(box=box.SIMPLE, show_header=False, padding=(0, 1))
    summary.add_column(style="dim", width=12)
    summary.add_column(overflow="fold")
    for label, value in rows:
        summary.add_row(label, value)
    # The panel widens for a long path, so it can be read and copied in one piece.
    longest = max((len(Text.from_markup(value).plain) for _, value in rows), default=0)
    width = min(max(PANEL_WIDTH, longest + 23), max(PANEL_WIDTH, c.width))
    c.print(Panel(summary, title=f"[cyan]{title}[/cyan]", border_style="dim", title_align="left", width=width))


def print_problems(problems, limit=15):
    for path, reason in problems[:limit]:
        c.print(f"  [red]✗[/red] Failed: {escape(shown(path))} [dim]({escape(reason)})[/dim]", soft_wrap=True)
    if len(problems) > limit:
        c.print(f"  [dim]... and {len(problems) - limit:,} more[/dim]")


def print_lines(lines):
    if not lines:
        return
    if OUT_TTY:
        for action, path in lines:
            mark = "[red]→[/red]" if action == "Deleted" else "[green]✓[/green]"
            c.print(Text.from_markup(f"{mark} {action}: ") + Text(shown(path)), soft_wrap=True)
    else:
        write_stdout("".join(path + "\n" for action, path in lines if action != "Deleted"))


def human_size(n):
    n = float(n)
    if n < 1000:
        return f"{int(n)} B"
    for unit in ["kB", "MB", "GB", "TB", "PB"]:
        n /= 1000
        if n < 1000 or unit == "PB":
            return f"{n:.1f} {unit}" if n >= 100 else f"{n:.2f} {unit}"


def human_time(seconds):
    if seconds < 0.001:
        return "<1ms"
    if seconds < 0.9995:
        return f"{seconds * 1000:.0f}ms"
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, secs = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes}m {secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def human_age(seconds):
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 172800:
        return f"{int(seconds // 3600)} h ago"
    return f"{int(seconds // 86400)} days ago"


def parse_size(text):
    m = re.match(r"^\s*([0-9]*\.?[0-9]+)\s*([kmgtp]?)(i?)b?\s*$", text, re.IGNORECASE)
    if not m:
        fail(f"Cannot read size '{escape(text)}'. Examples: 500k, 10M, 2G.")
    base = 1024 if m.group(3) else 1000
    return int(float(m.group(1)) * base ** " kmgtp".index(m.group(2).lower() or " "))


def parse_age(text):
    m = re.match(r"^\s*([0-9]+)\s*([hdwmy])\s*$", text, re.IGNORECASE)
    if not m:
        fail(f"Cannot read age '{escape(text)}'. Examples: 12h, 30d, 8w, 6m, 1y.")
    return int(m.group(1)) * {"h": 3600, "d": 86400, "w": 604800, "m": 2592000, "y": 31536000}[m.group(2).lower()]


def split_list(values):
    items = []
    for value in values or []:
        items += [v.strip() for v in value.split(",") if v.strip()]
    return items


def compile_globs(patterns):
    patterns = [p.rstrip("/") for p in patterns or [] if p.rstrip("/")]
    if not patterns:
        return None
    return re.compile("|".join(fnmatch.translate(p) for p in patterns), re.IGNORECASE)


def is_text(path):
    try:
        path.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def shown(path):
    if is_text(path):
        return path
    return path.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def short(path):
    home = os.path.expanduser("~")
    if path == home or path.startswith(os.path.join(home, "")):
        return "~" + path[len(home):]
    return path


def write_stdout(text):
    sys.stdout.buffer.write(text.encode("utf-8", "surrogateescape"))
    sys.stdout.buffer.flush()


def write_file(path, text):
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w", encoding="utf-8", errors="surrogateescape", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)


def check_output(path, force):
    if os.path.isdir(path):
        fail(f"'{escape(path)}' is a directory.")
    if os.path.exists(path) and not force:
        fail(f"'{escape(path)}' already exists. Use [cyan]-f[/cyan] to overwrite.")
    parent = os.path.dirname(os.path.abspath(path))
    if not os.path.isdir(parent):
        fail(f"Directory '{escape(parent)}' does not exist.")
    if not os.access(parent, os.W_OK):
        fail(f"Cannot write to '{escape(parent)}'.")


def save_output(path, text):
    try:
        write_file(path, text)
    except OSError as e:
        fail(f"Cannot write '{escape(path)}': {escape(e.strerror or str(e))}")


def add_suffix(path, suffix):
    root, ext = os.path.splitext(path)
    return f"{root}{suffix}{ext}"


def is_inside(path, parent):
    return path == parent or path.startswith(os.path.join(parent, ""))


def archive_type(path):
    lower = path.lower()
    for ext in sorted(ARCHIVE_TYPES, key=len, reverse=True):
        if lower.endswith(ext) and len(lower) > len(ext):
            return ext, ARCHIVE_TYPES[ext]
    return None, None


def new_filter(junk=True, dev=True, hidden=True, follow=False):
    return {
        "junk": junk, "dev": dev, "hidden": hidden, "follow": follow, "backups": False,
        "include": None, "ignore": None, "exts": None, "depth": 0, "min_size": 0, "max_size": 0,
    }


def filter_options(opts, ignore):
    return {
        "junk": not opts.no_junk, "dev": not opts.no_dev, "hidden": not opts.no_hidden, "follow": opts.follow,
        "ignore": ignore, "include": split_list(opts.include),
        "ext": sorted({x.lower().lstrip(".") for x in split_list(opts.ext)}),
        "min_size": parse_size(opts.min_size) if opts.min_size else 0,
        "max_size": parse_size(opts.max_size) if opts.max_size else 0,
    }


def build_filter(options, depth=0):
    flt = new_filter(options.get("junk", True), options.get("dev", True), options.get("hidden", True), options.get("follow", False))
    flt["ignore"] = compile_globs(options.get("ignore"))
    flt["include"] = compile_globs(options.get("include"))
    flt["exts"] = set(options.get("ext") or []) or None
    flt["depth"] = depth
    flt["min_size"] = options.get("min_size", 0)
    flt["max_size"] = options.get("max_size", 0)
    return flt


def read_ignore_file(src):
    try:
        with open(os.path.join(src, ".bakignore"), encoding="utf-8", errors="surrogateescape") as f:
            return [line.strip() for line in f if line.strip() and not line.lstrip().startswith("#")]
    except OSError:
        return []


def is_skipped(flt, skipped, name, rel, is_dir):
    if not flt["junk"] and (name in JUNK_NAMES or name.startswith("._")):
        skipped["junk"] += 1
        return True
    if not flt["dev"]:
        if is_dir and (name in DEV_DIRS or name.endswith(".egg-info")):
            skipped["dev"] += 1
            return True
        if not is_dir and name.endswith((".pyc", ".pyo")):
            skipped["dev"] += 1
            return True
    if not flt["hidden"] and name.startswith("."):
        skipped["hidden"] += 1
        return True
    if flt["backups"] and not is_dir and name.lower().endswith(SIDECAR):
        skipped["backup"] += 1
        return True
    if flt["ignore"] and (flt["ignore"].match(name) or flt["ignore"].match(rel)):
        skipped["ignored"] += 1
        return True
    if is_dir:
        return False
    if flt["exts"] and os.path.splitext(name)[1][1:].lower() not in flt["exts"]:
        skipped["filtered"] += 1
        return True
    if flt["include"] and not (flt["include"].match(name) or flt["include"].match(rel)):
        skipped["filtered"] += 1
        return True
    return False


def wrong_size(flt, size):
    return size < flt["min_size"] or (flt["max_size"] and size > flt["max_size"])


def skipped_text(skipped):
    labels = {
        "subdir": "subdirectories", "junk": "junk", "dev": "dev", "hidden": "hidden", "symlink": "symlinks",
        "backup": "backups", "ignored": "ignored", "filtered": "filtered", "special": "special files",
    }
    total = sum(skipped.get(k, 0) for k in labels)
    if not total:
        return ""
    return f"{total:,} ({', '.join(f'{label} {skipped[k]:,}' for k, label in labels.items() if skipped.get(k))})"


def entry_is_dir(de, follow):
    if de.is_symlink():
        return follow and de.is_dir()
    return de.is_dir(follow_symlinks=False)


def same_mtime(backup_ns, source_ns):
    if backup_ns == source_ns:
        return True
    # Backups on exFAT, FAT, or HFS+ keep coarse timestamps.
    return backup_ns % 10_000_000 == 0 and abs(backup_ns - source_ns) < 2_000_000_000


def clone_file(src, dst, st, follow=False):
    if IS_MAC:
        if LIBC.clonefile(os.fsencode(src), os.fsencode(dst), 0 if follow else CLONE_NOFOLLOW) == 0:
            return None
        return ctypes.get_errno() or errno.EIO
    try:
        fin = os.open(src, OPEN_FLAGS | (0 if follow else NOFOLLOW))
        try:
            fout = os.open(dst, WRITE_FLAGS, stat.S_IMODE(st.st_mode))
            try:
                fcntl.ioctl(fout, FICLONE, fin)
            except OSError:
                os.close(fout)
                os.unlink(dst)
                raise
            os.close(fout)
        finally:
            os.close(fin)
    except OSError as e:
        return e.errno or errno.EIO
    copy_meta(src, dst, st, follow)
    return None


def copy_meta(src, dst, st, follow=False):
    try:
        if IS_MAC and LIBC is not None:
            # ACLs are left behind on purpose: the "deny delete" entry of folders like Downloads would lock the snapshot.
            LIBC.copyfile(os.fsencode(src), os.fsencode(dst), None, COPYFILE_XATTR | (0 if follow else COPYFILE_NOFOLLOW))
        elif HAS_XATTR:
            for name in os.listxattr(src, follow_symlinks=follow):
                try:
                    os.setxattr(dst, name, os.getxattr(src, name, follow_symlinks=follow), follow_symlinks=False)
                except OSError:
                    pass
    except OSError:
        pass
    os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns), follow_symlinks=False)


def copy_stream(fin, fout, size, buf, view, tally=None, wid=0, stop=None):
    total = 0
    if HAS_RANGE and size >= CHUNK_SIZE:
        try:
            while True:
                n = os.copy_file_range(fin, fout, RANGE_SIZE)
                if not n:
                    return total
                total += n
                if tally is not None:
                    tally[wid] += n
                    if stop.is_set():
                        raise InterruptedError
        except OSError:
            if total:
                raise
    while True:
        if HAS_READV:
            n = os.readv(fin, [buf])
            data = view[:n]
        else:
            data = os.read(fin, CHUNK_SIZE)
            n = len(data)
        if not n:
            return total
        done = 0
        while done < n:
            done += os.write(fout, data[done:])
        total += n
        if tally is not None:
            tally[wid] += n
            if stop.is_set():
                raise InterruptedError
        if total >= size and n < CHUNK_SIZE:
            return total


def copy_file(src, dst, st, buf, view, follow=False, tally=None, wid=0, stop=None):
    fin = os.open(src, OPEN_FLAGS | (0 if follow else NOFOLLOW))
    try:
        fout = os.open(dst, WRITE_FLAGS, stat.S_IMODE(st.st_mode))
        try:
            total = copy_stream(fin, fout, st.st_size, buf, view, tally, wid, stop)
        except BaseException:
            os.close(fout)
            os.unlink(dst)
            raise
        os.close(fout)
    finally:
        os.close(fin)
    copy_meta(src, dst, st, follow)
    return total


def new_strategy(enabled=True):
    return {"on": enabled, "ok": 0, "fails": 0}


def strategy_failed(strategy, code):
    strategy["fails"] += 1
    if code in NO_CLONE or (strategy["fails"] >= CLONE_TRIES and not strategy["ok"]):
        strategy["on"] = False


def new_context(src, dst, prev=None, follow=False, min_size=0, max_size=0, dry_run=False, mode="snapshot", suffix="", force=False, delete=False, listing=False):
    buf = bytearray(CHUNK_SIZE)
    return {
        "src": src, "dst": dst, "prev": prev, "follow": follow,
        "min_size": min_size, "max_size": max_size, "dry_run": dry_run,
        "mode": mode, "suffix": suffix, "force": force, "delete": delete,
        "args": (src, dst, prev, follow, min_size, max_size, dry_run, mode, suffix, force, delete, listing),
        "counts": defaultdict(int), "problems": [], "lines": [] if listing else None, "big": None,
        "clone": new_strategy(CAN_CLONE), "reclone": new_strategy(CAN_CLONE), "link": new_strategy(hasattr(os, "link")),
        "buf": buf, "view": memoryview(buf),
    }


def clear_part(part):
    try:
        os.unlink(part)
    except OSError:
        pass


def settle(part, dst):
    # A finished copy takes its final name; if that fails or is interrupted, nothing half-named stays behind.
    try:
        os.replace(part, dst)
    except BaseException:
        clear_part(part)
        raise


def store_file(ctx, src, dst, rel, st, replace=False):
    counts = ctx["counts"]
    follow = ctx["follow"]
    clone = ctx["clone"]
    # Next to the original and in a mirror, a copy gets its final name only once it is complete,
    # and an existing copy is replaced only then. A snapshot is safe as a whole until it is renamed.
    part = f"{dst}.tmp{os.getpid()}" if ctx["mode"] != "snapshot" else dst
    work = part if replace else dst
    if clone["on"]:
        if work != dst:
            clear_part(work)
        code = clone_file(src, work, st, follow)
        if code is None:
            # The first clone is checked before the rest are trusted.
            try:
                good = clone["ok"] or os.lstat(work).st_size == st.st_size
            except OSError:
                good = False
            if good:
                if work != dst:
                    settle(work, dst)
                clone["ok"] += 1
                counts["cloned"] += 1
                return "Cloned"
            clone["on"] = False
            clear_part(work)
        else:
            strategy_failed(clone, code)

    prev = ctx["prev"]
    if prev and (ctx["reclone"]["on"] or ctx["link"]["on"]):
        old = f"{prev}/{rel}"
        try:
            pst = os.lstat(old)
        except OSError:
            pst = None
        if pst and stat.S_ISREG(pst.st_mode) and pst.st_size == st.st_size and stat.S_IMODE(pst.st_mode) == stat.S_IMODE(st.st_mode) and same_mtime(pst.st_mtime_ns, st.st_mtime_ns):
            if ctx["reclone"]["on"]:
                code = clone_file(old, dst, pst)
                if code is None:
                    ctx["reclone"]["ok"] += 1
                    counts["reused"] += 1
                    return "Reused"
                strategy_failed(ctx["reclone"], code)
            if ctx["link"]["on"]:
                try:
                    os.link(old, dst)
                    ctx["link"]["ok"] += 1
                    counts["reused"] += 1
                    return "Reused"
                except OSError as e:
                    strategy_failed(ctx["link"], e.errno)

    if part != dst:
        clear_part(part)
    if ctx["big"] is not None and st.st_size >= BIG_SIZE:
        ctx["big"].append((src, part, dst, st))
        return "Copied"
    try:
        counts["copied_bytes"] += copy_file(src, part, st, ctx["buf"], ctx["view"], follow)
    except BaseException:
        if part != dst:
            clear_part(part)
        raise
    if part != dst:
        settle(part, dst)
    counts["copied"] += 1
    return "Copied"


def clear_way(ctx, dst, st):
    counts = ctx["counts"]
    try:
        old = os.lstat(dst)
    except OSError:
        return "free"
    if ctx["mode"] == "sidecar" and not ctx["force"]:
        counts["existing"] += 1
        return "skip"
    if ctx["mode"] == "mirror" and stat.S_ISREG(old.st_mode) and old.st_size == st.st_size and stat.S_IMODE(old.st_mode) == stat.S_IMODE(st.st_mode) and same_mtime(old.st_mtime_ns, st.st_mtime_ns):
        counts["unchanged"] += 1
        return "skip"
    counts["replaced"] += 1
    if not stat.S_ISDIR(old.st_mode):
        return "replace"
    if not ctx["delete"]:
        raise OSError(errno.EISDIR, "A directory is in the way at the destination (use --delete)")
    if not ctx["dry_run"]:
        remove_tree(dst)
    return "free"


def store_batch(ctx, rel, names):
    counts = ctx["counts"]
    mode = ctx["mode"]
    dry_run = ctx["dry_run"]
    lines = ctx["lines"]
    suffix = ctx["suffix"]
    get_stat = os.stat if ctx["follow"] else os.lstat
    src_dir = f"{ctx['src']}/{rel}" if rel else ctx["src"]
    dst_dir = f"{ctx['dst']}/{rel}" if rel else ctx["dst"]
    for name in names:
        src = f"{src_dir}/{name}"
        dst = f"{dst_dir}/{name}{suffix}"
        try:
            st = get_stat(src)
            if stat.S_ISREG(st.st_mode):
                if st.st_size < ctx["min_size"] or (ctx["max_size"] and st.st_size > ctx["max_size"]):
                    counts["filtered"] += 1
                    continue
                counts["files"] += 1
                counts["bytes"] += st.st_size
                way = clear_way(ctx, dst, st) if mode != "snapshot" else "free"
                if way == "skip" or dry_run:
                    continue
                action = store_file(ctx, src, dst, f"{rel}/{name}" if rel else name, st, way == "replace")
                if lines is not None:
                    lines.append((action, src if mode == "snapshot" else dst))
            elif stat.S_ISLNK(st.st_mode):
                if mode == "sidecar":
                    counts["symlink"] += 1
                    continue
                counts["symlinks"] += 1
                target = os.readlink(src)
                if mode == "mirror" and os.path.lexists(dst):
                    if os.path.islink(dst) and os.readlink(dst) == target:
                        continue
                    if not os.path.islink(dst) and os.path.isdir(dst):
                        if not ctx["delete"]:
                            raise OSError(errno.EISDIR, "A directory is in the way at the destination (use --delete)")
                        if not dry_run:
                            remove_tree(dst)
                    elif not dry_run:
                        os.unlink(dst)
                if not dry_run:
                    os.symlink(target, dst)
            else:
                counts["special"] += 1
        except OSError as e:
            ctx["problems"].append((src, e.strerror or str(e)))


def make_dir(ctx, path, st):
    # Owner access is forced while the directory is filled; finish_dirs restores the real mode.
    mode = stat.S_IMODE(st.st_mode) | 0o700
    try:
        os.mkdir(path, mode)
        return
    except FileExistsError:
        if ctx["mode"] != "mirror":
            raise
    old = os.lstat(path)
    if not stat.S_ISDIR(old.st_mode):
        if not ctx["delete"]:
            raise OSError(errno.ENOTDIR, "A file is in the way at the destination (use --delete)")
        remove_tree(path)
        os.mkdir(path, mode)
    elif stat.S_IMODE(old.st_mode) & 0o700 != 0o700:
        os.chmod(path, stat.S_IMODE(old.st_mode) | 0o700)


def prune_mirror(ctx, rel, src_dir, dst_dir, names):
    try:
        present = os.listdir(dst_dir)
    except OSError:
        return
    if not rel and not names and present:
        ctx["problems"].append((src_dir, "The source is empty, so nothing was deleted from the mirror"))
        return
    # Names are compared in one Unicode form, because filesystems store accented names differently.
    known = {unicodedata.normalize("NFC", name) for name in names}
    for name in present:
        if unicodedata.normalize("NFC", name) in known:
            continue
        path = f"{dst_dir}/{name}"
        try:
            if not ctx["dry_run"]:
                remove_tree(path)
            ctx["counts"]["deleted"] += 1
            if ctx["lines"] is not None:
                ctx["lines"].append(("Deleted", path))
        except OSError as e:
            ctx["problems"].append((path, e.strerror or str(e)))


def scan_tree(ctx, flt, skip_rel, status):
    counts = ctx["counts"]
    problems = ctx["problems"]
    make_dirs = not ctx["dry_run"] and ctx["mode"] != "sidecar"
    batches = []
    dirs = []
    found = 0
    stack = [("", 1, root_key(ctx["src"]) if flt["follow"] else None)]
    while stack:
        rel, depth, above = stack.pop()
        src_dir = f"{ctx['src']}/{rel}" if rel else ctx["src"]
        dst_dir = f"{ctx['dst']}/{rel}" if rel else ctx["dst"]
        try:
            with os.scandir(src_dir) as it:
                items = list(it)
        except OSError as e:
            problems.append((src_dir, e.strerror or str(e)))
            continue
        if ctx["delete"]:
            prune_mirror(ctx, rel, src_dir, dst_dir, [de.name for de in items])
        names = []
        subdirs = []
        for de in items:
            name = de.name
            sub = f"{rel}/{name}" if rel else name
            try:
                is_dir = entry_is_dir(de, flt["follow"])
                if is_skipped(flt, counts, name, sub, is_dir):
                    continue
                if not is_dir:
                    names.append(name)
                    continue
                if sub == skip_rel:
                    continue
                if flt["depth"] and depth >= flt["depth"]:
                    counts["subdir"] += 1
                    continue
                st = de.stat(follow_symlinks=flt["follow"])
                below = None
                if flt["follow"]:
                    # With -L a link that leads back to a folder it is inside of would never end, so it is left out.
                    if (st.st_dev, st.st_ino) in above:
                        counts["symlink"] += 1
                        continue
                    below = above | {(st.st_dev, st.st_ino)}
                if make_dirs:
                    make_dir(ctx, f"{dst_dir}/{name}", st)
                dirs.append((sub, st))
                subdirs.append((sub, depth + 1, below))
            except OSError as e:
                problems.append((f"{src_dir}/{name}", e.strerror or str(e)))
        stack += reversed(subdirs)
        for k in range(0, len(names), BATCH_SIZE):
            batches.append((rel, names[k:k + BATCH_SIZE]))
        found += len(names)
        if status and len(dirs) % 100 == 0:
            status.update(f"[cyan]Scanning...[/cyan] [dim]{found:,} files[/dim]")
    counts["dirs"] = len(dirs)
    return batches, dirs, found


def pool_stop(signum, frame):
    sys.exit(1)


def pool_init(args):
    global WORKER
    # Ctrl-C is handled by the main process; it stops the workers, which then drop a half-written file.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, pool_stop)
    os.umask(0)
    WORKER = new_context(*args)


def pool_batch(job):
    rel, names = job
    store_batch(WORKER, rel, names)
    counts, problems, lines = dict(WORKER["counts"]), WORKER["problems"], WORKER["lines"]
    WORKER["counts"] = defaultdict(int)
    WORKER["problems"] = []
    if lines is not None:
        WORKER["lines"] = []
    return len(names), counts, problems, lines


def new_progress(by_bytes):
    columns = [SpinnerColumn(), TextColumn("[progress.description]{task.description}"), BarColumn(bar_width=None)]
    if by_bytes:
        columns += [DownloadColumn(), TransferSpeedColumn()]
    columns += [TimeRemainingColumn(compact=True), TextColumn("[dim]{task.fields[files]}[/dim]")]
    return Progress(*columns, console=c, transient=True)


def store_pooled(ctx, batches, found, jobs, show, label):
    procs = max(2, min(jobs, found // (POOL_MIN_FILES // 2)))
    try:
        pool = multiprocessing.get_context("spawn").Pool(procs, initializer=pool_init, initargs=(ctx["args"],))
    except (OSError, ValueError):
        return False
    counts = ctx["counts"]
    progress = new_progress(False) if show else None
    try:
        if progress is not None:
            task = progress.add_task(f"[cyan]{label}...", total=found, files="")
            progress.start()
        done = 0
        for n, part, problems, lines in pool.imap_unordered(pool_batch, batches):
            done += n
            for key, value in part.items():
                counts[key] += value
            ctx["problems"] += problems
            print_lines(lines)
            if progress is not None:
                progress.update(task, completed=done, files=f"{done:,}/{found:,} files  ·  {human_size(counts['bytes'])}")
        pool.close()
    except BaseException:
        pool.terminate()
        raise
    finally:
        pool.join()
        if progress is not None:
            progress.stop()
    return True


def big_worker(state, wid):
    ctx = state["ctx"]
    buf = bytearray(CHUNK_SIZE)
    view = memoryview(buf)
    while not state["stop"].is_set():
        with state["lock"]:
            item = next(state["queue"], None)
        if item is None:
            return
        src, part, dst, st = item
        try:
            try:
                copy_file(src, part, st, buf, view, ctx["follow"], state["tally"], wid, state["stop"])
            except BaseException:
                if part != dst:
                    clear_part(part)
                raise
            if part != dst:
                settle(part, dst)
            state["finished"][wid] += 1
        except InterruptedError:
            return
        except OSError as e:
            ctx["problems"].append((src, e.strerror or str(e)))


def copy_big(ctx, jobs, show, label):
    big = ctx["big"]
    workers = max(1, min(jobs, len(big)))
    state = {
        "ctx": ctx, "queue": iter(big), "lock": threading.Lock(), "stop": threading.Event(),
        "tally": [0] * workers, "finished": [0] * workers,
    }
    todo_bytes = sum(st.st_size for _, _, _, st in big)
    threads = [threading.Thread(target=big_worker, args=(state, w), daemon=True) for w in range(workers)]
    start_time = time.monotonic()
    for t in threads:
        t.start()
    progress = None
    task = None
    nap = 0.0005
    try:
        while True:
            alive = any(t.is_alive() for t in threads)
            if progress is not None:
                progress.update(task, completed=sum(state["tally"]), files=f"{sum(state['finished']):,}/{len(big):,} large files")
            elif show and alive and time.monotonic() - start_time > 0.25:
                progress = new_progress(True)
                task = progress.add_task(f"[cyan]{label}...", total=todo_bytes or 1, files="")
                progress.start()
            if not alive:
                break
            time.sleep(nap)
            nap = min(0.02, nap * 1.5)
    finally:
        state["stop"].set()
        for t in threads:
            t.join()
        if progress is not None:
            progress.stop()
    ctx["counts"]["copied"] += sum(state["finished"])
    ctx["counts"]["copied_bytes"] += sum(state["tally"])


def finish_dirs(ctx, dirs, root_meta):
    if root_meta:
        try:
            dirs = dirs + [("", os.stat(ctx["src"]))]
        except OSError:
            pass
    # Deepest first, so a directory is closed only after everything below it is done.
    for rel, st in sorted(dirs, key=lambda d: (bool(d[0]), d[0].count("/")), reverse=True):
        dst = f"{ctx['dst']}/{rel}" if rel else ctx["dst"]
        try:
            copy_meta(f"{ctx['src']}/{rel}" if rel else ctx["src"], dst, st, True)
            if ctx["mode"] == "mirror" or stat.S_IMODE(st.st_mode) & 0o700 != 0o700:
                os.chmod(dst, stat.S_IMODE(st.st_mode))
        except OSError as e:
            ctx["problems"].append((dst, e.strerror or str(e)))


def run_store(ctx, flt, jobs, skip_rel, show, label, root_meta=False, only=None):
    start_time = time.monotonic()
    dry_run = ctx["dry_run"]
    # Modes are given in full when files and directories are created, so the umask must not trim them.
    mask = os.umask(0)
    try:
        if only is not None:
            if ctx["mode"] == "snapshot" and not dry_run:
                os.mkdir(ctx["dst"], 0o755)
            batches = [("", only[k:k + BATCH_SIZE]) for k in range(0, len(only), BATCH_SIZE)]
            dirs = []
            found = len(only)
        else:
            if not dry_run and ctx["mode"] != "sidecar":
                make_dir(ctx, ctx["dst"], os.stat(ctx["src"]))
            with (c.status("[cyan]Scanning...", spinner="dots") if show else nullcontext()) as status:
                batches, dirs, found = scan_tree(ctx, flt, skip_rel, status)
        # Many small files are spread over worker processes, because threads only fight over the GIL there.
        pooled = found >= POOL_MIN_FILES and jobs > 1 and not dry_run and store_pooled(ctx, batches, found, jobs, show, label)
        if not pooled:
            ctx["big"] = []
            with (c.status(f"[cyan]{label}...", spinner="dots") if show else nullcontext()) as status:
                for i, (rel, names) in enumerate(batches):
                    store_batch(ctx, rel, names)
                    if ctx["lines"]:
                        print_lines(ctx["lines"])
                        ctx["lines"] = []
                    if status and i % 16 == 0:
                        status.update(f"[cyan]{label}...[/cyan] [dim]{ctx['counts']['files']:,}/{found:,} files  ·  {human_size(ctx['counts']['bytes'])}[/dim]")
            if ctx["big"]:
                copy_big(ctx, jobs, show, label)
        if ctx["lines"]:
            print_lines(ctx["lines"])
            ctx["lines"] = []
        if not dry_run and ctx["mode"] != "sidecar":
            finish_dirs(ctx, dirs, root_meta and only is None)
    finally:
        os.umask(mask)
    return time.monotonic() - start_time


def unlock_path(path, is_dir):
    try:
        if hasattr(os, "lchflags"):
            os.lchflags(path, 0)
        if is_dir:
            os.chmod(path, 0o700)
    except OSError:
        pass


def remove_tree(path):
    if os.path.islink(path) or not os.path.isdir(path):
        os.unlink(path)
        return
    try:
        shutil.rmtree(path)
    except OSError:
        # Read-only directories, locked files, and ACLs are cleared first, then the delete is repeated.
        if IS_MAC:
            subprocess.run(["/bin/chmod", "-RN", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        unlock_path(path, True)
        for parent, dirs, files in os.walk(path):
            for name in dirs:
                unlock_path(os.path.join(parent, name), not os.path.islink(os.path.join(parent, name)))
            for name in files:
                unlock_path(os.path.join(parent, name), False)
        shutil.rmtree(path)


def root_key(root):
    try:
        st = os.stat(root)
        return {(st.st_dev, st.st_ino)}
    except OSError:
        return set()


def walk(root, flt, problems, skip_rel=None, skipped=None, with_dirs=False):
    skipped = defaultdict(int) if skipped is None else skipped
    stack = [("", 1, root_key(root) if flt["follow"] else None)]
    while stack:
        rel_dir, depth, above = stack.pop()
        path = f"{root}/{rel_dir}" if rel_dir else root
        try:
            with os.scandir(path) as it:
                items = sorted(it, key=lambda de: de.name)
        except OSError as e:
            problems.append((path, e.strerror or str(e)))
            continue
        subdirs = []
        for de in items:
            name = de.name
            rel = f"{rel_dir}/{name}" if rel_dir else name
            try:
                is_dir = entry_is_dir(de, flt["follow"])
                if is_skipped(flt, skipped, name, rel, is_dir):
                    continue
                st = de.stat(follow_symlinks=flt["follow"])
                if is_dir:
                    if rel == skip_rel:
                        continue
                    if flt["depth"] and depth >= flt["depth"]:
                        skipped["subdir"] += 1
                        continue
                    below = None
                    if flt["follow"]:
                        if (st.st_dev, st.st_ino) in above:
                            skipped["symlink"] += 1
                            continue
                        below = above | {(st.st_dev, st.st_ino)}
                    subdirs.append((rel, below))
                    if with_dirs:
                        yield rel, st
                elif stat.S_ISLNK(st.st_mode):
                    yield rel, st
                elif stat.S_ISREG(st.st_mode):
                    if wrong_size(flt, st.st_size):
                        skipped["filtered"] += 1
                    else:
                        yield rel, st
                else:
                    skipped["special"] += 1
            except OSError as e:
                problems.append((f"{path}/{name}", e.strerror or str(e)))
        for sub, below in reversed(subdirs):
            stack.append((sub, depth + 1, below))


def collect(root, flt, problems, show, label, skip_rel=None):
    found = {}
    with (c.status(f"[cyan]{label}...", spinner="dots") if show else nullcontext()) as status:
        for rel, st in walk(root, flt, problems, skip_rel):
            found[rel] = st
            if status and len(found) % 1000 == 0:
                status.update(f"[cyan]{label}...[/cyan] [dim]{len(found):,} files[/dim]")
    return found


def source_dir(path):
    return os.path.realpath(os.path.abspath(os.path.expanduser(path or ".")))


def backup_root(output):
    root = output or os.environ.get("BAK_DEST") or os.path.join("~", "Backups")
    return os.path.realpath(os.path.abspath(os.path.expanduser(root)))


def find_set(root, src):
    name = os.path.basename(src) or "root"
    plain = os.path.join(root, name)
    try:
        with open(os.path.join(plain, META_DIR, "source"), encoding="utf-8", errors="surrogateescape") as f:
            if f.read().strip() == src:
                return plain
    except OSError:
        try:
            if not os.listdir(plain):
                return plain
        except OSError:
            return plain
    return f"{plain}-{hashlib.sha1(os.fsencode(src)).hexdigest()[:6]}"


def list_snapshots(set_dir):
    try:
        names = [n for n in os.listdir(set_dir) if SNAPSHOT_NAME.match(n) and os.path.isdir(os.path.join(set_dir, n))]
        names.sort(key=lambda n: (n[:19], int(n[20:] or 1)))
    except OSError:
        return []
    return [{"name": n, "path": os.path.join(set_dir, n), "time": datetime.strptime(n[:19], STAMP)} for n in names]


def read_stats(set_dir, name):
    try:
        with open(os.path.join(set_dir, META_DIR, f"{name}.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def matching(snaps, want):
    if not want or want == "latest":
        return snaps[-1:]
    if want.isdigit() and len(want) < 4:
        return [snaps[-int(want)]] if 1 <= int(want) <= len(snaps) else []
    return [s for s in snaps if s["name"] == want] or [s for s in snaps if s["name"].startswith(want)]


def pick_snapshot(snaps, want):
    hits = matching(snaps, want)
    if not hits:
        fail(f"No snapshot matches '{escape(want)}'. Use [cyan]bak list[/cyan] to see them.")
    if len(hits) > 1:
        fail(f"'{escape(want)}' matches {len(hits)} snapshots. Be more specific.")
    return hits[0]


def sets_above(root, path):
    here = path
    while True:
        set_dir = find_set(root, here)
        snaps = list_snapshots(set_dir)
        if snaps:
            yield here, set_dir, snaps
        parent = os.path.dirname(here)
        if parent == here:
            return
        here = parent


def locate_set(root, path):
    # A folder without snapshots of its own belongs to the nearest folder above it that has some.
    for src, set_dir, _ in sets_above(root, path):
        return src, set_dir
    return path, find_set(root, path)


def open_set(directory, output):
    root = backup_root(output)
    src, set_dir = locate_set(root, source_dir(directory))
    snaps = list_snapshots(set_dir)
    if not snaps:
        fail(f"There are no snapshots of '{escape(short(src))}' in [dim]{escape(short(root))}[/dim].")
    return src, set_dir, snaps


def is_selection(stats):
    options = stats.get("options") or {}
    return bool(options.get("ext") or options.get("include") or options.get("min_size") or options.get("max_size"))


def scope_text(stats):
    scope = stats.get("scope") or {}
    files = scope.get("files")
    if files is not None:
        return f"{len(files):,} file{'s' if len(files) != 1 else ''}"
    depth = scope.get("depth", 0)
    text = "all" if not depth else "top level" if depth == 1 else f"{depth} levels"
    return f"{text}, filtered" if is_selection(stats) else text


def covers_all(stats):
    scope = stats.get("scope") or {}
    if scope.get("files") is not None or is_selection(stats):
        return False
    return not scope.get("depth", 0) or stats.get("subdirs_skipped") == 0


def acquire_lock(set_dir):
    path = os.path.join(set_dir, META_DIR, "lock")
    pid = 0
    for attempt in range(2):
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            os.write(fd, f"{os.getpid()}\n".encode())
            os.close(fd)
            return path
        except FileExistsError:
            try:
                with open(path) as f:
                    pid = int(f.read().strip() or 0)
                os.kill(pid, 0)
                alive = pid > 0
            except (OSError, ValueError):
                alive = False
            if alive or attempt:
                fail(f"Another bak is already working on this folder (pid {pid}).")
            os.unlink(path)
        except OSError as e:
            fail(f"Cannot write to '{escape(set_dir)}': {escape(e.strerror or str(e))}")


def release_lock(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def scope_rank(stats):
    scope = stats.get("scope") or {}
    if scope.get("files") is not None:
        return (0, 0)
    depth = scope.get("depth", 0)
    if not depth or stats.get("subdirs_skipped") == 0:
        depth = float("inf")
    return (depth, 0 if is_selection(stats) else 1)


def prune_plan(set_dir, snaps, keep, older):
    # The newest snapshot is always kept, and so is the newest one with the widest scope,
    # so that a later snapshot of a few files can never push out the last complete one.
    ranks = [scope_rank(read_stats(set_dir, snap["name"])) for snap in snaps]
    widest = max(i for i, rank in enumerate(ranks) if rank == max(ranks)) if ranks else -1
    doomed = []
    now = datetime.now()
    for i, snap in enumerate(snaps[:-1]):
        if i == widest:
            continue
        beyond = len(snaps) - i > keep
        old = older and (now - snap["time"]).total_seconds() > older
        # With both limits given, --keep protects the newest N from --older-than.
        if (beyond and old) if keep and older else (beyond if keep else old):
            doomed.append(snap)
    return doomed


def prune(set_dir, doomed, problems):
    removed = 0
    for snap in doomed:
        try:
            remove_tree(snap["path"])
            removed += 1
        except OSError as e:
            problems.append((snap["path"], e.strerror or str(e)))
            continue
        try:
            os.unlink(os.path.join(set_dir, META_DIR, f"{snap['name']}.json"))
        except OSError:
            pass
    return removed


def usage_error(message):
    fail(f"{escape(message[:1].upper() + message[1:])}.")


def parse(parser, args):
    parser.error = usage_error
    opts, unknown = parser.parse_known_args(args)
    if unknown:
        fail(f"Unknown option: {escape(unknown[0])}")
    if getattr(opts, "jobs", 1) < 1:
        fail("--jobs requires a positive integer.")
    return opts


def resolve_targets(targets, problems):
    groups = {}
    for target in targets or ["."]:
        full = source_dir(target)
        try:
            st = os.stat(full)
        except OSError as e:
            problems.append((target, e.strerror or str(e)))
            continue
        if stat.S_ISDIR(st.st_mode):
            groups[full] = None
        elif stat.S_ISREG(st.st_mode):
            parent, name = os.path.split(full)
            names = groups.setdefault(parent, [])
            if names is not None and name not in names:
                names.append(name)
        else:
            problems.append((target, "Not a regular file"))
    return groups


def group_filter(job, src):
    opts = job["opts"]
    options = filter_options(opts, read_ignore_file(src) + split_list(opts.ignore))
    return options, build_filter(options, job["depth"])


def merge(counts, ctx):
    for key, value in ctx["counts"].items():
        counts[key] += value


def snapshot_group(job, root, src, only):
    opts = job["opts"]
    dry_run = opts.dry_run
    if root == src:
        fail("The backup location cannot be the folder that is backed up.")
    set_dir = find_set(root, src)
    options, flt = group_filter(job, src)

    lock = None
    if not dry_run:
        try:
            os.makedirs(os.path.join(set_dir, META_DIR), exist_ok=True)
        except OSError as e:
            fail(f"Cannot create '{escape(set_dir)}': {escape(e.strerror or str(e))}")
        lock = acquire_lock(set_dir)

    snaps = list_snapshots(set_dir)
    prev = snaps[-1]["path"] if snaps else None
    stamp = datetime.now().strftime(STAMP)
    name = stamp
    n = 1
    # When the clock was set back, the new snapshot is numbered after the newest one, so names always sort in the order they were made.
    if snaps and stamp <= snaps[-1]["name"][:19]:
        stamp = snaps[-1]["name"][:19]
        n = int(snaps[-1]["name"][20:] or 1) + 1
        name = f"{stamp}-{n}"
    while os.path.lexists(os.path.join(set_dir, name)):
        n += 1
        name = f"{stamp}-{n}"
    final = os.path.join(set_dir, name)
    partial = final + PARTIAL

    # Files named on the command line are stored as they are; filters only apply to what a search finds.
    sized = only is None
    ctx = new_context(src, partial, prev, flt["follow"], flt["min_size"] if sized else 0, flt["max_size"] if sized else 0, dry_run, listing=job["listing"])
    skip_rel = os.path.relpath(root, src) if is_inside(root, src) else None
    counts = ctx["counts"]
    pruned = 0
    try:
        if not dry_run:
            write_file(os.path.join(set_dir, META_DIR, "source"), src + "\n")
            for leftover in os.listdir(set_dir):
                if leftover.endswith(PARTIAL):
                    remove_tree(os.path.join(set_dir, leftover))
        try:
            seconds = run_store(ctx, flt, opts.jobs, skip_rel, job["show"], "Backing up", root_meta=True, only=only)
        except BaseException:
            if not dry_run and os.path.lexists(partial):
                remove_tree(partial)
            raise

        if not (counts["files"] or counts["symlinks"] or counts["dirs"]):
            final = None
            if not dry_run:
                remove_tree(partial)
                if not snaps:
                    shutil.rmtree(os.path.join(set_dir, META_DIR), ignore_errors=True)
                    try:
                        os.rmdir(set_dir)
                    except OSError:
                        pass
        elif not dry_run:
            os.rename(partial, final)
            link = os.path.join(set_dir, "latest")
            try:
                os.symlink(name, link + ".tmp")
                os.replace(link + ".tmp", link)
            except OSError:
                pass
            stats = {k: counts[k] for k in ["files", "bytes", "cloned", "reused", "copied", "copied_bytes", "symlinks"]}
            stats.update({
                "directories": counts["dirs"], "subdirs_skipped": counts["subdir"],
                "failed": len(ctx["problems"]), "seconds": round(seconds, 3),
                "options": options, "scope": {"files": only, "depth": flt["depth"]},
            })
            write_file(os.path.join(set_dir, META_DIR, f"{name}.json"), json.dumps(stats) + "\n")
            if job["keep"]:
                pruned = prune(set_dir, prune_plan(set_dir, list_snapshots(set_dir), job["keep"], 0), ctx["problems"])
    except OSError as e:
        fail(f"Cannot write to '{escape(shown(str(e.filename or set_dir)))}': {escape(e.strerror or str(e))}")
    finally:
        if lock:
            release_lock(lock)
    return ctx, final, pruned


def run_snapshots(job):
    root = backup_root(job["opts"].output)
    counts = defaultdict(int)
    finals = []
    pruned = 0
    for src, only in job["groups"].items():
        ctx, final, gone = snapshot_group(job, root, src, only)
        merge(counts, ctx)
        job["problems"] += ctx["problems"]
        pruned += gone
        if final:
            finals.append(final)
    rows = [("Snapshot", f"[dim]{escape(shown(short(final)))}[/dim]") for final in finals[:3]]
    if len(finals) > 3:
        rows.append(("", f"[dim]... and {len(finals) - 3:,} more in {escape(shown(short(root)))}[/dim]"))
    if pruned:
        rows.append(("Pruned", f"{pruned:,} old snapshot{'s' if pruned != 1 else ''}"))
    return {"counts": counts, "rows": rows, "json": {"snapshots": [shown(f) for f in finals], "pruned": pruned}, "stdout": finals}


def run_sidecar(job):
    opts = job["opts"]
    counts = defaultdict(int)
    for src, only in job["groups"].items():
        options, flt = group_filter(job, src)
        flt["backups"] = True
        sized = only is None
        ctx = new_context(
            src, src, None, flt["follow"], flt["min_size"] if sized else 0, flt["max_size"] if sized else 0,
            opts.dry_run, "sidecar", f"{job['ts']}{SIDECAR}", opts.force, False, job["listing"],
        )
        try:
            run_store(ctx, flt, opts.jobs, None, job["show"], "Backing up", only=only)
        except OSError as e:
            job["problems"].append((src, e.strerror or str(e)))
        merge(counts, ctx)
        job["problems"] += ctx["problems"]
    return {"counts": counts, "rows": [], "json": {}, "stdout": []}


def run_mirror(job):
    opts = job["opts"]
    dest = source_dir(opts.mirror)
    names = set()
    owned = []
    for src, only in job["groups"].items():
        if dest == src:
            fail("The mirror cannot be the folder that is backed up.")
        for name in [os.path.basename(src) or "root"] if only is None else only:
            if name in names:
                fail(f"Two targets are named '{escape(name)}'. A mirror needs different names.")
            names.add(name)
        if only is not None:
            continue
        name = os.path.basename(src) or "root"
        dst = os.path.join(dest, name)
        if name == META_DIR:
            fail(f"A folder named '{META_DIR}' cannot be mirrored, because bak keeps its own notes under that name.")
        if is_inside(src, dst):
            fail(f"The mirror of '{escape(short(src))}' would be '{escape(short(dst))}', which is the folder itself or holds it. Choose another [cyan]-m[/cyan].")
        # bak notes which folder each mirror belongs to, so --delete never empties a folder that is not a backup.
        owner = mirror_owner(dest, name)
        if owner is not None and owner != src:
            fail(f"'{escape(short(dst))}' is the mirror of '{escape(short(owner))}'. Two folders cannot share one mirror.")
        if owner is None and opts.delete:
            try:
                foreign = bool(os.listdir(dst))
            except NotADirectoryError:
                foreign = True
            except OSError:
                foreign = False
            if foreign:
                fail(f"'{escape(short(dst))}' already exists and was not made by bak, so [cyan]--delete[/cyan] could remove files that are not a backup. Run once without --delete to adopt it, or choose another [cyan]-m[/cyan].")
        owned.append((name, src))
    if not opts.dry_run:
        try:
            os.makedirs(os.path.join(dest, META_DIR) if owned else dest, exist_ok=True)
            for name, src in owned:
                write_file(os.path.join(dest, META_DIR, name), src + "\n")
        except OSError as e:
            fail(f"Cannot write to '{escape(dest)}': {escape(e.strerror or str(e))}")

    counts = defaultdict(int)
    for src, only in job["groups"].items():
        options, flt = group_filter(job, src)
        whole = only is None
        dst = os.path.join(dest, os.path.basename(src) or "root") if whole else dest
        ctx = new_context(
            src, dst, None, flt["follow"], flt["min_size"] if whole else 0, flt["max_size"] if whole else 0,
            opts.dry_run, "mirror", "", False, opts.delete and whole, job["listing"],
        )
        skip_rel = os.path.relpath(dest, src) if is_inside(dest, src) else None
        try:
            run_store(ctx, flt, opts.jobs, skip_rel, job["show"], "Mirroring", root_meta=True, only=only)
        except OSError as e:
            job["problems"].append((dst, e.strerror or str(e)))
        merge(counts, ctx)
        job["problems"] += ctx["problems"]
    rows = [("Mirror", f"[dim]{escape(shown(short(dest)))}[/dim]")]
    return {"counts": counts, "rows": rows, "json": {"mirror": shown(dest)}, "stdout": [dest]}


def mirror_owner(dest, name):
    try:
        with open(os.path.join(dest, META_DIR, name), encoding="utf-8", errors="surrogateescape") as f:
            return f.read().strip()
    except OSError:
        return None


def padded_read(f, short):
    # The tar header promises a size, so a file that shrinks or fails while it is read is filled up with zeros.
    def read(n):
        try:
            data = f.read(n)
        except OSError:
            data = b""
        if len(data) < n:
            short.append(True)
            data += bytes(n - len(data))
        return data
    return read


def add_to_tar(archive, full, name, st):
    # The header is built from the stat result already at hand; tarfile.add would look everything up again.
    info = tarfile.TarInfo(name)
    info.mtime = int(st.st_mtime)
    info.mode = stat.S_IMODE(st.st_mode)
    info.uid = st.st_uid
    info.gid = st.st_gid
    if stat.S_ISDIR(st.st_mode):
        info.type = tarfile.DIRTYPE
        archive.addfile(info)
    elif stat.S_ISLNK(st.st_mode):
        info.type = tarfile.SYMTYPE
        info.linkname = os.readlink(full)
        archive.addfile(info)
    else:
        info.size = st.st_size
        short = []
        with open(full, "rb") as f:
            archive.addfile(info, types.SimpleNamespace(read=padded_read(f, short)))
        if short:
            raise OSError(errno.EIO, "Changed while it was read, so its copy in the archive is incomplete")


def run_archive(job):
    opts = job["opts"]
    path = os.path.abspath(os.path.expanduser(opts.archive))
    ext, kind = archive_type(path)
    if not kind:
        fail(f"Cannot tell the archive type of '{escape(opts.archive)}'. Use one of: {', '.join(ARCHIVE_TYPES)}.")
    path = f"{path[:-len(ext)]}{job['ts']}{ext}"
    if not opts.dry_run:
        check_output(path, opts.force)
    tmp = f"{path}.tmp{os.getpid()}"
    own = {os.path.basename(path), os.path.basename(tmp)}
    home = os.path.realpath(os.path.dirname(path))

    counts = defaultdict(int)
    problems = job["problems"]
    entries = []
    tops = set()
    with (c.status("[cyan]Scanning...", spinner="dots") if job["show"] else nullcontext()):
        for src, only in job["groups"].items():
            for name in [os.path.basename(src) or "root"] if only is None else only:
                if name in tops:
                    fail(f"Two targets are named '{escape(name)}'. An archive needs different names.")
                tops.add(name)
            if only is not None:
                for name in only:
                    try:
                        entries.append((f"{src}/{name}", name, os.stat(f"{src}/{name}")))
                    except OSError as e:
                        problems.append((f"{src}/{name}", e.strerror or str(e)))
                continue
            options, flt = group_filter(job, src)
            top = os.path.basename(src) or "root"
            try:
                entries.append((src, top, os.stat(src)))
            except OSError as e:
                problems.append((src, e.strerror or str(e)))
                continue
            for rel, st in walk(src, flt, problems, None, counts, True):
                # The archive is not packed into itself.
                if os.path.basename(rel) in own and os.path.realpath(os.path.dirname(f"{src}/{rel}")) == home:
                    continue
                entries.append((f"{src}/{rel}", f"{top}/{rel}", st))
    for _, _, st in entries:
        if stat.S_ISDIR(st.st_mode):
            counts["dirs"] += 1
        elif stat.S_ISLNK(st.st_mode):
            counts["symlinks"] += 1
        else:
            counts["files"] += 1
            counts["bytes"] += st.st_size
    counts["dirs"] -= sum(1 for only in job["groups"].values() if only is None)

    rows = []
    if not opts.dry_run and (counts["files"] or counts["symlinks"] or counts["dirs"]):
        progress = new_progress(True) if job["show"] else None
        try:
            if progress is not None:
                task = progress.add_task("[cyan]Archiving...", total=counts["bytes"] or 1, files="")
                progress.start()
            done_bytes = 0
            done = 0
            if kind == "zip":
                archive = zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, allowZip64=True, strict_timestamps=False)
            else:
                archive = tarfile.open(tmp, kind)
            with archive:
                for full, name, st in entries:
                    try:
                        if kind == "zip" and not is_text(name):
                            raise ValueError("The name is not valid UTF-8 and cannot be stored in a zip archive")
                        if kind != "zip":
                            add_to_tar(archive, full, name, st)
                        elif stat.S_ISLNK(st.st_mode):
                            info = zipfile.ZipInfo(name, time.localtime(max(st.st_mtime, 315532800))[:6])
                            info.create_system = 3
                            info.external_attr = (stat.S_IFLNK | 0o777) << 16
                            archive.writestr(info, os.readlink(full))
                        else:
                            archive.write(full, name)
                        if job["listing"]:
                            print_lines([("Added", name)])
                    except (OSError, ValueError) as e:
                        problems.append((full, getattr(e, "strerror", None) or str(e)))
                    if stat.S_ISREG(st.st_mode):
                        done_bytes += st.st_size
                        done += 1
                    if progress is not None:
                        progress.update(task, completed=done_bytes, files=f"{done:,}/{counts['files']:,} files")
            os.replace(tmp, path)
        except (OSError, ValueError) as e:
            clear_part(tmp)
            fail(f"Cannot write '{escape(shown(short(path)))}': {escape(getattr(e, 'strerror', None) or str(e))}")
        except BaseException:
            clear_part(tmp)
            raise
        finally:
            if progress is not None:
                progress.stop()
        rows.append(("Packed", human_size(os.path.getsize(path))))
    rows.append(("Archive", f"[dim]{escape(shown(short(path)))}[/dim]"))
    return {"counts": counts, "rows": rows, "json": {"archive": shown(path)}, "stdout": [path]}


def run_backup(args):
    parser = argparse.ArgumentParser(prog="bak", add_help=False)
    parser.add_argument("targets", nargs="*")
    parser.add_argument("-r", "--recursive", action="store_true")
    parser.add_argument("-d", "--depth", type=int, default=0)
    parser.add_argument("-s", "--sidecar", action="store_true")
    parser.add_argument("-a", "--archive", metavar="FILE")
    parser.add_argument("-m", "--mirror", metavar="DIR")
    parser.add_argument("-o", "--output", metavar="DIR")
    parser.add_argument("-k", "--keep", type=int)
    parser.add_argument("-f", "--force", action="store_true")
    parser.add_argument("-t", "--timestamp", action="store_true")
    parser.add_argument("-p", "--print", action="store_true")
    parser.add_argument("-q", "--quiet", action="store_true")
    parser.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 4)
    parser.add_argument("-L", "--follow", action="store_true")
    parser.add_argument("--delete", action="store_true")
    parser.add_argument("--no-junk", action="store_true")
    parser.add_argument("--no-dev", action="store_true")
    parser.add_argument("--no-hidden", action="store_true")
    parser.add_argument("--ext", action="append")
    parser.add_argument("--include", action="append")
    parser.add_argument("--ignore", action="append")
    parser.add_argument("--min-size")
    parser.add_argument("--max-size")
    parser.add_argument("--json", metavar="FILE")
    parser.add_argument("--dry-run", action="store_true")
    opts = parse(parser, args)

    chosen = [name for name, on in [("-s", opts.sidecar), ("-a", opts.archive), ("-m", opts.mirror)] if on]
    if len(chosen) > 1:
        fail(f"{' and '.join(chosen)} cannot be used together. Run bak once for each.")
    mode = {"-s": "sidecar", "-a": "archive", "-m": "mirror"}[chosen[0]] if chosen else "snapshot"
    if opts.delete and mode != "mirror":
        fail("--delete only works together with [cyan]-m[/cyan].")
    if opts.output and mode != "snapshot":
        fail(f"--output only sets where snapshots are stored. It cannot be used with [cyan]{chosen[0]}[/cyan].")
    if opts.depth < 0:
        fail("--depth requires a positive integer.")
    keep = opts.keep
    if keep is None and mode == "snapshot" and os.environ.get("BAK_KEEP"):
        try:
            keep = int(os.environ["BAK_KEEP"])
        except ValueError:
            fail("BAK_KEEP requires a positive integer.")
    if keep is not None and (keep < 1 or mode != "snapshot"):
        fail("--keep requires a positive integer and only works for snapshots.")
    if opts.json and opts.json != "-" and not opts.dry_run:
        check_output(opts.json, opts.force)

    targets = opts.targets or ["."]
    problems = []
    job = {
        "opts": opts, "mode": mode, "keep": keep, "problems": problems,
        "depth": opts.depth if opts.depth > 0 else (0 if opts.recursive else 1),
        "ts": f"_{datetime.now().strftime('%Y%m%d-%H%M%S')}" if opts.timestamp else "",
        "show": c.is_terminal and not opts.quiet,
        "listing": not opts.quiet and opts.json != "-" and ((opts.print and OUT_TTY) or (mode == "sidecar" and not OUT_TTY)),
        "groups": resolve_targets(targets, problems),
    }

    if job["show"]:
        where = ", ".join(targets) if len(targets) <= 3 else f"{len(targets)} targets"
        deep = "  ·  recursive" if job["depth"] != 1 else ""
        print_header("bak", f"{mode}  ·  {escape(where)}{deep}  ·  {opts.jobs} worker{'s' if opts.jobs != 1 else ''}")

    start_time = time.monotonic()
    result = {"snapshot": run_snapshots, "sidecar": run_sidecar, "mirror": run_mirror, "archive": run_archive}[mode](job)
    seconds = time.monotonic() - start_time
    counts = result["counts"]
    stored = counts["cloned"] + counts["reused"] + counts["copied"]

    if opts.json and not opts.dry_run:
        doc = {
            "tool": "bak",
            "version": VERSION,
            "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "mode": mode,
            "targets": [shown(src) if only is None else shown(f"{src}/{name}") for src, only in job["groups"].items() for name in (only or [""])],
            "files": counts["files"], "bytes": counts["bytes"],
            "cloned": counts["cloned"], "reused": counts["reused"],
            "copied": counts["copied"], "copied_bytes": counts["copied_bytes"],
            "unchanged": counts["unchanged"], "existing": counts["existing"], "deleted": counts["deleted"],
            "directories": counts["dirs"], "symlinks": counts["symlinks"],
            "skipped": {k: counts[k] for k in ["subdir", "junk", "dev", "hidden", "symlink", "backup", "ignored", "filtered", "special"] if counts[k]},
            "failed": [{"path": shown(p), "reason": r} for p, r in problems],
            "seconds": round(seconds, 3),
        }
        doc.update(result["json"])
        text = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
        if opts.json == "-":
            write_stdout(text)
        else:
            save_output(opts.json, text)
    elif not OUT_TTY and not opts.dry_run and not opts.quiet:
        write_stdout("".join(path + "\n" for path in result["stdout"]))

    print_problems(problems)

    if not (counts["files"] or counts["symlinks"] or counts["dirs"] or counts["deleted"]):
        skipped = skipped_text(counts)
        c.print("[yellow]Nothing to back up.[/yellow]" + (f" [dim]Skipped: {skipped}[/dim]" if skipped else ""))
        if counts["subdir"]:
            c.print("Use [cyan]-r[/cyan] to include subdirectories.")
        sys.exit(EXIT_ERROR if problems else EXIT_SUCCESS)

    if c.is_terminal and not opts.quiet:
        todo = counts["files"] - counts["unchanged"] - counts["existing"]
        rows = [("Would store", f"[green]{todo:,}[/green]") if opts.dry_run else ("Files", f"[green]{counts['files']:,}[/green]")]
        if mode != "archive" and not opts.dry_run:
            if counts["cloned"]:
                rows.append(("Cloned", f"[cyan]{counts['cloned']:,}[/cyan] [dim]copy-on-write, no extra space[/dim]"))
            if counts["reused"]:
                rows.append(("Reused", f"[cyan]{counts['reused']:,}[/cyan] [dim]unchanged, shared with previous[/dim]"))
            if counts["copied"]:
                rows.append(("Copied", f"{counts['copied']:,} [dim]({human_size(counts['copied_bytes'])})[/dim]"))
        if counts["unchanged"]:
            rows.append(("Unchanged", f"{counts['unchanged']:,}"))
        if counts["existing"]:
            rows.append(("Existing", f"[yellow]{counts['existing']:,}[/yellow] [dim]kept, use -f to overwrite[/dim]"))
        if counts["deleted"]:
            rows.append(("Would delete" if opts.dry_run else "Deleted", f"[red]{counts['deleted']:,}[/red]"))
        if mode != "sidecar":
            rows.append(("Folders", f"{counts['dirs']:,}"))
        if counts["symlinks"]:
            rows.append(("Symlinks", f"{counts['symlinks']:,}"))
        if skipped_text(counts):
            rows.append(("Skipped", f"[yellow]{skipped_text(counts)}[/yellow]"))
        rows.append(("Failed", f"[red]{len(problems):,}[/red]"))
        rows.append(("Size", human_size(counts["bytes"])))
        rows.append(("Time", f"[cyan]{human_time(seconds)}[/cyan]"))
        if not opts.dry_run and seconds > 0.05 and stored:
            speed = f"{stored / seconds:,.0f} files/s"
            if counts["copied_bytes"] > CHUNK_SIZE:
                speed += f"  ·  {human_size(counts['copied_bytes'] / seconds)}/s"
            rows.append(("Speed", speed))
        rows += result["rows"]
        if opts.json and opts.json != "-" and not opts.dry_run:
            rows.append(("JSON", f"[dim]{escape(opts.json)}[/dim]"))
        print_summary(f"bak · {mode}" + (" · dry run" if opts.dry_run else ""), rows)
        if counts["subdir"]:
            c.print("Use [cyan]-r[/cyan] to include subdirectories.")

    sys.exit(EXIT_ERROR if problems else EXIT_SUCCESS)


def run_list(args):
    parser = argparse.ArgumentParser(prog="bak list", add_help=False)
    parser.add_argument("directory", nargs="?")
    parser.add_argument("-o", "--output", metavar="DIR")
    parser.add_argument("-f", "--force", action="store_true")
    parser.add_argument("--json", metavar="FILE")
    opts = parse(parser, args)

    if opts.json and opts.json != "-":
        check_output(opts.json, opts.force)
    src, set_dir = locate_set(backup_root(opts.output), source_dir(opts.directory))
    snaps = list_snapshots(set_dir)
    for snap in snaps:
        snap["stats"] = read_stats(set_dir, snap["name"])

    if opts.json:
        doc = {
            "tool": "bak",
            "version": VERSION,
            "source": shown(src),
            "location": shown(set_dir),
            "snapshots": [
                {
                    "name": s["name"], "path": shown(s["path"]), "scope": scope_text(s["stats"]),
                    "files": s["stats"].get("files"), "bytes": s["stats"].get("bytes"),
                    "copied_bytes": s["stats"].get("copied_bytes"), "failed": s["stats"].get("failed"),
                }
                for s in snaps
            ],
        }
        text = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
        if opts.json == "-":
            write_stdout(text)
        else:
            save_output(opts.json, text)
        sys.exit(EXIT_SUCCESS)

    if not OUT_TTY:
        write_stdout("".join(s["path"] + "\n" for s in snaps))
        sys.exit(EXIT_SUCCESS)

    print_header("bak list", escape(short(src)))
    if not snaps:
        c.print("[yellow]No snapshots yet.[/yellow] Run [cyan]bak[/cyan] on this folder to create the first one.")
        sys.exit(EXIT_SUCCESS)

    table = Table(box=box.SIMPLE, header_style="dim", padding=(0, 1))
    table.add_column("#", justify="right", style="dim")
    table.add_column("Snapshot")
    table.add_column("When")
    table.add_column("Scope")
    table.add_column("Files", justify="right")
    table.add_column("Size", justify="right")
    table.add_column("New data", justify="right")
    now = datetime.now()
    for i, snap in enumerate(reversed(snaps), 1):
        stats = snap["stats"]
        table.add_row(
            str(i), f"[cyan]{snap['name']}[/cyan]" if i == 1 else snap["name"],
            human_age((now - snap["time"]).total_seconds()), scope_text(stats),
            f"{stats['files']:,}" if "files" in stats else "-",
            human_size(stats["bytes"]) if "bytes" in stats else "-",
            (human_size(stats["copied_bytes"]) if "copied_bytes" in stats else "-") + (" [red]✗[/red]" if stats.get("failed") else ""),
        )
    c.print(table)
    print_summary("bak list", [("Snapshots", f"{len(snaps):,}"), ("Location", f"[dim]{escape(shown(short(set_dir)))}[/dim]")])
    sys.exit(EXIT_SUCCESS)


def run_restore(args):
    parser = argparse.ArgumentParser(prog="bak restore", add_help=False)
    parser.add_argument("path", nargs="?")
    parser.add_argument("-n", "--snapshot", metavar="NAME")
    parser.add_argument("-o", "--output", metavar="DIR")
    parser.add_argument("--to", metavar="PATH")
    parser.add_argument("-q", "--quiet", action="store_true")
    parser.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 4)
    parser.add_argument("--dry-run", action="store_true")
    opts = parse(parser, args)

    original = source_dir(opts.path)
    root = backup_root(opts.output)
    # A snapshot may cover only part of a folder, so the nearest folder and the newest snapshot that hold the path are used.
    holding = []
    for src, set_dir, snaps in sets_above(root, original):
        rel = "" if original == src else os.path.relpath(original, src)
        hits = matching(snaps, opts.snapshot) if opts.snapshot else snaps
        holding = [s for s in hits if not rel or os.path.lexists(os.path.join(s["path"], rel))]
        if holding:
            break
    if not holding:
        which = f"snapshot '{escape(opts.snapshot)}'" if opts.snapshot else "any snapshot"
        fail(f"'{escape(short(original))}' is not in {which} in [dim]{escape(short(root))}[/dim].")
    for s in holding:
        s["item"] = os.path.join(s["path"], rel) if rel else s["path"]
        s["whole"] = os.path.isdir(s["item"]) and not os.path.islink(s["item"])
    snap = holding[-1]
    notes = []
    # A folder is restored from the newest snapshot that covers all of it, not from a later one of a few files.
    if snap["whole"] and not opts.snapshot:
        complete = [s for s in holding if s["whole"] and covers_all(read_stats(set_dir, s["name"]))]
        if complete and complete[-1] is not snap:
            newer = len(holding) - 1 - holding.index(complete[-1])
            snap = complete[-1]
            notes.append(f"{newer:,} newer snapshot{'s cover' if newer != 1 else ' covers'} only part of this folder. Use [cyan]-n[/cyan] to restore from one of them.")
    item = snap["item"]
    whole = snap["whole"]
    if whole and not covers_all(read_stats(set_dir, snap["name"])):
        notes.append(f"This snapshot covers only part of the folder ({scope_text(read_stats(set_dir, snap['name']))}). Use [cyan]bak list[/cyan] to see the others.")

    if opts.to:
        target = os.path.abspath(os.path.expanduser(opts.to))
        if rel and os.path.isdir(target):
            target = os.path.join(target, os.path.basename(rel))
    elif not os.path.lexists(original):
        target = original
    else:
        target = f"{original}.restored-{snap['name']}" if whole else add_suffix(original, f".restored-{snap['name']}")
    if os.path.lexists(target):
        fail(f"'{escape(short(target))}' already exists. Restore never overwrites; choose another [cyan]--to[/cyan].")

    show = c.is_terminal and not opts.quiet
    if show:
        print_header("bak restore", f"{snap['name']}  ·  {escape(shown(rel or short(src)))}")
    for note in notes:
        c.print(f"[yellow]→[/yellow] {note}")

    ctx = new_context(item, target, dry_run=opts.dry_run)
    counts = ctx["counts"]
    problems = ctx["problems"]
    start_time = time.monotonic()
    try:
        if not opts.dry_run:
            os.makedirs(os.path.dirname(target), exist_ok=True)
        if whole:
            try:
                run_store(ctx, new_filter(), opts.jobs, None, show, "Restoring", root_meta=True)
            except BaseException:
                if not opts.dry_run and os.path.lexists(target):
                    remove_tree(target)
                raise
        else:
            st = os.lstat(item)
            if stat.S_ISLNK(st.st_mode):
                counts["symlinks"] += 1
                if not opts.dry_run:
                    os.symlink(os.readlink(item), target)
            else:
                counts["files"] += 1
                counts["bytes"] += st.st_size
                if not opts.dry_run:
                    mask = os.umask(0)
                    try:
                        store_file(ctx, item, target, "", st)
                    finally:
                        os.umask(mask)
    except OSError as e:
        fail(f"Cannot restore to '{escape(shown(str(e.filename or target)))}': {escape(e.strerror or str(e))}")

    print_problems(problems)
    if not OUT_TTY and not opts.dry_run and not opts.quiet:
        write_stdout(target + "\n")
    if c.is_terminal and not opts.quiet:
        rows = [
            ("To restore" if opts.dry_run else "Restored", f"[green]{counts['files']:,}[/green] file{'s' if counts['files'] != 1 else ''}"),
            ("Folders", f"{counts['dirs']:,}"),
            ("Failed", f"[red]{len(problems):,}[/red]"),
            ("Size", human_size(counts["bytes"])),
            ("Time", f"[cyan]{human_time(time.monotonic() - start_time)}[/cyan]"),
            ("From", f"[dim]{escape(shown(short(item)))}[/dim]"),
            ("To", f"[dim]{escape(shown(short(target)))}[/dim]"),
        ]
        print_summary("bak restore · dry run" if opts.dry_run else "bak restore", rows)

    sys.exit(EXIT_ERROR if problems else EXIT_SUCCESS)


def load_trees(opts, show):
    src, set_dir, snaps = open_set(opts.directory, opts.output)
    snap = pick_snapshot(snaps, opts.snapshot)
    if not os.path.isdir(src):
        fail(f"'{escape(short(src))}' no longer exists. Use [cyan]bak restore[/cyan] to bring it back.")
    if show:
        print_header(f"bak {opts.command}", f"{escape(short(src))}  ·  {snap['name']}")
    problems = []
    stats = read_stats(set_dir, snap["name"])
    options = stats.get("options") or {}
    scope = stats.get("scope") or {}
    # The folder is read the way the snapshot was made, so only what the snapshot set out to cover is compared.
    if scope.get("files") is not None:
        current = {}
        get_stat = os.stat if options.get("follow") else os.lstat
        for name in scope["files"]:
            try:
                current[name] = get_stat(f"{src}/{name}")
            except FileNotFoundError:
                pass
            except OSError as e:
                problems.append((f"{src}/{name}", e.strerror or str(e)))
    else:
        root = os.path.dirname(set_dir)
        skip_rel = os.path.relpath(root, src) if is_inside(root, src) else None
        current = collect(src, build_filter(options, scope.get("depth", 0)), problems, show, "Scanning", skip_rel)
    stored = collect(snap["path"], new_filter(), problems, show, "Reading snapshot")
    return src, snap, current, stored, problems


def print_report(report, opts, hidden_label):
    if opts.quiet:
        return
    if not OUT_TTY:
        write_stdout("".join(f"{status:<8} {path}\n" for status, _, path in report))
        return
    shown_count = defaultdict(int)
    hidden = 0
    for status, label, path in report:
        shown_count[status] += 1
        if not opts.verbose and shown_count[status] > LIST_LIMIT:
            hidden += 1
            continue
        c.print(Text.from_markup(f"{label}: ") + Text(shown(path)), soft_wrap=True)
    if hidden:
        c.print(f"  [dim]... and {hidden:,} more {hidden_label} (use -v to list all)[/dim]")


def run_diff(args):
    parser = argparse.ArgumentParser(prog="bak diff", add_help=False)
    parser.add_argument("directory", nargs="?")
    parser.add_argument("-n", "--snapshot", metavar="NAME")
    parser.add_argument("-o", "--output", metavar="DIR")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("-q", "--quiet", action="store_true")
    opts = parse(parser, args)
    opts.command = "diff"

    show = c.is_terminal
    start_time = time.monotonic()
    src, snap, current, stored, problems = load_trees(opts, show)

    added = sorted(rel for rel in current if rel not in stored)
    removed = sorted(rel for rel in stored if rel not in current)
    changed = []
    for rel, st in current.items():
        old = stored.get(rel)
        if old is None:
            continue
        if stat.S_IFMT(st.st_mode) != stat.S_IFMT(old.st_mode):
            changed.append(rel)
        elif stat.S_ISLNK(st.st_mode):
            try:
                if os.readlink(f"{src}/{rel}") != os.readlink(f"{snap['path']}/{rel}"):
                    changed.append(rel)
            except OSError as e:
                problems.append((rel, e.strerror or str(e)))
        elif st.st_size != old.st_size or not same_mtime(old.st_mtime_ns, st.st_mtime_ns):
            changed.append(rel)
    changed.sort()

    report = [("ADDED", "[green]→[/green] Added", p) for p in added]
    report += [("CHANGED", "[yellow]→[/yellow] Changed", p) for p in changed]
    report += [("REMOVED", "[red]→[/red] Removed", p) for p in removed]
    print_report(report, opts, "differences")
    print_problems(problems)

    if show:
        print_summary("bak diff", [
            ("Added", f"[green]{len(added):,}[/green]"),
            ("Changed", f"[yellow]{len(changed):,}[/yellow]"),
            ("Removed", f"[red]{len(removed):,}[/red]"),
            ("Unchanged", f"{len(current) - len(added) - len(changed):,}"),
            ("Failed", f"[red]{len(problems):,}[/red]"),
            ("Time", f"[cyan]{human_time(time.monotonic() - start_time)}[/cyan]"),
            ("Snapshot", f"[dim]{escape(shown(short(snap['path'])))}[/dim]"),
        ])

    if problems:
        sys.exit(EXIT_ERROR)
    sys.exit(EXIT_FAILED if report else EXIT_SUCCESS)


def compare_files(state, wid, entry, bufs):
    try:
        a = os.open(entry["stored"], OPEN_FLAGS | NOFOLLOW)
        try:
            b = os.open(entry["current"], OPEN_FLAGS)
            try:
                same = True
                while same:
                    if HAS_READV:
                        n = os.readv(a, [bufs[0]])
                        m = os.readv(b, [bufs[1]])
                        # The buffers are compared directly, which is many times faster than comparing memoryview slices.
                        same = n == m and (bufs[0] == bufs[1] if n == CHUNK_SIZE else bufs[0][:n] == bufs[1][:n])
                    else:
                        one = os.read(a, CHUNK_SIZE)
                        n = len(one)
                        same = one == os.read(b, CHUNK_SIZE)
                    state["tally"][wid] += n
                    if not n or state["stop"].is_set():
                        break
                entry["same"] = same
            finally:
                os.close(b)
        finally:
            os.close(a)
    except OSError as e:
        entry["error"] = e.strerror or str(e)
    state["finished"][wid] += 1


def compare_worker(state, wid):
    entries = state["entries"]
    bufs = [bytearray(CHUNK_SIZE), bytearray(CHUNK_SIZE)]
    while not state["stop"].is_set():
        with state["lock"]:
            i = next(state["queue"], None)
        if i is None:
            return
        compare_files(state, wid, entries[i], bufs)


def tiny_worker(state):
    entries = state["entries"]
    bufs = [bytearray(CHUNK_SIZE), bytearray(CHUNK_SIZE)]
    for i in state["tiny"]:
        if state["stop"].is_set():
            return
        compare_files(state, state["tiny_slot"], entries[i], bufs)


def run_comparing(entries, jobs, show):
    if not entries:
        return 0
    # Below TINY_SIZE threads only fight over the GIL, so those files get one thread of their own.
    big = [i for i, e in enumerate(entries) if e["size"] >= TINY_SIZE or jobs == 1]
    tiny = [i for i, e in enumerate(entries) if e["size"] < TINY_SIZE and jobs > 1]
    workers = max(1, min(jobs, len(big))) if big else 0
    state = {
        "entries": entries, "queue": iter(big), "lock": threading.Lock(), "stop": threading.Event(),
        "tiny": tiny, "tiny_slot": workers,
        "tally": [0] * (workers + 1), "finished": [0] * (workers + 1),
    }
    todo_bytes = sum(e["size"] for e in entries)
    threads = [threading.Thread(target=compare_worker, args=(state, w), daemon=True) for w in range(workers)]
    if tiny:
        threads.append(threading.Thread(target=tiny_worker, args=(state,), daemon=True))
    start_time = time.monotonic()
    for t in threads:
        t.start()
    progress = None
    task = None
    nap = 0.0005
    try:
        while True:
            alive = any(t.is_alive() for t in threads)
            if progress is not None:
                progress.update(task, completed=sum(state["tally"]), files=f"{sum(state['finished']):,}/{len(entries):,} files")
            elif show and alive and time.monotonic() - start_time > 0.25:
                progress = new_progress(True)
                task = progress.add_task("[cyan]Verifying...", total=todo_bytes or 1, files="")
                progress.start()
            if not alive:
                break
            time.sleep(nap)
            nap = min(0.02, nap * 1.5)
    finally:
        state["stop"].set()
        for t in threads:
            t.join()
        if progress is not None:
            progress.stop()
    return sum(state["tally"])


def run_verify(args):
    parser = argparse.ArgumentParser(prog="bak verify", add_help=False)
    parser.add_argument("directory", nargs="?")
    parser.add_argument("-n", "--snapshot", metavar="NAME")
    parser.add_argument("-o", "--output", metavar="DIR")
    parser.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 4)
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("-q", "--quiet", action="store_true")
    parser.add_argument("--no-new", action="store_true")
    parser.add_argument("--strict", action="store_true")
    opts = parse(parser, args)
    opts.command = "verify"

    show = c.is_terminal
    start_time = time.monotonic()
    src, snap, current, stored, problems = load_trees(opts, show)

    ok = []
    changed = []
    missing = []
    entries = []
    for rel, old in stored.items():
        st = current.get(rel)
        if st is None:
            missing.append(rel)
        elif stat.S_IFMT(st.st_mode) != stat.S_IFMT(old.st_mode):
            changed.append(rel)
        elif stat.S_ISLNK(old.st_mode):
            try:
                (ok if os.readlink(f"{src}/{rel}") == os.readlink(f"{snap['path']}/{rel}") else changed).append(rel)
            except OSError as e:
                problems.append((rel, e.strerror or str(e)))
        elif st.st_size != old.st_size:
            changed.append(rel)
        else:
            entries.append({"path": rel, "stored": f"{snap['path']}/{rel}", "current": f"{src}/{rel}", "size": old.st_size, "same": None, "error": None})
    verified_bytes = run_comparing(entries, opts.jobs, show)
    ok += [e["path"] for e in entries if e["same"]]
    changed += [e["path"] for e in entries if e["same"] is False]
    problems += [(e["path"], e["error"]) for e in entries if e["error"]]
    new = [] if opts.no_new else sorted(rel for rel in current if rel not in stored)

    report = []
    if opts.verbose:
        report += [("OK", "[green]✓[/green] OK", p) for p in sorted(ok)]
    report += [("CHANGED", "[red]✗[/red] Changed", p) for p in sorted(changed)]
    report += [("MISSING", "[yellow]→[/yellow] Missing", p) for p in sorted(missing)]
    report += [("NEW", "[cyan]→[/cyan] New", p) for p in new]
    print_report(report, opts, "files")
    print_problems(problems)

    if show:
        rows = [
            ("Verified", f"[green]{len(ok):,}[/green]"),
            ("Changed", f"[red]{len(changed):,}[/red]"),
            ("Missing", f"[yellow]{len(missing):,}[/yellow]"),
        ]
        if not opts.no_new:
            rows.append(("New", f"[cyan]{len(new):,}[/cyan]"))
        rows.append(("Failed", f"[red]{len(problems):,}[/red]"))
        rows.append(("Size", human_size(verified_bytes)))
        rows.append(("Time", f"[cyan]{human_time(time.monotonic() - start_time)}[/cyan]"))
        rows.append(("Snapshot", f"[dim]{escape(shown(short(snap['path'])))}[/dim]"))
        print_summary("bak verify", rows)

    if changed or missing or (opts.strict and new):
        sys.exit(EXIT_FAILED)
    sys.exit(EXIT_ERROR if problems else EXIT_SUCCESS)


def run_prune(args):
    parser = argparse.ArgumentParser(prog="bak prune", add_help=False)
    parser.add_argument("directory", nargs="?")
    parser.add_argument("-o", "--output", metavar="DIR")
    parser.add_argument("-k", "--keep", type=int, default=0)
    parser.add_argument("--older-than", metavar="AGE")
    parser.add_argument("-y", "--yes", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    opts = parse(parser, args)

    if opts.keep < 0 or (not opts.keep and not opts.older_than):
        fail("Say what to keep: [cyan]--keep N[/cyan] or [cyan]--older-than AGE[/cyan] (e.g. 30d).")
    older = parse_age(opts.older_than) if opts.older_than else 0
    src, set_dir, snaps = open_set(opts.directory, opts.output)
    doomed = prune_plan(set_dir, snaps, opts.keep, older)

    print_header("bak prune", escape(short(src)))
    if not doomed:
        c.print(f"[yellow]Nothing to prune.[/yellow] [dim]{len(snaps):,} snapshot{'s' if len(snaps) != 1 else ''}, the newest and the newest complete one are always kept.[/dim]")
        sys.exit(EXIT_SUCCESS)
    for snap in doomed:
        c.print(f"[red]→[/red] {'[DRY-RUN] ' if opts.dry_run else ''}Delete: {snap['name']} [dim]({human_age((datetime.now() - snap['time']).total_seconds())})[/dim]")
    if opts.dry_run:
        sys.exit(EXIT_SUCCESS)
    if not opts.yes:
        if not sys.stdin.isatty():
            fail("Use [cyan]-y[/cyan] to delete snapshots without being asked.")
        answer = c.input(f"Permanently delete {len(doomed):,} snapshot{'s' if len(doomed) != 1 else ''}? \\[y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            c.print("[yellow]Nothing deleted.[/yellow]")
            sys.exit(EXIT_SUCCESS)

    problems = []
    start_time = time.monotonic()
    lock = acquire_lock(set_dir)
    try:
        with c.status("[cyan]Deleting...", spinner="dots") if c.is_terminal else nullcontext():
            removed = prune(set_dir, doomed, problems)
    finally:
        release_lock(lock)
    print_problems(problems)
    print_summary("bak prune", [
        ("Deleted", f"[green]{removed:,}[/green]"),
        ("Kept", f"{len(snaps) - removed:,}"),
        ("Failed", f"[red]{len(problems):,}[/red]"),
        ("Time", f"[cyan]{human_time(time.monotonic() - start_time)}[/cyan]"),
    ])
    sys.exit(EXIT_ERROR if problems else EXIT_SUCCESS)


def usage():
    out = Console(highlight=False)
    out.print(f"[white]bak {VERSION}[/white] - Fast backups of files and folders")
    out.print()
    out.print("[yellow]Usage:[/yellow] bak \\[options] \\[files or directories...]")
    out.print("       bak list    \\[options] \\[directory]")
    out.print("       bak restore \\[options] \\[path]")
    out.print("       bak diff    \\[options] \\[directory]")
    out.print("       bak verify  \\[options] \\[directory]")
    out.print("       bak prune   \\[options] \\[directory]")
    out.print()
    out.print("[yellow]Commands:[/yellow]")
    out.print("  [cyan](default)[/cyan]                Back up the given files and directories")
    out.print("  [cyan]list[/cyan]                     Show the snapshots of a directory")
    out.print("  [cyan]restore[/cyan]                  Restore a file or directory from a snapshot")
    out.print("  [cyan]diff[/cyan]                     Show what changed since a snapshot")
    out.print("  [cyan]verify[/cyan]                   Compare a snapshot with the directory, byte by byte")
    out.print("  [cyan]prune[/cyan]                    Delete old snapshots")
    out.print()
    out.print("[yellow]Backup forms:[/yellow]")
    out.print("  [cyan](default)[/cyan]                Timestamped snapshot in the backup location")
    out.print("  [cyan]-s, --sidecar[/cyan]            Copy next to each file (report.docx.bak)")
    out.print("  [cyan]-a, --archive FILE[/cyan]       One archive (.zip, .tar, .tar.gz, .tar.bz2, .tar.xz)")
    out.print("  [cyan]-m, --mirror DIR[/cyan]         Up-to-date copy in DIR, without history")
    out.print()
    out.print("[yellow]Options:[/yellow]")
    out.print("  [cyan]-r, --recursive[/cyan]          Include subdirectories")
    out.print("  [cyan]-d, --depth N[/cyan]            Include subdirectories down to N levels")
    out.print("  [cyan]-o, --output DIR[/cyan]         Where snapshots are stored (default: ~/Backups)")
    out.print("  [cyan]-k, --keep N[/cyan]             Keep only the newest N snapshots afterwards")
    out.print("  [cyan]-f, --force[/cyan]              Overwrite existing sidecar, archive, and JSON files")
    out.print("  [cyan]-t, --timestamp[/cyan]          Add timestamp to sidecar and archive names")
    out.print("  [cyan]-p, --print[/cyan]              Print a line for every stored file")
    out.print("  [cyan]-q, --quiet[/cyan]              Suppress the header and summary")
    out.print("  [cyan]-j, --jobs N[/cyan]             Parallel workers (default: CPU count)")
    out.print("  [cyan]-L, --follow[/cyan]             Follow symbolic links")
    out.print("  [cyan]    --delete[/cyan]             With -m: delete what no longer exists in the source")
    out.print("  [cyan]    --no-junk[/cyan]            Leave out junk files (.DS_Store, ._*, Thumbs.db)")
    out.print("  [cyan]    --no-dev[/cyan]             Leave out dev directories (.git, node_modules, venv)")
    out.print("  [cyan]    --no-hidden[/cyan]          Leave out hidden files and directories")
    out.print("  [cyan]    --ext LIST[/cyan]           Only files with these extensions (comma-separated)")
    out.print("  [cyan]    --include LIST[/cyan]       Only files matching glob patterns (comma-separated)")
    out.print("  [cyan]    --ignore LIST[/cyan]        Leave out paths matching glob patterns")
    out.print("  [cyan]    --min-size SIZE[/cyan]      Skip smaller files (e.g. 500k, 10M, 2G)")
    out.print("  [cyan]    --max-size SIZE[/cyan]      Skip larger files")
    out.print("  [cyan]    --json FILE[/cyan]          Export the result as JSON (- for stdout)")
    out.print("  [cyan]    --dry-run[/cyan]            Preview without writing anything")
    out.print("  [cyan]    --version[/cyan]            Print version and exit")
    out.print("  [cyan]-h, --help[/cyan]               Show this help")
    out.print()
    out.print("[yellow]Options for list, restore, diff, verify, prune:[/yellow]")
    out.print("  [cyan]-o, --output DIR[/cyan]         Where snapshots are stored")
    out.print()
    out.print("[yellow]Options for restore, diff, verify:[/yellow]")
    out.print("  [cyan]-n, --snapshot NAME[/cyan]      Snapshot to use (default: the newest)")
    out.print()
    out.print("[yellow]Options for restore:[/yellow]")
    out.print("  [cyan]    --to PATH[/cyan]            Restore to PATH (never overwrites)")
    out.print("  [cyan]    --dry-run[/cyan]            Preview without writing anything")
    out.print()
    out.print("[yellow]Options for diff and verify:[/yellow]")
    out.print("  [cyan]-v, --verbose[/cyan]            List every file (verify: files that are OK too)")
    out.print("  [cyan]-q, --quiet[/cyan]              Suppress per-file output, show only summary")
    out.print("  [cyan]    --no-new[/cyan]             With verify: do not report new files")
    out.print("  [cyan]    --strict[/cyan]             With verify: treat new files as a failure")
    out.print()
    out.print("[yellow]Options for prune:[/yellow]")
    out.print("  [cyan]-k, --keep N[/cyan]             Keep the newest N snapshots")
    out.print("  [cyan]    --older-than AGE[/cyan]     Delete snapshots older than AGE (e.g. 12h, 30d)")
    out.print("  [cyan]-y, --yes[/cyan]                Delete without asking")
    out.print("  [cyan]    --dry-run[/cyan]            Show what would be deleted")
    out.print()
    out.print("[yellow]Snapshots:[/yellow]")
    out.print("  NAME is a snapshot name, the start of one (2026-12-08),")
    out.print("  a number (1 is the newest), or latest.")
    out.print("  Without -n, restore uses the newest snapshot that holds the path.")
    out.print()
    out.print("[yellow]Env:[/yellow]")
    out.print("  [cyan]BAK_DEST[/cyan]                 Replace the default backup location")
    out.print("  [cyan]BAK_KEEP[/cyan]                 Keep only the newest N snapshots after every backup")


def interrupt(signum, frame):
    raise KeyboardInterrupt


def main():
    args = sys.argv[1:]

    # After "--" everything is a file name, even "--help".
    options = args[:args.index("--")] if "--" in args else args
    if args and args[0] == "help" or "-h" in options or "--help" in options:
        usage()
        sys.exit(EXIT_SUCCESS)

    if args and args[0] in ("--version", "-V", "version"):
        print(f"bak {VERSION}")
        sys.exit(EXIT_SUCCESS)

    signal.signal(signal.SIGTERM, interrupt)

    if args and args[0] == "list":
        run_list(args[1:])
    elif args and args[0] == "restore":
        run_restore(args[1:])
    elif args and args[0] == "diff":
        run_diff(args[1:])
    elif args and args[0] == "verify":
        run_verify(args[1:])
    elif args and args[0] == "prune":
        run_prune(args[1:])
    else:
        run_backup(args)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        c.print("\n[yellow]Interrupted.[/yellow]")
        sys.exit(130)
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(141)
    except OSError as e:
        fail(f"{escape(e.strerror or str(e))}" + (f": '{escape(shown(str(e.filename)))}'" if e.filename else ""))
