"""
NAS-side least-privilege Google Drive read-only Bearer token minter & metadata resolver.

Security invariants:
- Long-lived OAuth refresh tokens (rclone.conf or authorized_user JSON) NEVER leave NAS.
- Supports read-only secret mounts (:ro) by copying rclone.conf to a mode-0700 temp dir
  before triggering refresh, then destroying the temp dir immediately.
- Mints ONLY a short-lived (~60 min) drive.readonly access_token for ephemeral Colab cloud pulls.
- Never logs or prints access_token or refresh_token values.
"""
from __future__ import annotations

import configparser
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DRIVE_FILES_API = "https://www.googleapis.com/drive/v3/files"
FILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,128}$")


def _require(ok: Any, msg: str) -> None:
    if not ok:
        raise ValueError(msg)


def mint_from_rclone(
    rclone_conf: Path,
    remote: str = "gdrive-ro",
    *,
    timeout_sec: int = 30,
) -> str:
    """
    Refresh and extract ONLY the short-lived OAuth2 access_token from an rclone Drive config.
    Works even when rclone_conf is mounted strictly read-only (:ro) by refreshing in a 0700 temp copy.
    """
    _require(rclone_conf.is_file(), f"rclone config not found: {rclone_conf}")
    _require(bool(shutil.which("rclone")), "rclone binary is not installed in tts-runner")
    _require(bool(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", remote)), f"invalid rclone remote name: {remote!r}")

    cp_orig = configparser.RawConfigParser()
    cp_orig.read(rclone_conf, encoding="utf-8")
    _require(cp_orig.has_section(remote), f"remote [{remote}] missing in rclone config")
    orig_tok_raw = cp_orig.get(remote, "token", fallback="").strip()
    orig_tok_doc = json.loads(orig_tok_raw) if orig_tok_raw else {}
    orig_access = str(orig_tok_doc.get("access_token") or "").strip()

    with tempfile.TemporaryDirectory(prefix="han960-rc-") as td:
        os.chmod(td, 0o700)
        tmp_conf = Path(td) / "rclone.conf"
        shutil.copyfile(rclone_conf, tmp_conf)
        os.chmod(tmp_conf, 0o600)

        # Single-shot metadata call triggers OAuth2 refresh into tmp_conf immediately.
        # --retries 1 --low-level-retries 1 prevents 30s+ pacer sleeps when rclone's
        # shared public OAuth project briefly hits Drive API per-minute rate limits
        # AFTER already writing a fresh access_token into tmp_conf!
        proc = subprocess.run(
            [
                "rclone",
                "about",
                f"{remote}:",
                "--config",
                str(tmp_conf),
                "--json",
                "--retries",
                "1",
                "--low-level-retries",
                "1",
                "--timeout",
                "12s",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )

        cp = configparser.RawConfigParser()
        cp.read(tmp_conf, encoding="utf-8")
        _require(cp.has_section(remote), f"remote [{remote}] missing in rclone config")
        raw_tok = cp.get(remote, "token", fallback="").strip()
        _require(bool(raw_tok), f"token field missing in [{remote}]")
        tok_doc = json.loads(raw_tok)
        access_token = str(tok_doc.get("access_token") or "").strip()

        refreshed = bool(access_token) and access_token != orig_access
        if proc.returncode != 0 and not refreshed:
            # Check if existing access_token still has a valid future expiry
            exp_str = str(tok_doc.get("expiry") or "")
            still_valid = False
            if exp_str:
                try:
                    from datetime import datetime, timezone
                    # Handle nanosecond ISO timestamps emitted by Go/rclone
                    norm_exp = re.sub(r"\.(\d{6})\d+", r".\1", exp_str.replace("Z", "+00:00"))
                    still_valid = datetime.fromisoformat(norm_exp) > datetime.now(timezone.utc)
                except Exception:
                    still_valid = False
            if not still_valid:
                err = (proc.stderr or proc.stdout or "").strip()
                raise RuntimeError(f"rclone token refresh failed (rc={proc.returncode}): {err[-300:]}")

        _require(len(access_token) >= 20, "refreshed rclone access_token is empty or malformed")
        return access_token


def mint_from_authorized_user(
    credentials_file: Path,
    *,
    scopes: tuple[str, ...] = ("https://www.googleapis.com/auth/drive.readonly",),
) -> str:
    """Refresh and extract ONLY the short-lived OAuth2 access_token from Google authorized_user JSON."""
    _require(credentials_file.is_file(), f"Drive credentials file not found: {credentials_file}")
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    creds = Credentials.from_authorized_user_file(str(credentials_file), scopes=list(scopes))
    creds.refresh(Request())
    access_token = str(creds.token or "").strip()
    _require(len(access_token) >= 20, "refreshed Google OAuth access_token is empty")
    return access_token


def mint_short_lived_drive_token(
    *,
    rclone_conf: Path | None = None,
    rclone_remote: str | None = None,
    credentials_file: Path | None = None,
) -> tuple[str, str]:
    """
    Mint a short-lived (~60m) read-only Drive access_token strictly on NAS.
    Returns (access_token, source_label) without ever returning a refresh_token.
    """
    rc_path = rclone_conf or Path(os.environ.get("RADIO_DRIVE_RCLONE_CONF", "/run/secrets/rclone_drive_ro.conf"))
    rc_remote = rclone_remote or os.environ.get("RADIO_DRIVE_RCLONE_REMOTE", "gdrive-ro")
    if rc_path.is_file():
        return mint_from_rclone(rc_path, remote=rc_remote), f"rclone:{rc_remote}"

    cred_path = credentials_file or Path(os.environ.get("RADIO_DRIVE_CREDENTIALS", "/tts-home/drive_credentials.json"))
    if cred_path.is_file():
        return mint_from_authorized_user(cred_path), "authorized_user"

    raise FileNotFoundError(
        f"No NAS Drive read-only credentials found at {rc_path} or {cred_path}. "
        "Configure rclone_drive_ro.conf (Option 1) or RADIO_DRIVE_CREDENTIALS on NAS."
    )


def _drive_get_json(url: str, access_token: str, *, timeout_sec: int = 20) -> dict[str, Any]:
    import time

    last_err: Exception | None = None
    for attempt in range(4):
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/json",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last_err = exc
            if exc.code in (403, 429, 500, 502, 503) and attempt < 3:
                time.sleep(2.0 * (attempt + 1))
                continue
            raise
    assert last_err is not None
    raise last_err


def resolve_drive_file(
    access_token: str,
    *,
    file_id: str | None = None,
    drive_path: str | None = None,
    timeout_sec: int = 20,
) -> dict[str, Any]:
    """
    Resolve and verify a Google Drive file's metadata (0 MB payload transfer!) via Drive API v3.
    Accepts either an explicit file_id OR a MyDrive-relative path like
    'CH0713/Han960-W8/Han960-cb08872abc8489c3.zip'.
    """
    _require(bool(file_id) != bool(drive_path), "provide exactly one of file_id or drive_path")
    if file_id:
        fid = file_id.strip()
        _require(bool(FILE_ID_RE.fullmatch(fid)), f"invalid Google Drive file_id: {fid!r}")
        url = f"{DRIVE_FILES_API}/{fid}?fields=id,name,size,mimeType,trashed"
        meta = _drive_get_json(url, access_token, timeout_sec=timeout_sec)
        _require(not meta.get("trashed"), f"Drive file {fid} is in trash")
        return {
            "id": str(meta["id"]),
            "name": str(meta.get("name") or ""),
            "size": int(meta.get("size") or 0),
            "mimeType": str(meta.get("mimeType") or ""),
        }

    # Walk MyDrive relative path segments cleanly without listing unrelated folders
    rel = str(drive_path or "").strip().lstrip("/")
    if rel.startswith("MyDrive/"):
        rel = rel[len("MyDrive/") :]
    parts = [p for p in rel.split("/") if p]
    _require(bool(parts), f"empty drive_path: {drive_path!r}")

    parent_id = "root"
    current: dict[str, Any] | None = None
    for idx, seg in enumerate(parts):
        is_last = idx == len(parts) - 1
        escaped = seg.replace("\\", "\\\\").replace("'", "\\'")
        q = f"'{parent_id}' in parents and name = '{escaped}' and trashed = false"
        if not is_last:
            q += " and mimeType = 'application/vnd.google-apps.folder'"
        params = urllib.parse.urlencode(
            {
                "q": q,
                "fields": "files(id,name,size,mimeType,trashed)",
                "pageSize": "5",
            }
        )
        res = _drive_get_json(f"{DRIVE_FILES_API}?{params}", access_token, timeout_sec=timeout_sec)
        files = res.get("files") or []
        _require(len(files) == 1, f"expected 1 Drive match for segment {seg!r}, found {len(files)}")
        current = files[0]
        parent_id = str(current["id"])

    assert current is not None
    return {
        "id": str(current["id"]),
        "name": str(current.get("name") or ""),
        "size": int(current.get("size") or 0),
        "mimeType": str(current.get("mimeType") or ""),
    }
