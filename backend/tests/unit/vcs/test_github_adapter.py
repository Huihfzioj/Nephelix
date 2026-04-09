# scripts/test_github_adapter.py

import logging
import os
import sys
from pathlib import Path
import pytest
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
logging.basicConfig(level=logging.INFO)

# Set Azure env vars before importing
os.environ.setdefault("AZURE_SUBSCRIPTION_ID", "")
os.environ.setdefault("AZURE_RESOURCE_GROUP",  "nephelix-sandbox-rg")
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

TEST_REPO = "https://github.com/tiangolo/fastapi"


@pytest.mark.asyncio
async def test_get_repo_meta():
    adapter = GitHubAdapter()

    meta = await adapter.get_repo_meta(TEST_REPO)
    assert meta.name is not None
    assert isinstance(meta.languages, dict)
    assert meta.default_branch in ["main", "master"]


@pytest.mark.asyncio
async def test_list_files():
    adapter = GitHubAdapter()

    files = await adapter.list_files(TEST_REPO)

    assert len(files) > 0
    assert any(f.path.endswith(".py") for f in files)


@pytest.mark.asyncio
async def test_read_file():
    adapter = GitHubAdapter()

    files = await adapter.list_files(TEST_REPO)
    py_file = next(
        (f for f in files if f.path.endswith(".py")),
        None
    )

    # 🔥 keep searching until non-empty
    while py_file:
        content = await adapter.read_file(TEST_REPO, py_file.path)
        if content:
            break
        py_file = next(
            (f for f in files if f.path.endswith(".py") and f.path != py_file.path),
            None
        )
    assert py_file is not None

    content = await adapter.read_file(TEST_REPO, py_file.path)

    assert content is not None
    assert len(content) > 0
    assert isinstance(content, str)


@pytest.mark.asyncio
async def test_find_files():
    adapter = GitHubAdapter()

    files = await adapter.find_files(TEST_REPO, "*.py")

    assert len(files) > 0
    assert all(f.path.endswith(".py") for f in files)  

if __name__ == "__main__":
    test_public_repo()
    test_invalid_repo()