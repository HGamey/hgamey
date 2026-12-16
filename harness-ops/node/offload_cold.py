#!/usr/bin/env python3
"""Move the oldest current compact datasets from the center to cold storage when the center disk runs low.

Admin tool: needs an admin token (storage move/delete are admin-only). Dry-run unless --execute.
Per dataset, one at a time and stopping at the first problem:
  1. POST /results/<id>/storage/move to the cold target; wait until it is moved and verified.
  2. GET  /results/<id>/storage/verify-read: every manifest file opens through the download path
     (center, then cold fallback) with its declared size.
  3. If the replica holds a copy, POST /results/<id>/storage/delete on the replica target.
Env: PF_NODE_URL, PF_NODE_ID, PF_NODE_TOKEN or PF_NODE_TOKEN_FILE.
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


def api(method, path, body=None, timeout=120):
    base = os.environ["PF_NODE_URL"].rstrip("/")
    token = os.environ.get("PF_NODE_TOKEN") or open(os.environ["PF_NODE_TOKEN_FILE"]).read().strip()
    headers = {"Authorization": "Bearer " + token, "X-Node-Id": os.environ.get("PF_NODE_ID", ""),
               "Content-Type": "application/json"}
    req = urllib.request.Request(base + path, method=method, headers=headers,
                                 data=None if body is None else json.dumps(body).encode())
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise SystemExit(f"{method} {path} -> {e.code}: {e.read()[:400].decode(errors='replace')}")


def wait_target(rid, target_id, want, timeout_s):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        st = api("GET", f"/results/{urllib.parse.quote(rid)}/storage?refresh=1")
        for t in st["targets"]:
            if t["id"] == target_id and t["status"] not in ("running", "queued"):
                return t
        time.sleep(15)
    raise SystemExit(f"{rid}: {target_id} did not finish within {timeout_s}s ({want})")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--low-gib", type=float, default=120, help="act only when center free space is below this")
    ap.add_argument("--target-gib", type=float, help="stop planning once center free space would reach this")
    ap.add_argument("--cold", default="cold-500g")
    ap.add_argument("--replica", default="office-win")
    ap.add_argument("--limit", type=int, help="at most this many datasets")
    ap.add_argument("--timeout-s", type=int, default=7200, help="per storage job")
    ap.add_argument("--execute", action="store_true", help="really move; without it only print the plan")
    a = ap.parse_args(argv)
    q = {"low_gib": a.low_gib, "cold": a.cold, "replica": a.replica}
    if a.target_gib is not None:
        q["target_gib"] = a.target_gib
    if a.limit:
        q["limit"] = a.limit
    plan = api("GET", "/datasets/storage/offload-plan?" + urllib.parse.urlencode(q))
    gib = lambda n: f"{n / (1 << 30):.1f} GiB"
    print(f"center free {gib(plan['center_free_bytes'])} (low {gib(plan['low_bytes'])}); "
          f"cold free {gib(plan['cold_free_bytes'])} (floor {gib(plan['cold_min_free_bytes'])})")
    if not plan["triggered"]:
        print("not below the low-water mark; nothing to do")
        return 0
    for c in plan["candidates"]:
        print(f"  {c['result_id']}  frees {gib(c['release_bytes'])}  cold<= {gib(c['cold_bytes_upper'])}  "
              f"replica copy: {'yes' if c['replica_copy'] else 'no'}")
    pinned = [s for s in plan.get("skipped", []) if s.get("pinned_hardlink_bytes") or s.get("blocking_datasets")]
    if pinned:
        print("skipped (pinned/shared on center):")
        for s in pinned:
            print(f"  {s['result_id']}  {s['reason']}")
    print(f"planned: {len(plan['candidates'])} datasets, center free after ~{gib(plan['center_free_after_bytes'])}")
    if not a.execute:
        print("dry run (add --execute to move)")
        return 0
    for c in plan["candidates"]:
        rid = c["result_id"]
        qr = urllib.parse.quote(rid)
        print(f"{rid}: move -> {a.cold}", flush=True)
        api("POST", f"/results/{qr}/storage/move", {"target_id": a.cold, "confirm_result_id": rid})
        t = wait_target(rid, a.cold, "moved", a.timeout_s)
        if t["status"] != "moved" or not t["verified"]:
            raise SystemExit(f"{rid}: move ended as {t['status']} verified={t['verified']}: {t.get('error')}")
        v = api("GET", f"/results/{qr}/storage/verify-read")
        if not v["ok"]:
            raise SystemExit(f"{rid}: not readable after move, keeping the replica copy: {json.dumps(v['problems'])[:400]}")
        print(f"{rid}: moved, {v['files_checked']} files readable", flush=True)
        if c["replica_copy"]:
            api("POST", f"/results/{qr}/storage/delete", {"target_id": a.replica, "confirm_result_id": rid})
            r = wait_target(rid, a.replica, "deleted", a.timeout_s)
            if r["status"] not in ("deleted", "verified"):
                raise SystemExit(f"{rid}: replica delete ended as {r['status']}: {r.get('error')}")
            print(f"{rid}: replica copy deleted", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
