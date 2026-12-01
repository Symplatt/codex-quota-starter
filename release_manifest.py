"""One validated allowlist for release archives and Windows installation."""

import argparse
import json
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

MANIFEST_NAME = "release_manifest.json"


@dataclass(frozen=True)
class ReleaseManifest:
    install: tuple[str, ...]
    development: tuple[str, ...]

    @property
    def files(self) -> tuple[str, ...]:
        return tuple(sorted((*self.install, *self.development)))


def load_manifest(root: Path) -> ReleaseManifest:
    data = json.loads((root / MANIFEST_NAME).read_text(encoding="utf-8"))
    if (
        not isinstance(data, dict)
        or type(data.get("schemaVersion")) is not int
        or data["schemaVersion"] != 1
    ):
        raise ValueError("Unsupported release manifest")
    groups = []
    seen = set()
    for group in ("install", "development"):
        names = data.get(group)
        if not isinstance(names, list) or not names:
            raise ValueError(f"Empty or invalid manifest group: {group}")
        for name in names:
            if not isinstance(name, str) or not name:
                raise ValueError("Invalid release path")
            path = PurePosixPath(name)
            if (
                path.is_absolute()
                or not path.parts
                or ".." in path.parts
                or str(path) != name
                or any(char in name for char in "\\:\r\n")
                or path.parts[0] in {"data", "dist", ".git", ".venv", "node_modules", "__pycache__"}
            ):
                raise ValueError(f"Unsafe release path: {name}")
            if name.casefold() in seen:
                raise ValueError(f"Duplicate release path: {name}")
            seen.add(name.casefold())
        groups.append(tuple(names))
    return ReleaseManifest(*groups)


def validate_sources(root: Path, names: tuple[str, ...]) -> None:
    root = root.resolve()
    for name in names:
        source = root / name
        if not source.resolve().is_relative_to(root) or source.is_symlink():
            raise ValueError(f"Release source escapes project: {name}")
        if not source.is_file():
            raise FileNotFoundError(f"Missing release file: {name}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install", action="store_true", help="Print validated install filenames")
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    manifest = load_manifest(root)
    names = manifest.install if args.install else manifest.files
    validate_sources(root, names)
    print("\n".join(names))


if __name__ == "__main__":
    main()
