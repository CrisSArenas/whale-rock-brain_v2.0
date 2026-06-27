"""Launch the whole V3 portal: V1 + V2 dashboards + the gateway.

V1 and V2 share the Python package name ``whale_rock_brain``, so they cannot run
in the same process. This launcher starts each as its own uvicorn subprocess on
an internal port, waits for both to report healthy, then runs the gateway in the
foreground.

    python run_all.py

Environment (loaded from V3/.env if present, then inherited by the children):
    SESSION_SECRET     signing key for the session cookie
    ALLOWED_EMAILS     comma-separated allowlist (server-side only)
    ANTHROPIC_API_KEY  required for refresh + chat in both dashboards
    COOKIE_SECURE      "false" for local HTTP testing (default "true")
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
APPS_DIR = BASE_DIR / "apps"

# Load V3/.env into the environment so both children and the gateway see it.
try:
    from dotenv import load_dotenv

    load_dotenv(BASE_DIR / ".env")
except Exception:  # python-dotenv missing is non-fatal; real env vars still work.
    pass

# Make `gateway` importable when we run uvicorn in-process below.
sys.path.insert(0, str(BASE_DIR))

GATEWAY_PORT = int(os.environ.get("PORT", "8000"))

CHILDREN = [
    {"name": "v1", "dir": APPS_DIR / "v1", "port": 8001},
    {"name": "v2", "dir": APPS_DIR / "v2", "port": 8002},
]


def _child_env(app_dir: Path) -> dict:
    env = os.environ.copy()
    src = str(app_dir / "src")
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = src + (os.pathsep + existing if existing else "")
    return env


def _spawn(child: dict) -> subprocess.Popen:
    cmd = [
        sys.executable, "-m", "uvicorn",
        "whale_rock_brain.api:app",
        "--host", "127.0.0.1",
        "--port", str(child["port"]),
        "--log-level", "warning",
    ]
    print(f"  starting {child['name']} dashboard on 127.0.0.1:{child['port']} ...")
    return subprocess.Popen(cmd, cwd=str(child["dir"]), env=_child_env(child["dir"]))


def _wait_healthy(port: int, timeout: float = 60.0) -> bool:
    deadline = time.time() + timeout
    url = f"http://127.0.0.1:{port}/health"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.5)
    return False


def main() -> None:
    bar = "=" * 64
    print(f"\n{bar}\n  Whale Rock Brain — V3 portal\n{bar}")

    if not os.environ.get("ALLOWED_EMAILS"):
        print("  WARNING: ALLOWED_EMAILS is empty — no one can log in. Set it in V3/.env.")
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("  WARNING: ANTHROPIC_API_KEY is not set — refresh + chat will fail.")

    procs: list[subprocess.Popen] = []

    def _shutdown(*_args) -> None:
        print("\n  shutting down child dashboards ...")
        for p in procs:
            if p.poll() is None:
                p.terminate()
        for p in procs:
            try:
                p.wait(timeout=8)
            except Exception:
                p.kill()
        sys.exit(0)

    signal.signal(signal.SIGINT, _shutdown)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _shutdown)

    try:
        for child in CHILDREN:
            procs.append(_spawn(child))

        for child in CHILDREN:
            if _wait_healthy(child["port"]):
                print(f"  {child['name']} dashboard is healthy.")
            else:
                print(f"  ERROR: {child['name']} dashboard did not become healthy. Aborting.")
                _shutdown()

        print(f"\n  Portal ready:   http://localhost:{GATEWAY_PORT}\n{bar}\n")

        import uvicorn

        uvicorn.run(
            "gateway.app:app",
            host="0.0.0.0",
            port=GATEWAY_PORT,
            log_level="info",
        )
    finally:
        _shutdown()


if __name__ == "__main__":
    main()
