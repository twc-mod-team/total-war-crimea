"""The online setup: finds the newest version of the mod, fetches the files of it that are not here yet, checks and unpacks them.

setup/source.json names one GitHub project. Its newest release holds latest.json: the version, one "core" file (everything small, the version's own
installer included) and the big files, each with size and SHA-256. A version is put together in versions/<build>; the window then uses the installer in there.
latest.json is only data: it is checked field by field, names no address (only releases of the same project), and no path outside the version's folder.
What it lists is trusted because it comes over https from that project: whoever controls the project controls what is installed.
Windows' own curl.exe does the transfer and checks the server's certificate. The game folder is never touched here.

  twc_download.py check                 what is newest, what is missing, which versions are here (one JSON line)
  twc_download.py download --build ID   fetch that version (JSON lines; "cancel" on standard input stops)
  twc_download.py console [words]       the same in a Command Prompt, then the version's own installer with these words (install.bat)
"""
import argparse
import ctypes
import errno
import hashlib
import json
import lzma
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import zipfile

try:
    import msvcrt
except ImportError:                # the checks of latest.json are also used where versions are published, on Linux
    msvcrt = None

HOME = Path(__file__).resolve().parent.parent
SETUP_VERSION = 1                  # latest.json can ask for a newer setup ("min_setup")
TEMP, VERSIONS, STATE = "download_temp", "versions", "twc_files.json"
LOCAL_TEST = False                 # stays False in everything that is shipped: no option, file or setting changes it. The tests replace this line.
AGENT = "TWC-Setup"
MARGIN = 100_000_000               # kept free beside the calculated need
BLOCK = 1 << 20
WAITS = (3, 5, 10, 20, 30, 30)     # seconds before each new try; the count starts again whenever something arrived
INDEX_LIMIT = 1_000_000
KEPT = " What was downloaded so far is kept, and the next start goes on from there. Your game was not changed."
NEW_SETUP = "Please get the newest setup from the mod's ModDB page."
OUT = sys.stdout


class Problem(ValueError):
    def __init__(self, code, text):
        super().__init__(text)
        self.code = code


class Cancelled(Exception):
    pass


def emit(event, **data):
    try:
        OUT.write(json.dumps({"event": event, **data}, ensure_ascii=True) + "\n")
        OUT.flush()
    except (OSError, ValueError):
        pass


def size_text(count):
    return f"{count / 2**30:.1f} GB" if count >= 2**30 else f"{max(1, round(count / 2**20))} MB"


def full_disk(exc):
    return exc.errno == errno.ENOSPC or getattr(exc, "winerror", None) in (39, 112)


def file_sha(path, watch=None):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        while block := stream.read(4 * BLOCK):
            if watch:
                watch.halt()
            digest.update(block)
    return digest.hexdigest()


# ---- latest.json: data from outside ------------------------------------------------------------------------------------------

HEX = re.compile(r"[0-9a-f]{64}")
NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?")          # an asset, a tag, a build
PART = re.compile(r"[A-Za-z0-9_(][A-Za-z0-9 _.()+,'&-]{0,99}")
DEVICE = re.compile(r"(con|prn|aux|nul|com\d|lpt\d)(\..*)?", re.I)
ASSET = {"asset", "asset_size", "asset_sha256", "tag"}
FIELDS = {"format", "label", "build", "notes", "min_setup", "core", "files"}


def safe_path(name):
    """A plain relative path inside the version's folder: no drive, no "..", no device name, no odd characters."""
    return (isinstance(name, str) and len(name) <= 150
            and all(PART.fullmatch(part) and not part.endswith((".", " ")) and not DEVICE.fullmatch(part) for part in name.split("/")))


def number(value, most):
    return type(value) is int and 0 < value <= most


def text(value, most):
    return isinstance(value, str) and len(value) <= most and value.isprintable()


def word(value):
    return isinstance(value, str) and NAME.fullmatch(value) and ".." not in value


def check_index(data):
    """The index if every field is as it must be; Problem if not."""
    if not isinstance(data, dict) or type(data.get("format")) is not int or type(data.get("min_setup")) is not int:
        raise Problem("index", "The list of the newest version cannot be read. Please try again later.")
    if data["format"] != 1 or data["min_setup"] > SETUP_VERSION:
        raise Problem("old_setup", "The newest version of the mod needs a newer setup than this one. " + NEW_SETUP)
    good = (set(data) == FIELDS and text(data["label"], 60) and data["label"].strip() and text(data["notes"], 600) and word(data["build"]) and len(data["build"]) <= 40
            and not DEVICE.fullmatch(data["build"]) and isinstance(data["core"], dict) and set(data["core"]) == ASSET | {"size", "sha256"}
            and isinstance(data["files"], list) and len(data["files"]) <= 500)
    entries = [data["core"], *data["files"]] if good else []
    good = good and all(isinstance(entry, dict) and set(entry) in (ASSET | {"size", "sha256"}, ASSET | {"size", "sha256", "path"}) and word(entry["asset"]) and word(entry["tag"])
                        and all(isinstance(entry[key], str) and HEX.fullmatch(entry[key]) for key in ("sha256", "asset_sha256"))
                        and number(entry["asset_size"], 2_000_000_000) and number(entry["size"], 8_000_000_000) for entry in entries)
    good = good and data["core"]["size"] <= 1_000_000_000 and all(safe_path(entry.get("path")) for entry in data["files"])
    paths = [entry["path"].casefold() for entry in data["files"]] if good else []
    if not good or len(paths) != len(set(paths)) or sum(entry["size"] for entry in entries) > 40_000_000_000:
        raise Problem("index", "The list of the newest version is damaged. Nothing was downloaded. Please try again later, and tell us if it stays like this.")
    return data


class Source:
    """setup/source.json: the one project everything comes from."""

    def __init__(self, home=None):
        self.home = Path(home or HOME).resolve()
        self.page = json.loads((self.home / "setup/source.json").read_text("utf-8"))["repository"]
        local = LOCAL_TEST and re.fullmatch(r"http://127\.0\.0\.1:\d+/[a-z-]+/[a-z-]+", self.page)
        if not local and not re.fullmatch(r"https://github\.com/[A-Za-z0-9-]+/[A-Za-z0-9._-]+", self.page):
            raise Problem("setup", "This setup is damaged. " + NEW_SETUP)
        self.scheme = "http" if local else "https"
        self.hosts = r"127\.0\.0\.1:\d+" if local else r"github\.com|[a-z0-9-]+\.githubusercontent\.com"

    def allowed(self, url):
        """This project itself, or the file servers GitHub sends every download to."""
        return bool(re.match(rf"{self.scheme}://(?:{self.hosts})/", url)) and url.isascii() and url.isprintable() and " " not in url

    @property
    def index(self):
        return self.page + "/releases/latest/download/latest.json"

    def asset(self, entry):
        return f"{self.page}/releases/download/{entry['tag']}/{entry['asset']}"


# ---- the versions in this folder ---------------------------------------------------------------------------------------------

class Version:
    """versions/<build>. twc_files.json in it notes every file that was checked, with its size and time."""

    def __init__(self, home, build):
        self.folder = Path(home) / VERSIONS / build
        try:
            self.state = json.loads((self.folder / STATE).read_text("utf-8"))
        except (OSError, ValueError):
            self.state = {"complete": False, "files": {}, "core": None}
        self.changed = False

    def save(self):
        self.folder.mkdir(parents=True, exist_ok=True)
        part = self.folder / (STATE + ".part")
        part.write_text(json.dumps(self.state, indent=1), encoding="utf-8")
        os.replace(part, self.folder / STATE)

    def note(self, name, digest):
        stat = (self.folder / name).stat()
        self.state["files"][name] = [digest, stat.st_size, stat.st_mtime_ns]
        self.changed = True

    def right(self, name, digest, size=None):
        """Is this file here with this checksum? It is read again when its size or time is not as noted."""
        try:
            stat = (self.folder / name).stat()
        except OSError:
            return False
        if size is not None and stat.st_size != size:
            return False
        if self.state["files"].get(name) == [digest, stat.st_size, stat.st_mtime_ns]:
            return True
        if file_sha(self.folder / name) != digest:
            return False
        self.note(name, digest)
        return True

    def core_right(self, digest=None):
        core = self.state.get("core")
        return bool(core) and (digest is None or core["sha256"] == digest) and all(self.right(name, want) for name, want in core["files"].items())

    def ready(self):
        """Complete and unchanged: it can be used without the internet."""
        names = self.state.get("big", {})
        return bool(self.state.get("complete")) and self.core_right() and all(self.right(name, want) for name, want in names.items())

    def missing(self, index):
        """What has to be fetched for this index: [(asset, [its files])], smallest first; the core has no files listed."""
        groups = {}
        for entry in index["files"]:
            if not self.right(entry["path"], entry["sha256"], entry["size"]):
                groups.setdefault(entry["asset_sha256"], []).append(entry)
        out = [(group[0], group) for group in groups.values()]
        if not self.core_right(index["core"]["sha256"]):
            out.append((index["core"], []))
        return sorted(out, key=lambda item: item[0]["asset_size"])


def versions(home):
    """The complete versions here, the newest download first."""
    found = [Version(home, path.name) for path in (Path(home) / VERSIONS).glob("*") if (path / STATE).is_file() and word(path.name)]
    found = [item for item in sorted(found, key=lambda item: -item.state.get("when", 0)) if item.ready()]
    for item in found:
        if item.changed:                                     # files were read again: note their new times
            item.save()
    return found


def reuse(home, version, index, watch=None):
    """Files that another version in this folder has already: linked instead of fetched. (Copied where the drive cannot link.)"""
    others = [Version(home, path.name) for path in (Path(home) / VERSIONS).glob("*") if path != version.folder and (path / STATE).is_file()]
    for entry in index["files"]:
        if version.right(entry["path"], entry["sha256"], entry["size"]):
            continue
        for other in others:
            name = next((name for name, note in other.state["files"].items() if note[0] == entry["sha256"] and safe_path(name)), None)
            if not name or not other.right(name, entry["sha256"], entry["size"]):
                continue
            target = version.folder / entry["path"]
            target.parent.mkdir(parents=True, exist_ok=True)
            part = Path(str(target) + ".part")
            part.unlink(missing_ok=True)
            try:
                os.link(other.folder / name, part)
            except OSError:
                shutil.copy2(other.folder / name, part)
                if file_sha(part, watch) != entry["sha256"]:
                    part.unlink()
                    continue
            os.replace(part, target)
            version.note(entry["path"], entry["sha256"])
            break


def elsewhere(home, version, entry):
    """The same, asked without doing it."""
    for path in (Path(home) / VERSIONS).glob("*"):
        if path != version.folder and (path / STATE).is_file():
            other = Version(home, path.name)
            if any(note[0] == entry["sha256"] and other.right(name, entry["sha256"], entry["size"]) for name, note in list(other.state["files"].items())):
                return True
    return False


def packed(home, entry):
    return Path(home) / TEMP / (entry["asset_sha256"][:32] + ".xz")


def need(home, version, index):
    """What is still to do for this version: sizes for the window."""
    groups = [(asset, [entry for entry in group if not elsewhere(home, version, entry)]) for asset, group in version.missing(index)]
    groups = [(asset, group) for asset, group in groups if group or asset is index["core"]]
    fetched = {}
    for asset, _ in groups:
        fetched[asset["asset_sha256"]] = 0
        for path in (packed(home, asset), Path(str(packed(home, asset)) + ".part")):
            if path.is_file():
                fetched[asset["asset_sha256"]] = min(path.stat().st_size, asset["asset_size"])
    size = lambda asset, group: sum(entry["size"] for entry in group) if group else asset["size"] * 2          # the core is a zip that is unpacked in turn
    used = most = sum(asset["asset_size"] - fetched[asset["asset_sha256"]] for asset, _ in groups)
    for asset, group in groups:
        used += size(asset, group)
        most = max(most, used)
        used -= asset["asset_size"]
    return groups, {"files": len(groups), "bytes": sum(asset["asset_size"] for asset, _ in groups), "fetched": sum(fetched.values()),
                    "unpacked": sum(size(asset, group) for asset, group in groups), "space": most + MARGIN if groups else 0, "free": shutil.disk_usage(home).free}


# ---- one transfer ------------------------------------------------------------------------------------------------------------

def curl_program():
    buffer = ctypes.create_unicode_buffer(300)
    ctypes.windll.kernel32.GetSystemDirectoryW(buffer, 300)
    path = Path(buffer.value) / "curl.exe"
    if not path.is_file():
        raise Problem("windows", "This Windows is too old for this setup: it needs Windows 10 version 1803 or later.")
    return path


def curl_command(url, *more):
    # -q first: no settings file of this PC can change what is asked for here
    return [str(curl_program()), "-q", "--fail", "--silent", "--show-error", "--globoff", "--proto", "=http" if LOCAL_TEST else "=https",
            "--tlsv1.2", "--connect-timeout", "30", "--speed-limit", "1000", "--speed-time", "60", "--user-agent", AGENT, *more, url]


def clean_environment():
    """Without the variables that give curl other certificates, other settings or a file for its keys."""
    drop = {"CURL_CA_BUNDLE", "SSL_CERT_FILE", "SSL_CERT_DIR", "CURL_HOME", "CURL_SSL_BACKEND", "SSLKEYLOGFILE"}
    return {name: value for name, value in os.environ.items() if name.upper() not in drop}


def meaning(code, words):
    """(what to do, code for the window, sentence) for an exit code of curl. What to do: retry, restart (from the first byte), final."""
    http = re.search(r"returned error: (\d{3})", words)
    status = int(http[1]) if http else 0
    if code == 22 and (status >= 500 or status in (408, 425, 429)):
        return "retry", "busy", f"The download server does not answer properly right now (error {status}). Please try again later."
    if code == 33 or status == 416:
        return "restart", "connection", "The server could not go on where the download had stopped."
    if code in (1, 3, 22, 47):
        return "final", "address", (f"The file was not found at the download address (error {status or code}). It may have been moved. "
                                    "Please look on the mod's ModDB page for a newer setup.")
    if code in (35, 51, 53, 54, 58, 59, 60, 64, 66, 77, 80, 83, 90, 91):
        return ("retry" if code == 35 else "final"), "certificate", ("A secure connection to the download server was not possible. Check that date and time of this PC are right; "
                                                                      "a virus scanner or a company network can also be the cause.")
    if code in (5, 6, 7):
        return "retry", "offline", "The download server cannot be reached. Please check your internet connection."
    return "retry", "connection", "The connection was lost again and again. Please check your internet connection."


def curl(command, watch, take):
    """Run curl; every block of its output goes to take(). Returns (exit code, its words)."""
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               env=clean_environment(), creationflags=0x08000000)
    words, ended = [], threading.Event()

    def guard():                                             # a stalled transfer must stop at once too
        while not ended.wait(0.2):
            if watch.stop:
                process.kill()
                return
    reader = threading.Thread(target=lambda: words.append(process.stderr.read()), daemon=True)
    reader.start()
    threading.Thread(target=guard, daemon=True).start()
    try:
        while block := process.stdout.read1(BLOCK):
            watch.halt()
            if not take(block):
                process.kill()
                break
        else:
            process.wait()
    finally:
        if process.poll() is None:
            process.kill()
        code = process.wait()
        ended.set()
        reader.join(5)
        process.stdout.close()
        process.stderr.close()
    return code, b"".join(words).decode("utf-8", "replace")


def locate(source, url, watch):
    """Follow the redirects one by one, so that none leads anywhere but to GitHub. Returns (exit code, words, final address)."""
    for _ in range(6):
        head = []
        code, words = curl(curl_command(url, "--range", "0-0", "--dump-header", "-", "--output", "NUL", "--max-filesize", "65536"), watch, lambda block: head.append(block) or sum(map(len, head)) < 100_000)
        found = re.findall(rb"^location:[ \t]*(\S+)[ \t]*\r?$", b"".join(head), re.I | re.M)
        if not found:
            return (0 if code == 63 else code), words, url                # 63: the file itself, from a server that sends no parts
        url = found[-1].decode("ascii", "replace")
        if not source.allowed(url):
            raise Problem("address", "The download address leads to another place than GitHub, so nothing was downloaded. Your network may ask for a sign-in first. Your game was not changed.")
    raise Problem("address", "The download address leads in a circle. Please try again later.")


def transfer(source, url, have, watch, take):
    code, words, final = locate(source, url, watch)
    return (code, words) if code else curl(curl_command(final, *(["--continue-at", str(have)] if have else [])), watch, take)


def read_latest(source, watch, tries=2):
    """latest.json of the newest release, checked."""
    for left in range(tries - 1, -1, -1):
        blocks = []
        code, words = transfer(source, source.index, 0, watch, lambda block: blocks.append(block) or sum(map(len, blocks)) <= INDEX_LIMIT)
        watch.halt()
        if not code or not left or meaning(code, words)[0] == "final":
            break
        time.sleep(1)
    raw = b"".join(blocks)
    if code and len(raw) <= INDEX_LIMIT:                     # (an answer that is too long was cut off here)
        _, name, said = meaning(code, words)
        raise Problem(name, said)
    try:
        return check_index(json.loads(raw.decode("utf-8")) if len(raw) <= INDEX_LIMIT else None)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise Problem("index", "The answer of the download server cannot be read. Your network may ask for a sign-in first. Please try again later.") from None


def fetch(source, entry, watch, meter):
    """One asset into download_temp, checked. Goes on with a part that is already there."""
    done, size = packed(source.home, entry), entry["asset_size"]
    part = Path(str(done) + ".part")
    if done.is_file():
        os.replace(done, part)                             # its checksum is made below
    tries = wrong = 0
    digest = None                                            # of the bytes in <part>; None: read them first
    while True:
        watch.halt()
        have = part.stat().st_size if part.is_file() else 0
        if have > size:
            part.unlink()
            have, digest = 0, None
        meter.set(have)
        if digest is None:
            digest = hashlib.sha256()
            if have:
                with open(part, "rb") as stream:
                    for block in iter(lambda: stream.read(BLOCK), b""):
                        watch.halt()
                        digest.update(block)
        if have == size:
            if digest.hexdigest() == entry["asset_sha256"]:
                os.replace(part, done)
                meter.close(size)
                return
            code = 0
        else:
            with open(part, "ab") as out:
                def take(block):
                    fits = block[:size - meter.now]          # more than announced: not our file; its checksum says so below
                    out.write(fits)
                    digest.update(fits)
                    meter.add(len(fits))
                    return len(fits) == len(block)
                code, words = transfer(source, source.asset(entry), have, watch, take)
            watch.halt()
            if meter.now > have:
                tries = 0
            if meter.now == size:
                continue
        if code == 0:                                        # complete, but wrong or too short
            part.unlink(missing_ok=True)
            digest, wrong = None, wrong + 1
            if wrong == 2:
                raise Problem("checksum", "A downloaded file is not what it should be (wrong checksum), twice in a row. It was thrown away; files that were right are kept. "
                              "Your game was not changed. Please try again later, and tell us if it stays like this.")
            continue
        what, name, text = meaning(code, words)
        if what == "restart" and have:
            part.unlink(missing_ok=True)
            digest = None
        if what == "final" or tries >= len(WAITS):
            raise Problem(name, text + KEPT)
        for left in range(WAITS[tries], 0, -1):
            meter.say(f"No connection. Next try in {left} s")
            for _ in range(5):
                watch.halt()
                time.sleep(0.2)
        meter.say("")
        tries += 1


class Meter:
    """Bytes of all assets together, for the progress bar."""

    def __init__(self, watch, total, clock=time.monotonic):
        self.watch, self.total, self.before, self.now, self.text = watch, total, 0, 0, ""
        self.clock, self.marks = clock, []

    def set(self, now):
        if now != self.now:
            self.marks = []
        self.now = now
        self.show()

    def add(self, count):
        self.now += count
        now = self.clock()
        if not self.marks or now - self.marks[-1][0] >= 1:
            self.marks = [*self.marks[-15:], (now, self.before + self.now)]
            seconds, count = now - self.marks[0][0], self.marks[-1][1] - self.marks[0][1]
            if seconds >= 3 and count:
                left = (self.total - self.before - self.now) * seconds / count / 60
                self.text = f"{count / seconds / 1e6:.1f} MB/s, " + (f"about {round(left)} min left" if left >= 1.5 else "about a minute left")
            self.show()

    def close(self, size):
        self.before, self.now = self.before + size, 0
        self.show()

    def say(self, text):
        self.text, self.marks = text, []
        self.show()

    def show(self):
        self.watch.at(self.before + self.now, self.text)


# ---- unpacking ---------------------------------------------------------------------------------------------------------------

def write_checked(blocks, part, want, size, watch):
    """Write blocks to <part>; True when size and checksum are right. Never writes more than <size>."""
    part.parent.mkdir(parents=True, exist_ok=True)
    digest, count = hashlib.sha256(), 0
    with open(part, "wb") as out:
        for block in blocks:
            watch.halt()
            count += len(block)
            if count > size:
                return False
            out.write(block)
            digest.update(block)
            watch.tick(len(block))
        out.flush()
        os.fsync(out.fileno())                               # a power cut must not leave a named but empty file
    return count == size and digest.hexdigest() == want


def blocks_of(opened):
    with opened as stream:
        while block := stream.read(4 * BLOCK):
            yield block


def unpack(source, version, asset, group, watch):
    """One asset into its files; each is written beside its place, checked, and then gets its name."""
    archive = packed(source.home, asset)
    parts = [Path(str(version.folder / entry["path"]) + ".part") for entry in group]
    try:
        for part, entry in zip(parts, group):
            try:
                right = write_checked(blocks_of(lzma.open(archive) if part is parts[0] else open(parts[0], "rb")), part, entry["sha256"], entry["size"], watch)
            except (lzma.LZMAError, EOFError):
                right = False
            if not right:
                archive.unlink()
                raise Problem("checksum", f"{part.stem} was not right after unpacking and was thrown away. Start the download again to fetch it once more. Your game was not changed.")
        for part, entry in zip(parts, group):
            os.replace(part, version.folder / entry["path"])
            version.note(entry["path"], entry["sha256"])
    finally:
        for part in parts:
            part.unlink(missing_ok=True)
    version.save()
    archive.unlink()


def unpack_core(source, version, index, watch):
    """The small files. The zip is checked as a whole before anything in it is used; its names are checked like those of the index."""
    core, archive = index["core"], packed(source.home, index["core"])
    whole = archive.with_suffix(".zip")
    try:
        try:
            right = write_checked(blocks_of(lzma.open(archive)), whole, core["sha256"], core["size"], watch)
        except (lzma.LZMAError, EOFError):
            right = False
        if not right:
            archive.unlink()
            raise Problem("checksum", "The installer files were not right after unpacking and were thrown away. Start the download again to fetch them once more. Your game was not changed.")
        big = {entry["path"].casefold() for entry in index["files"]}
        files = {}
        with zipfile.ZipFile(whole) as pack:
            items = pack.infolist()
            names = [item.filename for item in items]
            if (len(items) > 5000 or len({name.casefold() for name in names}) != len(names) or sum(item.file_size for item in items) > core["size"]
                    or not all(safe_path(name) and name.casefold() not in big and name.casefold() != STATE.casefold() for name in names)
                    or not {"manifest.json", "setup/twc_setup.py", "setup/twc_install.py", "setup/options.json", "SHA256SUMS.txt"} <= set(names)):
                raise Problem("index", "The installer files of the newest version are not in order. Nothing was installed. Please try again later, and tell us if it stays like this.")
            for item in items:
                target = version.folder / item.filename
                part = Path(str(target) + ".part")
                part.parent.mkdir(parents=True, exist_ok=True)
                digest = hashlib.sha256()
                with pack.open(item) as stream, open(part, "wb") as out:
                    while block := stream.read(BLOCK):
                        watch.halt()
                        out.write(block)
                        digest.update(block)
                        watch.tick(len(block))
                os.replace(part, target)
                files[item.filename] = digest.hexdigest()
                version.note(item.filename, digest.hexdigest())
    finally:
        whole.unlink(missing_ok=True)
    # an earlier try with other small files: what is no longer in the list goes
    for name in (version.state.get("core") or {"files": {}})["files"]:
        if name not in files and name.casefold() not in big and safe_path(name):
            (version.folder / name).unlink(missing_ok=True)
    version.state["core"] = {"sha256": core["sha256"], "files": files}
    version.save()
    archive.unlink()


def compare_sums(version, index):
    """The version's own SHA256SUMS.txt against everything that is here now."""
    have = {**version.state["core"]["files"], **{entry["path"]: entry["sha256"] for entry in index["files"]}}
    for line in (version.folder / "SHA256SUMS.txt").read_text("utf-8").splitlines():
        digest, _, name = line.partition("  ")
        if name.startswith("runtime/") and name not in have:            # the program that runs the installer comes with this setup
            continue
        if have.get(name) != digest:
            raise Problem("checksum", f"{name} of the newest version is missing or is not the one in its own list. Nothing was installed. Please tell us about this. Your game was not changed.")


# ---- all of it ---------------------------------------------------------------------------------------------------------------

def look(source, watch):
    """For the window: the newest version and what it needs, or why that is unknown; and the versions that are here."""
    here = versions(source.home)
    result = {"page": source.page, "folder": str(source.home), "local": [{"label": item.state["label"], "build": item.folder.name, "folder": str(item.folder)} for item in here]}
    try:
        index = read_latest(source, watch)
    except Problem as exc:
        return {**result, "problem": {"code": exc.code, "text": str(exc)}}
    version = Version(source.home, index["build"])
    sizes = need(source.home, version, index)[1]
    if not sizes["files"] and not version.ready():           # all files are here or in another version: only put together
        sizes = {**sizes, "files": 1}
    return {**result, "newest": {"label": index["label"], "build": index["build"], "notes": index["notes"], "folder": str(version.folder), **sizes}}


def download(source, build, watch):
    """Fetch and put together that version; returns its folder. The game is not touched."""
    lock = None
    temp = source.home / TEMP
    try:
        temp.mkdir(exist_ok=True)
        handle = open(temp / "lock", "wb")
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            handle.close()
            raise Problem("twice", "Another window of this setup is downloading into this folder already.") from None
        lock = handle
        index = read_latest(source, watch)
        if index["build"] != build:
            raise Problem("changed", f"A newer version, {index['label']}, came out just now. Look at the page again, then start.")
        version = Version(source.home, build)
        groups, sizes = need(source.home, version, index)
        if sizes["free"] < sizes["space"]:
            raise Problem("space", f"There is not enough free space on the drive of this folder: {size_text(sizes['space'])} are needed and {size_text(sizes['free'])} are free. "
                          "Free some space, or move the whole folder to another drive. Nothing was downloaded now, and your game was not changed.")
        version.state.update(complete=False, label=index["label"])
        version.save()
        watch.begin("download", sizes["bytes"])
        meter = Meter(watch, sizes["bytes"])
        for asset, _ in groups:
            fetch(source, asset, watch, meter)
        watch.begin("unpack", sizes["unpacked"])
        reuse(source.home, version, index, watch)
        for asset, group in groups:
            unpack(source, version, asset, group, watch) if group else unpack_core(source, version, index, watch)
        left = version.missing(index)
        if left:
            raise Problem("checksum", "Not every file is right yet. Start the download again: only what is missing is fetched. Your game was not changed.")
        compare_sums(version, index)
        version.state.update(complete=True, when=time.time(), big={entry["path"]: entry["sha256"] for entry in index["files"]})
        version.save()
        return version.folder
    except OSError as exc:
        if full_disk(exc):
            raise Problem("space", "The drive of this folder is full." + KEPT) from exc
        if isinstance(exc, PermissionError):
            raise Problem("access", "Windows does not let this setup write into its own folder. Move the whole folder to a place of your own, for example Downloads, and start it there "
                          f"({exc.filename or source.home}). Your game was not changed.") from exc
        raise
    finally:
        if lock:
            lock.close()
            (temp / "lock").unlink(missing_ok=True)
        try:
            temp.rmdir()                                     # only when it is empty
        except OSError:
            pass


class Watch:
    """Progress lines for the window, and its stop button."""
    stop = False

    def __init__(self):
        self.name, self.total, self.done, self.last = "", 0, 0, None

    def halt(self):
        if self.stop:
            raise Cancelled()

    def begin(self, name, total):
        self.name, self.total, self.done, self.last = name, total, 0, None
        emit("stage", name=name, total=total, can_cancel=True)

    def at(self, done, said=""):
        self.done = done
        now = (done * 1000 // max(1, self.total), said)
        if now != self.last:
            self.last = now
            emit("progress", stage=self.name, done=min(done, self.total), total=self.total, text=said)

    def tick(self, count):
        self.at(self.done + count)

    def listen(self):
        def run():
            for line in sys.stdin:
                if line.strip() == "cancel":
                    break
            self.stop = True                                 # also when the window is gone
        threading.Thread(target=run, daemon=True).start()


# ---- in a Command Prompt -----------------------------------------------------------------------------------------------------

class Console(Watch):
    def halt(self):
        pass                                                 # Ctrl+C stops it

    def begin(self, name, total):
        self.name, self.total, self.done, self.last = {"download": "Downloading", "unpack": "Unpacking"}[name], total, 0, None
        print()

    def at(self, done, said=""):
        self.done = done
        line = f"{self.name}: {done * 100 // max(1, self.total)} % of {size_text(self.total)}  {said}"
        if line != self.last:
            self.last = line
            print("\r" + line.ljust(78)[:78], end="", flush=True)


def yes(question):
    return sys.stdin.isatty() and input(question + " [y/N]: ").strip().lower().startswith("y")


def console(source, words):
    """The version to use, asked for in a Command Prompt; its installer is started with the same words."""
    here = versions(source.home)
    folder = here[0].folder if here else None
    if not folder or not {"uninstall", "verify"} & set(words):
        print("Looking for the newest version ...")
        state = look(source, Console())
        new = state.get("newest")
        if new and not new["files"]:
            folder = Path(new["folder"])
        elif new:
            print(f"\n{new['label']}. {new['notes']}\n\n  from   {state['page']}\n  to     {new['folder']}\n  size   {size_text(new['bytes'] - new['fetched'])}"
                  f"\n  space  {size_text(new['space'])} needed on this drive, {size_text(new['free'])} free; the installation needs about 6 GB more on the drive of the game\n")
            if yes("Download now?"):
                folder = download(source, new["build"], Console())
                print("\nEverything is here and checked.\n")
            elif not folder or not yes(f"Go on with {here[0].state['label']}, which is here already?"):
                print("Nothing was changed.")
                return 1
        else:
            print(state["problem"]["text"])
            if not folder or not yes(f"Go on with {here[0].state['label']}, which is here already?"):
                return 1
    return subprocess.call([sys.executable, "-B", str(folder / "twc_install.py"), *words])


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["console"]:
        sys.stdout.reconfigure(errors="replace")
        try:
            return console(Source(), argv[1:])
        except KeyboardInterrupt:
            print("\nStopped." + KEPT)
        except (Problem, OSError) as exc:
            print(f"\nTWC: {exc}")
        return 1
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["check", "download"])
    parser.add_argument("--build", default="")
    parser.add_argument("--release", type=Path, default=HOME, help="the folder of this setup")
    args, _ = parser.parse_known_args(argv)                  # the window also passes the person's folders, which are not needed here
    watch = Watch()
    try:
        source = Source(args.release)
        if args.command == "check":
            emit("versions", **look(source, watch))
        else:
            watch.listen()
            emit("downloaded", folder=str(download(source, args.build, watch)))
        return 0
    except Cancelled:
        emit("cancelled", text="Stopped." + KEPT)
        return 3
    except Problem as exc:
        emit("error", code=exc.code, text=str(exc), changed=False)
    except Exception as exc:
        emit("trace", text=traceback.format_exc())
        emit("error", code="bug", text=(str(exc) or type(exc).__name__) + "\n\nYour game was not changed.", changed=False)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
