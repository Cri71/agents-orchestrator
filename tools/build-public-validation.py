#!/usr/bin/env python3
"""Assemble the reviewed CPython 3.14 Linux test wheels without network or installation."""

import argparse
import hashlib
import io
import json
import os
import sys
import zipfile
from pathlib import Path, PurePosixPath


def build(wheelhouse, output):
    if sys.version_info[:2] != (3, 14) or sys.platform != "linux":
        raise ValueError("the reviewed wheel lock targets Linux CPython 3.14")
    lock = Path(__file__).with_name("public-validation-wheels.sha256")
    wheels, files = {}, {}
    for line in lock.read_text().splitlines():
        digest, name = line.split()
        raw = (wheelhouse / name).read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError(f"wheel digest mismatch: {name}")
        wheels[name] = digest
        with zipfile.ZipFile(io.BytesIO(raw)) as wheel:
            for entry in wheel.infolist():
                if entry.is_dir():
                    continue
                path = PurePosixPath(entry.filename)
                if (path.is_absolute() or str(path) != entry.filename or ".." in path.parts
                        or path.parts[0].endswith(".data") or path.suffix == ".pth" or path in files):
                    raise ValueError(f"unsupported wheel layout: {name}")
                files[path] = wheel.read(entry)
    manifest = {"version": 1, "python_sha256": hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest(),
                "wheels": wheels}
    os.umask(0o077)
    with output.open("xb") as stream, zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr(zipfile.ZipInfo("bundle.json"), json.dumps(manifest, sort_keys=True))
        for path in sorted(files):
            archive.writestr(zipfile.ZipInfo(f"site/{path}"), files[path])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheelhouse", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    build(args.wheelhouse, args.output)


if __name__ == "__main__":
    main()
