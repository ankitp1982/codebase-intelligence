"""Record the Git revision tested by a GitHub Actions job."""
from __future__ import annotations

import json
import os
import subprocess


def main() -> None:
    subprocess.run(["git", "diff", "--quiet", "HEAD"], check=True)
    commit, tree = subprocess.check_output(
        ["git", "rev-parse", "HEAD", "HEAD^{tree}"], text=True,
    ).splitlines()
    print(json.dumps({
        "run_id": int(os.environ["GITHUB_RUN_ID"]),
        "attempt": int(os.environ["GITHUB_RUN_ATTEMPT"]),
        "job": os.environ["GITHUB_JOB"],
        "event": os.environ["GITHUB_EVENT_NAME"],
        "checkout_sha": commit,
        "tree_sha": tree,
    }))


if __name__ == "__main__":
    main()
