"""Watch each site's bill folder (OneDrive-synced SharePoint) and add new bills to its master workbook.

    bill-reader watch sites.csv
    bill-reader watch sites.csv --once

sites.csv has one row per site: Site, Folder, Master, Enabled (Folder and Master
may be relative to sites.csv or use %VARIABLES%), and optionally
Plugin, a .py file that reads the site's own kind of bill (plugin.py), and
Evidence, which marks what was read on the bill (evidence.py): Y marks a PDF
where it is and puts a photo's marked copy beside the master, a folder puts a
marked copy of every bill there. Subfolders are watched too. Each site has its own scanner thread; the bills are read one at a
time by one reader, so the models are loaded once. What was read is kept in a
local database. A master gets the new rows once no new bill has come for it
for --quiet seconds, or, while bills keep coming, every --write-every seconds;
one that cannot be written, as when it is open, is tried again after --retry
seconds. Rows already in a master are never changed (master.py).
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import logging
import os
import platform
import queue
import re
import shutil
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, NamedTuple

from .evidence import from_json, has_marks, is_encrypted, mark_pdf, mark_photo, page_marks, to_json
from .master import ID, MASTER_COLUMNS, PAGE, READ_AT, SITE, SOURCE, MasterLocked, MasterRefused, is_locked, write_master
from .plugin import PLUGIN_SUFFIXES, PluginError, extra_columns, load as load_plugin, read_rows
from .reader import PDF_SUFFIXES, SUPPORTED_SUFFIXES, PageDone, FileFinished, PageReader, has_bill_values, iter_pages
from .record import COLUMNS, with_zeros

log = logging.getLogger("bill_reader.watch")

_ON = {"", "y", "yes", "true", "1", "是"}
_OFF = {"n", "no", "false", "0", "否"}
_STATUS = {"done": "完成", "failed": "失敗", "deleted": "來源已刪除"}


@dataclass(frozen=True)
class Site:
    name: str
    folder: Path
    master: Path
    plugin: Path | None = None
    evidence: Path | None = None  # where marked copies go; None when the site's bills are not marked
    in_place: bool = False  # a PDF is marked where it is; only a photo's copy goes to ``evidence``


def _read_text(path: Path) -> str:
    """Saved from Excel as plain CSV, a file is in the code page, not UTF-8."""
    data = path.read_bytes()
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp950")


_UNSET = re.compile(r"%[^%\\/]+%")  # what os.path.expandvars leaves: a variable this computer lacks


def site_path(text: str, base: Path) -> Path:
    """A Folder or Master: %VARIABLES% filled in, and a relative path taken from sites.csv's folder.

    So one sites.csv in a synced folder fits every computer, whose user names differ.
    """
    return (base / os.path.expandvars(text)).resolve()


def missing_paths(sites: Iterable[Site]) -> list[str]:
    """Folders a site needs that this computer lacks, with the paths as resolved, to see which part is off."""
    problems = []
    for site in sites:
        if not site.folder.is_dir():
            problems.append(f"{site.name}: Folder not found: {site.folder}")
        if not site.master.parent.is_dir():
            problems.append(f"{site.name}: the folder of Master not found: {site.master.parent}")
    return problems


def load_sites(path: Path) -> list[Site]:
    rows = list(csv.DictReader(_read_text(path).splitlines()))
    sites: list[Site] = []
    problems: list[str] = []
    for line, raw in enumerate(rows, start=2):
        row = {(key or "").strip().lower(): (value or "").strip() for key, value in raw.items()}
        if not any(row.values()):
            continue
        enabled = row.get("enabled", "").lower()
        if enabled in _OFF:
            continue
        if enabled not in _ON:
            problems.append(f"line {line}: Enabled should be Y or N, not {enabled!r}")
            continue
        name, folder, master = row.get("site", ""), row.get("folder", ""), row.get("master", "")
        paths = "/".join(os.path.expandvars(row.get(key, "")) for key in ("folder", "master", "evidence"))
        unknown = sorted(set(_UNSET.findall(paths)))
        if not (name and folder and master):
            problems.append(f"line {line}: Site, Folder and Master are all needed")
        elif not master.lower().endswith(".xlsx"):
            problems.append(f"line {line}: Master should be an .xlsx file")
        elif unknown:
            problems.append(f"line {line}: no such environment variable: {', '.join(unknown)}")
        elif any(site.name == name for site in sites):
            problems.append(f"line {line}: site {name} is listed twice")
        elif (plugin := row.get("plugin", "")) and not plugin.lower().endswith(".py"):
            problems.append(f"line {line}: Plugin should be a .py file")
        elif plugin and not (path.parent / plugin).is_file():
            problems.append(f"line {line}: Plugin {plugin} not found")
        elif (evidence := _evidence_of(row.get("evidence", ""), name, site_path(folder, path.parent),
                                            site_path(master, path.parent), path.parent)) is None:
            problems.append(f"line {line}: Evidence should be Y, N or a folder outside the site's Folder")
        else:
            copies, in_place = evidence
            sites.append(Site(name, site_path(folder, path.parent), site_path(master, path.parent),
                              (path.parent / plugin).resolve() if plugin else None, copies, in_place))
    if problems:
        raise SystemExit(f"{path}:\n  " + "\n  ".join(problems))
    if not sites:
        raise SystemExit(f"{path}: no site is enabled (columns: Site, Folder, Master, Enabled)")
    return sites


def _evidence_of(text: str, name: str, folder: Path, master: Path, base: Path) -> tuple[Path | None, bool] | None:
    """Where a site's marked copies go and whether PDFs are marked in place; None when ``text`` is no setting.

    A folder inside the watched one would have its copies read as new bills.
    """
    if text.lower() in _OFF or not text:
        return (None, False)
    if text.lower() in _ON:
        return (master.parent / "Evidence" / name, True)
    copies = site_path(text, base)  # like Folder and Master: relative to sites.csv, or with %VARIABLES%
    return None if copies.is_relative_to(folder) else (copies, False)


class Listing(NamedTuple):
    """The bill files in a site's folder, or None when the folder cannot be seen."""

    site: str
    files: list[tuple[str, int, float]] | None  # relative path, size, mtime


def list_site(site: Site) -> Listing:
    if not site.folder.is_dir():
        return Listing(site.name, None)
    files = []
    suffixes = (*SUPPORTED_SUFFIXES, *PLUGIN_SUFFIXES) if site.plugin else SUPPORTED_SUFFIXES
    for path in site.folder.rglob("*"):
        if path.suffix.lower() not in suffixes or path.name.startswith(("~$", ".")):
            continue
        try:
            stat = path.stat()
        except OSError:
            continue  # being replaced by the sync client
        if path.is_file():
            files.append((path.relative_to(site.folder).as_posix(), stat.st_size, stat.st_mtime))
    return Listing(site.name, sorted(files))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


_SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    site TEXT, path TEXT, size INTEGER, mtime REAL, sha256 TEXT, status TEXT,
    bills INTEGER, review INTEGER, read_at TEXT, attempts INTEGER, error TEXT,
    PRIMARY KEY (site, path));
CREATE TABLE IF NOT EXISTS bills (id TEXT PRIMARY KEY, site TEXT, sha256 TEXT, row TEXT, replaces TEXT);
CREATE TABLE IF NOT EXISTS placed (id TEXT, master TEXT, kind TEXT, target TEXT, PRIMARY KEY (id, master));
CREATE TABLE IF NOT EXISTS evidence (
    site TEXT, path TEXT, marks TEXT, state TEXT, note TEXT, output TEXT, sha256 TEXT, PRIMARY KEY (site, path));
"""
_EVIDENCE = {"pending": "等待標記（檔案開著或剛更新）", "skipped": "未標記", "failed": "標記失敗"}


class Watcher:
    def __init__(
        self,
        sites: list[Site],
        state: Path,
        *,
        reader: Any = None,
        settle: float = 30,
        write_every: float = 1800,
        quiet: float = 120,
        retry: float = 300,
        attempts: int = 3,
        clock: Callable[[], float] = time.time,
        shared: SharedState | None = None,
    ) -> None:
        self.sites = {site.name: site for site in sites}
        self.shared = shared
        self.state = state
        self.reader = reader
        self.settle = settle
        self.write_every = write_every
        self.quiet = quiet
        self.retry = retry
        self.attempts = attempts
        self.clock = clock
        state.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(state / "watch.db")
        self.db.executescript(_SCHEMA)
        self.dirty: set[str] = set()
        self.written: dict[str, float] = {}
        self.changed: dict[str, float] = {}  # when a master last got something new to write
        self.retry_at: dict[str, float] = {}  # when a master that could not be written is tried again
        self.unseen: set[str] = set()
        for site in sites:  # bills read last time but not yet in a master, as when it could not be written
            key = self._master_key(site)
            if self.db.execute("SELECT 1 FROM bills WHERE site = ? AND id NOT IN (SELECT id FROM placed WHERE master = ?)",
                               (site.name, key)).fetchone():
                self.dirty.add(key)

    @staticmethod
    def _master_key(site: Site) -> str:
        return str(site.master.resolve()).lower()

    # ------------------------------------------------------------------ reading
    def take(self, listing: Listing) -> None:
        """Reads what in a site's listing is new or changed and has stopped changing."""
        site = self.sites[listing.site]
        if listing.files is None:
            if site.name not in self.unseen:
                log.warning("%s: folder not found: %s", site.name, site.folder)
                self.unseen.add(site.name)
            return  # its files are not taken for deleted
        self.unseen.discard(site.name)
        here = {path for path, _, _ in listing.files}
        known = dict(self.db.execute("SELECT path, status FROM files WHERE site = ?", (site.name,)).fetchall())
        gone = [path for path, status in known.items() if path not in here and status != "deleted"]
        for path in gone:
            log.info("%s: %s was removed", site.name, path)
            self.db.execute("UPDATE files SET status = 'deleted' WHERE site = ? AND path = ?", (site.name, path))
        if gone:
            self.db.commit()
            self._changed(site)
        for path, size, mtime in listing.files:
            if self.clock() - mtime >= self.settle:
                self._take_file(site, path, size, mtime)
        if site.evidence is not None:  # marks that waited, as for a file open in Acrobat
            for (path,) in self.db.execute("SELECT path FROM evidence WHERE site = ? AND state = 'pending'", (site.name,)).fetchall():
                if path in here:
                    self._apply_evidence(site, path)

    def _take_file(self, site: Site, relative: str, size: int, mtime: float) -> None:
        entry = self.db.execute(
            "SELECT size, mtime, sha256, status, attempts FROM files WHERE site = ? AND path = ?", (site.name, relative)
        ).fetchone()
        if entry and (entry[0], entry[1]) == (size, mtime) and (entry[3] == "done" or entry[4] >= self.attempts):
            return
        path = site.folder / relative
        try:
            digest = _sha256(path)
        except OSError as error:
            log.info("%s: %s not readable yet (%s)", site.name, relative, error)
            return
        earlier = self.db.execute(
            "SELECT bills, review, read_at FROM files WHERE sha256 = ? AND status IN ('done', 'deleted') AND bills IS NOT NULL",
            (digest,),
        ).fetchone()
        if earlier:  # the same file, moved, renamed or synced again: nothing to read
            self._save_file(site, relative, size, mtime, digest, "done", *earlier, attempts=0, error=None)
            return
        tries = entry[4] + 1 if entry and entry[2] == digest else 1
        self._read(site, path, relative, size, mtime, digest, tries, entry[2] if entry and entry[2] != digest else None)

    def _read(self, site: Site, path: Path, relative: str, size: int, mtime: float, digest: str, tries: int,
              before: str | None = None) -> None:
        """``before`` is the hash of what was at this path until its content changed."""
        started = time.time()
        read_at = time.strftime("%Y-%m-%d %H:%M:%S")
        if site.plugin is not None:
            try:
                found = read_rows(site.plugin, path, site.name)
            except PluginError as error:
                self._failed(site, relative, size, mtime, digest, tries, read_at, [str(error)])
                return
            if found is not None:
                rows = []
                for got in found:
                    row = with_zeros(dict.fromkeys(COLUMNS) | got)
                    row.update({ID: f"{digest[:16]}-p{got[PAGE]}", SITE: site.name, SOURCE: relative, READ_AT: read_at})
                    rows.append({column: row.get(column) for column in MASTER_COLUMNS}
                                | {key: got[key] for key in extra_columns(got)})
                self._keep(site, relative, size, mtime, digest, tries, before, rows, read_at, started)
                if rows:
                    self._evidence(site, relative, None, [])
                return
            if path.suffix.lower() not in SUPPORTED_SUFFIXES:  # a spreadsheet the plugin left: no Taipower bill
                self._keep(site, relative, size, mtime, digest, tries, before, [], read_at, started)
                return
        if self.reader is None:
            log.info("Loading the models...")
            self.reader = PageReader()
        rows, errors, marks, unmarked = [], [], [], []
        for event in iter_pages([path], self.reader):
            if isinstance(event, PageDone):
                if event.record is None or (event.bill is not None and not has_bill_values(event.bill)):
                    continue
                if site.evidence is not None and event.bill is not None:
                    on_page, missing = page_marks(event.bill, event.record.row, event.page_number or 1)
                    marks += on_page
                    unmarked += missing
                row = with_zeros(event.record.row)
                row.update({ID: f"{digest[:16]}-p{event.page_number or 1}", SITE: site.name, SOURCE: relative,
                            PAGE: event.page_number, READ_AT: read_at})
                rows.append({column: row.get(column) for column in MASTER_COLUMNS})
            elif isinstance(event, FileFinished) and event.error:
                errors.append(event.error)
        if errors:
            self._failed(site, relative, size, mtime, digest, tries, read_at, errors)
            return
        self._keep(site, relative, size, mtime, digest, tries, before, rows, read_at, started)
        if rows:
            self._evidence(site, relative, marks, unmarked)

    # ----------------------------------------------------------------- evidence
    def _evidence(self, site: Site, relative: str, marks: list | None, missing: list[str]) -> None:
        """Keeps a file's marks and puts them on it; ``marks`` is None for bills a plugin read."""
        if site.evidence is None:
            return
        note = f"找不到：{', '.join(dict.fromkeys(missing))}" if missing else None
        if marks is None:
            state, note = "skipped", "plugin 讀的帳單不標記"
        elif not marks:
            state, note = "skipped", note or "沒有可標記的值"
        else:
            state = "pending"
        self.db.execute(
            "INSERT INTO evidence (site, path, marks, state, note) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (site, path) DO UPDATE SET marks = excluded.marks, state = excluded.state, note = excluded.note",
            (site.name, relative, json.dumps(to_json(marks or [])), state, note),
        )
        self.db.commit()
        self._apply_evidence(site, relative)

    def _apply_evidence(self, site: Site, relative: str) -> None:
        """Puts a file's waiting marks on it, or on its copy; a file that is open or changing waits."""
        found = self.db.execute("SELECT marks, state, note, output, sha256 FROM evidence WHERE site = ? AND path = ?",
                                (site.name, relative)).fetchone()
        if found is None or found[1] != "pending" or site.evidence is None:
            return
        marks, _, note, output, written = from_json(json.loads(found[0])), *found[1:]
        source = site.folder / relative

        def settle(state: str, text: str | None, output: str | None = output, written: str | None = written) -> None:
            self.db.execute("UPDATE evidence SET state = ?, note = ?, output = ?, sha256 = ? WHERE site = ? AND path = ?",
                            (state, text, output, written, site.name, relative))
            self.db.commit()
            self._changed(site)

        try:
            is_pdf = source.suffix.lower() in PDF_SUFFIXES
            if site.in_place and is_pdf and not is_encrypted(source):
                self._mark_in_place(site, relative, source, marks, note, settle)
                return
            if site.in_place and is_pdf:  # marking it in place would rewrite it without its encryption
                note = "PDF 有加密，不能標在原檔，已另存" + (f"；{note}" if note else "")
            target = site.evidence / f"{relative}.evidence.pdf"
            if target.exists() and (written is None or _sha256(target) != written):
                settle("done", "證據檔已被修改，未覆蓋" + (f"；{note}" if note else ""))
                return
            target.parent.mkdir(parents=True, exist_ok=True)
            temp = target.with_name(f"~${target.name}")
            (mark_pdf if source.suffix.lower() in PDF_SUFFIXES else mark_photo)(source, temp, marks)
            os.replace(temp, target)
            settle("done", note, str(target), _sha256(target))
            log.info("%s: %s marked in %s", site.name, relative, target)
        except Exception as error:  # noqa: BLE001 - the bill is read all the same
            log.warning("%s: %s not marked: %s", site.name, relative, error)
            settle("failed", f"{type(error).__name__}: {error}")

    def _mark_in_place(self, site: Site, relative: str, source: Path, marks: list, note: str | None,
                       settle: Callable[..., None]) -> None:
        """Marks a PDF where it is, keeping its original in the state folder.

        It is taken for the same file afterwards, as a moved one is, so it is not read again.
        """
        entry = self.db.execute("SELECT size, mtime, sha256 FROM files WHERE site = ? AND path = ?", (site.name, relative)).fetchone()
        before = source.stat()
        if entry is None or (before.st_size, before.st_mtime) != (entry[0], entry[1]):
            return  # changed since it was read: it is read again first
        if is_locked(source):
            log.info("%s: %s is open; marked later", site.name, relative)
            return
        if has_marks(source):
            settle("done", "來源檔已有標記" + (f"；{note}" if note else ""), "", entry[2])
            return
        original = self.state / "originals" / site.name / relative
        if not original.exists():
            original.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, original)
        temp = source.with_name(f"~${source.stem}.billreader.tmp")  # not ~$<name>, which is taken for a lock
        try:
            mark_pdf(source, temp, marks)
            now = source.stat()
            if (now.st_size, now.st_mtime) != (before.st_size, before.st_mtime):
                return  # changed while it was marked: it is read again first
            os.replace(temp, source)
        finally:
            temp.unlink(missing_ok=True)
        after, digest = source.stat(), _sha256(source)
        self.db.execute("UPDATE files SET size = ?, mtime = ?, sha256 = ? WHERE site = ? AND path = ?",
                        (after.st_size, after.st_mtime, digest, site.name, relative))
        self.db.execute("UPDATE bills SET sha256 = ? WHERE site = ? AND sha256 = ?", (digest, site.name, entry[2]))
        settle("done", note, "", digest)
        log.info("%s: %s marked in place; the original is in %s", site.name, relative, original)

    def _failed(self, site: Site, relative: str, size: int, mtime: float, digest: str, tries: int, read_at: str,
                errors: list[str]) -> None:
        log.warning("%s: %s failed (try %d of %d): %s", site.name, relative, tries, self.attempts, "; ".join(errors))
        self._save_file(site, relative, size, mtime, digest, "failed", None, None, read_at, attempts=tries, error="; ".join(errors))

    def _keep(self, site: Site, relative: str, size: int, mtime: float, digest: str, tries: int, before: str | None,
              rows: list[dict[str, Any]], read_at: str, started: float) -> None:
        """The rows read from a file, kept until they are written to the master."""
        review = sum(1 for row in rows if row.get("需人工檢查"))
        earlier = self._versions_of(site, relative, before) if before else {}
        for row in rows:
            self.db.execute("INSERT OR IGNORE INTO bills VALUES (?, ?, ?, ?, ?)",
                            (row[ID], site.name, digest, json.dumps(row, ensure_ascii=False), earlier.get(row[PAGE])))
        self._save_file(site, relative, size, mtime, digest, "done", len(rows), review, read_at, attempts=tries, error=None)
        log.info("%s: %s, %d bill(s), %d to review, %.0f s", site.name, relative, len(rows), review, time.time() - started)

    def _versions_of(self, site: Site, relative: str, before: str) -> dict[int | None, str]:
        """By page, the row a new version of a file stands for: the first reading that went into a master.

        A page of the old content that reached no master is forgotten instead,
        so only the newest content is added.
        """
        roots: dict[int | None, str] = {}
        still_used = self.db.execute("SELECT 1 FROM files WHERE sha256 = ? AND status = 'done' AND NOT (site = ? AND path = ?)",
            (before, site.name, relative),).fetchone()
        for row_id, row, replaces in self.db.execute(
            "SELECT id, row, replaces FROM bills WHERE site = ? AND sha256 = ?", (site.name, before)
        ).fetchall():
            root = replaces or row_id
            if self.db.execute("SELECT 1 FROM placed WHERE id = ?", (root,)).fetchone():
                roots[json.loads(row)[PAGE]] = root
            elif not still_used and root == row_id:
                self.db.execute("DELETE FROM bills WHERE id = ?", (row_id,))
        return roots

    def _save_file(self, site: Site, relative: str, size: int, mtime: float, digest: str, status: str,
                   bills: int | None, review: int | None, read_at: str | None, *, attempts: int, error: str | None) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (site.name, relative, size, mtime, digest, status, bills, review, read_at, attempts, error),
        )
        self.db.commit()
        self._changed(site)

    def _changed(self, site: Site) -> None:
        key = self._master_key(site)
        self.dirty.add(key)
        self.changed[key] = self.clock()

    # ------------------------------------------------------------------ writing
    def write_masters(self, *, now: bool = False) -> None:
        """Each master with something new, once reading for it has gone quiet.

        While bills keep coming, a master is still written every --write-every
        seconds; one that could not be written waits --retry seconds.
        """
        for key in sorted(self.dirty):
            clock = self.clock()
            if not now:
                if clock < self.retry_at.get(key, float("-inf")):
                    continue
                quiet = clock - self.changed.get(key, float("-inf")) >= self.quiet
                overdue = clock - self.written.get(key, float("-inf")) >= self.write_every
                if not (quiet or overdue):
                    continue
            sites = [site for site in self.sites.values() if self._master_key(site) == key]
            if sites and self._write(sites[0].master, key, [site.name for site in sites]):
                self.dirty.discard(key)
                self.written[key] = clock
                self.retry_at.pop(key, None)
                if self.shared is not None:
                    self.shared.save(self.db)
            else:
                self.retry_at[key] = clock + self.retry

    def _write(self, master: Path, key: str, names: list[str]) -> bool:
        marks = ",".join("?" * len(names))
        bills: dict[str, dict[str, Any]] = {}
        replaces: dict[str, str | None] = {}
        for row_id, row, root in self.db.execute(f"SELECT id, row, replaces FROM bills WHERE site IN ({marks}) ORDER BY rowid", names):
            bills[row_id], replaces[row_id] = json.loads(row), root
        placed = {row_id: (kind, target) for row_id, kind, target in self.db.execute("SELECT id, kind, target FROM placed WHERE master = ?", (key,))}
        waiting, settled = [], []
        for row_id, row in bills.items():
            if row_id in placed:
                continue
            root = placed.get(replaces[row_id] or "")
            if root is None:
                waiting.append(row)
            elif root[0] == "duplicate":  # the file was already there as another file
                settled.append((row_id, "duplicate", root[1]))
            else:
                settled.append((row_id, "version", replaces[row_id]))
        placed.update({row_id: (kind, target) for row_id, kind, target in settled})
        duplicates = [(bills[row_id], target) for row_id, (kind, target) in placed.items() if kind == "duplicate" and row_id in bills]
        newest = {target: row_id for row_id, (kind, target) in placed.items() if kind == "version" and row_id in bills}
        versions = [(bills[row_id], target) for target, row_id in newest.items()]
        files = [
            [site, path, "沒有帳單頁" if status == "done" and count == 0 else _STATUS.get(status, status),
             count, review, read_at, attempts, error, _evidence_text(*evidence)]
            for site, path, status, count, review, read_at, attempts, error, *evidence in self.db.execute(
                f"SELECT f.site, f.path, f.status, f.bills, f.review, f.read_at, f.attempts, f.error, e.state, e.note, e.output "
                f"FROM files f LEFT JOIN evidence e ON e.site = f.site AND e.path = f.path "
                f"WHERE f.site IN ({marks}) ORDER BY f.site, f.path", names)
        ]
        try:
            result = write_master(master, waiting, bills, duplicates, versions, files, self.state / "backups")
        except MasterLocked as error:
            log.info("%s: %s; trying again next time", master.name, error)
            return False
        except MasterRefused as error:
            log.error("%s not written: %s", master, error)
            return False
        except OSError as error:
            log.warning("%s not written: %s", master, error)
            return False
        self.db.executemany(
            "INSERT OR REPLACE INTO placed VALUES (?, ?, ?, ?)",
            [(placement.id, key, "duplicate" if placement.duplicate_of else "row", placement.duplicate_of) for placement in result.placements]
            + [(row_id, key, kind, target) for row_id, kind, target in settled],
        )
        self.db.commit()
        doubled = sum(1 for placement in result.placements if placement.duplicate_of)
        log.info("%s: %d bill(s) added%s", master.name, result.appended, f", {doubled} already there as another file" if doubled else "")
        return True

    def run_once(self) -> None:
        for site in self.sites.values():
            self.take(list_site(site))
        self.write_masters(now=True)

    def close(self) -> None:
        if self.shared is not None:
            self.shared.save(self.db, force=True)
        self.db.close()


def _evidence_text(state: str | None, note: str | None, output: str | None) -> str | None:
    """A file's marks, as the Files sheet says it."""
    if state is None:
        return None
    if state == "done":
        text = f"已另存：{output}" if output else "已標記在來源檔"
    else:
        text = _EVIDENCE.get(state, state)
    return f"{text}；{note}" if note else text


def _scan(site: Site, listings: queue.Queue, every: float, stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            listings.put(list_site(site))
        except OSError as error:
            log.warning("%s: cannot list %s: %s", site.name, site.folder, error)
        stop.wait(every)


def watch(watcher: Watcher, scan_every: float, stop: threading.Event) -> None:
    listings: queue.Queue = queue.Queue()
    for site in watcher.sites.values():
        threading.Thread(target=_scan, args=(site, listings, scan_every, stop), name=f"scan {site.name}", daemon=True).start()
    while not stop.is_set():
        try:
            watcher.take(listings.get(timeout=5))
        except queue.Empty:
            pass
        watcher.write_masters()


class SingleInstance:
    """Two watchers on one state folder would read every bill twice."""

    def __init__(self, folder: Path) -> None:
        self.path = folder / "watch.lock"
        self.handle: Any = None

    def __enter__(self) -> "SingleInstance":
        import msvcrt

        self.handle = open(self.path, "a+")  # noqa: SIM115
        self.handle.seek(0)
        try:
            msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            self.handle.close()
            raise SystemExit(f"Another watcher is already running on {self.path.parent}") from None
        return self

    def __exit__(self, *exc: object) -> None:
        import msvcrt

        self.handle.seek(0)
        msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
        self.handle.close()


class RunningElsewhere:
    """A note beside sites.csv, BillReader.running, that says which computer watches; for a shared sites.csv.

    SingleInstance only sees this computer: two people opening the same sites.csv
    from a synced folder would each keep a database, read every bill and write
    the same masters. The note is rewritten every ``refresh`` seconds; one not
    rewritten for ``stale`` seconds is from a watcher that is gone. The sync's
    delay leaves a short window, so this guards against a slip, not a race.
    """

    def __init__(self, sites: Path, refresh: float = 600, stale: float = 1800,
                 computer: str | None = None, clock: Callable[[], float] = time.time) -> None:
        self.path = sites.resolve().parent / "BillReader.running"
        self.refresh, self.stale, self.clock = refresh, stale, clock
        self.computer = computer or os.environ.get("COMPUTERNAME") or platform.node()
        self.mine: dict[str, Any] = {}
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None

    def other(self) -> dict[str, Any] | None:
        """The note of a watcher on another computer that is still there."""
        try:
            note = json.loads(self.path.read_text(encoding="utf-8"))
            seen = float(note["seen"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if note.get("computer", "").lower() == self.computer.lower():
            return None  # this computer's own, left by a watcher that stopped; SingleInstance covers this computer
        return note if self.clock() - seen < self.stale else None

    def _write(self) -> None:
        self.mine["seen"] = self.clock()
        temp = self.path.with_name(f"~${self.path.stem}.tmp")
        temp.write_text(json.dumps(self.mine, ensure_ascii=False), encoding="utf-8")
        os.replace(temp, self.path)

    def __enter__(self) -> "RunningElsewhere":
        note = self.other()
        if note is not None:
            since = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(note.get("started", note["seen"]))))
            raise SystemExit(
                f"{note.get('computer')} ({note.get('user', '?')}) has watched these sites since {since}; "
                f"only one computer should. If it no longer does, delete {self.path}")
        self.mine = {"computer": self.computer, "user": os.environ.get("USERNAME", ""), "pid": os.getpid(),
                     "started": self.clock()}
        try:
            self._write()
        except OSError as error:  # a sites.csv nobody may write beside: watch, but others cannot be told
            log.warning("cannot write %s: %s", self.path, error)
            return self
        self.thread = threading.Thread(target=self._keep, name="running note", daemon=True)
        self.thread.start()
        return self

    def _keep(self) -> None:
        while not self.stop.wait(self.refresh):
            try:
                self._write()
            except OSError as error:
                log.warning("cannot write %s: %s", self.path, error)

    def __exit__(self, *exc: object) -> None:
        self.stop.set()
        if self.thread is None:
            return
        self.thread.join()
        try:
            note = json.loads(self.path.read_text(encoding="utf-8"))
            if note.get("computer") == self.computer and note.get("pid") == self.mine["pid"]:
                self.path.unlink()
        except (OSError, ValueError):
            pass


class SharedState:
    """A copy of the database beside sites.csv, BillReader-state\\watch.db, so another computer can carry on.

    The database itself stays on this computer: OneDrive syncing a database while
    it is written breaks it. The copy is made whole in a temporary file and put in
    place in one step, at most every ``every`` seconds after a master is written,
    and when the watcher stops. A computer with no database of its own starts from
    the copy; one with its own keeps it.
    """

    def __init__(self, sites: Path, every: float = 600, computer: str | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.folder = sites.resolve().parent / "BillReader-state"
        self.copy = self.folder / "watch.db"
        self.note = self.folder / "watch.json"
        self.every, self.clock = every, clock
        self.computer = computer or os.environ.get("COMPUTERNAME") or platform.node()
        self.saved = float("-inf")

    def _saved_by(self) -> dict[str, Any]:
        try:
            return json.loads(self.note.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def restore(self, database: Path) -> None:
        """Starts ``database`` from the copy when this computer has none; warns when the copy is newer than its own."""
        if not self.copy.is_file():
            return
        note = self._saved_by()
        by, at = note.get("computer", "?"), float(note.get("saved", 0) or 0)
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(at)) if at else "?"
        if database.exists():
            if by.lower() != self.computer.lower() and at > database.stat().st_mtime:
                log.warning("%s saved %s at %s, after this computer's database was last used; this computer's is "
                            "kept. To carry on from %s's instead, stop, delete %s and start again",
                            by, self.copy, when, by, database)
            return
        try:
            source = sqlite3.connect(f"{self.copy.as_uri()}?mode=ro", uri=True)
            try:
                if source.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise sqlite3.DatabaseError("quick_check failed")
                database.parent.mkdir(parents=True, exist_ok=True)
                target = sqlite3.connect(database)
                try:
                    source.backup(target)
                finally:
                    target.close()
            finally:
                source.close()
        except sqlite3.Error as error:
            database.unlink(missing_ok=True)
            log.warning("cannot carry on from %s (%s); starting with an empty database", self.copy, error)
            return
        log.info("Carrying on from %s, saved by %s at %s", self.copy, by, when)

    def save(self, db: sqlite3.Connection, *, force: bool = False) -> None:
        if not force and self.clock() - self.saved < self.every:
            return
        temp = self.folder / "~$watch.db.tmp"
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            temp.unlink(missing_ok=True)
            target = sqlite3.connect(temp)
            try:
                target.execute("PRAGMA journal_mode=OFF")  # no journal file beside it for OneDrive to pick up
                db.backup(target)
            finally:
                target.close()
            os.replace(temp, self.copy)
            note = self.note.with_name("~$watch.json.tmp")
            note.write_text(json.dumps({"computer": self.computer, "saved": self.clock()}), encoding="utf-8")
            os.replace(note, self.note)
        except (OSError, sqlite3.Error) as error:  # as when OneDrive holds the file: tried again next time
            log.warning("cannot save %s: %s", self.copy, error)
            return
        self.saved = self.clock()


def default_state(sites: Path) -> Path:
    """Kept on this computer: a database in a synced folder is a database OneDrive breaks."""
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    tag = hashlib.sha1(str(sites.resolve()).lower().encode()).hexdigest()[:8]
    return base / "BillReader" / f"watch-{tag}"


def _logging_to(folder: Path) -> None:
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    handlers: list[logging.Handler] = [logging.FileHandler(folder / "watch.log", encoding="utf-8")]
    if sys.stderr is not None:  # a file's name the console's code page lacks must not stop the log
        sys.stderr.reconfigure(errors="replace")
        handlers.append(logging.StreamHandler())
    parent = logging.getLogger("bill_reader")  # bill_reader.watch, and bill_reader.plugin for plugins
    for handler in handlers:
        handler.setFormatter(formatter)
        parent.addHandler(handler)
    parent.setLevel(logging.INFO)


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bill-reader watch", description="Watch each site's bill folder and add new bills to its master workbook")
    parser.add_argument("sites", type=Path, help="CSV with the columns Site, Folder, Master, Enabled")
    parser.add_argument("--state", type=Path, help="folder for the database, log and backups (by default in %%LOCALAPPDATA%%)")
    parser.add_argument("--once", action="store_true", help="read what is new, write the masters and stop (for Task Scheduler)")
    parser.add_argument("--scan-every", type=float, default=60, help="seconds between looks at each folder (default 60)")
    parser.add_argument("--settle", type=float, default=30, help="seconds a file must be unchanged before it is read (default 30)")
    parser.add_argument("--quiet", type=float, default=120, help="seconds with no new bill before a master is written (default 120)")
    parser.add_argument("--write-every", type=float, default=1800,
                        help="while bills keep coming, seconds between writes of a master (default 1800)")
    parser.add_argument("--retry", type=float, default=300, help="seconds before a master that could not be written is tried again (default 300)")
    parser.add_argument("--attempts", type=int, default=3, help="tries for a file that fails to read (default 3)")
    parser.add_argument("--share-state", action="store_true",
                        help="keep a copy of the database beside sites.csv, for another computer to carry on from")
    args = parser.parse_args(list(argv) if argv is not None else None)

    sites = load_sites(args.sites)
    if problems := missing_paths(sites):
        raise SystemExit(f"{args.sites}:\n  " + "\n  ".join(problems))
    state =args.state or default_state(args.sites)
    state.mkdir(parents=True, exist_ok=True)
    _logging_to(state)
    for site in sites:
        if site.plugin is None:
            continue
        try:
            load_plugin(site.plugin)
        except PluginError as error:
            raise SystemExit(f"{site.name}: {error}") from None
        if site.plugin.is_relative_to(site.folder.resolve()):
            log.warning("%s: the plugin %s is in the bill folder: whoever can change that folder can run code here",
                        site.name, site.plugin)
    with SingleInstance(state), RunningElsewhere(args.sites):
        shared = SharedState(args.sites) if args.share_state else None
        if shared is not None:
            shared.restore(state / "watch.db")
        watcher = Watcher(sites, state, settle=args.settle, write_every=args.write_every,
                          quiet=args.quiet, retry=args.retry, attempts=args.attempts, shared=shared)
        log.info("Watching %d site(s); state in %s", len(sites), state)
        for site in sites:
            log.info("%s: %s -> %s", site.name, site.folder, site.master)
        try:
            if args.once:
                watcher.run_once()
            else:
                stop = threading.Event()
                try:
                    watch(watcher, args.scan_every, stop)
                except KeyboardInterrupt:
                    stop.set()
                    watcher.write_masters(now=True)
                    log.info("Stopped")
        finally:
            watcher.close()
    return 0
