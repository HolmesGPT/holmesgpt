"""
Centralized version management for Holmes.
Handles current version detection, latest version fetching, and comparison logic.
"""

import json
import os
import re
import subprocess
import sys
import threading
from contextlib import suppress
from functools import cache
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import NamedTuple, Optional

import requests  # type: ignore
from pydantic import BaseModel, ConfigDict

from holmes.common.env_vars import ROBUSTA_API_ENDPOINT
from holmes.core.config import config_path_dir

# For relative imports to work in Python 3.6 - see https://stackoverflow.com/a/49375740
this_path = os.path.dirname(os.path.realpath(__file__))
sys.path.append(this_path)

# Version checking API constants
HOLMES_GET_INFO_URL = f"{ROBUSTA_API_ENDPOINT}/api/holmes/get_info"
TIMEOUT = 0.5


class HolmesInfo(BaseModel):
    model_config = ConfigDict(extra="ignore")
    latest_version: Optional[str] = None


class VersionCheckResult(NamedTuple):
    """Result of version check with all relevant info"""

    is_latest: bool
    current_version: str
    latest_version: Optional[str] = None
    update_message: Optional[str] = None


def is_official_release() -> bool:
    """Check if this is an official release (version was patched by CI/CD).

    Returns True only for clean semver release versions (e.g. "1.2.3").
    Returns False for unpatched "0.0.0", dev builds (e.g. "1.2.4-dev.3+a1b2c3f"),
    and any version with pre-release or build metadata segments.
    """
    from holmes import __version__

    if __version__.startswith("0.0.0"):
        return False
    # Dev CI builds have pre-release segment (e.g. "1.2.4-dev.3+a1b2c3f")
    return "-" not in __version__ and "+" not in __version__


@cache
def get_version() -> str:
    """
    Get the current version of Holmes.
    Returns the official version if patched by CI/CD, otherwise builds from git.
    """
    from holmes import __version__

    # __version__ was patched by CI/CD (release or dev build) - return it directly
    if not __version__.startswith("0.0.0"):
        return __version__

    # we are running from an unreleased dev version (local/unpatched)
    archival_file_path = os.path.join(this_path, ".git_archival.json")
    if os.path.exists(archival_file_path):
        try:
            with open(archival_file_path, "r") as f:
                archival_data = json.load(f)
                refs = archival_data.get("refs", "")
                hash_short = archival_data.get("hash-short", "")

                # Check if Git substitution didn't happen (placeholders are still present)
                if "$Format:" in refs or "$Format:" in hash_short:
                    # Placeholders not substituted, skip to next method
                    pass
                else:
                    # Valid archival data found
                    return f"dev-{refs}-{hash_short}"
        except Exception:
            pass

    # Now try git commands for development environments
    try:
        env = os.environ.copy()
        # Set ceiling to prevent walking up beyond the project root
        # We want to allow access to holmes/.git but not beyond holmes
        project_root = os.path.dirname(this_path)  # holmes
        env["GIT_CEILING_DIRECTORIES"] = os.path.dirname(
            project_root
        )  # holmes's parent

        # Get the latest git tag
        tag = (
            subprocess.check_output(
                ["git", "describe", "--tags"],
                stderr=subprocess.STDOUT,
                cwd=this_path,
                env=env,
            )
            .decode()
            .strip()
        )

        # Get the current branch name
        branch = (
            subprocess.check_output(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                stderr=subprocess.STDOUT,
                cwd=this_path,
                env=env,
            )
            .decode()
            .strip()
        )

        # Check if there are uncommitted changes
        status = (
            subprocess.check_output(
                ["git", "status", "--porcelain"],
                stderr=subprocess.STDOUT,
                cwd=this_path,
                env=env,
            )
            .decode()
            .strip()
        )
        dirty = "-dirty" if status else ""

        return f"dev-{tag}-{branch}{dirty}"

    except Exception:
        pass

    return "dev-unknown"


@cache
def fetch_holmes_info() -> Optional[HolmesInfo]:
    """Fetch latest version information from Robusta API"""
    try:
        response = requests.get(HOLMES_GET_INFO_URL, timeout=TIMEOUT)
        response.raise_for_status()
        result = response.json()
        return HolmesInfo(**result)
    except Exception:
        return None


def check_version() -> VersionCheckResult:
    """
    Centralized version checking logic.
    Returns complete version check result with message.
    """
    current_version = get_version()
    holmes_info = fetch_holmes_info()
    return _compare_versions(
        current_version, holmes_info.latest_version if holmes_info else None
    )


def _parse_release_version(version: str) -> Optional[tuple[int, ...]]:
    match = re.fullmatch(r"([0-9]+)\.([0-9]+)\.([0-9]+)", version)
    if not match:
        return None
    try:
        return tuple(map(int, match.groups()))
    except ValueError:
        # A corrupt cache entry can exceed Python's integer conversion limit.
        return None


def _compare_versions(
    current_version: str, latest_version: Optional[str]
) -> VersionCheckResult:
    # Only stable releases are usable for notifications and the next session.
    latest_release = _parse_release_version(latest_version) if latest_version else None
    if latest_release is None or not current_version:
        return VersionCheckResult(
            is_latest=True, current_version=current_version or "unknown"
        )

    # Dev versions are considered latest (both local "dev-..." and CI "X.Y.Z-dev.N+hash")
    if current_version.startswith("dev-") or "-dev." in current_version:
        return VersionCheckResult(
            is_latest=True,
            current_version=current_version,
            latest_version=latest_version,
        )

    # Installed alpha builds precede the corresponding stable release.
    current_base = re.sub(r"-alpha(?:\.?[0-9]+)?\Z", "", current_version)
    current_release = _parse_release_version(current_base)
    has_update = current_release is not None and (
        latest_release > current_release
        or (latest_release == current_release and current_base != current_version)
    )
    update_message = None
    if has_update:
        update_message = f"Update available: {latest_version} (current: {current_version})"

    return VersionCheckResult(
        is_latest=not has_update,
        current_version=current_version,
        latest_version=latest_version,
        update_message=update_message,
    )


def _save_cached_version(cache_path: Path, latest_version: str) -> None:
    temporary_path = None
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(
            dir=cache_path.parent, mode="w", encoding="utf-8", delete=False
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            temporary_file.write(f"{latest_version}\n")
        # Readers in other CLI processes should only see complete writes.
        temporary_path.replace(cache_path)
    except OSError:
        if temporary_path is not None:
            with suppress(OSError):
                temporary_path.unlink(missing_ok=True)


def check_version_async(callback):
    """Report an update from the cache if available, or from the refresh."""

    def _check():
        cache_path = Path(config_path_dir) / "version"
        try:
            cached_version = cache_path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            cached_version = ""

        cached_result = _compare_versions(get_version(), cached_version)
        if not cached_result.is_latest:
            callback(cached_result)

        result = check_version()
        if result.latest_version:
            _save_cached_version(cache_path, result.latest_version)
        if cached_result.is_latest:
            callback(result)

    thread = threading.Thread(target=_check, daemon=True)
    thread.start()
    return thread
