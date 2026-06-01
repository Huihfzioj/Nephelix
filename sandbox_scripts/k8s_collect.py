"""Sandbox-side K8s manifest collector.

Walks /repo for Kubernetes manifest YAML/YML files in conventional
directories (k8s/, kubernetes/, manifests/, kube/, deploy/, release/,
kustomize/, helm-chart/, charts/, overlays/, base/, plus the hyphenated
variants kubernetes-manifests/, k8s-manifests/, kustomize-manifests/)
AND any other top-level directory whose name contains 'manifest', 'k8s',
'kubernetes', or 'kustomize'.  Also picks up loose root-level YAMLs that
have apiVersion + kind markers.

Replaces the host-driven approach where the agent wrote a multi-KB script
to /tmp via chunked `python3 -c open(...).write(...)` exec calls.  ACI's
`execute_command` has a ~2 KB command-string limit AND tokenises commands
in a way that collapses shlex single-quote escapes, so any non-trivial
`python3 -c "..."` invocation silently failed.

Baked into the image at /opt/helex/scripts/k8s_collect.py and invoked
directly with a URL-safe-b64 argv token — same transport as svc_parse /
trivy_scan / scip_index.

argv[1]: urlsafe-b64( json({}) )  [reserved for future config; ignored]
stdout : ||GZ:<gzip+b64 of {"manifests": {basename: yaml_content},
                            "diagnostics": {dirs_scanned: [...], file_count: N}}>||
"""

import sys
import os
import json
import base64
import gzip
import glob
import traceback

REPO_ROOT = "/repo"
# Per-file size cap so a runaway YAML doesn't blow the payload.
# Real K8s manifests are typically <20 KB; pin at 64 KB.
MAX_FILE_BYTES = 64_000
# Total manifests cap — defend against repos that ship hundreds of
# similar deployment yamls (overlays etc.).
MAX_TOTAL_FILES = 200

# Exact-name candidate directories.  Includes hyphenated variants that
# Google-style repos (microservices-demo, gcp-samples) use.
_EXACT_DIRS = (
    "k8s", "kubernetes", "manifests", "kube", "deploy",
    "release", "kustomize", "helm-chart", "charts",
    "overlays", "base",
    "kubernetes-manifests", "k8s-manifests", "kustomize-manifests",
)

# Substring keywords for the second pass — any top-level dir whose name
# contains one of these counts.  Picks up `app-manifests/`, `infra-k8s/`,
# `deploy-kustomize/` etc.
_SUBSTR_KW = ("manifest", "k8s", "kubernetes", "kustomize")


def _frame(doc):
    """Emit `doc` as a ||GZ:<gzip+b64>|| frame, b64 split into short lines."""
    payload = base64.b64encode(
        gzip.compress(json.dumps(doc, ensure_ascii=False).encode(),
                      compresslevel=6)
    ).decode()
    sys.stdout.write("||GZ:")
    for i in range(0, len(payload), 160):
        sys.stdout.write(payload[i:i + 160])
        sys.stdout.write("\n")
    sys.stdout.write("||\n")
    sys.stdout.flush()


def _looks_like_k8s_yaml(text):
    return "apiVersion:" in text and "kind:" in text


def _collect():
    paths = set()
    dirs_scanned = []

    # Pass 1: exact-name candidates.
    for d in _EXACT_DIRS:
        full = os.path.join(REPO_ROOT, d)
        if not os.path.isdir(full):
            continue
        dirs_scanned.append(d)
        for ext in ("yaml", "yml"):
            paths.update(glob.glob(f"{full}/**/*.{ext}", recursive=True))

    # Pass 2: substring match for top-level dirs not already covered.
    try:
        for entry in os.listdir(REPO_ROOT):
            ep = os.path.join(REPO_ROOT, entry)
            if not os.path.isdir(ep):
                continue
            if entry in _EXACT_DIRS:
                continue
            el = entry.lower()
            if not any(kw in el for kw in _SUBSTR_KW):
                continue
            dirs_scanned.append(entry)
            for ext in ("yaml", "yml"):
                paths.update(glob.glob(f"{ep}/**/*.{ext}", recursive=True))
    except OSError:
        pass

    # Pass 3: loose root-level YAMLs that LOOK like K8s manifests.
    for ext in ("yaml", "yml"):
        for f in glob.glob(f"{REPO_ROOT}/*.{ext}"):
            try:
                with open(f, "r", encoding="utf-8", errors="replace") as fh:
                    head = fh.read(2000)
                if _looks_like_k8s_yaml(head):
                    paths.add(f)
            except OSError:
                continue

    # Read each matched file and build the manifests dict.
    manifests = {}
    skipped = []
    sorted_paths = sorted(paths)
    for full in sorted_paths[:MAX_TOTAL_FILES]:
        try:
            size = os.path.getsize(full)
            if size > MAX_FILE_BYTES:
                skipped.append({"path": full, "reason": "too_large", "size": size})
                continue
            with open(full, "r", encoding="utf-8", errors="replace") as fh:
                content = fh.read(MAX_FILE_BYTES)
            # The host expects a flat {basename: content} dict.  On a
            # name collision (same basename in different dirs), prefer
            # the longer path — usually the more specific one.
            name = os.path.basename(full)
            prev = manifests.get(name)
            if prev is None or len(full) > len(prev[0]):
                manifests[name] = (full, content)
        except Exception as exc:
            skipped.append({
                "path": full, "reason": str(exc)[:160],
            })
    # Flatten: drop the path tuple, keep only content.
    manifests_out = {name: content for name, (_, content) in manifests.items()}

    truncated = max(0, len(sorted_paths) - MAX_TOTAL_FILES)

    return {
        "manifests": manifests_out,
        "diagnostics": {
            "dirs_scanned":   sorted(set(dirs_scanned)),
            "file_count":     len(manifests_out),
            "candidate_count": len(sorted_paths),
            "truncated":      truncated,
            "skipped":        skipped[:20],
        },
    }


def main():
    # argv is currently unused; reserved for future config.
    try:
        doc = _collect()
        _frame(doc)
    except Exception:
        tb = traceback.format_exc()
        try:
            _frame({"manifests": {}, "fatal_error": tb[:4000]})
        except Exception:
            pass
        sys.stderr.write(tb)
        sys.exit(1)


if __name__ == "__main__":
    main()
