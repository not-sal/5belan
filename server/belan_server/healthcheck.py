"""Container health check (the image has no curl): exit 0 when /healthz answers 200."""
import os
import sys
import urllib.request

port = os.environ.get("BELAN_LISTEN", "0.0.0.0:8080").rpartition(":")[2]
try:
    with urllib.request.urlopen("http://127.0.0.1:%s/healthz" % port, timeout=4) as r:
        sys.exit(0 if r.status == 200 else 1)
except Exception:
    sys.exit(1)
