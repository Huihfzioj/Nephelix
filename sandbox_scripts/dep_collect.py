"""Sandbox-side polyglot dependency collector.

syft only catalogs *resolved* dependencies (lockfiles / installed
artifacts) and skips ecosystems with no lockfile in the clone — e.g. a
frontend that ships only `package.json` (version ranges, no
`package-lock.json`) yields zero npm packages from syft.

This script complements syft by parsing **every** dependency file it can
find under /repo: lockfiles (resolved versions) AND manifests (declared
ranges).  `run_syft` then UNIONS the two, preferring resolved versions.
Net effect: `dependencies` becomes polyglot-complete regardless of which
lockfiles a repo commits — which the IaC synthesizer needs to build
images correctly for each service.

No third-party imports (no PyYAML dependency): YAML/yarn-lock formats are
parsed with tolerant regex.  tomllib is stdlib in the sandbox's 3.11.

argv[1] (optional): urlsafe-b64( json({"roots": ["/repo", ...]}) )
                    defaults to ["/repo"] when absent.
stdout : ||GZ:<gzip+b64 of {"packages":[{name,version,type,source}, ...]}>||
"""

import sys
import os
import re
import json
import base64
import gzip
import traceback

DEFAULT_ROOTS = ["/repo"]
MAX_FILE_BYTES = 4_000_000          # lockfiles can be large; cap to be safe
SKIP_DIRS = {
    "node_modules", "vendor", ".venv", "venv", ".git", "__pycache__",
    "target", "dist", "build", ".tox", ".next", ".nuxt", "site-packages",
    "out", "bin", "obj", ".gradle", ".cargo",
}

# syft-compatible ecosystem type strings
T_NPM = "npm"
T_PY = "python"
T_GO = "go-module"
T_RUST = "rust-crate"
T_GEM = "gem"
T_PHP = "php-composer"
T_JAVA = "java-archive"


def _read(path, limit=MAX_FILE_BYTES):
    try:
        if os.path.getsize(path) > limit:
            return None
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


# ── npm ──────────────────────────────────────────────────────────────────
def _parse_package_lock(text):
    out = []
    try:
        d = json.loads(text)
    except Exception:
        return out
    # v2 / v3: "packages" map keyed by "node_modules/<name>" (and "")
    pkgs = d.get("packages")
    if isinstance(pkgs, dict):
        for key, meta in pkgs.items():
            if not key or not isinstance(meta, dict):
                continue
            # key like "node_modules/react" or "node_modules/@scope/x"
            name = key.split("node_modules/")[-1]
            ver = meta.get("version", "")
            if name and ver:
                out.append((name, ver, T_NPM, "package-lock.json"))
    # v1: nested "dependencies" tree
    if not out and isinstance(d.get("dependencies"), dict):
        def _walk(dep):
            for nm, m in dep.items():
                if isinstance(m, dict):
                    v = m.get("version", "")
                    if v:
                        out.append((nm, v, T_NPM, "package-lock.json"))
                    if isinstance(m.get("dependencies"), dict):
                        _walk(m["dependencies"])
        _walk(d["dependencies"])
    return out


def _parse_yarn_lock(text):
    # yarn.lock entries:  "<spec>", "<spec>":\n  version "1.2.3"
    out = []
    cur_names = []
    for line in text.splitlines():
        if line and not line[0].isspace() and line.rstrip().endswith(":"):
            # header line — may list multiple comma-separated specs
            hdr = line.rstrip()[:-1]
            cur_names = []
            for spec in hdr.split(","):
                spec = spec.strip().strip('"')
                # strip the version range: "pkg@^1.0.0" -> pkg ; "@scope/x@~2" -> @scope/x
                if spec.startswith("@"):
                    at = spec.find("@", 1)
                    nm = spec[:at] if at != -1 else spec
                else:
                    nm = spec.split("@", 1)[0]
                if nm:
                    cur_names.append(nm)
        else:
            m = re.match(r'\s+version:?\s+"?([^"\s]+)"?', line)
            if m and cur_names:
                for nm in cur_names:
                    out.append((nm, m.group(1), T_NPM, "yarn.lock"))
                cur_names = []
    return out


def _parse_pnpm_lock(text):
    # pnpm-lock.yaml: packages: keys like  /react@19.1.1:  or  '/@scope/x@1.2.3':
    out = []
    for m in re.finditer(r"^\s+'?/?(@?[\w.\-]+(?:/[\w.\-]+)?)@([\w.\-+]+)'?:",
                         text, re.MULTILINE):
        out.append((m.group(1), m.group(2), T_NPM, "pnpm-lock.yaml"))
    return out


def _parse_bun_lock(text):
    # bun.lock (text, JSONC-ish) — best-effort: find "name": ["name@ver", ...]
    out = []
    # bun lockfile v1 text: "pkg": ["pkg@1.2.3", ...]
    for m in re.finditer(r'"([^"]+)@([\d][\w.\-+]*)"', text):
        out.append((m.group(1), m.group(2), T_NPM, "bun.lock"))
    return out


def _parse_package_json(text):
    out = []
    try:
        d = json.loads(text)
    except Exception:
        return out
    for sect in ("dependencies", "devDependencies", "peerDependencies",
                 "optionalDependencies"):
        block = d.get(sect)
        if isinstance(block, dict):
            for nm, ver in block.items():
                out.append((nm, str(ver).lstrip("^~>=< "), T_NPM,
                            "package.json:" + sect))
    return out


# ── python ───────────────────────────────────────────────────────────────
def _parse_toml_packages(text, source, typ):
    """poetry.lock / uv.lock / Cargo.lock — [[package]] name/version blocks."""
    out = []
    try:
        import tomllib
        d = tomllib.loads(text)
        for p in d.get("package", []):
            nm = p.get("name")
            ver = p.get("version", "")
            if nm:
                out.append((nm, ver, typ, source))
        return out
    except Exception:
        pass
    # Regex fallback if tomllib unavailable / malformed
    for blk in re.split(r"\[\[package\]\]", text)[1:]:
        nm = re.search(r'name\s*=\s*"([^"]+)"', blk)
        ver = re.search(r'version\s*=\s*"([^"]+)"', blk)
        if nm:
            out.append((nm.group(1), ver.group(1) if ver else "", typ, source))
    return out


def _parse_pipfile_lock(text):
    out = []
    try:
        d = json.loads(text)
    except Exception:
        return out
    for sect in ("default", "develop"):
        block = d.get(sect)
        if isinstance(block, dict):
            for nm, meta in block.items():
                ver = ""
                if isinstance(meta, dict):
                    ver = str(meta.get("version", "")).lstrip("=")
                out.append((nm, ver, T_PY, "Pipfile.lock:" + sect))
    return out


def _parse_requirements(text, source):
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("-"):
            continue
        s = s.split(";", 1)[0].split("#", 1)[0].strip()
        m = re.match(r"^([A-Za-z0-9._\-]+)\s*(?:\[[^\]]*\])?\s*"
                     r"(?:==|>=|<=|~=|!=|>|<)?\s*([\w.\-+*]+)?", s)
        if m and m.group(1):
            out.append((m.group(1), (m.group(2) or ""), T_PY, source))
    return out


def _parse_pyproject(text):
    out = []
    try:
        import tomllib
        d = tomllib.loads(text)
    except Exception:
        return out
    proj = d.get("project") or {}
    for entry in (proj.get("dependencies") or []):
        m = re.match(r"^([A-Za-z0-9._\-]+)", str(entry).strip())
        if m:
            out.append((m.group(1), "", T_PY, "pyproject.toml"))
    opt = proj.get("optional-dependencies") or {}
    if isinstance(opt, dict):
        for grp in opt.values():
            for entry in (grp or []):
                m = re.match(r"^([A-Za-z0-9._\-]+)", str(entry).strip())
                if m:
                    out.append((m.group(1), "", T_PY, "pyproject.toml"))
    poetry = (d.get("tool") or {}).get("poetry") or {}
    for sect in ("dependencies", "dev-dependencies"):
        blk = poetry.get(sect)
        if isinstance(blk, dict):
            for nm, ver in blk.items():
                if nm.lower() == "python":
                    continue
                out.append((nm, ver if isinstance(ver, str) else "",
                            T_PY, "pyproject.toml:" + sect))
    return out


# ── go / ruby / php ──────────────────────────────────────────────────────
def _parse_go_mod(text):
    out = []
    in_block = False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("require ("):
            in_block = True
            continue
        if in_block and s == ")":
            in_block = False
            continue
        body = s[len("require "):].strip() if s.startswith("require ") else (
            s if in_block else "")
        if body:
            parts = body.split()
            if len(parts) >= 2 and "/" in parts[0]:
                out.append((parts[0], parts[1].lstrip("v"), T_GO, "go.mod"))
    return out


def _parse_gemfile_lock(text):
    out = []
    in_specs = False
    for line in text.splitlines():
        if line.strip() in ("GEM", "GIT", "PATH"):
            in_specs = False
        if line.strip() == "specs:":
            in_specs = True
            continue
        if in_specs:
            m = re.match(r"^\s{4}([A-Za-z0-9._\-]+) \(([^)]+)\)", line)
            if m:
                out.append((m.group(1), m.group(2), T_GEM, "Gemfile.lock"))
    return out


def _parse_composer_lock(text):
    out = []
    try:
        d = json.loads(text)
    except Exception:
        return out
    for sect in ("packages", "packages-dev"):
        for p in (d.get(sect) or []):
            if isinstance(p, dict) and p.get("name"):
                out.append((p["name"], str(p.get("version", "")).lstrip("v"),
                            T_PHP, "composer.lock:" + sect))
    return out


def _parse_pom_xml(text):
    out = []
    for m in re.finditer(r"<dependency>(.*?)</dependency>", text, re.DOTALL):
        blk = m.group(1)
        g = re.search(r"<groupId>([^<]+)</groupId>", blk)
        a = re.search(r"<artifactId>([^<]+)</artifactId>", blk)
        v = re.search(r"<version>([^<]+)</version>", blk)
        if a:
            name = (g.group(1).strip() + ":" if g else "") + a.group(1).strip()
            ver = v.group(1).strip() if v else ""
            # skip property placeholders like ${spring.version}
            if ver.startswith("${"):
                ver = ""
            out.append((name, ver, T_JAVA, "pom.xml"))
    return out


# filename → parser
_PARSERS = {
    "package-lock.json": _parse_package_lock,
    "npm-shrinkwrap.json": _parse_package_lock,
    "yarn.lock": _parse_yarn_lock,
    "pnpm-lock.yaml": _parse_pnpm_lock,
    "bun.lock": _parse_bun_lock,
    "package.json": _parse_package_json,
    "poetry.lock": lambda t: _parse_toml_packages(t, "poetry.lock", T_PY),
    "uv.lock": lambda t: _parse_toml_packages(t, "uv.lock", T_PY),
    "Cargo.lock": lambda t: _parse_toml_packages(t, "Cargo.lock", T_RUST),
    "Pipfile.lock": _parse_pipfile_lock,
    "pyproject.toml": _parse_pyproject,
    "go.mod": _parse_go_mod,
    "Gemfile.lock": _parse_gemfile_lock,
    "composer.lock": _parse_composer_lock,
    "pom.xml": _parse_pom_xml,
}
# requirements*.txt handled separately (glob-ish match)


def _collect(root):
    found = []
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns
                  if d not in SKIP_DIRS and not d.startswith(".")]
        for fn in fns:
            parser = _PARSERS.get(fn)
            if parser is None:
                if fn.startswith("requirements") and fn.endswith(".txt"):
                    txt = _read(os.path.join(dp, fn))
                    if txt:
                        found.extend(_parse_requirements(txt, fn))
                continue
            txt = _read(os.path.join(dp, fn))
            if txt is None:
                continue
            try:
                found.extend(parser(txt))
            except Exception:
                continue
    return found


def main():
    roots = DEFAULT_ROOTS
    if len(sys.argv) >= 2:
        try:
            spec = json.loads(base64.urlsafe_b64decode(sys.argv[1]).decode())
            roots = spec.get("roots") or DEFAULT_ROOTS
        except Exception:
            pass

    raw = []
    for r in roots:
        if os.path.isdir(r):
            raw.extend(_collect(r))

    # Dedup by (name, type): prefer a tuple that HAS a version; among
    # versioned, prefer lockfile sources over bare manifests.
    _LOCK_SRC = ("lock", "shrinkwrap")
    best = {}
    for name, ver, typ, src in raw:
        if not name:
            continue
        key = (name, typ)
        is_lock = any(s in src for s in _LOCK_SRC)
        cand = (name, ver, typ, src)
        if key not in best:
            best[key] = cand
            continue
        _, ev, _, es = best[key]
        e_is_lock = any(s in es for s in _LOCK_SRC)
        # Prefer: versioned over not; lockfile over manifest
        if (ver and not ev) or (ver and is_lock and not e_is_lock):
            best[key] = cand

    packages = [
        {"name": n, "version": v, "type": t, "source": s}
        for (n, v, t, s) in best.values()
    ]

    doc = {"packages": packages}
    payload = base64.b64encode(
        gzip.compress(json.dumps(doc, ensure_ascii=False).encode(),
                      compresslevel=6)
    ).decode()
    sys.stdout.write("||GZ:")
    for i in range(0, len(payload), 160):
        sys.stdout.write(payload[i:i + 160])
        sys.stdout.write("\n")
    sys.stdout.write("||\n")


try:
    main()
except Exception:
    tb = traceback.format_exc()
    try:
        payload = base64.b64encode(
            gzip.compress(json.dumps({"packages": [],
                                      "fatal_error": tb[:4000]}).encode())
        ).decode()
        sys.stdout.write("||GZ:")
        for i in range(0, len(payload), 160):
            sys.stdout.write(payload[i:i + 160])
            sys.stdout.write("\n")
        sys.stdout.write("||\n")
    except Exception:
        pass
    sys.stderr.write(tb)
    sys.exit(1)
