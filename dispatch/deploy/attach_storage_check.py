"""one check against the REAL storage, run by hand on the scheduler machine before go-live.

  ./.venv/bin/python deploy/attach_storage_check.py   (from the checkout)

Uses the same code and configuration as the server (~/.config/agent-runtime/s3.env, or AGENT_RUNTIME_S3_* in the
environment). Under <prefix>/<project>/_check/ it:
  1. uploads 64 KB with a presigned PUT, reads it back with a presigned GET, compares sha256;
  2. uploads 5 MB + 1 KB as a two-part multipart upload through presigned part URLs, completes, HEADs the size;
  3. asks the bucket whether a browser at the site's own address may PUT (CORS preflight; needed by /admin);
  4. deletes both objects.
Prints status codes and OK/FAIL only: no URL, no key, no secret. Exit 0 = storage ready for /admin uploads."""
import hashlib
import os
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from common import config, deployment  # noqa: E402
from server import attach  # noqa: E402

ORIGIN = os.environ.get("CHECK_ORIGIN") or "https://" + (config.get("AGENT_RUNTIME_PUBLIC_HOST") or deployment.PRIMARY_HOST)
endpoint = os.environ.get("AGENT_RUNTIME_S3_ENDPOINT") or deployment.S3_ENDPOINT
bucket = os.environ.get("AGENT_RUNTIME_S3_BUCKET") or deployment.S3_BUCKET
prefix = (os.environ.get("AGENT_RUNTIME_S3_PREFIX") or "orchestrator-files").strip("/")
project = os.environ.get("AGENT_RUNTIME_PROJECT") or "roan"
creds = Path(os.environ.get("AGENT_RUNTIME_S3_CREDS") or Path.home() / deployment.S3_CREDS).expanduser()
results = []


def step(name, ok, detail=""):
    results.append(ok)
    print(f"{'OK  ' if ok else 'FAIL'} {name}{(' - ' + detail) if detail else ''}", flush=True)


try:
    s3 = attach.S3(endpoint, bucket, attach.load_creds(creds))
except attach.StorageError as e:
    sys.exit(f"FAIL storage setup - {e}")
print(f"storage {endpoint} bucket {bucket}, under {prefix}/{project}/_check/")
stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
k1, k2 = f"{prefix}/{project}/_check/{stamp}-single.bin", f"{prefix}/{project}/_check/{stamp}-multi.bin"

# 1. single PUT / GET
data = os.urandom(64 * 1024)
r = httpx.put(s3.presign("PUT", k1, 300), content=data, headers={"Content-Type": "application/octet-stream"}, timeout=60)
step("presigned PUT 64 KB", r.status_code == 200, f"HTTP {r.status_code}")
r = httpx.get(s3.presign("GET", k1, 300), timeout=60)
step("presigned GET, same sha256", r.status_code == 200 and hashlib.sha256(r.content).digest() == hashlib.sha256(data).digest(),
     f"HTTP {r.status_code}, {len(r.content)} bytes")

# 2. multipart through presigned part URLs
big = os.urandom(5 * 1024 * 1024 + 1024)
try:
    uid = s3.start_multipart(k2, "application/octet-stream")
    parts = []
    for n, chunk in ((1, big[:5 * 1024 * 1024]), (2, big[5 * 1024 * 1024:])):
        r = httpx.put(s3.presign("PUT", k2, 300, {"partNumber": n, "uploadId": uid}), content=chunk, timeout=120)
        parts.append((n, r.headers.get("etag", "")))
        step(f"presigned part {n} PUT", r.status_code == 200 and bool(parts[-1][1]), f"HTTP {r.status_code}")
    s3.complete_multipart(k2, uid, parts)
    size = s3.head_size(k2)
    step("multipart complete + HEAD size", size == len(big), f"{size} bytes")
except attach.StorageError as e:
    step("multipart", False, str(e))

# 3. CORS for the /admin page
r = httpx.options(s3.presign("PUT", k1, 300), headers={"Origin": ORIGIN, "Access-Control-Request-Method": "PUT",
                                                       "Access-Control-Request-Headers": "content-type"}, timeout=30)
allow = r.headers.get("access-control-allow-origin", "")
step(f"CORS preflight PUT from {ORIGIN}", r.status_code in (200, 204) and allow in (ORIGIN, "*"),
     f"HTTP {r.status_code}, allow-origin {'set' if allow else 'missing'}")
r = httpx.get(s3.presign("GET", k1, 300), headers={"Origin": ORIGIN}, timeout=60)
step("CORS GET exposes ETag", "etag" in r.headers.get("access-control-expose-headers", "").lower(),
     "needed for multipart uploads from the browser")

# 4. clean up
for k in (k1, k2):
    try:
        s3.delete(k)
        step("delete " + k.rsplit("/", 1)[1], s3.head_size(k) is None)
    except attach.StorageError as e:
        step("delete", False, str(e))

print("all OK: storage ready for attachments" if all(results) else "some checks failed (see FAIL lines)")
sys.exit(0 if all(results) else 1)
