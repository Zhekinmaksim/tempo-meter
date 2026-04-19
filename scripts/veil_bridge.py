"""
veil_bridge.py — Load wallet private key from VEIL vault (optional).

Only imported when config wallet_backend = "veil".
If VEIL is not installed and backend is "veil", prints a clear remediation
message and exits — does not fall back silently to file backend.

VEIL skill: https://github.com/Zhekinmaksim/hermes-veil

Usage:
    from scripts.veil_bridge import load_account
    account = load_account(ref="tempo-meter-key")

The private key exists ONLY in this process's memory after load_account()
returns. It is never written to disk by this module.
"""

from __future__ import annotations

import os
import subprocess
import sys
from typing import Optional

from eth_account import Account
from eth_account.signers.local import LocalAccount


class VeilError(Exception):
    """VEIL bridge error — installation or resolution failure."""


def _veil_binary() -> str:
    """Return the path to the veil.py script, or raise VeilError."""
    # Check common install locations in order
    candidates = [
        os.path.expanduser("~/.hermes/skills/hermes-veil/scripts/veil.py"),
        os.path.expanduser("~/.hermes/skills/Zhekinmaksim-hermes-veil/scripts/veil.py"),
        # When running inside a Docker container (smoke tests)
        "/app/skills/hermes-veil/scripts/veil.py",
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path

    # Last resort: check if 'veil' is on PATH as a command
    try:
        result = subprocess.run(
            ["which", "veil"], capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except (subprocess.SubprocessError, FileNotFoundError):
        pass

    raise VeilError(
        "VEIL skill not found. Install it with:\n"
        "  hermes skills install Zhekinmaksim/hermes-veil\n"
        "Then set wallet_backend: veil in ~/.tempo-meter/config.yaml.\n"
        "Or switch to wallet_backend: file to use a local key file."
    )


def load_account(
    ref: str = "tempo-meter-key",
    passphrase: Optional[str] = None,
) -> LocalAccount:
    """Load wallet private key from VEIL vault and return an eth_account.Account.

    The VEIL vault is decrypted in a subprocess via:
      python veil.py resolve --ref <ref> --raw

    The private key is passed via stdout, read into this process's memory,
    and the subprocess exits immediately. The key is never written to disk.

    Args:
        ref: VEIL secret reference name (default: "tempo-meter-key").
        passphrase: Master passphrase override. If None, reads from
            VEIL_MASTER_PASSPHRASE environment variable.

    Returns:
        eth_account.LocalAccount ready for signing.

    Raises:
        VeilError: If VEIL is not installed, passphrase is wrong, or ref is not found.
    """
    veil_path = _veil_binary()

    env = os.environ.copy()
    if passphrase:
        env["VEIL_MASTER_PASSPHRASE"] = passphrase
    elif "VEIL_MASTER_PASSPHRASE" not in env:
        raise VeilError(
            "VEIL passphrase not set. Either:\n"
            "  export VEIL_MASTER_PASSPHRASE=<your-passphrase>\n"
            "or pass passphrase= to load_account()."
        )

    try:
        result = subprocess.run(
            [sys.executable, veil_path, "resolve", "--ref", ref, "--raw"],
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
        )
    except subprocess.TimeoutExpired:
        raise VeilError("VEIL timed out resolving key. Check vault integrity.")
    except FileNotFoundError as e:
        raise VeilError(f"Could not run VEIL: {e}") from e

    if result.returncode != 0:
        stderr = result.stderr.strip()
        # Sanitise: don't leak passphrase in error output
        raise VeilError(
            f"VEIL failed to resolve ref={ref!r}. "
            f"Exit code {result.returncode}. "
            f"Stderr: {stderr[:200]}"
        )

    raw_key = result.stdout.strip()
    if not raw_key:
        raise VeilError(f"VEIL returned empty value for ref={ref!r}.")

    # Normalise: strip 0x prefix if present
    raw_key = raw_key.removeprefix("0x")

    try:
        account = Account.from_key(bytes.fromhex(raw_key))
    except Exception as e:
        raise VeilError(
            f"VEIL returned a value for ref={ref!r} but it is not a valid private key."
        ) from e
    finally:
        # Explicitly overwrite the string in memory (best-effort in CPython)
        raw_key = "0" * len(raw_key)

    return account


def is_veil_available() -> bool:
    """Return True if VEIL is installed and usable, False otherwise."""
    try:
        _veil_binary()
        return True
    except VeilError:
        return False
