"""Changes the password of the Grafana `admin` user and records it in .env.

Reads the new password on stdin (one line), so that it never appears in a command line, a
log or the output; `make vps-grafana-password` prompts for it on the local machine and sends
it through SSH. Runs with the host's python3 (stdlib only) from the project directory.

GRAFANA_ADMIN_PASSWORD in .env is only applied by Grafana on its first run ("Set once on
first-run": https://grafana.com/docs/grafana/latest/setup-grafana/configure-grafana/), so the
change goes through Grafana's User API, authenticated with the current password of .env:
PUT /api/user/password {"oldPassword", "newPassword", "confirmNew"} -> 200
{"message": "User password changed"}
(https://grafana.com/docs/grafana/latest/developers/http_api/user/#change-password).
Then .env is rewritten (mode 600 kept) so that `make vps-grafana-check` keeps working.
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from pathlib import Path

from grafana_check import Http, read_env

KEY = "GRAFANA_ADMIN_PASSWORD"
MIN_LENGTH = 12
# Kept out of .env values: compose interpolates `$`, and quotes, `#`, `\` and spaces change
# how a .env line is read.
FORBIDDEN = set("$'\"#\\")


def problem(password: str) -> str | None:
    if len(password) < MIN_LENGTH:
        return f"at least {MIN_LENGTH} characters"
    if any(char.isspace() or char in FORBIDDEN for char in password):
        return "no space and none of: $ ' \" # \\"
    return None


def replace_value(env_file: Path, key: str, value: str) -> None:
    """Rewrites `key=value` in env_file atomically, keeping its permissions."""
    lines = env_file.read_text(encoding="utf-8").splitlines(keepends=True)
    prefix = f"{key}="
    updated = [f"{prefix}{value}\n" if line.startswith(prefix) else line for line in lines]
    if updated == lines:
        updated.append(f"{prefix}{value}\n")
    mode = env_file.stat().st_mode & 0o777
    handle, temporary = tempfile.mkstemp(dir=env_file.parent, prefix=".env.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as output:
            output.writelines(updated)
        os.chmod(temporary, mode)
        os.replace(temporary, env_file)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args(argv)

    new = sys.stdin.readline().rstrip("\r\n")
    reason = problem(new)
    if reason:
        print(f"Password rejected: {reason}.", file=sys.stderr)
        return 1
    env = read_env(args.env_file)
    current = env.get(KEY, "")
    if not current:
        print(f"{KEY} is not set in {args.env_file}.", file=sys.stderr)
        return 1
    if new == current:
        print("This is already the Grafana admin password.")
        return 0

    grafana = Http(
        f"http://{args.host}:{env.get('GRAFANA_HOST_PORT') or 3000}", auth=("admin", current)
    )
    status, body = grafana.request(
        "/api/user/password",
        {"oldPassword": current, "newPassword": new, "confirmNew": new},
        method="PUT",
    )
    message = body.get("message") if isinstance(body, dict) else body
    if status != 200:
        print(f"Grafana refused the change (HTTP {status}: {message}).", file=sys.stderr)
        if status == 401:
            print(
                f"The {KEY} of .env is not Grafana's current admin password; reset it with\n"
                "  docker compose exec grafana grafana cli admin reset-admin-password <password>\n"
                f"then put the same value in {KEY} (make vps-env-edit).",
                file=sys.stderr,
            )
        return 1
    replace_value(args.env_file, KEY, new)
    print(f"{message}; {KEY} updated in {args.env_file}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
