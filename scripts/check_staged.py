"""Run the full local audit gate against exactly the files being committed."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile


def main():
    root = Path(subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True).strip())
    with tempfile.TemporaryDirectory(prefix="audit-staged-") as directory:
        snapshot = Path(directory)
        print("Checking staged files before commit", flush=True)
        subprocess.run(["git", "checkout-index", "--all", "--prefix=" + snapshot.as_posix() + "/"],
                       cwd=root, check=True)
        return subprocess.run([sys.executable, "-B", str(snapshot / "scripts" / "check.py")],
                              cwd=snapshot, env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1")).returncode


if __name__ == "__main__":
    raise SystemExit(main())
