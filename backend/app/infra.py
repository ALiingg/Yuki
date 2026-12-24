import os
import re
import shutil
import time
from typing import Any

import httpx

DOCKER_SOCK = "/var/run/docker.sock"

DEFAULT_SERVICE_PROBES: list[tuple[str, str]] = [
    ("SenMaaS 网关", "https://senmaas.site/v1/models"),
    ("Siege API 网关", "https://api.siegeapi.com"),
    ("Siege 控制台", "https://dashboard.siegeapi.com"),
    ("本地 SearXNG", "http://searxng:8080/healthz"),
]

REDACT_PATTERNS = [
    (re.compile(r"sk-[A-Za-z0-9_\-]{10,}"), "sk-***REDACTED***"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9_\-\.]{12,}", re.I), r"\1***REDACTED***"),
    (re.compile(r"((?:password|passwd|secret|token|api_key)\s*[:=]\s*)[^\s\"'&]+", re.I), r"\1***REDACTED***"),
]


def redact_sensitive(text: str) -> str:
    out = text
    for pat, repl in REDACT_PATTERNS:
        out = pat.sub(repl, out)
    return out


def _docker_client() -> httpx.AsyncClient:
    transport = httpx.AsyncHTTPTransport(uds=DOCKER_SOCK)
    return httpx.AsyncClient(transport=transport, base_url="http://docker", timeout=8.0)


async def list_docker_containers() -> dict[str, Any]:
    if not os.path.exists(DOCKER_SOCK):
        return {
            "available": False,
            "error": "未挂载 /var/run/docker.sock（请在 docker-compose.yml 只读挂载）",
            "containers": [],
        }
    try:
        async with _docker_client() as client:
            resp = await client.get("/containers/json", params={"all": "true"})
            resp.raise_for_status()
            raw = resp.json()
            containers = []
            for c in raw:
                names = [n.lstrip("/") for n in (c.get("Names") or [])]
                containers.append(
                    {
                        "name": names[0] if names else c.get("Id", "")[:12],
                        "image": c.get("Image", ""),
                        "state": c.get("State", ""),
                        "status": c.get("Status", ""),
                    }
                )
            containers.sort(key=lambda x: x["name"])
            return {
                "available": True,
                "total": len(containers),
                "running": sum(1 for c in containers if c["state"] == "running"),
                "containers": containers,
            }
    except Exception as exc:
        return {"available": False, "error": str(exc), "containers": []}


async def get_docker_logs(container_name: str, tail: int = 40) -> dict[str, Any]:
    if not os.path.exists(DOCKER_SOCK):
        return {"available": False, "error": "未挂载 /var/run/docker.sock"}
    safe_name = re.sub(r"[^A-Za-z0-9_.\-]", "", container_name.strip())
    if not safe_name:
        return {"available": False, "error": "容器名称不能为空"}
    tail = max(5, min(int(tail or 40), 120))
    try:
        async with _docker_client() as client:
            resp = await client.get(
                f"/containers/{safe_name}/logs",
                params={"stdout": "true", "stderr": "true", "tail": str(tail)},
            )
            if resp.status_code == 404:
                return {"available": True, "error": f"找不到容器：{safe_name}"}
            resp.raise_for_status()
            # Strip Docker multiplexed 8-byte stream header bytes cleanly
            raw_bytes = resp.content
            lines: list[str] = []
            i = 0
            if len(raw_bytes) >= 8 and raw_bytes[0] in (0, 1, 2) and raw_bytes[1:4] == b"\x00\x00\x00":
                while i + 8 <= len(raw_bytes):
                    size = int.from_bytes(raw_bytes[i + 4 : i + 8], "big")
                    chunk = raw_bytes[i + 8 : i + 8 + size]
                    lines.append(chunk.decode("utf-8", errors="replace"))
                    i += 8 + size
                text = "".join(lines)
            else:
                text = raw_bytes.decode("utf-8", errors="replace")
            return {
                "available": True,
                "container": safe_name,
                "tail": tail,
                "logs": redact_sensitive(text)[-6000:],
            }
    except Exception as exc:
        return {"available": False, "error": str(exc)}


async def probe_http_endpoint(url: str, name: str = "") -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
            resp = await client.get(url)
            ms = round((time.perf_counter() - t0) * 1000)
            ok = resp.status_code < 500
            return {
                "name": name or url,
                "url": url,
                "ok": ok,
                "status_code": resp.status_code,
                "latency_ms": ms,
            }
    except Exception as exc:
        ms = round((time.perf_counter() - t0) * 1000)
        return {
            "name": name or url,
            "url": url,
            "ok": False,
            "error": str(exc),
            "latency_ms": ms,
        }


def get_host_metrics() -> dict[str, Any]:
    load_avg = ""
    try:
        with open("/proc/loadavg", "r", encoding="utf-8") as f:
            load_avg = " ".join(f.read().split()[:3])
    except Exception:
        load_avg = "unavailable"

    mem_info: dict[str, int] = {}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and parts[0] in ("MemTotal:", "MemAvailable:"):
                    mem_info[parts[0].rstrip(":")] = int(parts[1]) // 1024
    except Exception:
        pass

    disk = {}
    try:
        usage = shutil.disk_usage("/app/data" if os.path.exists("/app/data") else ".")
        disk = {
            "total_gb": round(usage.total / (1024**3), 1),
            "used_gb": round(usage.used / (1024**3), 1),
            "free_gb": round(usage.free / (1024**3), 1),
            "used_pct": round(usage.used / usage.total * 100, 1) if usage.total else 0,
        }
    except Exception:
        pass

    return {
        "load_avg": load_avg,
        "mem_total_mb": mem_info.get("MemTotal", 0),
        "mem_avail_mb": mem_info.get("MemAvailable", 0),
        "disk": disk,
    }


async def full_infra_health_report() -> dict[str, Any]:
    docker_info = await list_docker_containers()
    metrics = get_host_metrics()
    probes = []
    for name, url in DEFAULT_SERVICE_PROBES:
        probes.append(await probe_http_endpoint(url, name=name))
    return {
        "node": "10400 (192.168.1.50)",
        "host_metrics": metrics,
        "docker": docker_info,
        "service_probes": probes,
    }
