"""Container entrypoint: writes the pyopensky config from environment variables, then runs the given command."""
import os
import sys
from pathlib import Path


def write_pyopensky_config() -> None:
    user = os.environ.get("OPENSKY_USERNAME")
    pwd = os.environ.get("OPENSKY_PASSWORD")
    if not user or not pwd:
        print("WARNING: OPENSKY_USERNAME/OPENSKY_PASSWORD not set, skipping pyopensky config", file=sys.stderr)
        return
    cfg_dir = Path.home() / ".config" / "pyopensky"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "settings.conf").write_text(
        "[default]\n"
        f"username = {user}\n"
        f"password = {pwd}\n"
        "client_id =\n"
        "client_secret =\n"
    )


if __name__ == "__main__":
    write_pyopensky_config()
    if len(sys.argv) < 2:
        sys.exit("Usage: <command> [args...]")
    os.execvp(sys.argv[1], sys.argv[1:])
