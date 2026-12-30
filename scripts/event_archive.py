"""Offline entry point. Run python -m scripts.event_archive --help."""
import argparse
import json
from pathlib import Path

from app.event_archive import archive_path, read_range, restore, seal, seal_for_reads

__all__ = ["read_range", "restore", "seal", "seal_for_reads"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True, dest="action")
    pack = commands.add_parser("seal", help="create a new shadow archive of an offline event log")
    pack.add_argument("source", type=Path)
    pack.add_argument("root", type=Path, help="existing private directory outside the workspace")
    unpack = commands.add_parser("restore", help="restore the sealed snapshot to a new JSONL file")
    unpack.add_argument("archive", type=Path)
    unpack.add_argument("target", type=Path)
    args = parser.parse_args()
    if args.action == "restore":
        restore(args.archive, args.target)
    else:
        data = seal_for_reads(args.source, args.root)
        print(json.dumps(dict(archive=str(archive_path(args.source, args.root)), length=data["length"],
                              sha256=data["sha256"], segments=len(data["segments"]))))


if __name__ == "__main__":
    main()
