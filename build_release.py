"""Build a reproducible source/Windows archive without including runtime data."""

import hashlib
import shutil
import tempfile
import zipfile
from pathlib import Path

from release_manifest import load_manifest, validate_sources
from version import VERSION

ROOT = Path(__file__).resolve().parent
ARCHIVE_TIMESTAMP = (2026, 10, 9, 0, 0, 0)


def _publish(staged: Path, checksum: Path, target: Path, sums: Path) -> None:
    """Restore the previous pair if either replacement fails."""
    backups = {}
    for destination in (target, sums):
        if destination.exists():
            backup = staged.parent / (destination.name + ".previous")
            shutil.copyfile(destination, backup)
            backups[destination] = backup
    replaced = []
    try:
        for source, destination in ((staged, target), (checksum, sums)):
            source.replace(destination)
            replaced.append(destination)
    except OSError:
        for destination in reversed(replaced):
            backup = backups.get(destination)
            if backup is None:
                destination.unlink(missing_ok=True)
            else:
                backup.replace(destination)
        raise


def build_release(root: Path = ROOT, output: Path | None = None) -> tuple[Path, str]:
    root = root.resolve()
    manifest = load_manifest(root)
    validate_sources(root, manifest.files)
    # Normalize text before staging; invalid or missing inputs cannot overwrite a release.
    sources = {
        name: (root / name).read_text(encoding="utf-8").encode("utf-8") for name in manifest.files
    }
    output = output or root / "dist"
    output.mkdir(parents=True, exist_ok=True)
    target = output / f"quota-starter-{VERSION}-windows.zip"
    with tempfile.TemporaryDirectory(dir=output, prefix="build-") as scratch:
        staged = Path(scratch) / target.name
        checksum = Path(scratch) / "SHA256SUMS.txt"
        with zipfile.ZipFile(staged, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name, data in sources.items():
                info = zipfile.ZipInfo("quota-starter/" + name, date_time=ARCHIVE_TIMESTAMP)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o644 << 16
                archive.writestr(info, data)
        with staged.open("rb") as content:
            digest = hashlib.file_digest(content, "sha256").hexdigest()
        checksum.write_text(digest + "  " + target.name + "\n", encoding="ascii", newline="\n")
        _publish(staged, checksum, target, output / checksum.name)
    return target, digest


def main() -> None:
    target, digest = build_release()
    print(target)
    print(digest)


if __name__ == "__main__":
    main()
