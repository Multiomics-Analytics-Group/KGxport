"""Runtime configuration for kgxport.

All settings can be passed explicitly to the functions that use them; this module only
supplies the *defaults*, read from environment variables so that a deployment (or a host
application such as OttoKG) can configure kgxport without code changes.

Environment variables:

``KGXPORT_BIOLINK_VERSION``
    Which Biolink Model to validate against. ``"master"`` (default) tracks the latest
    development head of the model; a release tag such as ``"4.2.6"`` / ``"v4.2.6"`` pins it;
    ``"bundled"`` uses the snapshot shipped inside the wheel (no network); a filesystem path
    to a ``biolink-model.yaml`` or a compiled profile (``.json``/``.json.gz``) is used as-is.
    See ``docs/biolink-versioning.md`` for the reproducibility implications.
``KGXPORT_BIOLINK_URL``
    URL template for downloading the Biolink Model YAML; ``{ref}`` is replaced by the git
    ref (branch or tag). Defaults to the canonical GitHub raw URL.
``KGXPORT_CACHE_DIR``
    Where compiled Biolink profiles are cached. Defaults to ``~/.cache/kgxport``.
``KGXPORT_BIOLINK_TTL_HOURS``
    How long a cached profile of a *moving* ref (``master``) is reused before it is
    re-downloaded. Pinned tags are cached forever. Default 24.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

#: Default Biolink Model reference. ``master`` tracks the model's development head.
DEFAULT_BIOLINK_VERSION = "master"
#: Download template for the Biolink Model YAML; ``{ref}`` is a git branch or tag.
DEFAULT_BIOLINK_URL = (
    "https://raw.githubusercontent.com/biolink/biolink-model/{ref}/biolink-model.yaml"
)


def _env_float(name: str, default: float) -> float:
    """Read a float environment variable, falling back to ``default`` when unset/invalid.

    Args:
        name: Environment variable name.
        default: Value returned when the variable is unset or not a number.

    Returns:
        The parsed float.
    """
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


@dataclass
class Settings:
    """kgxport defaults, resolved from the environment at construction time.

    Attributes:
        biolink_version: Biolink Model reference (``master``, a tag, ``bundled`` or a path).
        biolink_url: Download URL template containing ``{ref}``.
        cache_dir: Directory for cached compiled profiles.
        biolink_ttl_hours: Cache lifetime for moving refs such as ``master``.
    """

    biolink_version: str = field(
        default_factory=lambda: os.environ.get("KGXPORT_BIOLINK_VERSION", DEFAULT_BIOLINK_VERSION))
    biolink_url: str = field(
        default_factory=lambda: os.environ.get("KGXPORT_BIOLINK_URL", DEFAULT_BIOLINK_URL))
    cache_dir: Path = field(
        default_factory=lambda: Path(os.environ.get(
            "KGXPORT_CACHE_DIR", str(Path.home() / ".cache" / "kgxport"))))
    biolink_ttl_hours: float = field(
        default_factory=lambda: _env_float("KGXPORT_BIOLINK_TTL_HOURS", 24.0))


def get_settings() -> Settings:
    """Return a fresh :class:`Settings` reflecting the *current* environment.

    Returns:
        The settings object.
    """
    return Settings()
