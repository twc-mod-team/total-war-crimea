"""Turn a finished release of Total War: Crimea into the files of one GitHub release. Python 3.12, standard library only; uploads nothing itself.

  publish_version.py source ZIP --sha256 HEX [--size BYTES] --out FOLDER
      check the release zip, unpack it, delete the zip
  publish_version.py overlay RELEASE --files FOLDER
      put corrected text files over the ones of the unpacked release; manifest.json and the checksum lists follow
  publish_version.py build RELEASE --build beta-1 --label "Beta 1" --tag beta-1 --notes-file FILE --out FOLDER --pool FOLDER [--previous latest.json]
      big files (over 20 MB) become <sha256>.xz, everything else core-<build>.xz, and latest.json lists them for the setup.
      What the previous latest.json lists already is not made again: the new list points to the older release.
  publish_version.py verify FOLDER --release RELEASE [--previous-assets-ok]
      unpack every file again from the finished assets and compare it with the release's SHA256SUMS.txt
  publish_version.py uploaded FOLDER < assets.json
      compare names, sizes and checksums of an uploaded release with FOLDER
"""
import argparse
from concurrent.futures import ProcessPoolExecutor
import hashlib
import io
import json
import lzma
import os
from pathlib import Path
import re
import shutil
import sys
import time
import zipfile

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[1] / "gui")]
import twc_download                            # the setup's own checks of latest.json

RUNTIME = HERE / "setup_runtime.json"          # checksum of the Python runtime that the setup brings along
BIG, LIMIT = 20_000_000, 1_900_000_000         # GitHub takes files below 2 GiB
FILTERS = [{"id": lzma.FILTER_LZMA2, "preset": 6, "dict_size": 32 << 20}]
BLOCK = 4 << 20
STAMP = (2026, 1, 1, 0, 0, 0)                  # one time for every file in the core
sha_file = twc_download.file_sha


def say(text):
    print(text, flush=True)


def blocks(path, opener=open):
    with opener(path, "rb") as stream:
        while block := stream.read(BLOCK):
            yield block


def files_of(root):
    """{name: path}, in the same order on every system."""
    found = ((path.relative_to(root).as_posix(), path) for path in root.rglob("*") if path.is_file() and "__pycache__" not in path.parts)
    return dict(sorted(found))


def sums(release):
    rows = (line.split("  ", 1) for line in (release / "SHA256SUMS.txt").read_text("utf-8").splitlines())
    return {name: digest for digest, name in rows}


def runtime_digest(folder):
    return hashlib.sha256("".join(f"{sha_file(path)}  {name}\n" for name, path in files_of(folder).items()).encode()).hexdigest()


# ---- the release zip ---------------------------------------------------------------------------------------------------------

def source(archive, digest, size, out):
    have = archive.stat().st_size
    if size and have != size:
        raise SystemExit(f"This is not the expected zip: {have:,} bytes instead of {size:,}.")
    if sha_file(archive) != digest.lower():
        raise SystemExit(f"This is not the expected zip: the SHA-256 is another one ({have:,} bytes).")
    with zipfile.ZipFile(archive) as pack:
        tops = {name.split("/")[0] for name in pack.namelist()}
        if len(tops) != 1:
            raise SystemExit("The zip must hold exactly one folder.")
        for item in pack.infolist():
            if not item.is_dir():
                inner = item.filename.split("/", 1)[1]
                if not twc_download.safe_path(inner):
                    raise SystemExit(f"Unusual file name in the zip: {inner!r}")
                target = out / inner
                target.parent.mkdir(parents=True, exist_ok=True)
                with pack.open(item) as stream, open(target, "wb") as file:
                    shutil.copyfileobj(stream, file, BLOCK)
    archive.unlink()
    say(f"The zip is right. {len(files_of(out))} files unpacked.")


# ---- corrected texts ---------------------------------------------------------------------------------------------------------

def replace_file(path, data):
    """A new file in its place: the old one may be a hard link to another folder's file."""
    fresh = path.with_name(path.name + ".new")
    fresh.write_bytes(data)
    os.replace(fresh, path)


def overlay(release, folder):
    """Only text files that the release has already; everything else needs a new release zip."""
    fresh = {name: path.read_bytes() for name, path in files_of(folder).items()}
    if not fresh:
        raise SystemExit("There is no corrected file")
    before = sums(release)
    for name, data in fresh.items():
        if not name.endswith(".txt") or name.endswith("SHA256SUMS.txt") or name.startswith("runtime/") or name not in before:
            raise SystemExit(f"{name}: only .txt files that the release has already can be corrected like this")
        data.decode("utf-8")
        if hashlib.sha256(data).hexdigest() == before[name]:
            raise SystemExit(f"{name} is the same as in the release")
    text = (release / "manifest.json").read_text("utf-8")
    manifest = json.loads(text)
    ways = [way for way in ({"indent": 2, "ensure_ascii": ascii} for ascii in (True, False)) if json.dumps(manifest, **way) == text.rstrip("\n")]
    if not ways:
        raise SystemExit("manifest.json has an unusual layout")

    def follow(part):
        if isinstance(part, dict):
            data = fresh.get(part.get("source")) if isinstance(part.get("source"), str) else None
            if data is not None:
                facts = {"sha256": hashlib.sha256(data).hexdigest(), "md5": hashlib.md5(data).hexdigest(), "size": len(data)}
                part.update({key: value for key, value in facts.items() if key in part})
        for item in part.values() if isinstance(part, dict) else part if isinstance(part, list) else ():
            follow(item)
    follow(manifest)
    changed = dict(fresh)
    after = json.dumps(manifest, **ways[0]) + text[len(text.rstrip("\n")):]
    if after != text:
        changed["manifest.json"] = after.encode("utf-8")
    for listing in ("setup/SHA256SUMS.txt", "SHA256SUMS.txt"):          # the big list also has the small one in it
        if not (release / listing).is_file():
            continue
        rows = (release / listing).read_text("utf-8").splitlines()
        new = [f"{hashlib.sha256(changed[name]).hexdigest()}  {name}" if name in changed else row for row in rows for name in [row.split("  ", 1)[1]]]
        if new != rows:
            changed[listing] = ("\n".join(new) + "\n").encode("utf-8")
    for name, data in changed.items():
        replace_file(release / name, data)
        say(f"corrected: {name}")


# ---- the assets --------------------------------------------------------------------------------------------------------------

def compress(job):
    """One file to one asset; read back and compared before it gets its name."""
    source_file, target, digest = job
    began, raw, back = time.time(), hashlib.sha256(), hashlib.sha256()
    part = Path(str(target) + ".part")
    packer = lzma.LZMACompressor(lzma.FORMAT_XZ, lzma.CHECK_CRC32, filters=FILTERS)
    with open(part, "wb") as out:
        for block in blocks(source_file):
            raw.update(block)
            out.write(packer.compress(block))
        out.write(packer.flush())
    for block in blocks(part, lzma.open):
        back.update(block)
    if {raw.hexdigest(), back.hexdigest()} != {digest}:
        raise ValueError(f"{Path(source_file).name}: not as listed in SHA256SUMS.txt, or it does not unpack to the same bytes")
    entry = {"asset_size": part.stat().st_size, "asset_sha256": sha_file(part)}
    if entry["asset_size"] >= LIMIT:
        raise ValueError(f"{Path(source_file).name} is too big for one download file")
    os.replace(part, target)
    Path(str(target) + ".json").write_text(json.dumps(entry), encoding="utf-8")
    return entry, time.time() - began


def pooled(pool, name):
    """The finished asset of an earlier run, if it is whole."""
    try:
        entry = json.loads((pool / (name + ".json")).read_text("utf-8"))
        return entry if (pool / name).stat().st_size == entry["asset_size"] else None
    except (OSError, ValueError):
        return None


def zip_core(files, target):
    """A plain zip without times, owners or folders. The .xz around it compresses."""
    with zipfile.ZipFile(target, "w", zipfile.ZIP_STORED) as pack:
        for name, path in files.items():
            item = zipfile.ZipInfo(name, STAMP)
            item.create_system, item.external_attr = 0, 0
            pack.writestr(item, path.read_bytes())


def build(release, out, pool, build_id, label, tag, notes, previous=None, workers=1, min_setup=1, big_over=BIG, runtime_known=None, crew=ProcessPoolExecutor):
    pool.mkdir(parents=True, exist_ok=True)
    if out.exists() and any(out.iterdir()):
        raise SystemExit(f"{out.name} is not empty")
    listed, here = sums(release), files_of(release)
    if set(here) - set(listed) != {"SHA256SUMS.txt"} or set(listed) - set(here):
        raise SystemExit(f"SHA256SUMS.txt and the files of the release differ: {sorted(set(here) ^ set(listed))[:5]}")
    for name, path in here.items():
        if name != "SHA256SUMS.txt" and sha_file(path) != listed[name]:
            raise SystemExit(f"{name} does not match SHA256SUMS.txt")
    say(f"{len(here)} files, all as listed in SHA256SUMS.txt")
    old = {}
    if previous:
        before = twc_download.check_index(previous)
        if before["build"] == build_id:
            raise SystemExit(f"The previous version is {build_id} too: every version needs its own name")
        old = {entry["sha256"]: entry for entry in before["files"]}
    known = runtime_known or json.loads(RUNTIME.read_text("utf-8"))["sha256"]
    with_runtime = runtime_digest(release / "runtime") != known            # normally the runtime of the setup is the same
    big = [name for name, path in here.items() if path.stat().st_size > big_over and not name.startswith(("runtime/", "setup/"))]
    small = {name: path for name, path in here.items() if name not in big and (with_runtime or not name.startswith("runtime/"))}
    jobs, entries = {}, {}
    for name in big:
        digest = listed[name]
        if digest in old:
            entries[digest] = {key: old[digest][key] for key in ("asset", "asset_size", "asset_sha256", "tag")}
        elif not pooled(pool, f"{digest}.xz"):
            jobs[digest] = (release / name, pool / f"{digest}.xz", digest)
    whole = pool / f"core-{build_id}.zip"
    zip_core(small, whole)
    core_sha, core_size, core_name = sha_file(whole), whole.stat().st_size, f"core-{build_id}.xz"
    core_pool = f"{core_sha}.core.xz"
    if not pooled(pool, core_pool):
        jobs[core_sha] = (whole, pool / core_pool, core_sha)
    say(f"{len(big)} big files, {len(jobs)} files to compress, runtime {'in the core' if with_runtime else 'as in the setup'}")
    order = sorted(jobs.values(), key=lambda job: -job[0].stat().st_size)
    if order:
        with crew(workers) as team:
            for job, (entry, seconds) in zip(order, team.map(compress, order)):
                say(f"{job[0].name}: {job[0].stat().st_size:,} -> {entry['asset_size']:,} bytes, {seconds:.0f} s")
    whole.unlink()
    out.mkdir(parents=True, exist_ok=True)
    upload = {}

    def put(made, name):
        if name not in upload:
            try:
                os.link(pool / made, out / name)
            except OSError:
                shutil.copyfile(pool / made, out / name)
            upload[name] = pooled(pool, made)
        return {"asset": name, "tag": tag, **{key: upload[name][key] for key in ("asset_size", "asset_sha256")}}
    for name in big:
        if listed[name] not in entries:
            entries[listed[name]] = put(f"{listed[name]}.xz", f"{listed[name]}.xz")
    index = {"format": 1, "label": label, "build": build_id, "notes": notes, "min_setup": min_setup,
             "core": {"size": core_size, "sha256": core_sha, **put(core_pool, core_name)},
             "files": [{"path": name, "size": here[name].stat().st_size, "sha256": listed[name], **entries[listed[name]]} for name in big]}
    twc_download.check_index(index)
    (out / "latest.json").write_text(json.dumps(index, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    lines = [f"Files of the release {tag} ({label}):", ""]
    for name, path in files_of(out).items():
        what = "the list" if name == "latest.json" else "everything small" if name == core_name else ", ".join(entry["path"] for entry in index["files"] if entry["asset"] == name)
        lines.append(f"{path.stat().st_size:>13,}  {sha_file(path)}  {name}  ({what})")
    kept = sorted({(entry["tag"], entry["asset"], entry["path"]) for entry in index["files"] if entry["asset"] not in upload})
    lines += ["", "Used from older releases (never delete these there):"] + [f"  {where}: {asset}  ({path})" for where, asset, path in kept] if kept else []
    (out.parent / f"{build_id}_upload_list.txt").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    say("\n".join(lines))
    return index


def verify(folder, release, older_ok=False):
    """Every file of the release, unpacked again from the assets in <folder>."""
    index = twc_download.check_index(json.loads((folder / "latest.json").read_text("utf-8")))
    listed, right, elsewhere = sums(release), set(), []
    core = lzma.decompress((folder / index["core"]["asset"]).read_bytes())
    if hashlib.sha256(core).hexdigest() != index["core"]["sha256"]:
        raise SystemExit("The core does not unpack to its checksum")
    with zipfile.ZipFile(io.BytesIO(core)) as pack:
        for name in pack.namelist():
            data = pack.read(name)
            if name == "SHA256SUMS.txt" and data == (release / name).read_bytes() or hashlib.sha256(data).hexdigest() == listed.get(name):
                right.add(name)
    for entry in index["files"]:
        path = folder / entry["asset"]
        if not path.is_file():
            elsewhere.append(entry["path"])
            continue
        digest = hashlib.sha256()
        for block in blocks(path, lzma.open):
            digest.update(block)
        if (digest.hexdigest() == entry["sha256"] == listed[entry["path"]] and path.stat().st_size == entry["asset_size"] and sha_file(path) == entry["asset_sha256"]):
            right.add(entry["path"])
    missing = set(listed) | {"SHA256SUMS.txt"}
    runtime = {name for name in missing if name.startswith("runtime/")} - right
    if runtime and runtime_digest(release / "runtime") == json.loads(RUNTIME.read_text("utf-8"))["sha256"]:
        say(f"{len(runtime)} runtime files are the ones in the setup")
        right |= runtime
    missing -= right
    if elsewhere and older_ok:
        say(f"from older releases, not read again: {', '.join(elsewhere)}")
        missing -= set(elsewhere)
    if missing:
        raise SystemExit(f"NOT RIGHT: {sorted(missing)[:10]}")
    say(f"All right: {len(right)} of {len(listed) + 1} files compared")


def uploaded(folder, assets):
    """<assets>: the list GitHub gives for a release."""
    here = {name: (path.stat().st_size, sha_file(path)) for name, path in files_of(folder).items()}
    there = {item["name"]: item for item in assets}
    if set(here) != set(there):
        raise SystemExit(f"The uploaded files differ: {sorted(set(here) ^ set(there))}")
    for name, (size, digest) in here.items():
        if there[name]["size"] != size or there[name].get("digest") not in (None, "", f"sha256:{digest}"):
            raise SystemExit(f"{name} did not arrive whole")
    say(f"{len(here)} uploaded files have the right size" + (" and checksum" if all(item.get("digest") for item in assets) else ""))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("what", choices=["source", "overlay", "build", "verify", "uploaded"])
    parser.add_argument("path", type=Path)
    for name in ("out", "pool", "previous", "notes-file", "release", "files"):
        parser.add_argument("--" + name, type=Path)
    for name in ("build", "label", "tag", "sha256"):
        parser.add_argument("--" + name)
    parser.add_argument("--size", type=int, default=0)
    parser.add_argument("--workers", type=int, default=1, choices=[1, 2, 3, 4])
    parser.add_argument("--min-setup", type=int, default=1)
    parser.add_argument("--previous-assets-ok", action="store_true")
    args = parser.parse_args()
    if args.what == "source":
        if not re.fullmatch(r"[0-9a-fA-F]{64}", args.sha256 or ""):
            parser.error("--sha256 must be 64 characters 0-9 a-f")
        source(args.path, args.sha256, args.size, args.out)
    elif args.what == "overlay":
        overlay(args.path, args.files)
    elif args.what == "build":
        release, out, pool = args.path.resolve(strict=True), args.out.resolve(), args.pool.resolve()
        if release in (out, *out.parents, pool, *pool.parents):
            parser.error("--out and --pool may not lie in the release")
        previous = json.loads(args.previous.read_text("utf-8")) if args.previous else None
        build(release, out, pool, args.build, args.label, args.tag, " ".join(args.notes_file.read_text("utf-8").split()), previous, args.workers, args.min_setup)
    elif args.what == "verify":
        verify(args.path, args.release, args.previous_assets_ok)
    else:
        uploaded(args.path, json.load(sys.stdin))


if __name__ == "__main__":
    main()
