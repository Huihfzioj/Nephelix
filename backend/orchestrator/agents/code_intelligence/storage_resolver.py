"""Phase 6C host-side storage / volume resolver (Tier 1 — no rebuild).

Turns already-collected facts into `StorageSpec`-shaped dicts +
`volume_mounts`, WITHOUT a sandbox image rebuild.  It mines two
zero-cost signals:

  1. config values (`.env` `env_examples`, Spring `env_refs`):
       * file-database connection strings — `sqlite:///./data/app.db`,
         Prisma `file:./dev.db`, a bare `*.sqlite3` path.  Losing the
         file = data loss on pod restart, so the file's DIRECTORY needs
         a PersistentVolume.
       * storage-intent path keys — `UPLOAD_DIR`, `MEDIA_ROOT`,
         `STATIC_ROOT`, `DATA_DIR`, `*_PATH`/`*_DIR` whose value is a
         real directory (not a URL / `:memory:` / `/tmp`).
  2. dependency corroboration — an embedded store package
     (`chromadb`, `duckdb`, `lancedb`, `lmdb`, `better-sqlite3`, …)
     with NO explicit path found gets a conventional default mount at
     low confidence, flagged so the synthesizer/operator can confirm.

Source-code patterns `.env` can't show (ORM `create_engine("sqlite://"
)`, Django `settings.py`, `StaticFiles(directory=)`, multer `dest`)
are Tier 2 — a baked `semgrep_rules/storage/` rule set fused through
the SAME dict shape this module returns, so the agent wiring is
written once here and reused.

Every spec carries a `source` provenance tag (like `external_services`)
so a low-confidence dep guess is never silently treated as fact.
"""

from __future__ import annotations

import posixpath
import re

# ── kind → (size, access_mode, retention_on_delete) ───────────────────────
# RWO is correct for the single-replica default; the agent upgrades an
# `uploads` volume to RWX when it knows replicas > 1 (shared media).
_KIND_DEFAULTS: dict[str, tuple[str, str, bool]] = {
    "database": ("5Gi",  "ReadWriteOnce", True),
    "uploads":  ("20Gi", "ReadWriteOnce", True),
    "data":     ("10Gi", "ReadWriteOnce", True),
    "cache":    ("5Gi",  "ReadWriteOnce", False),
    "logs":     ("2Gi",  "ReadWriteOnce", False),
}

# Storage-intent config key → kind.  Checked as substrings on the
# UPPER-cased var name, most specific first.
_KEY_KIND: tuple[tuple[str, str], ...] = (
    ("UPLOAD",      "uploads"),
    ("MEDIA_ROOT",  "uploads"),
    ("MEDIA_DIR",   "uploads"),
    ("ATTACHMENT",  "uploads"),
    ("STATIC_ROOT", "data"),
    ("CACHE_DIR",   "cache"),
    ("CACHE_PATH",  "cache"),
    ("LOG_DIR",     "logs"),
    ("LOG_PATH",    "logs"),
    ("LOG_FILE",    "logs"),
    ("BACKUP",      "data"),
    ("ARTIFACT",    "data"),
    ("DATA_DIR",    "data"),
    ("DATA_PATH",   "data"),
    ("STORAGE",     "data"),
    ("STORE_DIR",   "data"),
    ("FILE_STORE",  "data"),
    ("REPO_DIR",    "data"),
    ("_PATH",       "data"),
    ("_DIR",        "data"),
)

# Embedded / file store dependency → (kind, default mount, package label).
_DEP_STORE: dict[str, tuple[str, str]] = {
    "aiosqlite":     ("database", "/data/sqlite"),
    "sqlite3":       ("database", "/data/sqlite"),
    "pysqlite3":     ("database", "/data/sqlite"),
    "better-sqlite3":("database", "/data/sqlite"),
    "sqlite":        ("database", "/data/sqlite"),
    "duckdb":        ("database", "/data/duckdb"),
    "chromadb":      ("data",     "/data/chroma"),
    "lancedb":       ("data",     "/data/lancedb"),
    "lmdb":          ("data",     "/data/lmdb"),
    "plyvel":        ("data",     "/data/leveldb"),   # python LevelDB
    "level":         ("data",     "/data/leveldb"),   # node LevelDB
    "tinydb":        ("database", "/data/tinydb"),
    "rocksdb":       ("data",     "/data/rocksdb"),
}

# Values that look path-ish but are NOT persistent storage.
_EPHEMERAL = ("/tmp", "/dev/", "/proc", "/sys", "/run", ":memory:")
# URL schemes that mean "remote service", never a local volume.
_REMOTE_SCHEME_RE = re.compile(
    r"^(?:https?|postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis|"
    r"rediss|amqps?|kafka|s3|gs|azure|ftp|ssh|jdbc):", re.I)
# A file-DB connection string we DO care about.
_FILEDB_RE = re.compile(
    r"^(?:sqlite(?:\+\w+)?://(?:/)?|file:(?://)?|jdbc:sqlite:)(?P<p>[^?#]+)",
    re.I)
_FILEDB_EXT_RE = re.compile(r"\.(?:db|sqlite3?|duckdb|s3db)$", re.I)


def _norm_dir(raw_path: str, *, is_file: bool) -> str:
    """Container mount path for a detected file/dir.

    Absolute → its directory (file) or itself (dir).  Relative
    (`./data/app.db`, `data/`) → anchored at `/` since the in-container
    working dir isn't reliably known; the synthesizer can re-root it on
    the resolved WORKDIR.  Always returns a clean POSIX dir, never '/'.
    """
    s = raw_path.strip().strip("'\"`").strip()
    s = s.split("?", 1)[0].split("#", 1)[0]
    if not s:
        return ""
    s = s.replace("\\", "/")
    s = re.sub(r"^\./+", "", s)
    s = re.sub(r"^(\.\./)+", "", s)
    abs_ = s.startswith("/")
    d = posixpath.dirname(s) if is_file else s
    d = d.rstrip("/")
    if not d or d == ".":
        return ""
    if not abs_ and not d.startswith("/"):
        d = "/" + d
    d = re.sub(r"/{2,}", "/", d)
    return d if d != "/" else ""


def _classify_key(up_name: str) -> str | None:
    for tok, kind in _KEY_KIND:
        if tok in up_name:
            return kind
    return None


def _looks_like_dir_value(v: str) -> bool:
    """A config value that plausibly names a writable directory/file."""
    if not v or _REMOTE_SCHEME_RE.search(v):
        return False
    if any(e in v for e in _EPHEMERAL):
        return False
    if "${" in v or "{{" in v or v.startswith("$"):
        return False  # unresolved interpolation — can't trust the path
    if any(c.isspace() for c in v):
        return False
    # Must look like a path: absolute, dot-relative, or has a separator.
    return v.startswith(("/", "./", "../")) or ("/" in v)


def _collect_config_values(svc_cfg: dict) -> dict[str, str]:
    vals: dict[str, str] = {}
    for k, v in (svc_cfg.get("env_examples") or {}).items():
        if isinstance(v, str):
            vals.setdefault(k, v)
    for ref in (svc_cfg.get("env_refs") or []):
        rn = (ref or {}).get("name")
        rd = (ref or {}).get("default")
        if rn and isinstance(rd, str):
            vals.setdefault(rn, rd)
    return vals


def _spec(svc: str, mount: str, kind: str, source: str) -> dict:
    size, mode, retain = _KIND_DEFAULTS.get(kind, _KIND_DEFAULTS["data"])
    return {
        "service_name":        svc,
        "mount_path":          mount,
        "size":                size,
        "storage_class":       "standard",
        "access_mode":         mode,
        "retention_on_delete": retain,
        "kind":                kind,
        "source":              source,
    }


# semgrep storage finding subtype → resolver kind.
_SUBTYPE_KIND: dict[str, str] = {
    "sqlite":   "database",
    "duckdb":   "database",
    "embedded": "data",
    "upload":   "uploads",
}


def resolve_storage(
    config_facts: dict | None,
    dependencies: dict | None,
    path_to_name: dict[str, str] | None = None,
    default_service: str = "app",
    storage_facts: dict | None = None,
) -> list[dict]:
    """Storage specs from config values + semgrep source findings +
    dependency corroboration.

    `path_to_name`: maps config_facts / storage_facts service-PATH keys
    → service NAME (both are keyed by scan path, like route_facts).
    Unknown keys fall back to `default_service`.

    `storage_facts`: Phase-6C Tier-2 semgrep output
    (`run_storage_extract`) — embedded DB / upload-dir patterns `.env`
    can't show.  Treated as EXPLICIT evidence (same tier as config),
    so it also suppresses the weak dep-corroboration guess.

    Returns StorageSpec-shaped dicts (+ `kind`/`source`), deduped by
    (service_name, mount_path); explicit (config/semgrep) beats dep.
    """
    path_to_name = path_to_name or {}
    out: dict[tuple[str, str], dict] = {}

    def _add(spec: dict, *, weak: bool) -> None:
        key = (spec["service_name"], spec["mount_path"])
        cur = out.get(key)
        if cur is None:
            out[key] = spec
            return
        # Explicit config beats a dep guess; otherwise first wins.
        if cur["source"].startswith("dep:") and not weak:
            out[key] = spec

    services = (config_facts or {}).get("services") or {}
    seen_db_kinds_by_svc: dict[str, set[str]] = {}

    for svc_path, svc_cfg in services.items():
        if not isinstance(svc_cfg, dict):
            continue
        norm = svc_path.strip("/") if svc_path not in ("", ".") else "."
        svc = (path_to_name.get(norm)
               or path_to_name.get(svc_path)
               or default_service)
        vals = _collect_config_values(svc_cfg)

        for name, value in vals.items():
            if not isinstance(value, str) or not value.strip():
                continue
            up = name.upper()
            v = value.strip().strip("'\"`").strip()

            # 1. file-database connection string (highest signal)
            m = _FILEDB_RE.match(v)
            fdb_path = ""
            if m:
                fdb_path = m.group("p")
            elif _FILEDB_EXT_RE.search(v) and not _REMOTE_SCHEME_RE.search(v):
                fdb_path = v
            if fdb_path and ":memory:" not in fdb_path:
                mount = _norm_dir(fdb_path, is_file=True)
                if mount:
                    _add(_spec(svc, mount, "database",
                               f"config-db:{name}"), weak=False)
                    seen_db_kinds_by_svc.setdefault(svc, set()).add("database")
                continue

            # 2. storage-intent path key with a directory-ish value
            kind = _classify_key(up)
            if kind and _looks_like_dir_value(v):
                is_file = bool(re.search(r"\.[A-Za-z0-9]{1,6}$", v)) \
                    and not v.rstrip("/").endswith(("dir", "data", "store"))
                mount = _norm_dir(v, is_file=is_file)
                if mount:
                    _add(_spec(svc, mount, kind,
                               f"config:{name}"), weak=False)

    # 2b. semgrep source findings (Tier 2) — explicit evidence, same
    #     tier as config.  raw `path` may be sqlite:///… / file:… /
    #     jdbc:sqlite:… / a bare dir; reuse the file-DB regex + _norm_dir.
    for svc_path, blob in ((storage_facts or {}).get("services") or {}).items():
        if not isinstance(blob, dict) or blob.get("error"):
            continue
        norm = svc_path.strip("/") if svc_path not in ("", ".") else "."
        svc = (path_to_name.get(norm)
               or path_to_name.get(svc_path)
               or default_service)
        for f in (blob.get("findings") or []):
            raw = (f.get("path") or "").strip().strip("'\"`").strip()
            if not raw:
                continue
            kind = _SUBTYPE_KIND.get((f.get("subtype") or "").lower(), "data")
            m = _FILEDB_RE.match(raw)
            if m:
                target, is_file = m.group("p"), True
            elif _FILEDB_EXT_RE.search(raw) and not _REMOTE_SCHEME_RE.search(raw):
                target, is_file = raw, True
            else:
                # an upload/embedded dir literal; treat a value with a
                # trailing file extension as a file, else a directory.
                target = raw
                is_file = bool(re.search(r"\.[A-Za-z0-9]{1,6}$", raw)) \
                    and not raw.rstrip("/").endswith(("dir", "data", "store"))
            if ":memory:" in target or any(e in target for e in _EPHEMERAL):
                continue
            mount = _norm_dir(target, is_file=is_file)
            if not mount:
                continue
            _add(_spec(svc, mount, kind,
                       f"semgrep:{f.get('subtype') or 'storage'}"),
                 weak=False)
            if kind == "database":
                seen_db_kinds_by_svc.setdefault(svc, set()).add("database")

    # 3. dependency corroboration — only when nothing explicit was found
    #    for that store kind on ANY service (avoid double-claiming the
    #    same sqlite that config/semgrep already pinned).
    deps = dependencies or {}
    flat: set[str] = set()
    if isinstance(deps, dict):
        for k, eco_pkgs in deps.items():
            if isinstance(eco_pkgs, dict):                 # {eco:{pkg:ver}}
                flat.update(p.lower() for p in eco_pkgs.keys())
            elif isinstance(eco_pkgs, (list, tuple)):       # {eco:[pkg,…]}
                flat.update(str(p).lower() for p in eco_pkgs)
            else:                                           # flat {pkg:ver}
                flat.add(str(k).lower())
    elif isinstance(deps, (list, tuple)):
        flat.update(str(p).lower() for p in deps)
    any_explicit_db = any(
        "database" in k for k in
        (s for kinds in seen_db_kinds_by_svc.values() for s in kinds)
    )
    for pkg, (kind, mount) in _DEP_STORE.items():
        if pkg not in flat:
            continue
        if kind == "database" and any_explicit_db:
            continue  # config already pinned the real sqlite path
        _add(_spec(default_service, mount, kind,
                   f"dep:{pkg}"), weak=True)

    # Deterministic order: explicit (config*) before weak (dep:*),
    # then by mount path.
    specs = sorted(
        out.values(),
        key=lambda s: (s["source"].startswith("dep:"), s["mount_path"]),
    )
    return specs
