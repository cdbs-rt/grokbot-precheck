#!/usr/bin/env python3
"""Optional OpenAI-compatible chat helper used for short precheck summaries.

Configuration is read from the environment (and optionally from a file
named by MAGPIE_ENV_FILE). Nothing is hardcoded: set MAGPIE_BASE_URL,
MAGPIE_API_KEY, and MAGPIE_MODEL before calling this script.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import urllib.error
import urllib.request


def load_env_file(path: str) -> dict[str, str]:
    env: dict[str, str] = {}
    with open(path, encoding="utf-8") as handle:
        for raw in handle:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, value = line.split("=", 1)
            env[name.strip()] = value.strip().strip('"').strip("'")
    return env


def main() -> None:
    if len(sys.argv) < 2:
        print("usage: magpie_chat.py <instruction>", file=sys.stderr)
        sys.exit(1)
    instruction = sys.argv[1]
    stdin_data = sys.stdin.read() if not sys.stdin.isatty() else ""

    file_env: dict[str, str] = {}
    env_file = os.environ.get("MAGPIE_ENV_FILE", "").strip()
    if env_file:
        try:
            file_env = load_env_file(env_file)
        except OSError:
            print("MAGPIE_OFFLINE", file=sys.stderr)
            sys.exit(2)

    def setting(name: str, default: str = "") -> str:
        return os.environ.get(name) or file_env.get(name, default)

    base = setting("MAGPIE_BASE_URL").rstrip("/")
    model = setting("MAGPIE_MODEL")
    secret = setting("MAGPIE_API_KEY")
    if not base or not model:
        print("MAGPIE_OFFLINE", file=sys.stderr)
        sys.exit(2)

    user_content = instruction
    if stdin_data:
        user_content = instruction + "\n\n" + stdin_data
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": user_content}],
        "temperature": 0.2,
    }
    headers = {"Content-Type": "application/json"}
    if secret:
        headers["Authorization"] = "Bearer " + secret
    req = urllib.request.Request(
        base + "/chat/completions",
        data=json.dumps(payload).encode(),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode())
        print(data["choices"][0]["message"]["content"])
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, socket.gaierror):
        print("MAGPIE_OFFLINE", file=sys.stderr)
        sys.exit(2)
    except Exception as exc:
        print("MAGPIE_ERROR:" + type(exc).__name__, file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
