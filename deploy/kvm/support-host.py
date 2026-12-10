#!/usr/bin/env python3
"""A KVM host's support bundle, with the redaction the manager's uses.

Run by bootfact-kvm-install.sh --support / --support-package, as
``python3 -I support-host.py ...`` from the unpacked release bundle; it needs
nothing but the standard library and the bundle's backend/vmbackup.

    support-host.py prepare RAW FOLDER [--days N] [--keep-names]
    support-host.py package FOLDER [--no-seal]
    support-host.py read REPLY --key KEY
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))

from vmbackup import supportbundle  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="support-host.py")
    steps = parser.add_subparsers(dest="step", required=True)
    prepare = steps.add_parser("prepare")
    prepare.add_argument("raw")
    prepare.add_argument("folder")
    prepare.add_argument("--days", type=int, default=3)
    prepare.add_argument("--keep-names", action="store_true")
    package = steps.add_parser("package")
    package.add_argument("folder")
    package.add_argument("--no-seal", action="store_true")
    read = steps.add_parser("read")
    read.add_argument("reply")
    read.add_argument("--key", required=True)
    args = parser.parse_args(argv)

    if args.step == "read":
        # The manager's own translation (vmbackup.supportcases): whole placeholders
        # only, and one the key does not hold left as written, and named.
        from vmbackup import supportcases  # noqa: PLC0415

        text = Path(args.reply).read_text(encoding="utf-8", errors="replace")
        translated, unknown = supportcases.translate(text, supportbundle.read_key(Path(args.key)))
        print(translated, end="" if translated.endswith("\n") else "\n")
        if unknown:
            print(f"\n(not in this key, left as written: {', '.join(unknown)})")
        return 0

    if args.step == "prepare":
        files, redactor = supportbundle.collect_host(Path(args.raw), days=args.days,
                                                     keep_names=args.keep_names)
        try:
            folder, key = supportbundle.prepare(files, redactor, Path(args.folder),
                                                review=supportbundle.HOST_REVIEW)
        except (supportbundle.BundleLeak, FileExistsError) as exc:
            print(f"bootfact-kvm-install: {exc}", file=sys.stderr)
            return 1
        print(f"Prepared {folder} ({len(files)} files) - read it before you send anything.")
        if key is not None:
            print(f"The names it hides are in {key}: keep it, never send it - it reads support's "
                  "answers back.")
        print("When you have looked it over:")
        print(f"  ./bootfact-kvm-install.sh --support-package {folder}")
        return 0

    try:
        bundle, changes = supportbundle.package(Path(args.folder), None, sealed=not args.no_seal)
    except (supportbundle.BundleLeak, FileNotFoundError) as exc:
        print(f"bootfact-kvm-install: {exc}", file=sys.stderr)
        return 1
    said = [f"{len(v)} {k}" for k, v in changes.items() if v]
    print(f"Packed {bundle}" + (f" ({', '.join(said)} since prepared)" if said else "")
          + (", sealed: only Bootfact support can open it." if bundle.name.endswith(".p7m")
             else ", NOT sealed."))
    print("E-mail this file to the support address, support@bootfact.org - not the names key.")
    for line in supportbundle.key_handover(supportbundle.key_file(Path(args.folder))):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
