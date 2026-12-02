"""The container's health check: ``python -m app.healthcheck`` asks the NVR's own /healthz and exits 0 when it answers (#541).

It asks at the address the interface is served on. The check used to be written out in the Dockerfile and the Compose file with
127.0.0.1 in it, which nothing answers on once the interface is bound to one other address. It imports nothing of the application
beyond the two settings: it runs every 30 seconds.

When the NVR is unhealthy it prints the reason /healthz gave ("Database damaged", "Data disk full") on one short line (#641). Docker
keeps a check's output in the container's health log (``docker inspect``), so whoever reads it, a person or a deploy script, can tell a
damaged database from a new version that does not start.
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

REASON_BYTES = 4096  # As much of an unhealthy answer as is read
REASON_LENGTH = 200  # As much of its reason as is printed

from app.entrypoint import health_url


def _reason(answer: urllib.error.HTTPError) -> str:
    """Why the NVR says it is unhealthy: the ``detail`` of its answer as one short line, or its status when it gave none."""
    try:
        detail = json.loads(answer.read(REASON_BYTES)).get("detail")
    except (ValueError, AttributeError, OSError):
        detail = None
    if not isinstance(detail, str) or not detail.strip():
        return f"the NVR answered {answer.code}"
    return " ".join(detail.split())[:REASON_LENGTH]


def outcome() -> tuple[int, str]:
    """The check's exit code and what it has to say: (0, "") when the NVR is healthy, (1, "unhealthy: <why>") when it is not."""
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # Never through a proxy: this is the machine asking itself
        with opener.open(health_url(), timeout=3) as response:
            return (0, "") if response.status == 200 else (1, f"unhealthy: the NVR answered {response.status}")
    except SystemExit:
        raise
    except urllib.error.HTTPError as answer:
        return 1, f"unhealthy: {_reason(answer)}"
    except Exception as error:  # noqa: BLE001 - whatever went wrong, the answer is "not healthy"
        return 1, f"unhealthy: {error}"


def main() -> int:
    code, said = outcome()
    if said:
        print(said, file=sys.stderr)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
