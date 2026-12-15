"""Paths, .env loading and sources.yaml loading."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import yaml

ROOT = Path(os.environ.get("RECON_ROOT", Path(__file__).resolve().parent.parent))
SOURCES = ("marketplace", "processor", "tax")


def load_dotenv(path: Path | None = None) -> None:
    """Minimal .env reader: KEY=VALUE lines, # comments. Never overrides real env vars."""
    path = path or ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


@dataclass(frozen=True)
class Paths:
    root: Path
    inbox: Path = field(init=False)
    archive: Path = field(init=False)
    failed: Path = field(init=False)
    data: Path = field(init=False)
    stored_files: Path = field(init=False)
    sources_yaml: Path = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "inbox", self.root / "inbox")
        object.__setattr__(self, "archive", self.root / "archive")
        object.__setattr__(self, "failed", self.root / "failed")
        object.__setattr__(self, "data", self.root / "data")
        object.__setattr__(self, "stored_files", self.root / "data" / "files")
        object.__setattr__(self, "sources_yaml", self.root / "config" / "sources.yaml")


def get_paths(root: Path | None = None) -> Paths:
    return Paths(Path(root) if root else ROOT)


@lru_cache(maxsize=8)
def _load_yaml(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def load_sources(path: Path | None = None) -> dict:
    """Return the parsed sources.yaml (timezone + per-source config)."""
    path = path or get_paths().sources_yaml
    return _load_yaml(str(path))


def database_url() -> str:
    load_dotenv()
    return os.environ.get("RECON_DATABASE_URL") or f"sqlite:///{get_paths().data / 'recon.db'}"
