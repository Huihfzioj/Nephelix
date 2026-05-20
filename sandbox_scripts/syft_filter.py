"""Sandbox-side syft SBOM filter.

Reads the full syft SBOM that `run_syft` wrote to /tmp/syft_sbom.json
(can be multi-MB), keeps at most `cap` packages per allowed ecosystem
type, and emits a slim package list as gzip+b64 framed stdout.

Replaces the old inline filter that was written via
`python3 -c "open(...).write(b64decode(b'<STANDARD-B64>'))"`.  Same
defect we already fixed for svc_parse: ACI joins argv with spaces and
runs it through /bin/sh -c, so the `+` chars in standard base64 were
URL-decoded to spaces, corrupting the filter script.  It then either
crashed (→ empty output) or emitted truncated JSON, forcing the
`_repair_truncated_json` salvage path and ultimately the
`_parse_manifest_files` fallback on most runs.

Baked into the image at /opt/helex/scripts/syft_filter.py and invoked
directly with a URL-safe-b64 argv token — same transport as
ast_extract / scip_index / config_collect / edge_finder / svc_parse.

argv[1]: urlsafe-b64( json({"types": [allowed type strings], "cap": int}) )
stdout : ||GZ:<gzip+b64 of {"packages": [{name, version, type}, ...]}>||
"""

import sys
import json
import base64
import gzip
import traceback

SBOM_PATH = "/tmp/syft_sbom.json"


def _frame(doc):
    payload = base64.b64encode(
        gzip.compress(json.dumps(doc, ensure_ascii=False).encode(),
                      compresslevel=6)
    ).decode()
    sys.stdout.write("||GZ:")
    for i in range(0, len(payload), 160):
        sys.stdout.write(payload[i:i + 160])
        sys.stdout.write("\n")
    sys.stdout.write("||\n")


def main():
    if len(sys.argv) < 2:
        cfg = {}
    else:
        try:
            cfg = json.loads(base64.urlsafe_b64decode(sys.argv[1]).decode())
        except Exception:
            cfg = {}

    allowed_types = set(cfg.get("types") or [])
    cap = int(cfg.get("cap") or 10)

    try:
        with open(SBOM_PATH) as f:
            sbom = json.load(f)
    except FileNotFoundError:
        _frame({"packages": [], "error": "sbom_not_found: " + SBOM_PATH})
        return
    except Exception as e:
        _frame({"packages": [],
                "error": "sbom_unreadable: {}: {}".format(
                    type(e).__name__, str(e)[:200])})
        return

    by_type = {}
    seen = set()
    for art in sbom.get("artifacts", []):
        t = art.get("type", "")
        if allowed_types and t not in allowed_types:
            continue
        name = art.get("name", "")
        version = art.get("version", "")
        key = (name, version, t)
        if key in seen:
            continue
        bucket = by_type.setdefault(t, [])
        if len(bucket) >= cap:
            continue
        seen.add(key)
        bucket.append({"name": name, "version": version, "type": t})

    packages = []
    for v in by_type.values():
        packages.extend(v)

    _frame({"packages": packages})


try:
    main()
except Exception:
    tb = traceback.format_exc()
    try:
        _frame({"packages": [], "fatal_error": tb[:4000]})
    except Exception:
        pass
    sys.stderr.write(tb)
    sys.exit(1)
