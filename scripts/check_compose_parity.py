"""Check that the development and production Compose files have not drifted apart.

    uv run --project backend python scripts/check_compose_parity.py

The production file (deploy/compose/docker-compose.prod.yml) is deliberately self-contained, so
it repeats the service definitions of the development file. This script fails when:

  * a shared service uses a different image, command, health check or volume mount target;
  * a production service other than `web` publishes a host port;
  * a production service lacks a restart policy, log rotation, no-new-privileges or (for
    long-running services) a memory limit;
  * a Nexus-built container is not read-only, non-privileged and capability-free.

It reads the YAML only; it starts nothing. Requires PyYAML (a backend dependency).
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent / "deploy" / "compose"
ONE_OFF = {"migrate", "seaweedfs-init", "embedding-model-pull"}
NEXUS_BUILT = {"web", "migrate", "api", "worker", "ingest-worker", "beat", "embedding-model-pull"}


def load(name: str) -> dict[str, Any]:
    with (ROOT / name).open(encoding="utf-8") as handle:
        return yaml.safe_load(handle)["services"]


def targets(service: dict[str, Any]) -> set[str]:
    out = set()
    for volume in service.get("volumes", []):
        if isinstance(volume, str):
            parts = (
                volume.rsplit(":", 2) if volume.endswith((":ro", ":rw")) else volume.rsplit(":", 1)
            )
            out.add(parts[1] if len(parts) > 1 else parts[0])
        else:
            out.add(volume["target"])
    return out


def main() -> int:
    dev, prod = load("docker-compose.yml"), load("docker-compose.prod.yml")
    problems: list[str] = []

    for name in sorted(set(dev) & set(prod)):
        d, p = dev[name], prod[name]
        d_image = d["image"].replace("${NEXUS_IMAGE_TAG:-dev}", "<tag>")
        p_image = (
            p["image"].split("${NEXUS_IMAGE_TAG")[0] + "<tag>"
            if "NEXUS_IMAGE_TAG" in p["image"]
            else p["image"]
        )
        if d_image != p_image:
            problems.append(f"{name}: image differs ({d['image']} vs {p['image']})")
        for key in ("command", "entrypoint"):
            if d.get(key) != p.get(key):
                problems.append(f"{name}: {key} differs")
        if d.get("healthcheck", {}).get("test") != p.get("healthcheck", {}).get("test"):
            problems.append(f"{name}: health check differs")
        missing = targets(d) - targets(p)
        if missing:
            problems.append(f"{name}: production lacks mounts {sorted(missing)}")

    for name in sorted(set(dev) - set(prod)):
        problems.append(f"{name}: defined for development only")

    for name, service in sorted(prod.items()):
        if name != "web" and service.get("ports"):
            problems.append(f"{name}: publishes host ports in production")
        if "no-new-privileges:true" not in service.get("security_opt", []):
            problems.append(f"{name}: missing no-new-privileges")
        if "logging" not in service:
            problems.append(f"{name}: missing log rotation")
        if "restart" not in service:
            problems.append(f"{name}: missing restart policy")
        if name not in ONE_OFF and "mem_limit" not in service:
            problems.append(f"{name}: missing memory limit")
        if name in NEXUS_BUILT:
            if service.get("read_only") is not True:
                problems.append(f"{name}: root filesystem is not read-only")
            if service.get("cap_drop") != ["ALL"]:
                problems.append(f"{name}: capabilities are not dropped")
            if service.get("privileged") or service.get("user") in {"root", "0", "0:0"}:
                problems.append(f"{name}: runs privileged or as root")

    web_ports = prod["web"].get("ports", [])
    if not web_ports or not all(
        str(port).startswith("${NEXUS_WEB_BIND_ADDRESS:?") for port in web_ports
    ):
        problems.append("web: every published port must use the required NEXUS_WEB_BIND_ADDRESS")

    if problems:
        print("Compose parity check FAILED:")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    shared = len(set(dev) & set(prod))
    print(
        f"Compose parity check passed ({shared} shared services, {len(prod)} production services)."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
