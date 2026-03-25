# scripts/test_github_adapter.py

import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
logging.basicConfig(level=logging.INFO)

# Set Azure env vars before importing
os.environ.setdefault("AZURE_SUBSCRIPTION_ID", "")
os.environ.setdefault("AZURE_RESOURCE_GROUP",  "helexia-sandbox-rg")
os.environ.setdefault("AZURE_LOCATION",        "austriaeast")

from backend.vcs_adapter.github import GitHubAdapter

def test_public_repo():
    print("\n── Test: public repo (no token) ──")
    adapter = GitHubAdapter()
    try:
        success = adapter.clone(
            url   = "https://github.com/tiangolo/fastapi",
            token = "",
        )
        print(f"Clone     : {'✓ succeeded' if success else '✗ failed'}")

        verified = adapter.verify()
        print(f"Verify    : {'✓ passed' if verified else '✗ failed'}")

    finally:
        adapter.destroy()
        print("Destroy   : ✓ done")


def test_invalid_repo():
    print("\n── Test: invalid repo URL ──")
    adapter = GitHubAdapter()
    try:
        success = adapter.clone(
            url   = "https://github.com/this-repo-does-not-exist-xyz/nope",
            token = "",
        )
        print(f"Clone     : {'✓ succeeded (unexpected)' if success else '✗ failed (expected)'}")

        verified = adapter.verify()
        print(f"Verify    : {'✓ passed (unexpected)' if verified else '✗ failed (expected)'}")

    finally:
        adapter.destroy()
        print("Destroy   : ✓ done")


if __name__ == "__main__":
    test_public_repo()
    test_invalid_repo()