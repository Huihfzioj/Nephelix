import json 
import logging
import os 
from pathlib import Path
from threading import Lock

logger = logging.getLogger(__name__)

DEFAULT_CACHE_PATH = Path(__file__).parent / "finding_classification.json"

lock = Lock()

class FindingCache:
    
    def __init__(self):
        self.cache_path = DEFAULT_CACHE_PATH
        self.cache: dict[str, dict] = {}
        self.load()

    def get(self, key: str) -> dict | None:
        return self.cache.get(key)
    
    def set(self, key: str, classification: dict) -> None:
        entry = {
            "fixable": classification["fixable"],
            "requires_human_intervention": classification["requires_human_intervention"],
            "fix_type": classification["fix_type"],
            "fix_difficulty": classification["fix_difficulty"],
            "fix_guidance": classification["fix_guidance"],
            "references": classification["references"]
        }
        self.cache[key] = entry
        self.persist()

    def stats(self) -> dict:
        return {
            "total": len(self.cache),
            "path": str(self.cache_path)
        }
    
    def load(self) -> None:
        if self.cache_path.exists():
            try:
                self.cache = json.loads(
                    self.cache_path.read_text(encoding="utf-8")
                )
                logger.info(
                    f"[iac_security] Loading findings from cache"
                    f" - loaded {len(self.cache)} entries"
                )
            except Exception as e:
                logger.warning(f"[iac_security] could not load findings cache : {e}")
                self.cache = {}
        else :
            self.cache = {}
            logger.info(f"[iac_security] No findings cache found at {self.cache_path}")

    def persist(self) -> None:
        with lock:
            try:
                self.cache_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.cache_path.with_suffix(".tmp")
                tmp.write_text(
                    json.dumps(self.cache, indent=2, sort_keys=True),
                    encoding="utf-8"
                )
                tmp.replace(self.cache_path)
            except Exception as e:
                logger.warning(f"[iac_security] could not persist findings cache : {e}")

cache_instance : FindingCache | None = None

def get_finding_cache() -> FindingCache:
    global cache_instance 
    if cache_instance is None:
        cache_instance = FindingCache()
    return cache_instance