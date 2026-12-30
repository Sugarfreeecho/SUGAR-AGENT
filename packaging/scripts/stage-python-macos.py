"""Inventory and optionally slim a newly prepared, single-architecture Python payload."""
from __future__ import annotations

import base64
import csv
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import stat
import subprocess
import sys
import tempfile

# Only these verified wheel families have been tested as single-arch slices.
SLICE = {"lxml", "orjson", "greenlet", "charset_normalizer", "httptools"}


def digest(path):
    h = sha256()
    with path.open("rb") as src:
        for block in iter(lambda: src.read(256 * 1024), b""):
            h.update(block)
    return h.digest()


def record_fields(path):
    value = base64.urlsafe_b64encode(digest(path)).rstrip(b"=").decode()
    return ["sha256=" + value, str(path.stat().st_size)]


def plain(path):
    if path.resolve() != path or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError(f"unsafe staging path {path}")


def slim(root, site, arch):
    total = count = rg_bytes = 0
    records = {}
    owned = {}
    for record in sorted(site.glob("*.dist-info/RECORD")):
        plain(record)
        with record.open(encoding="utf8", newline="") as f:
            rows = list(csv.reader(f))
        records[record] = rows
        for row in rows:
            if len(row) != 3:
                raise ValueError(f"invalid RECORD in {record.parent.name}")
            owned.setdefault(row[0], []).append((record, row))
    changed = set()
    binary = root / "bin/rg"
    duplicate = site / "bin/rg"
    owners = owned.get("../../bin/rg", [])
    if (len(owners) == 1 and owners[0][0].parent.name.startswith("ripgrep-")
            and "bin/rg" not in owned and duplicate.is_file() and not duplicate.is_symlink()):
        plain(binary)
        plain(duplicate)
        record, row = owners[0]
        if row[1:] == record_fields(binary) == record_fields(duplicate):
            with tempfile.TemporaryDirectory(dir=duplicate.parent) as tmp:
                alias = Path(tmp) / "alias"
                alias.symlink_to(os.path.relpath(binary, duplicate.parent))
                os.replace(alias, duplicate)
            if not duplicate.samefile(binary):
                raise ValueError("invalid rg alias")
            # pip --target relocates wheel scripts into site/bin.
            row[0] = "bin/rg"
            changed.add(record)
            rg_bytes = binary.stat().st_size
    for source in sorted(site.rglob("*.so")):
        rel = source.relative_to(site)
        if rel.parts[0] not in SLICE:
            continue
        plain(source)
        with source.open("rb") as f:
            if f.read(4) not in (b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"):
                continue
        entries = owned.get(rel.as_posix(), [])
        if len(entries) != 1 or entries[0][1][1:] != record_fields(source):
            raise ValueError(f"unverified universal extension: {rel}")
        record, row = entries[0]
        if str(record.parent.name).split("-")[0] != rel.parts[0]:
            raise ValueError(f"unexpected owner: {rel}")
        with tempfile.TemporaryDirectory(dir=source.parent) as tmp:
            out = Path(tmp) / "thin"
            subprocess.run(["/usr/bin/lipo", source, "-thin", arch, "-output", out], check=True)
            if subprocess.check_output(["/usr/bin/lipo", "-archs", out], text=True).strip() != arch:
                raise ValueError(f"architecture mismatch: {rel}")
            out.chmod(stat.S_IMODE(source.stat().st_mode))
            total += source.stat().st_size - out.stat().st_size
            count += 1
            os.replace(out, source)
        row[1:] = record_fields(source)
        changed.add(record)
    for record in changed:
        with record.open("w", encoding="utf8", newline="") as f:
            csv.writer(f).writerows(records[record])
    return dict(extensions=count, extensionBytesSaved=total, rgBytesSaved=rg_bytes)


def inventory(site):
    """Bind the complete staged layer, including unowned files, to its build and ABI."""
    whole = sha256()
    sealed = sha256()
    records = {}
    files = 0
    for file in sorted(site.rglob("*")):
        rel = file.relative_to(site).as_posix()
        if file.is_symlink():
            if not file.resolve(strict=True).is_relative_to(Path(sys.prefix).resolve()):
                raise ValueError(f"external dependency link: {rel}")
            checksum = "link:" + os.readlink(file)
        elif file.is_file():
            checksum = digest(file).hex()
            if rel.count("/") == 1 and rel.endswith(".dist-info/RECORD"):
                records[rel] = checksum
        elif file.is_dir():
            continue
        else:
            raise ValueError(f"non-file in package tree: {rel}")
        files += 1
        mode = file.lstat().st_mode
        whole.update(json.dumps([rel, mode, checksum], ensure_ascii=True).encode() + b"\n")
        # ditto recreates a link with the invoking process's umask. Bind its
        # type and exact target, and bind all permission bits on regular files.
        locked = stat.S_IFLNK if file.is_symlink() else mode & ~0o7222
        sealed.update(json.dumps([rel, locked, checksum], ensure_ascii=True).encode() + b"\n")
    return dict(files=files, sha256=whole.hexdigest(), sealedSha256=sealed.hexdigest(), records=records,
                abi=sys.implementation.cache_tag, machine=platform.machine())


def main():
    target, arch, option = sys.argv[1:]
    output = Path(target).resolve()
    root = output / "python"
    marker = output / ".python-layer-staging"
    plain(marker)
    if (sys.platform != "darwin" or platform.machine() != arch or Path(sys.prefix).resolve() != root
            or not sys.flags.isolated or not sys.flags.no_site
            or marker.read_text() != "new-payload" or (output / "runtime-manifest.json").exists()):
        raise ValueError("requires a matching, freshly staged macOS interpreter")
    site = root / f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
    if not site.is_dir() or site.resolve() != site:
        raise ValueError("missing or redirected site-packages")
    savings = slim(root, site, arch) if option == "slim" else None
    print(json.dumps(dict(inventory(site), slim=savings)))


if __name__ == "__main__":
    main()
