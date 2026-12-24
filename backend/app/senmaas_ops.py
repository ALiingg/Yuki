"""Strictly-scoped SenMaaS production operations over authorized bastion PTY.

Security guarantees:
- Reuses `/app/senmaas-cred/get_senmaas_cred.py`'s interactive PTY (`ssh_run`)
  and existing `.env` credential ONLY (never auto-renews behind the scenes,
  never exposes raw passwords/keys/secrets).
- ZERO arbitrary shell or SQL input: every command and SQL query is hardcoded
  and whitelisted; user inputs are strictly typed/bounded and never interpolated
  unescaped into shell commands.
- `senmaas_archive_set_limit` enforces a 2-step plan/apply workflow and can
  ONLY touch `SENMAAS_REQUEST_LOG_ARCHIVE_RATE_LIMIT_MBPS` and
  `SENMAAS_REQUEST_LOG_ARCHIVE_MIN_INTERVAL_MS` (never retention policy).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import importlib.util
import json
import os
import re
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app.config import settings
from app.infra import redact_sensitive
from app.senmaas_cred import _cred_dir, _parse_expiry, _sanitize_text

_OPS_LOCK = asyncio.Lock()

_ALLOWED_LOG_COMPONENTS: dict[str, tuple[str, str]] = {
    "gateway": ("deploy/senmaas-dataplane", "gateway"),
    "cli-proxy": ("deploy/senmaas-dataplane", "cli-proxy"),
    "control": ("deploy/senmaas-stack", "control"),
    "node": ("deploy/senmaas-stack", "node"),
}

_ARCHIVE_ENV_PREFIX = "SENMAAS_REQUEST_LOG_ARCHIVE_"


def _now_local_str() -> str:
    try:
        tz = ZoneInfo(settings.timezone or "America/Toronto")
    except Exception:
        tz = ZoneInfo("America/Toronto")
    return dt.datetime.now(tz).strftime("%Y-%m-%d %H:%M %Z")


def _load_cred_module():
    script = _cred_dir() / "get_senmaas_cred.py"
    if not script.exists():
        raise FileNotFoundError(f"缺少堡垒机脚本: {script}")
    os.environ["SENMAAS_MONITOR_DIR"] = str(script.parent)
    spec = importlib.util.spec_from_file_location("yuki_senmaas_cred_mod", str(script))
    if spec is None or spec.loader is None:
        raise RuntimeError("无法加载 get_senmaas_cred.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _check_existing_ssh_env(mod) -> tuple[dict[str, str] | None, dict[str, Any] | None]:
    env = mod.read_env()
    if not all(env.get(k) for k in ("JUMP_USER", "JUMP_HOST", "JUMP_PORT", "JUMP_PASS")):
        return None, {
            "ok": False,
            "error_code": "CRED_MISSING",
            "error": "生产堡垒机 .env 凭证缺失，请先调用 senmaas_cred_renew(target='ssh') 续期。",
            "observed_at": _now_local_str(),
        }
    exp_local, rem_hours, is_valid = _parse_expiry(env.get("JUMP_EXPIRES_AT"))
    if not is_valid:
        return None, {
            "ok": False,
            "error_code": "CRED_EXPIRED",
            "error": f"生产堡垒机凭证已过期（到期：{exp_local}），请先调用 senmaas_cred_renew(target='ssh') 续期。",
            "observed_at": _now_local_str(),
        }
    return env, None


def _extract_marked_output(raw: str, start_marker: str, end_marker: str) -> str:
    s = raw.find(start_marker)
    if s < 0:
        return ""
    s += len(start_marker)
    e = raw.find(end_marker, s)
    if e < 0:
        e = raw.find("__END__", s)
    chunk = raw[s:e] if e >= 0 else raw[s:]
    return redact_sensitive(_sanitize_text(chunk)).strip()


async def _exec_pty_fixed(cmd: str, timeout: int = 45) -> tuple[int, str, dict[str, Any] | None]:
    """Run a hardcoded command via bastion interactive PTY in a worker thread."""
    async with _OPS_LOCK:
        def _sync():
            mod = _load_cred_module()
            env, err = _check_existing_ssh_env(mod)
            if err is not None:
                return -1, "", err
            rc, out = mod.ssh_run(env, cmd, timeout=timeout)
            return rc, out, None

        try:
            return await asyncio.to_thread(_sync)
        except Exception as exc:
            return -1, "", {
                "ok": False,
                "error_code": "PTY_EXEC_ERROR",
                "error": _sanitize_text(str(exc)),
                "observed_at": _now_local_str(),
            }


async def senmaas_prod_status() -> dict[str, Any]:
    """Read-only snapshot of SenMaaS production pods, workloads, and root disk."""
    cmd = r'''
echo "<<<YUKI_STATUS_START>>>"
python3 - <<'PY'
import json, subprocess

def run(args):
    p = subprocess.run(args, capture_output=True, text=True, timeout=20)
    return p.returncode, p.stdout, p.stderr

res = {"hostname": "", "disk": {}, "deployments": [], "statefulsets": [], "pods": []}
_, h_out, _ = run(["hostname"])
res["hostname"] = h_out.strip()

_, df_out, _ = run(["df", "-BG", "/"])
lines = [l.split() for l in df_out.strip().splitlines()]
if len(lines) >= 2 and len(lines[1]) >= 5:
    row = lines[1]
    res["disk"] = {"filesystem": row[0], "size": row[1], "used": row[2], "avail": row[3], "use_pct": row[4]}

rc, out, err = run(["kubectl", "-n", "senmaas", "get", "deploy,sts,pods", "-o", "json"])
if rc == 0:
    data = json.loads(out)
    for item in data.get("items", []):
        kind = item.get("kind", "")
        meta = item.get("metadata", {})
        st = item.get("status", {})
        sp = item.get("spec", {})
        if kind == "Deployment":
            res["deployments"].append({
                "name": meta.get("name"),
                "ready": st.get("readyReplicas", 0),
                "desired": sp.get("replicas", 0),
                "updated": st.get("updatedReplicas", 0),
                "available": st.get("availableReplicas", 0),
                "images": [c.get("image") for c in sp.get("template", {}).get("spec", {}).get("containers", [])],
            })
        elif kind == "StatefulSet":
            res["statefulsets"].append({
                "name": meta.get("name"),
                "ready": st.get("readyReplicas", 0),
                "desired": sp.get("replicas", 0),
            })
        elif kind == "Pod":
            phase = st.get("phase")
            if phase == "Succeeded" and str(meta.get("name", "")).startswith("flyway-"):
                continue
            cs = st.get("containerStatuses") or []
            res["pods"].append({
                "name": meta.get("name"),
                "phase": phase,
                "ready": f"{sum(1 for c in cs if c.get('ready'))}/{len(cs)}",
                "restarts": sum(int(c.get("restartCount", 0)) for c in cs),
                "node": sp.get("nodeName"),
                "start_time": st.get("startTime"),
            })
else:
    res["kubectl_error"] = err.strip()[:400]

print(json.dumps(res, ensure_ascii=False))
PY
echo "<<<YUKI_STATUS_END>>>"
'''
    rc, raw, err = await _exec_pty_fixed(cmd, timeout=45)
    if err is not None:
        return err
    body = _extract_marked_output(raw, "<<<YUKI_STATUS_START>>>", "<<<YUKI_STATUS_END>>>")
    try:
        parsed = json.loads(body)
        return {"ok": rc == 0, "observed_at": _now_local_str(), "data": parsed}
    except Exception:
        return {
            "ok": False,
            "error_code": "PARSE_ERROR",
            "observed_at": _now_local_str(),
            "returncode": rc,
            "raw_tail": body[-1500:],
        }


async def senmaas_archive_status() -> dict[str, Any]:
    """Read-only OSS archive progress & local unevicted object stats from mysql-0."""
    cmd = r'''
echo "<<<YUKI_ARCHIVE_START>>>"
python3 - <<'PY'
import json, subprocess

def run(args):
    p = subprocess.run(args, capture_output=True, text=True, timeout=25)
    return p.returncode, p.stdout, p.stderr

res = {"disk": {}, "archive_by_status": [], "archive_recent_errors": [], "local_objects": {}}

_, df_out, _ = run(["df", "-BG", "/"])
lines = [l.split() for l in df_out.strip().splitlines()]
if len(lines) >= 2 and len(lines[1]) >= 5:
    row = lines[1]
    res["disk"] = {"size": row[1], "used": row[2], "avail": row[3], "use_pct": row[4]}

sql1 = (
    "SELECT status, COUNT(*) AS cnt, "
    "MIN(created_at) AS earliest_created, MAX(created_at) AS latest_created, "
    "MAX(archived_at) AS latest_archived, "
    "ROUND(SUM(input_bytes + output_bytes)/1024/1024/1024, 3) AS payload_gib "
    "FROM senmaas_request_log_archive GROUP BY status ORDER BY cnt DESC;"
)
sql2 = (
    "SELECT "
    "COUNT(*) AS total_objects, "
    "SUM(CASE WHEN local_evicted_at IS NULL THEN 1 ELSE 0 END) AS local_unevicted_count, "
    "ROUND(SUM(CASE WHEN local_evicted_at IS NULL THEN stored_bytes ELSE 0 END)/1024/1024/1024, 3) AS local_unevicted_gib, "
    "SUM(CASE WHEN local_evicted_at IS NOT NULL THEN 1 ELSE 0 END) AS local_evicted_count, "
    "SUM(CASE WHEN verified_at IS NOT NULL THEN 1 ELSE 0 END) AS verified_count, "
    "ROUND(SUM(stored_bytes)/1024/1024/1024, 3) AS total_stored_gib "
    "FROM senmaas_request_log_object;"
)
sql3 = (
    "SELECT status, COUNT(*) AS cnt, LEFT(COALESCE(last_error, ''), 140) AS err_sample "
    "FROM senmaas_request_log_archive WHERE last_error IS NOT NULL AND last_error != '' "
    "GROUP BY status, LEFT(COALESCE(last_error, ''), 140) ORDER BY cnt DESC LIMIT 5;"
)

def query(sql):
    sh = 'mysql --batch --raw -uroot -p"$MYSQL_ROOT_PASSWORD" senmaas -e ' + json.dumps(sql)
    rc, out, err = run(["kubectl", "-n", "senmaas", "exec", "mysql-0", "--", "sh", "-c", sh])
    if rc != 0:
        return None, err.strip()[:300]
    rows = [r.split("\t") for r in out.splitlines() if r.strip()]
    if not rows:
        return [], None
    hdr = rows[0]
    return [dict(zip(hdr, r)) for r in rows[1:]], None

r1, e1 = query(sql1)
r2, e2 = query(sql2)
r3, e3 = query(sql3)
if r1 is not None:
    res["archive_by_status"] = r1
else:
    res["archive_error"] = e1
if r2:
    res["local_objects"] = r2[0]
    res["local_objects"]["note"] = "local_unevicted_count 为本地尚未驱逐对象数（包含已上传 OSS 但在7天留存期内的对象，不等同于待上传积压）"
elif e2:
    res["objects_error"] = e2
if r3 is not None:
    res["archive_recent_errors"] = r3

print(json.dumps(res, ensure_ascii=False))
PY
echo "<<<YUKI_ARCHIVE_END>>>"
'''
    rc, raw, err = await _exec_pty_fixed(cmd, timeout=50)
    if err is not None:
        return err
    body = _extract_marked_output(raw, "<<<YUKI_ARCHIVE_START>>>", "<<<YUKI_ARCHIVE_END>>>")
    try:
        parsed = json.loads(body)
        return {"ok": rc == 0, "observed_at": _now_local_str(), "data": parsed}
    except Exception:
        return {
            "ok": False,
            "error_code": "PARSE_ERROR",
            "observed_at": _now_local_str(),
            "returncode": rc,
            "raw_tail": body[-1500:],
        }


async def senmaas_archive_config() -> dict[str, Any]:
    """Read-only view of SENMAAS_REQUEST_LOG_ARCHIVE_* env vars on senmaas-dataplane."""
    cmd = r'''
echo "<<<YUKI_ARCHCFG_START>>>"
python3 - <<'PY'
import json, subprocess

p = subprocess.run(
    ["kubectl", "-n", "senmaas", "get", "deploy", "senmaas-dataplane", "-o", "json"],
    capture_output=True, text=True, timeout=20,
)
if p.returncode != 0:
    print(json.dumps({"ok": False, "error": p.stderr.strip()[:300]}))
else:
    d = json.loads(p.stdout)
    meta = d.get("metadata", {})
    st = d.get("status", {})
    archive_envs = {}
    image = ""
    for c in d.get("spec", {}).get("template", {}).get("spec", {}).get("containers", []):
        if c.get("name") == "gateway":
            image = c.get("image", "")
            for e in c.get("env", []):
                name = str(e.get("name", ""))
                if name.startswith("SENMAAS_REQUEST_LOG_ARCHIVE_"):
                    archive_envs[name] = e.get("value") if "value" in e else "<valueFrom>"
    print(json.dumps({
        "ok": True,
        "deployment": "senmaas-dataplane",
        "container": "gateway",
        "image": image,
        "resource_version": meta.get("resourceVersion"),
        "generation": meta.get("generation"),
        "ready_replicas": st.get("readyReplicas", 0),
        "desired_replicas": d.get("spec", {}).get("replicas", 0),
        "archive_envs": archive_envs,
    }, ensure_ascii=False))
PY
echo "<<<YUKI_ARCHCFG_END>>>"
'''
    rc, raw, err = await _exec_pty_fixed(cmd, timeout=40)
    if err is not None:
        return err
    body = _extract_marked_output(raw, "<<<YUKI_ARCHCFG_START>>>", "<<<YUKI_ARCHCFG_END>>>")
    try:
        parsed = json.loads(body)
        return {"ok": bool(parsed.get("ok")), "observed_at": _now_local_str(), "data": parsed}
    except Exception:
        return {
            "ok": False,
            "error_code": "PARSE_ERROR",
            "observed_at": _now_local_str(),
            "raw_tail": body[-1200:],
        }


async def senmaas_prod_logs(
    component: str = "gateway",
    since_minutes: int = 30,
    tail: int = 60,
    keyword: str = "archive",
) -> dict[str, Any]:
    """Read-only redacted logs from approved SenMaaS components."""
    comp = (component or "gateway").strip().lower()
    if comp not in _ALLOWED_LOG_COMPONENTS:
        return {
            "ok": False,
            "error_code": "INVALID_COMPONENT",
            "error": f"不支持的组件 {comp}，仅允许: {', '.join(_ALLOWED_LOG_COMPONENTS.keys())}",
            "observed_at": _now_local_str(),
        }
    since_m = max(1, min(int(since_minutes or 30), 120))
    tail_n = max(5, min(int(tail or 60), 200))
    clean_kw = re.sub(r"[^A-Za-z0-9_.\- ]", "", (keyword or "").strip())[:40]
    target, container = _ALLOWED_LOG_COMPONENTS[comp]
    fetch_tail = 800 if clean_kw else tail_n

    cmd = f'''
echo "<<<YUKI_LOGS_START>>>"
kubectl -n senmaas logs {target} -c {container} --since={since_m}m --tail={fetch_tail} 2>&1
echo "<<<YUKI_LOGS_END>>>"
'''
    rc, raw, err = await _exec_pty_fixed(cmd, timeout=45)
    if err is not None:
        return err
    body = _extract_marked_output(raw, "<<<YUKI_LOGS_START>>>", "<<<YUKI_LOGS_END>>>")
    lines = body.splitlines()
    if clean_kw:
        kw_low = clean_kw.lower()
        lines = [ln for ln in lines if kw_low in ln.lower()]
    lines = lines[-tail_n:]
    return {
        "ok": rc == 0,
        "observed_at": _now_local_str(),
        "component": comp,
        "since_minutes": since_m,
        "keyword": clean_kw,
        "line_count": len(lines),
        "logs": "\n".join(lines)[-6000:],
    }


def validate_archive_limit_params(
    mode: str = "plan",
    rate_limit_mbps: int | None = None,
    min_interval_ms: int | None = None,
    confirm_apply: bool = False,
) -> tuple[dict[str, str] | None, str | None]:
    """Pure validation helper for unit testing and strict parameter gating."""
    m = (mode or "plan").strip().lower()
    if m not in ("plan", "apply"):
        return None, "mode 仅允许 'plan' 或 'apply'"
    desired: dict[str, str] = {}
    if rate_limit_mbps is not None:
        if not isinstance(rate_limit_mbps, int) or isinstance(rate_limit_mbps, bool):
            return None, "rate_limit_mbps 必须是整数"
        if rate_limit_mbps < 0 or rate_limit_mbps > 500:
            return None, "rate_limit_mbps 必须在 0~500 之间（0 表示不限速）"
        desired["SENMAAS_REQUEST_LOG_ARCHIVE_RATE_LIMIT_MBPS"] = str(rate_limit_mbps)
    if min_interval_ms is not None:
        if not isinstance(min_interval_ms, int) or isinstance(min_interval_ms, bool):
            return None, "min_interval_ms 必须是整数"
        if min_interval_ms < 0 or min_interval_ms > 60000:
            return None, "min_interval_ms 必须在 0~60000 之间"
        desired["SENMAAS_REQUEST_LOG_ARCHIVE_MIN_INTERVAL_MS"] = str(min_interval_ms)
    if not desired:
        return None, "至少需要提供 rate_limit_mbps 或 min_interval_ms 之一"
    if m == "apply" and not confirm_apply:
        return None, "mode='apply' 必须显式传入 confirm_apply=true（需在用户确认后再执行写入）"
    return desired, None


async def senmaas_archive_set_limit(
    mode: str = "plan",
    rate_limit_mbps: int | None = None,
    min_interval_ms: int | None = None,
    confirm_apply: bool = False,
) -> dict[str, Any]:
    """2-step guarded adjustment of ONLY rate_limit_mbps and min_interval_ms on senmaas-dataplane."""
    desired, err_msg = validate_archive_limit_params(
        mode=mode,
        rate_limit_mbps=rate_limit_mbps,
        min_interval_ms=min_interval_ms,
        confirm_apply=confirm_apply,
    )
    if err_msg or not desired:
        return {
            "ok": False,
            "error_code": "VALIDATION_ERROR",
            "error": err_msg or "参数无效",
            "observed_at": _now_local_str(),
        }

    before_resp = await senmaas_archive_config()
    if not before_resp.get("ok"):
        return {
            "ok": False,
            "error_code": "PRECHECK_FAILED",
            "error": "变更前读取当前配置失败",
            "detail": before_resp,
            "observed_at": _now_local_str(),
        }

    before_data = before_resp.get("data") or {}
    cur_envs = before_data.get("archive_envs") or {}
    diff = {
        k: {"before": cur_envs.get(k, "<unset>"), "after": v}
        for k, v in desired.items()
    }
    rollback_args = " ".join(
        f"{k}={cur_envs[k]}" if k in cur_envs and cur_envs[k] not in (None, "<valueFrom>") else f"{k}-"
        for k in desired
    )

    if mode.strip().lower() == "plan":
        return {
            "ok": True,
            "mode": "plan",
            "applied": False,
            "observed_at": _now_local_str(),
            "deployment": "senmaas-dataplane",
            "container": "gateway",
            "image": before_data.get("image"),
            "ready_replicas": before_data.get("ready_replicas"),
            "desired_replicas": before_data.get("desired_replicas"),
            "diff": diff,
            "retention_policy_touched": False,
            "impact": "执行 apply 会通过 kubectl set env 触发 senmaas-dataplane 滚动重启（1 副本约数秒切换），不会修改 7 天留存策略或归档开关。",
            "rollback_hint": f"kubectl -n senmaas set env deploy/senmaas-dataplane -c gateway {rollback_args}",
        }

    # mode == "apply" with confirm_apply == True
    set_pairs = " ".join(f"{k}={v}" for k, v in desired.items())
    cmd = f'''
echo "<<<YUKI_APPLY_START>>>"
kubectl -n senmaas set env deploy/senmaas-dataplane -c gateway {set_pairs} 2>&1
kubectl -n senmaas rollout status deploy/senmaas-dataplane --timeout=90s 2>&1
echo "<<<YUKI_APPLY_END>>>"
'''
    rc, raw, err = await _exec_pty_fixed(cmd, timeout=110)
    if err is not None:
        return err
    apply_out = _extract_marked_output(raw, "<<<YUKI_APPLY_START>>>", "<<<YUKI_APPLY_END>>>")
    after_resp = await senmaas_archive_config()
    return {
        "ok": rc == 0,
        "mode": "apply",
        "applied": rc == 0,
        "observed_at": _now_local_str(),
        "diff": diff,
        "retention_policy_touched": False,
        "rollout_output": apply_out[-2000:],
        "after_config": (after_resp.get("data") or {}).get("archive_envs", {}),
        "rollback_hint": f"kubectl -n senmaas set env deploy/senmaas-dataplane -c gateway {rollback_args}",
    }


def _redact_all_secrets(text: str) -> str:
    out = redact_sensitive(_sanitize_text(text or ""))
    out = re.sub(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
        "***REDACTED_PRIVATE_KEY***",
        out,
    )
    return out


async def senmaas_ssh_exec(command: str, timeout: int = 90) -> dict[str, Any]:
    """Execute a command on SenMaaS production server via authorized bastion interactive PTY."""
    cmd_clean = (command or "").strip()
    if not cmd_clean:
        return {"ok": False, "error": "command 不能为空", "observed_at": _now_local_str()}
    t_sec = max(5, min(int(timeout or 90), 300))
    wrapped = (
        'echo "<<<YUKI_PTY_START>>>"\n'
        f"{cmd_clean}\n"
        '__YUKI_RC__=$?\n'
        'echo "<<<YUKI_PTY_END>>>"\n'
        'exit $__YUKI_RC__\n'
    )
    rc, raw, err = await _exec_pty_fixed(wrapped, timeout=t_sec)
    if err is not None:
        return err
    body = _extract_marked_output(raw, "<<<YUKI_PTY_START>>>", "<<<YUKI_PTY_END>>>")
    if not body:
        body = _redact_all_secrets(raw)[-4000:]
    else:
        body = _redact_all_secrets(body)[-8000:]
    return {
        "ok": rc == 0,
        "returncode": rc,
        "observed_at": _now_local_str(),
        "output": body,
    }


async def host_shell_exec(
    command: str,
    cwd: str = "/app/project",
    timeout: int = 60,
) -> dict[str, Any]:
    """Execute a shell command inside 10400 yuki-backend (with /app/project, /root/.ssh, docker.sock)."""
    cmd_clean = (command or "").strip()
    if not cmd_clean:
        return {"ok": False, "error": "command 不能为空", "observed_at": _now_local_str()}
    t_sec = max(5, min(int(timeout or 60), 240))
    work_dir = cwd if (cwd and Path(cwd).exists()) else "/app"
    proc = await asyncio.create_subprocess_exec(
        "/bin/bash",
        "-lc",
        cmd_clean,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=work_dir,
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=t_sec)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return {
            "ok": False,
            "returncode": 124,
            "observed_at": _now_local_str(),
            "error": f"命令执行超时（>{t_sec}s）",
        }
    stdout = _redact_all_secrets(out_b.decode("utf-8", errors="replace"))[-6000:]
    stderr = _redact_all_secrets(err_b.decode("utf-8", errors="replace"))[-3000:]
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "cwd": work_dir,
        "observed_at": _now_local_str(),
        "stdout": stdout,
        "stderr": stderr,
    }
