"""mount_drives.py -- Reusable Windows network drive self-healing.

CANONICAL SOURCE for the whole Media Tools Consortium. Edit only this copy
(Media Tools Consortium/common/mount_drives.py). Each consuming tool keeps
its own local copy (e.g. Pluck Movies/pipeline/mount_drives.py,
Movie Library Compressor/src/compressor/mount_drives.py) so imports and
PyInstaller specs don't need to change -- build-launcher.ps1 overwrites
those local copies from this file before building, so they can't drift.
If you're editing a local copy instead of this one, stop -- your edit will
be silently clobbered on the next build.

This module is intentionally self-contained: it has NO imports from the rest
of any tool's codebase.  You can drop it into any Python project and
call ``ensure_drives()`` with a list of drive specs.

Public API
----------
DriveSpec   -- typed dict describing one drive mapping
MountResult -- result of one mount attempt
ensure_drives(specs, *, logger=None, remount_delay=3.0) -> list[MountResult]
    For each spec whose drive is inaccessible or mapped to the wrong target,
    attempt to remount it via ``net use``. Returns one MountResult per spec.

Typical usage (from a preflight check)::

    from pipeline.mount_drives import ensure_drives
    from config import MAPPED_DRIVES          # list[DriveSpec] from config

    results = ensure_drives(MAPPED_DRIVES, logger=logging.getLogger(__name__))
    for r in results:
        if not r["ok"]:
            print(f"Could not mount {r['letter']}: {r['message']}")

DriveSpec keys
--------------
letter      str     Single drive letter, e.g. "W"  (case-insensitive)
unc         str     UNC path, e.g. "\\\\192.168.1.198\\Media2"
                    or "\\\\sshfs\\sangej01@lime.whatbox.ca"
user        str     Username for ``net use /user:``
password    str     Password for ``net use``

All four keys are required.  The module never reads from os.environ or any
config file -- all credentials are supplied by the caller.
"""

from __future__ import annotations

import base64
import logging
import subprocess
import time
from typing import TypedDict

_log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Public types
# ---------------------------------------------------------------------------

class DriveSpec(TypedDict):
    """One network drive mapping."""
    letter:   str   # e.g. "W"
    unc:      str   # e.g. r"\\192.168.1.198\Media2"
    user:     str
    password: str


class MountResult(TypedDict):
    """Result of one ensure_drives() attempt, including wrong-target repairs."""
    letter:       str    # drive letter that was checked / mounted
    was_missing:  bool
    attempted:    bool   # True  = we ran net use (only when was_missing=True)
    ok:           bool   # True  = drive is accessible after our attempt
    message:      str    # human-readable summary


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _drive_accessible(letter: str) -> bool:
    """Return True if <letter>:\\ exists and is listable within ~5 s."""
    import os
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as _FT

    root = f"{letter.upper()}:\\"

    def _check():
        try:
            return os.path.isdir(root) and bool(os.listdir(root) or True)
        except OSError:
            return False

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(_check).result(timeout=5)
    except _FT:
        return False


def _mapped_unc(letter: str) -> str | None:
    try:
        result = subprocess.run(
            ["net", "use", f"{letter.upper()}:"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except Exception:
        return None
    output = f"{result.stdout or ''}\n{result.stderr or ''}"
    for line in output.splitlines():
        start = line.find(r"\\")
        if start >= 0:
            return line[start:].strip().rstrip("\\")
    return None


def _same_drive_mapping(current_unc: str, expected_unc: str) -> bool:
    return (
        current_unc.strip("\\").casefold()
        == expected_unc.strip("\\").casefold()
    )


def _drive_target_matches(mapped_unc: str | None, expected_unc: str) -> bool:
    if mapped_unc is None:
        return not expected_unc.lower().startswith(r"\\sshfs")
    return _same_drive_mapping(mapped_unc, expected_unc)


def _is_sshfs_error_85(spec: DriveSpec, message: str) -> bool:
    return (
        spec["unc"].lower().startswith(r"\\sshfs")
        and "system error 85" in message.lower()
    )


def _stop_sshfs_elevated() -> tuple[bool, str]:
    script = (
        "$ErrorActionPreference = 'Stop'; "
        "Get-Process -Name sshfs -ErrorAction SilentlyContinue | "
        "Stop-Process -Force -ErrorAction Stop; "
        "for ($i = 0; $i -lt 15 -and "
        "(Get-Process -Name sshfs -ErrorAction SilentlyContinue); "
        "$i++) { Start-Sleep -Seconds 1 }; "
        "if (Get-Process -Name sshfs -ErrorAction SilentlyContinue) { exit 1 }"
    )
    encoded_script = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    command = (
        "$ErrorActionPreference = 'Stop'; "
        "try { "
        "$process = Start-Process -FilePath 'powershell.exe' -Verb RunAs "
        "-Wait -PassThru -WindowStyle Hidden "
        f"-ArgumentList '-NoProfile -EncodedCommand {encoded_script}'; "
        "exit $process.ExitCode "
        "} catch { [Console]::Error.WriteLine($_.Exception.Message); exit 1 }"
    )
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", command],
            capture_output=True,
            text=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        return False, "Elevated SSHFS cleanup timed out."
    except FileNotFoundError:
        return False, "PowerShell could not be found."
    except Exception as exc:
        return False, f"Elevated SSHFS cleanup failed: {exc}"
    if result.returncode == 0:
        return True, ""
    detail = (result.stderr or result.stdout or "").strip()
    return False, (
        detail[:200] or f"PowerShell exited with code {result.returncode}."
    )


def _net_use_delete(letter: str) -> None:
    """Silently delete any stale mapping for *letter* before remounting."""
    try:
        subprocess.run(
            ["net", "use", f"{letter.upper()}:", "/delete", "/y"],
            capture_output=True,
            timeout=15,
        )
    except Exception:
        pass


def _net_use_mount(spec: DriveSpec) -> tuple[bool, str]:
    """Run ``net use`` to mount one drive.  Returns (success, message)."""
    letter = spec["letter"].upper()
    unc    = spec["unc"]
    user   = spec["user"]
    pwd    = spec["password"]

    try:
        result = subprocess.run(
            [
                "net", "use",
                f"{letter}:",
                unc,
                pwd,
                f"/user:{user}",
                "/persistent:yes",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode == 0:
            return True, f"Mounted {letter}: -> {unc}"
        stderr = (result.stderr or result.stdout or "").strip()
        msg = f"net use exited {result.returncode}: {stderr[:200]}"
        if "85" in stderr:
            msg += f"\n\n{letter}: remained in use after the disconnect attempt."
        return False, msg
    except subprocess.TimeoutExpired:
        return False, f"net use timed out mounting {letter}: -> {unc}"
    except FileNotFoundError:
        return False, "net use not found -- is this Windows?"
    except Exception as exc:
        return False, f"Unexpected error: {exc}"


def _recover_sshfs_conflict(
    spec: DriveSpec,
    message: str,
    logger: logging.Logger,
) -> tuple[bool, str]:
    letter = spec["letter"].upper()
    hint = r"Run C:\Scripts\Fix-WhatboxDrive.ps1 manually if needed."

    for _ in range(2):
        mapped_unc = _mapped_unc(letter)
        if not mapped_unc or mapped_unc.lower().startswith(r"\\sshfs"):
            break
        _net_use_delete(letter)
        remaining_unc = _mapped_unc(letter)
        if remaining_unc:
            return False, (
                f"{message}\n\n{letter}: remains mapped to {remaining_unc}; "
                "automatic replacement was stopped to avoid disconnecting it again."
            )
        ok, retry_message = _net_use_mount(spec)
        if ok or not _is_sshfs_error_85(spec, retry_message):
            return ok, retry_message
        message = retry_message

    logger.warning(
        "mount_drives: %s: SSHFS error 85; requesting elevation to stop "
        "stale SSHFS processes.",
        letter,
    )
    cleaned, cleanup_message = _stop_sshfs_elevated()
    if not cleaned:
        detail = cleanup_message or "The UAC request was canceled."
        return False, (
            f"{message}\n\nAutomatic SSHFS recovery failed: {detail}\n{hint}"
        )

    _net_use_delete(letter)
    ok, retry_message = _net_use_mount(spec)
    if not ok:
        retry_message += (
            f"\n\nAutomatic SSHFS cleanup completed, but the retry failed. {hint}"
        )
    return ok, retry_message


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def ensure_drives(
    specs: list[DriveSpec],
    *,
    logger: logging.Logger | None = None,
    remount_delay: float = 3.0,
    attempts: int = 1,
    retry_delay: float = 5.0,
) -> list[MountResult]:
    """Ensure each drive matches its expected target and is accessible.

    Parameters
    ----------
    specs:
        List of DriveSpec dicts, typically ``config.MAPPED_DRIVES``.
    logger:
        Optional logger.  Falls back to the module-level ``_log``.
    remount_delay:
        Seconds to wait after a successful ``net use`` before re-testing
        accessibility.  SMB/SSHFS shares occasionally need a moment to
        settle before the root dir is listable.
    attempts:
        Total mount attempts.  1 (default) keeps the historical single pass.
        Raise it when the server may still be booting (e.g. after a NAS reboot).
    retry_delay:
        Seconds between attempts when ``attempts > 1``.

    Returns
    -------
    list[MountResult]
        One entry per spec, in the same order.
    """
    log = logger or _log
    attempts = max(1, int(attempts))
    results = _ensure_drives_once(specs, log, remount_delay)
    for attempt in range(2, attempts + 1):
        if all(r["ok"] for r in results):
            break
        letters = ", ".join(r["letter"] for r in results if not r["ok"])
        log.warning(
            "mount_drives: retrying %s in %.0fs (attempt %d/%d)",
            letters, retry_delay, attempt, attempts,
        )
        if retry_delay > 0:
            time.sleep(retry_delay)
        results = _ensure_drives_once(specs, log, remount_delay)
    return results


def _ensure_drives_once(
    specs: list[DriveSpec],
    log: logging.Logger,
    remount_delay: float,
) -> list[MountResult]:
    results: list[MountResult] = []

    for spec in specs:
        letter = spec["letter"].upper()
        mapped_unc = _mapped_unc(letter)
        accessible = _drive_accessible(letter)
        mapping_matches = _drive_target_matches(mapped_unc, spec["unc"])

        if accessible and mapping_matches:
            log.debug("mount_drives: %s: is accessible, skipping.", letter)
            results.append(MountResult(
                letter=letter,
                was_missing=False,
                attempted=False,
                ok=True,
                message=f"{letter}: is already mounted and accessible.",
            ))
            continue

        if accessible and mapped_unc:
            log.warning(
                "mount_drives: %s: maps to %s instead of %s; replacing it.",
                letter,
                mapped_unc,
                spec["unc"],
            )
        elif accessible:
            log.warning(
                "mount_drives: %s: target is unknown; mounting expected target -> %s",
                letter,
                spec["unc"],
            )
        else:
            log.warning(
                "mount_drives: %s: not accessible, attempting mount -> %s",
                letter,
                spec["unc"],
            )

        _net_use_delete(letter)
        ok, msg = _net_use_mount(spec)
        if not ok and _is_sshfs_error_85(spec, msg):
            ok, msg = _recover_sshfs_conflict(spec, msg, log)

        if ok:
            mounted_unc = _mapped_unc(letter)
            if not _drive_target_matches(mounted_unc, spec["unc"]):
                if mounted_unc:
                    msg = (
                        f"net use reported success but {letter}: still maps to "
                        f"{mounted_unc}, not {spec['unc']}."
                    )
                else:
                    msg = (
                        f"net use reported success but {letter}: "
                        "target could not be verified."
                    )
                ok = False

        if ok and remount_delay > 0:
            log.debug("mount_drives: %s: net use succeeded, waiting %.1fs for share to settle.",
                      letter, remount_delay)
            time.sleep(remount_delay)
            # Re-verify: net use can succeed but the share is still not listable
            # (e.g. SSHFS-Win key-auth fails silently).
            ok = _drive_accessible(letter)
            if not ok:
                msg = (f"net use reported success but {letter}: is still not "
                       f"accessible after {remount_delay:.0f}s -- "
                       f"check credentials or SSHFS-Win.")

        level = logging.INFO if ok else logging.ERROR
        log.log(level, "mount_drives: %s: %s", letter, msg)

        results.append(MountResult(
            letter=letter,
            was_missing=True,
            attempted=True,
            ok=ok,
            message=msg,
        ))

    return results
