"""Pictures that come out of a zip opened in Explorer (Dec 25 2026).

Two things Windows does that the viewer has to make up for:

* Double-clicking a file inside a zip extracts ONLY that file, into its own temp
  folder ("<guid>_Name.zip.abc"). The arrows had nowhere to go and the Tools dialogs
  had no sensible folder to start in. Here the real zip is found again and the media
  beside the clicked file is extracted so it can be walked.
* Dragging files out of a zip offers no file paths at all, only FileGroupDescriptorW
  (the names) + FileContents, so a drop was refused. Here the names are read and the
  files are taken from the zip itself.
"""
import hashlib
import logging
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path

from PySide6.QtCore import QObject, Qt, Signal

from peek.utils import get_media_files, is_archive, is_media, natural_sort_key

_log = logging.getLogger('rfab_viewer')

_DESCRIPTOR = 'application/x-qt-windows-mime;value="FileGroupDescriptorW"'
_TEMP_DIR = re.compile(r'^(?:\{?[0-9a-fA-F-]{36}\}?_|Temp\d+_)(.+?\.zip)(?:\.\w{3})?$', re.IGNORECASE)
_CACHE = Path(tempfile.gettempdir()) / "rfab-viewer-zip"
_MARKER = ".source-zip"

_mapped = {}       # Explorer's lone temp copy -> the same file in our full extraction
last_file = None   # the file of the window whose Home button was pressed


def is_zip_temp(path):
    return bool(_TEMP_DIR.match(Path(path).parent.name))


def mapped(path):
    return _mapped.get(str(path), Path(path))


# --- finding the zip ---

def _explorer_paths():
    """Folders (a zip browses as one) open in Explorer windows right now."""
    if sys.platform != "win32":
        return []
    script = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
              "(New-Object -ComObject Shell.Application).Windows()|"
              "ForEach-Object{try{$_.Document.Folder.Self.Path}catch{}}")
    try:
        out = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, timeout=8, creationflags=subprocess.CREATE_NO_WINDOW,
            stdin=subprocess.DEVNULL,
        ).stdout.decode("utf-8", "replace")
    except Exception as e:
        _log.warning(f"ZIP: could not list Explorer windows: {e}")
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


def _candidate_zips(zip_name=None):
    """Likely zips, best first. With no name (a drag), every zip open in Explorer."""
    wanted = zip_name.lower() if zip_name else None
    seen = set()

    def fits(p):
        key = str(p).lower()
        if key in seen or not is_archive(p) or (wanted and p.name.lower() != wanted):
            return False
        seen.add(key)
        return p.is_file()

    shown_folders = [Path(s) for s in _explorer_paths()]
    for shown in shown_folders:
        # The window may be inside a folder of the zip: walk up to the .zip itself
        for p in [shown, *shown.parents]:
            if fits(p):
                yield p
    if zip_name:  # then a copy lying in, or just above, a folder that is open
        for shown in shown_folders:
            for p in (shown / zip_name, shown.parent / zip_name):
                if fits(p):
                    yield p
    home = Path.home()
    roots = [home / n for n in ("Downloads", "Desktop", "Documents", "Pictures")]
    roots += [home / "OneDrive" / n for n in ("Desktop", "Documents", "Pictures")]
    deadline = time.monotonic() + 6
    for root in roots:
        for folder, dirs, files in os.walk(root):
            if len(Path(folder).relative_to(root).parts) >= 3:
                dirs[:] = []
            for name in files:
                if name.lower().endswith(".zip"):
                    p = Path(folder) / name
                    if fits(p):
                        yield p
            if time.monotonic() > deadline:
                return


def _find_member(zip_name, names_and_sizes):
    """(zip path, [member, ...]) for the zip holding every (name, size or None)."""
    for zip_path in _candidate_zips(zip_name):
        try:
            with zipfile.ZipFile(zip_path) as zf:
                infos = [i for i in zf.infolist() if not i.is_dir()]
        except Exception:
            continue
        found = []
        for name, size in names_and_sizes:
            want = name.replace("\\", "/").lower()
            hit = next((i for i in infos
                        if ("/" + i.filename.lower()).endswith("/" + want)
                        and (size is None or i.file_size == size)), None)
            if hit is None:
                break
            found.append(hit)
        else:
            return zip_path, found
    return None, []


# --- extracting ---

def _clean_old():
    try:
        for d in _CACHE.iterdir():
            if time.time() - d.stat().st_mtime > 2 * 86400:
                shutil.rmtree(d, ignore_errors=True)
    except OSError:
        pass


def _extract_folder(zip_path, member_dir):
    """Extract the media of one folder inside the zip; returns where they are."""
    key = f"{zip_path}|{zip_path.stat().st_mtime_ns}|{member_dir}"
    out = _CACHE / hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
    out.mkdir(parents=True, exist_ok=True)
    os.utime(out)
    (out / _MARKER).write_text(str(zip_path), encoding="utf-8")
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            parent, _, name = info.filename.rpartition("/")
            # Only the bare file name is ever written, so a member path cannot escape
            name = name.replace("\\", "_")
            if info.is_dir() or parent != member_dir or not is_media(name) or ":" in name:
                continue
            target = out / name
            if target.exists() and target.stat().st_size == info.file_size:
                continue
            part = out / f"{name}.{os.getpid()}-{threading.get_ident()}.part"
            try:
                with zf.open(info) as src, open(part, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                os.replace(part, target)
            except Exception as e:
                _log.warning(f"ZIP: could not extract '{info.filename}': {e}")
                part.unlink(missing_ok=True)
    return out


def _expand(path):
    """(extracted siblings, the copy of `path` among them) or None."""
    path = Path(path)
    m = _TEMP_DIR.match(path.parent.name)
    if not m:
        return None
    zip_path, found = _find_member(m.group(1), [(path.name, path.stat().st_size)])
    if zip_path is None:
        _log.warning(f"ZIP: could not find the zip behind '{path}'")
        return None
    out = _extract_folder(zip_path, found[0].filename.rpartition("/")[0])
    copy = out / path.name
    if not copy.exists():
        return None
    _mapped[str(path)] = copy
    files = get_media_files(out)
    _log.info(f"ZIP: '{path.name}' is in '{zip_path}', {len(files)} files to walk")
    return files, copy


def source_folder(path):
    """The folder a person thinks a file is in: for a zip's file, the zip's folder."""
    if not path:
        return ""
    path = Path(path)
    try:
        marker = mapped(path).parent / _MARKER
        if marker.is_file():
            return str(Path(marker.read_text(encoding="utf-8")).parent)
        m = _TEMP_DIR.match(path.parent.name)
        if m:
            zip_path, _ = _find_member(m.group(1), [(path.name, path.stat().st_size)])
            return str(zip_path.parent) if zip_path else ""
        return str(path.parent)
    except OSError:
        return ""


# --- running off the UI thread ---

class _Job(QObject):
    done = Signal(object)


_jobs = set()


def _run(work, then):
    """work() on a thread, then(result) back on the UI thread."""
    job = _Job()
    _jobs.add(job)

    def deliver(result):
        _jobs.discard(job)
        if result is not None:
            try:
                then(result)
            except RuntimeError as e:  # the window was closed meanwhile
                _log.info(f"ZIP: window gone before the zip was ready: {e}")

    job.done.connect(deliver, Qt.ConnectionType.QueuedConnection)

    def target():
        try:
            result = work()
        except Exception:
            _log.error("ZIP: failed", exc_info=True)
            result = None
        job.done.emit(result)

    threading.Thread(target=target, daemon=True).start()


def expand_async(path, then):
    """For a lone file out of a zip: then(files, copy) once its neighbours are out."""
    if path and is_zip_temp(path):
        _clean_old()
        _run(lambda: _expand(path), lambda r: then(*r))


# --- drag and drop ---

def can_drop(mime):
    return mime.hasUrls() or mime.hasFormat(_DESCRIPTOR)


def parse_descriptor(data):
    """[(name, size or None)] from a FILEGROUPDESCRIPTORW."""
    if len(data) < 4:
        return []
    count = struct.unpack_from("<I", data, 0)[0]
    entries = []
    for n in range(count):
        at = 4 + n * 592
        if at + 592 > len(data):
            break
        flags = struct.unpack_from("<I", data, at)[0]
        high, low = struct.unpack_from("<II", data, at + 64)
        name = data[at + 72:at + 592].decode("utf-16-le", "replace").split("\0")[0]
        entries.append((name, (high << 32) | low if flags & 0x40 else None))
    return entries


def _from_drag(entries):
    wanted = [(n, s) for n, s in entries if is_media(n) or is_archive(n)]
    if not wanted:
        return None
    zip_path, found = _find_member(None, wanted)
    if zip_path is None:
        _log.warning(f"ZIP DROP: no open zip holds {[n for n, _ in wanted][:5]}")
        return None
    paths = []
    for info in found:
        parent, _, name = info.filename.rpartition("/")
        p = _extract_folder(zip_path, parent) / name
        if p.is_file():
            paths.append(p)
    paths.sort(key=lambda p: natural_sort_key(p.name))
    _log.info(f"ZIP DROP: {len(paths)} files from '{zip_path}'")
    return paths or None


def handle_drop(mime, then):
    """then([Path, ...]) with the dropped files, now or once they are out of the zip."""
    paths = [Path(u.toLocalFile()) for u in mime.urls() if u.isLocalFile()]
    if paths:
        then(paths)
        return
    if mime.hasFormat(_DESCRIPTOR):
        entries = parse_descriptor(bytes(mime.data(_DESCRIPTOR)))
        # Never ask Explorer anything from inside its own drag: it is waiting on us
        _log.info(f"ZIP DROP: {len(entries)} virtual files dropped")
        _clean_old()
        _run(lambda: _from_drag(entries), then)
        return
    _log.info(f"DROP: nothing usable in {mime.formats()}")
