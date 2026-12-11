"""Sign a frozen PyInstaller app inside out, without importing or running it."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def signing_order(app: Path):
    """Visit real binaries before enclosing bundles. PyInstaller cross-links are symlinks."""
    if app.is_symlink() or not app.is_dir():
        raise ValueError("Expected a real app directory")
    root = app.resolve()
    for path in root.rglob("*"):
        if path.is_symlink() and not path.resolve().is_relative_to(root):
            raise ValueError("App symlink escapes its bundle")
    for directory, _, filenames in os.walk(root, topdown=False):
        folder = Path(directory)
        for name in filenames:
            binary = folder / name
            if binary.is_symlink() or not binary.is_file():
                continue
            # Mach-O and universal binaries. Confirm candidates with file(1)
            # because Java class files also start with CAFEBABE.
            with binary.open("rb") as stream:
                magic = stream.read(4).hex()
            if magic in {"cffaedfe", "feedfacf", "cefaedfe", "feedface",
                         "cafebabe", "bebafeca", "cafebabf", "bfbafeca"}:
                if "Mach-O" in subprocess.check_output(
                    ["/usr/bin/file", "-b", str(binary)], text=True
                ):
                    yield binary
        if folder.suffix in {".framework", ".app", ".xpc", ".appex"}:
            yield folder


def main() -> None:
    app, entitlements = map(Path, sys.argv[1:])
    identity = os.environ["OPENWHISPER_MACOS_CODESIGN_IDENTITY"]
    if not identity.startswith("Developer ID Application: "):
        raise ValueError("Expected a Developer ID Application identity")
    for target in signing_order(app):
        args = ["/usr/bin/codesign", "--force", "--sign", identity,
                "--options", "runtime", "--timestamp"]
        if target == app.resolve():
            args.extend(["--entitlements", str(entitlements)])
        subprocess.run([*args, str(target)], check=True)


if __name__ == "__main__":
    main()
