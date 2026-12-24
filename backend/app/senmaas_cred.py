"""Safe wrapper for SenMaaS bastion SSH & DB credential status and renewal.

Security guarantees:
- NEVER reads or returns raw passwords (JUMP_PASS, DB_AUTH_PASS), web password,
  TOTP secret, session cookies, or SSH private key contents.
- Uses an asyncio.Lock so concurrent renewals cannot collide on jump.baison.net.
- Scrubs any password-like patterns from subprocess output before returning.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import re
import sys
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app.config import settings

_RENEW_LOCK = asyncio.Lock()

_SAFE_SSH_KEYS = (
    "JUMP_USER",
    "JUMP_HOST",
    "JUMP_PORT",
    "JUMP_IP",
    "JUMP_CREATED_AT",
    "JUMP_EXPIRES_AT",
)

_SAFE_DB_KEYS = (
    "DB_NAME",
    "DB_ID",
    "DB_USER",
    "DB_PROXY_HOST",
    "DB_PROXY_INNER_IP",
    "DB_PROXY_REMOTE_IP",
    "DB_PROXY_PORT",
    "DB_PROXY_SERVE_TYPE",
    "DB_AUTH_USER",
    "DB_EXPIRES_AT",
)

_SECRET_LINE_PATTERNS = [
    re.compile(r"(?i)(password\s*[:=]\s*)\S+"),
    re.compile(r'(?i)("(?:password|auth_pass|authPassword|JUMP_PASS|DB_AUTH_PASS)"\s*:\s*")[^"]*(")'),
    re.compile(r"(?i)((?:JUMP_PASS|DB_AUTH_PASS|JUMP_WEB_PASS)\s*=\s*)\S+"),
]


def _tz() -> ZoneInfo:
    try:
        return ZoneInfo(settings.timezone or "America/Toronto")
    except Exception:
        return ZoneInfo("America/Toronto")


def _cred_dir() -> Path:
    return Path(
        os.environ.get("SENMAAS_CRED_DIR")
        or os.environ.get("SENMAAS_MONITOR_DIR")
        or settings.senmaas_cred_dir
    )


def _ssh_dir() -> Path:
    return Path(os.environ.get("YUKI_SSH_DIR") or "/root/.ssh")


def _parse_safe_env(path: Path, allowed_keys: tuple[str, ...]) -> dict[str, str]:
    data: dict[str, str] = {}
    if not path.exists() or not path.is_file():
        return data
    try:
        for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            if k in allowed_keys:
                data[k] = v.strip().strip('"').strip("'")
    except Exception:
        pass
    return data


def _has_nonempty_key(path: Path, key_name: str) -> bool:
    if not path.exists() or not path.is_file():
        return False
    try:
        for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == key_name and v.strip():
                return True
    except Exception:
        pass
    return False


def _parse_expiry(iso_str: str | None) -> tuple[str, float | None, bool]:
    if not iso_str:
        return "未知", None, False
    tz = _tz()
    try:
        t = dt.datetime.fromisoformat(iso_str.strip().replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=tz)
        t_local = t.astimezone(tz)
        now = dt.datetime.now(tz)
        rem_hours = round((t_local - now).total_seconds() / 3600.0, 2)
        return t_local.strftime("%Y-%m-%d %H:%M %Z"), rem_hours, rem_hours > 0
    except Exception:
        return iso_str, None, False


def _sanitize_text(text: str) -> str:
    out = text or ""
    for pat in _SECRET_LINE_PATTERNS:
        if pat.groups == 2:
            out = pat.sub(r"\1***REDACTED***\2", out)
        else:
            out = pat.sub(r"\1***REDACTED***", out)
    return out


def _ssh_status_from_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"present": False, "valid": False, "needs_renew": True}
    env = _parse_safe_env(path, _SAFE_SSH_KEYS)
    has_pass = _has_nonempty_key(path, "JUMP_PASS")
    exp_local, rem_hours, is_valid = _parse_expiry(env.get("JUMP_EXPIRES_AT"))
    needs_renew = (not has_pass) or (not is_valid) or (rem_hours is not None and rem_hours < 1.5)
    return {
        "present": True,
        "has_password": has_pass,
        "valid": bool(has_pass and is_valid),
        "needs_renew": needs_renew,
        "user": env.get("JUMP_USER", ""),
        "host": env.get("JUMP_HOST", ""),
        "port": env.get("JUMP_PORT", ""),
        "jump_ip": env.get("JUMP_IP", ""),
        "created_at": env.get("JUMP_CREATED_AT", ""),
        "expires_at": env.get("JUMP_EXPIRES_AT", ""),
        "expires_at_local": exp_local,
        "remaining_hours": rem_hours,
    }


def _db_status_from_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"present": False, "valid": False, "needs_renew": True}
    env = _parse_safe_env(path, _SAFE_DB_KEYS)
    has_pass = _has_nonempty_key(path, "DB_AUTH_PASS")
    exp_local, rem_hours, is_valid = _parse_expiry(env.get("DB_EXPIRES_AT"))
    needs_renew = (not has_pass) or (not is_valid) or (rem_hours is not None and rem_hours < 1.5)
    return {
        "present": True,
        "has_password": has_pass,
        "valid": bool(has_pass and is_valid),
        "needs_renew": needs_renew,
        "db_name": env.get("DB_NAME", ""),
        "db_id": env.get("DB_ID", ""),
        "db_user": env.get("DB_USER", ""),
        "auth_user": env.get("DB_AUTH_USER", ""),
        "proxy_host": env.get("DB_PROXY_HOST", ""),
        "proxy_port": env.get("DB_PROXY_PORT", ""),
        "serve_type": env.get("DB_PROXY_SERVE_TYPE", ""),
        "expires_at": env.get("DB_EXPIRES_AT", ""),
        "expires_at_local": exp_local,
        "remaining_hours": rem_hours,
    }


def get_senmaas_cred_status() -> dict[str, Any]:
    cdir = _cred_dir()
    sdir = _ssh_dir()

    ssh_key_names: list[str] = []
    if sdir.exists() and sdir.is_dir():
        for p in sorted(sdir.iterdir()):
            if p.is_file() and not p.name.endswith(".pub") and p.name not in ("known_hosts", "known_hosts.old", "config", "authorized_keys"):
                ssh_key_names.append(p.name)

    vault = {
        "cred_dir": str(cdir),
        "cred_dir_exists": cdir.exists(),
        "has_ssh_script": (cdir / "get_senmaas_cred.py").exists(),
        "has_db_script": (cdir / "get_db_cred.py").exists(),
        "has_web_pass": (cdir / ".jump_web_pass").exists() and (cdir / ".jump_web_pass").stat().st_size > 0,
        "has_totp_secret": (cdir / ".totp_secret").exists() and (cdir / ".totp_secret").stat().st_size > 0,
        "has_session_cache": (cdir / ".jump_web_session.json").exists(),
        "ssh_keys": ssh_key_names,
        "ssh_config_present": (sdir / "config").exists(),
    }

    return {
        "ok": True,
        "checked_at": dt.datetime.now(_tz()).strftime("%Y-%m-%d %H:%M %Z"),
        "vault": vault,
        "ssh_prod": _ssh_status_from_file(cdir / ".env"),
        "ssh_test": _ssh_status_from_file(cdir / ".env.test"),
        "db": _db_status_from_file(cdir / ".env.db"),
    }


async def _run_script(
    script_path: Path,
    args: list[str],
    extra_env: dict[str, str] | None = None,
    timeout: int = 120,
) -> dict[str, Any]:
    if not script_path.exists():
        return {"ok": False, "returncode": -1, "logs": [f"脚本不存在: {script_path}"]}

    env = dict(os.environ)
    env["SENMAAS_MONITOR_DIR"] = str(script_path.parent)
    env["PYTHONIOENCODING"] = "utf-8"
    if extra_env:
        env.update(extra_env)

    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(script_path),
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        cwd=str(script_path.parent),
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return {"ok": False, "returncode": 124, "logs": [f"执行超时（>{timeout}s）"]}

    stderr_txt = _sanitize_text(stderr_b.decode("utf-8", errors="replace"))
    stdout_txt = _sanitize_text(stdout_b.decode("utf-8", errors="replace"))

    # Keep only safe non-secret lines (discard Password/sshpass lines strictly)
    safe_logs: list[str] = []
    for line in stderr_txt.splitlines():
        s = line.strip()
        if s:
            safe_logs.append(s)

    verify_summary = ""
    for line in stdout_txt.splitlines():
        s = line.strip()
        if s.startswith(("Verify:", "CHECK:", "Expires:")):
            safe_logs.append(s)
            if s.startswith(("Verify:", "CHECK:")):
                verify_summary = s

    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "verify_summary": verify_summary,
        "logs": safe_logs[-25:],
    }


async def renew_senmaas_cred(
    target: str = "ssh",
    check: bool = False,
    verify: bool = False,
    force: bool = False,
    target_ip: str | None = None,
    db_target: str | None = None,
) -> dict[str, Any]:
    """Run SenMaaS bastion SSH and/or DB credential check/renewal safely under mutex lock."""
    target = (target or "ssh").strip().lower()
    if target not in ("ssh", "db", "all"):
        return {"ok": False, "error": f"不支持的 target: {target}（可选 ssh / db / all）"}

    cdir = _cred_dir()
    results: dict[str, Any] = {}

    async with _RENEW_LOCK:
        if target in ("ssh", "all"):
            ssh_args: list[str] = []
            if check:
                ssh_args.append("--check")
            if verify:
                ssh_args.append("--verify")
            if force:
                ssh_args.append("--force")

            extra_env: dict[str, str] = {}
            if target_ip:
                extra_env["JUMP_TARGET_IP"] = target_ip.strip()

            results["ssh"] = await _run_script(
                cdir / "get_senmaas_cred.py",
                ssh_args,
                extra_env=extra_env,
                timeout=150,
            )

        if target in ("db", "all"):
            db_args: list[str] = []
            if db_target:
                db_args.extend(["--target", db_target])
            if force:
                db_args.append("--force")
            if check:
                db_args.append("--check")

            results["db"] = await _run_script(
                cdir / "get_db_cred.py",
                db_args,
                timeout=120,
            )

    overall_ok = all(r.get("ok") for r in results.values()) if results else False
    return {
        "ok": overall_ok,
        "target": target,
        "results": results,
        "status": get_senmaas_cred_status(),
    }
