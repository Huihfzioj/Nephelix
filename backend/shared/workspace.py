import os 
import shutil
import tempfile
from pathlib import Path

WORKSPACE_BASE = os.environ.get(
    "NEPHELIX_WORKSPACE",
    os.path.join(tempfile.gettempdir(), "nephelix_runs")
)

def get_workspace(run_id: str) -> Path:
    """Returns the workspace directory for a given run.
    Creates the directory if it doesn't exist"""
    path = Path(WORKSPACE_BASE) / run_id
    path.mkdir(parents=True, exist_ok=True)
    return path

def cleanup_workspace(run_id: str) -> None:
    """Removes the entire workspace for a specific run"""
    path = Path(WORKSPACE_BASE) / run_id
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)