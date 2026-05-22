"""Sandbox-side file-operations helper.

A tiny multi-op utility the host (GitHubAdapter) invokes to read/write/size
files inside the ACI sandbox without depending on shell quoting.

Subcommands (all output `||MARKER||`-framed so PTY noise can't corrupt them):
  * python3 _helex_helper.py size  <path>                 → ||SZ=N||   (-2 if missing)
  * python3 _helex_helper.py truncate <path>              → ||TRUNC=OK||
  * python3 _helex_helper.py append <path> <urlsafe-b64>  → ||APP=N||  (N = size after, -1 on error)
  * python3 _helex_helper.py read  <path> <offset> <len>  → ||READ=<n>:<urlsafe-b64>||

Baked into the image at /opt/helex/scripts/_helex_helper.py and invoked
directly with plain argv tokens — same transport as svc_parse / syft_filter
/ trivy_scan.  The old approach wrote this script at runtime via
`python3 -c "open(...).write(b64decode(b'...'))"`; ACI's argv→sh handling
mangled the embedded quotes and standard-base64 `+`/`/` chars, so the file
was never created and every file read/write failed.
"""

import os
import sys
import base64


def main() -> None:
    argv = sys.argv[1:]
    op = argv[0] if argv else ""

    if op == "size":
        p = argv[1] if len(argv) > 1 else ""
        try:
            sz = os.path.getsize(p)
        except OSError:
            sz = -2
        print("||SZ=" + str(sz) + "||")

    elif op == "truncate":
        p = argv[1]
        open(p, "wb").close()
        print("||TRUNC=OK||")

    elif op == "append":
        p = argv[1]
        b = argv[2] if len(argv) > 2 else ""
        print("||ARGV_LEN=" + str(len(argv)) + ",B64_LEN=" + str(len(b)) + "||")
        try:
            data = base64.urlsafe_b64decode(b)
            with open(p, "ab") as f:
                f.write(data)
            sz = os.path.getsize(p)
            print("||APP=" + str(sz) + "||")
        except Exception as e:
            print("||APP_ERR=" + repr(e)[:200] + "||")
            print("||APP=-1||")

    elif op == "read":
        p = argv[1]
        offset = int(argv[2]) if len(argv) > 2 else 0
        length = int(argv[3]) if len(argv) > 3 else 1500
        try:
            with open(p, "rb") as f:
                f.seek(offset)
                data = f.read(length)
            b64 = base64.urlsafe_b64encode(data).decode()
            print("||READ=" + str(len(data)) + ":" + b64 + "||")
        except Exception as e:
            print("||READ_ERR=" + repr(e)[:200] + "||")

    else:
        print("||ERR=unknown-op||")


if __name__ == "__main__":
    main()
