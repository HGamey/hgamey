"""Fleet & remote node health evaluator (B2-07): detects remote node disconnects,
disappeared/offline phones, low battery (<25%), and overheating across local and remote nodes."""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.request

SCHEMA_VERSION = 1
DEFAULT_LOW_BATTERY_PCT = 25
DEFAULT_HIGH_TEMP_C = 43.0
DEFAULT_HIGH_SOC_TEMP_C = 75.0
DEFAULT_NODE_STALE_S = 90.0
DEFAULT_DEVICE_MISSING_WINDOW_S = 7 * 86400  # recently seen within 7 days


class RemoteSeenStore:
    """Thread-safe persistent `(node_id, serial) -> timestamp` store so remote nodes that report
    only `remote.devices` (without `fleet.last_seen`) still detect disappeared devices across restarts."""

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self._data = self._load()

    def _load(self):
        if not self.path:
            return {}
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                return {
                    str(nid): {str(s): float(ts) for s, ts in m.items() if isinstance(ts, (int, float))}
                    for nid, m in raw.items() if isinstance(m, dict)
                }
        except (OSError, ValueError):
            pass
        return {}

    def _save_locked(self):
        if not self.path:
            return
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + f".tmp.{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self._data, fh)
            os.replace(tmp, self.path)
        except OSError:
            pass

    def observe(self, node_id, serials, now):
        if not node_id or not serials:
            return
        changed = False
        with self._lock:
            bucket = self._data.setdefault(str(node_id), {})
            for s in serials:
                if not s:
                    continue
                prev = bucket.get(s)
                if prev is None or now - prev >= 15.0:
                    bucket[s] = float(now)
                    changed = True
            if changed:
                self._save_locked()

    def for_node(self, node_id):
        if not node_id:
            return {}
        with self._lock:
            return dict(self._data.get(str(node_id)) or {})


def _extract_device_record(dev, *, node_id, node_name, source):
    if not isinstance(dev, dict):
        return None
    serial = dev.get("serial")
    if not isinstance(serial, str) or not serial.strip():
        return None
    battery = dev.get("battery") if isinstance(dev.get("battery"), dict) else {}
    thermal = dev.get("thermal") if isinstance(dev.get("thermal"), dict) else {}
    online = dev.get("online")
    if online is None:
        state = str(dev.get("state") or "").lower()
        online = state == "device"
    charging = battery.get("charging")
    if charging is None:
        status_str = str(battery.get("status") or "").lower()
        if status_str in ("charging", "full"):
            charging = True
        elif battery.get("plugged") is True:
            charging = True
        elif battery.get("on_battery") is True:
            charging = False
    level = battery.get("level_pct")
    temp_c = battery.get("temp_c")
    if temp_c is None:
        temp_c = thermal.get("battery_c")
    soc_temp_c = thermal.get("soc_max_c")
    return {
        "node_id": node_id,
        "node_name": node_name,
        "serial": serial,
        "transport": dev.get("transport"),
        "model": dev.get("model"),
        "online": bool(online),
        "battery_pct": level,
        "charging": charging,
        "temp_c": temp_c,
        "soc_temp_c": soc_temp_c,
        "source": source,
    }


def _merge_node_devices(fleet_snap, remote_snap, *, node_id, node_name):
    by_serial = {}
    if isinstance(remote_snap, dict):
        for dev in remote_snap.get("devices") or []:
            rec = _extract_device_record(dev, node_id=node_id, node_name=node_name, source="remote")
            if rec:
                by_serial[rec["serial"]] = rec
    if isinstance(fleet_snap, dict):
        for dev in fleet_snap.get("devices") or []:
            rec = _extract_device_record(dev, node_id=node_id, node_name=node_name, source="fleet")
            if rec:
                prior = by_serial.get(rec["serial"]) or {}
                merged = {**prior, **{k: v for k, v in rec.items() if v is not None}}
                merged["online"] = rec["online"]
                by_serial[rec["serial"]] = merged
    return by_serial


def evaluate(
    *,
    local_node_id,
    local_node_name="local",
    local_fleet=None,
    local_remote=None,
    remote_nodes=None,
    registered_devices=None,
    remote_seen_store=None,
    now=None,
    low_battery_pct=DEFAULT_LOW_BATTERY_PCT,
    high_temp_c=DEFAULT_HIGH_TEMP_C,
    high_soc_temp_c=DEFAULT_HIGH_SOC_TEMP_C,
    node_stale_s=DEFAULT_NODE_STALE_S,
):
    """Build unified health summary + actionable alerts across local and remote nodes."""
    now = time.time() if now is None else float(now)
    alerts = []
    nodes_out = []
    devices_out = []

    # 1. Local node
    local_devs = _merge_node_devices(local_fleet, local_remote, node_id=local_node_id, node_name=local_node_name)
    local_last_seen = (local_fleet or {}).get("last_seen") if isinstance(local_fleet, dict) else {}
    local_stale = bool((local_fleet or {}).get("stale")) if isinstance(local_fleet, dict) else False
    local_err = (local_fleet or {}).get("error") if isinstance(local_fleet, dict) else None
    local_age = (local_fleet or {}).get("age_s") if isinstance(local_fleet, dict) else None
    local_status = "error" if local_err else ("stale" if local_stale else "ready")
    nodes_out.append({
        "node_id": local_node_id,
        "name": local_node_name,
        "local": True,
        "status": local_status,
        "age_s": round(float(local_age), 1) if isinstance(local_age, (int, float)) else 0.0,
        "error": local_err,
        "device_count": len(local_devs),
        "online_count": sum(1 for d in local_devs.values() if d["online"]),
    })
    if local_stale or local_err:
        alerts.append({
            "kind": "node_disconnected",
            "severity": "critical",
            "node_id": local_node_id,
            "node_name": local_node_name,
            "serial": None,
            "status": local_status,
            "age_s": round(float(local_age), 1) if isinstance(local_age, (int, float)) else None,
            "detail": f"本地节点 {local_node_name} 采样异常：{local_status}"
            + (f"（{local_err}）" if local_err else "")
            + (f"（滞后 {int(local_age)}s）" if isinstance(local_age, (int, float)) else ""),
        })
    for serial, seen_at in (local_last_seen or {}).items():
        if serial not in local_devs and isinstance(seen_at, (int, float)) and (now - seen_at) <= DEFAULT_DEVICE_MISSING_WINDOW_S:
            alerts.append({
                "kind": "device_offline",
                "severity": "critical",
                "node_id": local_node_id,
                "node_name": local_node_name,
                "serial": serial,
                "last_seen_at": seen_at,
                "detail": f"设备 {serial} 已从节点 {local_node_name} 离线消失（上次在线 {int(now - seen_at)}s 前）",
            })

    # 2. Remote nodes
    remote_by_node = {}
    for entry in (remote_nodes or []):
        if not isinstance(entry, dict):
            continue
        nid = entry.get("node_id") or ""
        name = entry.get("name") or nid[:8]
        snap = entry.get("snapshot") if isinstance(entry.get("snapshot"), dict) else {}
        conn = entry.get("connection") if isinstance(entry.get("connection"), dict) else {}
        status = conn.get("status")
        snap_at = snap.get("at") or conn.get("last_seen_at") or entry.get("last_seen_at")
        age_s = max(0.0, now - float(snap_at)) if isinstance(snap_at, (int, float)) else None
        if not status:
            status = "disconnected" if (age_s is None or age_s > node_stale_s) else "ready"
        fleet_snap = snap.get("fleet") if isinstance(snap.get("fleet"), dict) else None
        remote_snap = snap.get("remote") if isinstance(snap.get("remote"), dict) else None
        devs = _merge_node_devices(fleet_snap, remote_snap, node_id=nid, node_name=name)
        remote_by_node[nid] = (name, devs, status)
        nodes_out.append({
            "node_id": nid,
            "name": name,
            "local": False,
            "status": status,
            "age_s": round(age_s, 1) if age_s is not None else None,
            "device_count": len(devs),
            "online_count": sum(1 for d in devs.values() if d["online"]),
        })
        if status != "ready" or (age_s is not None and age_s > node_stale_s):
            alerts.append({
                "kind": "node_disconnected",
                "severity": "critical",
                "node_id": nid,
                "node_name": name,
                "serial": None,
                "status": status,
                "age_s": round(age_s, 1) if age_s is not None else None,
                "detail": f"远端节点 {name} ({nid[:8]}) 状态异常：{status}" + (f"（失联 {int(age_s)}s）" if age_s is not None else ""),
            })
        if remote_seen_store is not None and nid:
            remote_seen_store.observe(nid, [s for s, rec in devs.items() if rec["online"]], now)
        last_seen = {}
        if remote_seen_store is not None and nid:
            last_seen.update(remote_seen_store.for_node(nid))
        fleet_last_seen = (fleet_snap or {}).get("last_seen") if isinstance(fleet_snap, dict) else {}
        if isinstance(fleet_last_seen, dict):
            for s, ts in fleet_last_seen.items():
                if isinstance(ts, (int, float)):
                    last_seen[s] = max(float(last_seen.get(s, 0.0)), float(ts))
        for serial, seen_at in last_seen.items():
            if serial not in devs and isinstance(seen_at, (int, float)) and (now - seen_at) <= DEFAULT_DEVICE_MISSING_WINDOW_S:
                alerts.append({
                    "kind": "device_offline",
                    "severity": "critical",
                    "node_id": nid,
                    "node_name": name,
                    "serial": serial,
                    "last_seen_at": seen_at,
                    "detail": f"远端设备 {serial} 已从节点 {name} 离线消失（上次在线 {int(now - seen_at)}s 前）",
                })

    # 3. Cross-check registered expected devices against live devices
    all_live = {}
    for s, rec in local_devs.items():
        all_live[(local_node_id, s)] = rec
        devices_out.append(rec)
    for nid, (name, devs, _st) in remote_by_node.items():
        for s, rec in devs.items():
            all_live[(nid, s)] = rec
            devices_out.append(rec)

    seen_missing = {(a["node_id"], a["serial"]) for a in alerts if a["kind"] == "device_offline"}
    for reg in (registered_devices or []):
        if not isinstance(reg, dict):
            continue
        if reg.get("enabled") is False:
            continue
        raw_aliases = reg.get("aliases") if isinstance(reg.get("aliases"), list) else []
        candidates = []
        for cand in (reg.get("serial"), reg.get("device_id"), *raw_aliases):
            if isinstance(cand, str) and cand.strip() and cand.strip() not in candidates:
                candidates.append(cand.strip())
        if not candidates:
            continue
        reg_nid = reg.get("node_id")
        if reg_nid:
            is_live = any((reg_nid, cand) in all_live for cand in candidates)
            already_alerted = any((reg_nid, cand) in seen_missing for cand in candidates)
            nid = reg_nid
        else:
            is_live = any(s in candidates for (_, s) in all_live)
            already_alerted = any(s in candidates for (_, s) in seen_missing)
            nid = local_node_id
        if not is_live and not already_alerted:
            display_serial = (raw_aliases[0] if raw_aliases else None) or reg.get("serial") or reg.get("device_id")
            node_name = remote_by_node[nid][0] if nid in remote_by_node else local_node_name
            label = reg.get("label") or reg.get("device_id") or display_serial
            alerts.append({
                "kind": "device_offline",
                "severity": "critical",
                "node_id": nid,
                "node_name": node_name,
                "serial": display_serial,
                "device_id": reg.get("device_id"),
                "label": label,
                "detail": f"已登记设备 {label} ({display_serial}) 未在节点 {node_name} 实时在线列表中",
            })
            for cand in candidates:
                seen_missing.add((nid, cand))

    # 4. Per-device offline / low battery / high temp checks
    for rec in devices_out:
        nid, name, serial = rec["node_id"], rec["node_name"], rec["serial"]
        if not rec["online"]:
            if (nid, serial) not in seen_missing:
                alerts.append({
                    "kind": "device_offline",
                    "severity": "critical",
                    "node_id": nid,
                    "node_name": name,
                    "serial": serial,
                    "detail": f"设备 {serial}（节点 {name}）当前离线",
                })
            continue
        bat = rec.get("battery_pct")
        if isinstance(bat, (int, float)) and bat < low_battery_pct:
            alerts.append({
                "kind": "low_battery",
                "severity": "critical" if bat < 15 else "warning",
                "node_id": nid,
                "node_name": name,
                "serial": serial,
                "battery_pct": bat,
                "charging": rec.get("charging"),
                "detail": f"设备 {serial}（节点 {name}）电量过低：{bat}% < {low_battery_pct}%（charging={rec.get('charging')}）",
            })
        temp = rec.get("temp_c")
        if isinstance(temp, (int, float)) and temp >= high_temp_c:
            alerts.append({
                "kind": "high_temperature",
                "severity": "warning",
                "sensor": "battery",
                "node_id": nid,
                "node_name": name,
                "serial": serial,
                "temp_c": temp,
                "detail": f"设备 {serial}（节点 {name}）电池温度过高：{temp:.1f}°C >= {high_temp_c:.1f}°C",
            })
        soc_temp = rec.get("soc_temp_c")
        if isinstance(soc_temp, (int, float)) and soc_temp >= high_soc_temp_c:
            alerts.append({
                "kind": "high_temperature",
                "severity": "warning",
                "sensor": "soc",
                "node_id": nid,
                "node_name": name,
                "serial": serial,
                "soc_temp_c": soc_temp,
                "detail": f"设备 {serial}（节点 {name}）SoC 温度过高：{soc_temp:.1f}°C >= {high_soc_temp_c:.1f}°C",
            })

    return {
        "schema_version": SCHEMA_VERSION,
        "at": now,
        "ok": len(alerts) == 0,
        "thresholds": {
            "low_battery_pct": low_battery_pct,
            "high_temp_c": high_temp_c,
            "high_soc_temp_c": high_soc_temp_c,
            "node_stale_s": node_stale_s,
        },
        "alerts": alerts,
        "nodes": nodes_out,
        "devices": devices_out,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="Query center /fleet/health and report node/device alerts")
    ap.add_argument("--url", default="http://127.0.0.1:18765", help="Center base URL")
    ap.add_argument("--token-file", required=True, help="Path to read-only or admin bearer token file")
    ap.add_argument("--check", action="store_true", help="Exit 2 when any alert is active")
    args = ap.parse_args(argv)
    with open(args.token_file, encoding="utf-8") as fh:
        tok = fh.read().strip()
    req = urllib.request.Request(
        args.url.rstrip("/") + "/fleet/health",
        headers={"Authorization": "Bearer " + tok},
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.loads(r.read().decode("utf-8"))
    print(json.dumps(data, ensure_ascii=False, indent=2))
    if args.check and not data.get("ok"):
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
