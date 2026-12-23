"""Orbit's releases on GitHub: which one is the latest, and downloading it."""

from __future__ import annotations

import hashlib
import json
import os
import re
import ssl
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .. import __version__
from . import SetupError

LATEST_URL = "https://api.github.com/repos/latekvo/orbit/releases/latest"
TIMEOUT = 15.0
MAX_ANSWER = 4 * 1024 * 1024
# Where systems keep their certificates, for a Python built to look elsewhere.
CA_FILES = (
    "/etc/ssl/cert.pem",
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/ssl/ca-bundle.pem",
)


@dataclass(frozen=True)
class Asset:
    url: str
    sha256: str
    size: int


@dataclass(frozen=True)
class Release:
    version: str
    wheel: Asset
    requirements: Asset

    def json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, d: Any) -> Release | None:
        try:
            return cls(str(d["version"]), Asset(**d["wheel"]), Asset(**d["requirements"]))
        except (KeyError, TypeError):
            return None


def version_key(version: str) -> tuple[int, int, int, int]:
    """Orders X.Y.Z and the builds before it, X.Y.Z.devN (a checkout after the previous release)."""
    m = re.match(r"(\d+)\.(\d+)(?:\.(\d+))?(\.dev|a|b|rc)?", version)
    if not m:
        return (0, 0, 0, 0)
    return (int(m[1]), int(m[2]), int(m[3] or 0), 0 if m[4] else 1)


def newer(version: str, than: str = __version__) -> bool:
    return version_key(version) > version_key(than)


def wheel_name(version: str) -> str:
    return f"orbit_desktop-{version}-py3-none-any.whl"


def requirements_name(version: str) -> str:
    return f"orbit-desktop-{version}-requirements.txt"


def parse(data: Any) -> Release | None:
    """The release if a computer can install it: some have only the phone app."""
    if not isinstance(data, Mapping) or data.get("draft") or data.get("prerelease"):
        return None
    tag = re.fullmatch(r"v(\d+\.\d+\.\d+)", str(data.get("tag_name")))
    if not tag:
        return None
    assets: dict[str, Asset] = {}
    for a in data.get("assets") if isinstance(data.get("assets"), list) else []:
        if not isinstance(a, Mapping):
            continue
        url, size = a.get("browser_download_url"), a.get("size")
        digest = re.fullmatch(r"sha256:([0-9a-f]{64})", str(a.get("digest")))
        if isinstance(url, str) and isinstance(size, int) and digest:
            assets[str(a.get("name"))] = Asset(url, digest[1], size)
    wheel, requirements = assets.get(wheel_name(tag[1])), assets.get(requirements_name(tag[1]))
    return Release(tag[1], wheel, requirements) if wheel and requirements else None


def _open(url: str) -> Any:
    context = ssl.create_default_context()
    if not Path(ssl.get_default_verify_paths().cafile or "/nonexistent").exists():
        for path in CA_FILES:
            if os.path.exists(path):
                context.load_verify_locations(path)
                break
    agent = "orbit-desktop/" + ".".join(map(str, version_key(__version__)[:3]))
    request = urllib.request.Request(url, headers={"User-Agent": agent, "Accept": "application/json, */*"})
    return urllib.request.urlopen(request, timeout=TIMEOUT, context=context)


def latest() -> Release | None:
    """Raises SetupError when GitHub does not answer."""
    try:
        with _open(os.environ.get("ORBIT_UPDATE_URL") or LATEST_URL) as answer:
            return parse(json.loads(answer.read(MAX_ANSWER)))
    except urllib.error.HTTPError as e:
        if e.code == 404:  # no release yet
            return None
        raise SetupError(f"GitHub answered with an error ({e.code})") from None
    except (OSError, ValueError) as e:
        raise SetupError(f"GitHub is not reachable ({getattr(e, 'reason', None) or e})") from None


def download(asset: Asset, path: Path) -> None:
    """Raises SetupError unless the file is exactly the released one."""
    digest = hashlib.sha256()
    left = asset.size
    try:
        with _open(asset.url) as answer, path.open("wb") as f:
            while chunk := answer.read(min(1 << 16, left + 1)):
                left -= len(chunk)
                if left < 0:
                    break
                digest.update(chunk)
                f.write(chunk)
    except (OSError, ValueError) as e:
        raise SetupError(f"the download failed ({getattr(e, 'reason', None) or e})") from None
    if left or digest.hexdigest() != asset.sha256:
        raise SetupError("the download is not the released file, so it was not installed")
