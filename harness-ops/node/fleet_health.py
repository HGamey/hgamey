"""Fleet & remote node health evaluator (B2-07): detects remote node disconnects,
disappeared/offline phones, low battery (<25%), and overheating across local and remote nodes."""
from __future__ import annotations

import argparse
import json
import os
import re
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
DEFAULT_RETIRED_NODE_AGE_S = 3 * 86400.0
DEFAULT_RETIRED_DEVICE_AGE_S = 3 * 86400.0

# Public smartphone model-code catalog (generic hardware facts only; zero serials/PII).
# Reference: Huawei official HarmonyOS supported device list (`LMR-AL10` = Pura 80 Pro+, `LMU-AL10` = Pura 80 Ultra).
PUBLIC_DEVICE_MODELS = {
    "LMU-AL10": {"market_name": "HUAWEI Pura 80 Ultra", "soc": "Kirin 9020", "gpu": "Maleoon 920"},
    "LMR-AL10": {"market_name": "HUAWEI Pura 80 Pro+", "soc": "Kirin 9020", "gpu": "Maleoon 920"},
    "LMR-AL00": {"market_name": "HUAWEI Pura 80 Pro", "soc": "Kirin 9020", "gpu": "Maleoon 920"},
    "NX809J": {"market_name": "REDMAGIC 11 Pro", "soc": "Snapdragon 8 Elite Gen 5", "gpu": "Adreno 840"},
    "PLC110": {"market_name": "OnePlus Ace 5 Ultra", "soc": "Dimensity 9400+", "gpu": "Immortalis-G925"},
    "PKG110": {"market_name": "OnePlus Ace 5", "soc": "Snapdragon 8 Gen 3", "gpu": "Adreno 750"},
    "PHK110": {"market_name": "OnePlus Ace 2", "soc": "Snapdragon 8+ Gen 1", "gpu": "Adreno 730"},
    "PHP110": {"market_name": "OnePlus Ace 2V", "soc": "Dimensity 9000", "gpu": "Mali-G710"},
    "AAP-AN00": {"market_name": "HONOR Win", "soc": "Snapdragon 8 Elite Gen 5", "gpu": "Adreno 840"},
}
_MODEL_CODE_PATTERNS = tuple(
    (code, re.compile(rf"(?<![A-Z0-9]){re.escape(code)}(?![A-Z0-9])"), meta)
    for code, meta in PUBLIC_DEVICE_MODELS.items()
)


def format_duration_zh(seconds):
    """Format a duration in seconds as plain Chinese (e.g. `4 分 46 秒`, `9.9 小时`, `12.4 天`)."""
    try:
        s = float(seconds)
    except (TypeError, ValueError):
        return "0 秒"
    if not (s == s) or s <= 0:
        return "0 秒"
    if s < 60:
        return f"{max(1, int(round(s)))} 秒"
    if s < 3600:
        mins, rem = divmod(int(round(s)), 60)
        if mins >= 60:
            return "1 小时"
        return f"{mins} 分钟" if rem == 0 else f"{mins} 分 {rem} 秒"
    if s < 86400:
        hrs = s / 3600.0
        txt = f"{hrs:.1f}".rstrip("0").rstrip(".")
        return f"{txt} 小时"
    days = s / 86400.0
    txt = f"{days:.1f}".rstrip("0").rstrip(".")
    return f"{txt} 天"


def latest_seen_at(*candidates):
    """Return the newest numeric timestamp among candidates (ignoring bool/None)."""
    nums = [float(x) for x in candidates if isinstance(x, (int, float)) and not isinstance(x, bool)]
    return max(nums) if nums else None


def _build_entity_map(nid, *, is_local, scopes_devices=None, registered_devices=None):
    """Map normalized aliases on `nid` to canonical entity keys + primary normalized alias.

    Returns `(entity_of, peers_of, primary_of)` where:
    - `entity_of(norm_s)` -> canonical immutable entity key (`tuple[str, ...]`)
    - `peers_of[ekey]` -> `frozenset[str]` of all normalized aliases belonging to `ekey`
    - `primary_of[ekey]` -> preferred primary normalized serial (registered `aliases[0]` or `serial`)
    """
    groups = []
    for dev in (scopes_devices or []):
        if not isinstance(dev, dict):
            continue
        raw_aliases = [a for a in (dev.get("aliases") or []) if a]
        cands = {normalize_serial(x) for x in (dev.get("device_id"), *raw_aliases) if x}
        cands.discard("")
        if cands:
            primary = normalize_serial(raw_aliases[0]) if raw_aliases else normalize_serial(dev.get("device_id"))
            groups.append((cands, primary))
    for reg in (registered_devices or []):
        if not isinstance(reg, dict) or reg.get("enabled") is False:
            continue
        reg_nid = reg.get("node_id")
        if is_local and reg_nid and reg_nid != nid:
            continue
        if (not is_local) and reg_nid != nid:
            continue
        raw_aliases = [a for a in (reg.get("aliases") or []) if a] if isinstance(reg.get("aliases"), list) else []
        cands = {normalize_serial(x) for x in (reg.get("serial"), reg.get("device_id"), *raw_aliases) if x}
        cands.discard("")
        if cands:
            primary = normalize_serial(raw_aliases[0] if raw_aliases else (reg.get("serial") or reg.get("device_id")))
            groups.append((cands, primary))
    # Transitive union of overlapping alias sets so every alias of a physical device shares one entity.
    merged = []
    for g, primary in groups:
        hit = [item for item in merged if item[0] & g]
        if not hit:
            merged.append((set(g), primary))
        else:
            combined = set(g)
            chosen_primary = hit[0][1] or primary
            for item in hit:
                combined |= item[0]
                merged.remove(item)
            merged.append((combined, chosen_primary))
    alias_to_ekey = {}
    peers_of = {}
    primary_of = {}
    for g, primary in merged:
        ekey = tuple(sorted(g))
        peers_of[ekey] = frozenset(g)
        primary_of[ekey] = primary if primary in g else ekey[0]
        for alias in g:
            alias_to_ekey[alias] = ekey

    def entity_of(norm_s):
        return alias_to_ekey.get(norm_s, (norm_s,))

    return entity_of, peers_of, primary_of


def _collapse_node_entities(
    nid, node_name, devs, last_seen_map, *,
    entity_of, peers_of, primary_of,
    now, include_retired, retired_device_age_s,
    record_retired_entity, alerts, missing_alert_prefix,
):
    """Group all observed devices & historical `last_seen` entries on `nid` by canonical device entity.

    Guarantees order-independence (`online` wins over offline, newest `last_seen` wins across all aliases)
    and at most ONE active device record, ONE `retired_devices` entry, or ONE `device_offline` alert per entity.
    """
    collapsed_devs = {}
    live_aliases = set()
    handled_entities = set()

    # 1. Group observed device rows by logical entity.
    dev_groups = {}
    for norm_s, rec in devs.items():
        dev_groups.setdefault(entity_of(norm_s), []).append((norm_s, rec))

    for ekey in sorted(dev_groups):
        group = dev_groups[ekey]
        peers = peers_of.get(ekey, frozenset(ekey))
        primary = primary_of.get(ekey)
        any_online = any(bool(rec.get("online")) for _, rec in group)
        ts_cands = []
        for norm_s, rec in group:
            ts_cands.append(rec.get("last_seen_at"))
        for p in peers:
            if p in last_seen_map:
                ts_cands.append(last_seen_map[p][1])
        merged_seen = latest_seen_at(*ts_cands)

        def _row_rank(pair):
            ns, rec = pair
            own_ts = latest_seen_at(rec.get("last_seen_at"), last_seen_map[ns][1] if ns in last_seen_map else None)
            return (1 if rec.get("online") else 0, own_ts if own_ts is not None else -1.0, 1 if ns == primary else 0, ns)

        win_norm, win_rec = max(group, key=_row_rank)
        merged_rec = {
            **win_rec,
            "online": any_online,
            **({"last_seen_at": merged_seen} if merged_seen is not None else {}),
        }
        handled_entities.add(ekey)
        if not include_retired and not any_online and is_device_retired(
            online=False, seen_at=merged_seen, now=now, retired_device_age_s=retired_device_age_s
        ):
            record_retired_entity(nid, node_name, win_rec["serial"], win_norm, peers, merged_seen)
            continue
        collapsed_devs[win_norm] = merged_rec
        live_aliases.update(peers)

    # 2. Group historical-only `last_seen` entries by logical entity (skip any entity already observed above).
    hist_groups = {}
    for norm_s, item in last_seen_map.items():
        ekey = entity_of(norm_s)
        if ekey in handled_entities:
            continue
        hist_groups.setdefault(ekey, []).append((norm_s, item))

    for ekey in sorted(hist_groups):
        group = hist_groups[ekey]
        peers = peers_of.get(ekey, frozenset(ekey))
        primary = primary_of.get(ekey)
        seen_at = latest_seen_at(*(ts for _, (_, ts) in group))
        # Deterministic representative alias: prefer primary registered alias, else newest timestamp, else lexicographical.
        win_norm, (disp_serial, _) = max(
            group, key=lambda pair: (1 if pair[0] == primary else 0, pair[1][1], pair[0])
        )
        if not include_retired and is_device_retired(
            online=False, seen_at=seen_at, now=now, retired_device_age_s=retired_device_age_s
        ):
            record_retired_entity(nid, node_name, disp_serial, win_norm, peers, seen_at)
            continue
        if seen_at is not None and (now - seen_at) <= DEFAULT_DEVICE_MISSING_WINDOW_S:
            alerts.append({
                "kind": "device_offline",
                "severity": "critical",
                "node_id": nid,
                "node_name": node_name,
                "serial": disp_serial,
                "last_seen_at": seen_at,
                "detail": f"{missing_alert_prefix}{disp_serial} 已从节点 {node_name} 离线消失（上次在线 {format_duration_zh(now - seen_at)}前）",
            })

    return collapsed_devs, live_aliases


def is_device_retired(*, online, seen_at, now, retired_device_age_s=DEFAULT_RETIRED_DEVICE_AGE_S):
    """Canonical device retirement predicate shared by `fleet_health` and `job_selection`."""
    return (
        not online
        and isinstance(seen_at, (int, float))
        and not isinstance(seen_at, bool)
        and (float(now) - float(seen_at)) > float(retired_device_age_s)
    )


def describe_device_model(model_text):
    """Return public market name / SoC / GPU metadata when a standalone known model code token is present."""
    raw = str(model_text or "").strip()
    if not raw:
        return {}
    upper = raw.upper()
    for code, pat, meta in _MODEL_CODE_PATTERNS:
        if pat.search(upper):
            return {
                "model_code": code,
                "market_name": meta["market_name"],
                "soc": meta["soc"],
                "gpu": meta["gpu"],
                "display_model": f"{meta['market_name']} ({code} · {meta['gpu']})",
            }
    return {}


def normalize_serial(serial):
    """Strip transport prefixes (`hdc:`, `adb:`) so HM 7.1 devices reported with and without `hdc:` merge as one."""
    if not isinstance(serial, str):
        return ""
    s = serial.strip()
    low = s.lower()
    if low.startswith("hdc:") or low.startswith("adb:"):
        return s[4:].strip()
    return s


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
    last_seen_at = dev.get("last_seen_at") if isinstance(dev.get("last_seen_at"), (int, float)) else (
        dev.get("last_seen") if isinstance(dev.get("last_seen"), (int, float)) else None
    )
    model = dev.get("model")
    hw = describe_device_model(model)
    return {
        "node_id": node_id,
        "node_name": node_name,
        "serial": serial,
        "transport": dev.get("transport"),
        "model": model,
        **({"market_name": hw["market_name"], "soc": hw["soc"], "gpu": hw["gpu"],
            "display_model": hw["display_model"]} if hw else {}),
        "online": bool(online),
        "battery_pct": level,
        "charging": charging,
        "temp_c": temp_c,
        "soc_temp_c": soc_temp_c,
        "last_seen_at": last_seen_at,
        "source": source,
    }


def _merge_same_source_records(records):
    """Merge records within a single source (`fleet` or `remote`) that collide on `normalize_serial`.

    Strictly order-independent: `online=True` beats offline, newest `last_seen_at` wins, and missing
    metadata fields are backfilled deterministically from lower-ranked colliding rows.
    """
    grouped = {}
    for rec in records:
        grouped.setdefault(rec["normalized_serial"], []).append(rec)
    out = {}
    for key, group in grouped.items():
        if len(group) == 1:
            out[key] = group[0]
            continue

        def _rank(r):
            ts = r.get("last_seen_at")
            ts_val = float(ts) if isinstance(ts, (int, float)) and not isinstance(ts, bool) else -1.0
            return (1 if r.get("online") else 0, ts_val, str(r.get("serial") or ""))

        ranked = sorted(group, key=_rank, reverse=True)
        merged = {}
        for r in reversed(ranked):
            for k, v in r.items():
                if v is not None:
                    merged[k] = v
        # Ensure all keys from the top-ranked row exist even if None, with top-ranked non-None values winning.
        for k, v in ranked[0].items():
            merged.setdefault(k, v)
            if v is not None:
                merged[k] = v
        merged["online"] = any(bool(r.get("online")) for r in group)
        merged["last_seen_at"] = latest_seen_at(*(r.get("last_seen_at") for r in group))
        merged["normalized_serial"] = key
        out[key] = merged
    return out


def _merge_node_devices(fleet_snap, remote_snap, *, node_id, node_name):
    remote_recs = []
    if isinstance(remote_snap, dict):
        for dev in remote_snap.get("devices") or []:
            rec = _extract_device_record(dev, node_id=node_id, node_name=node_name, source="remote")
            if rec:
                rec["normalized_serial"] = normalize_serial(rec["serial"])
                remote_recs.append(rec)
    by_norm = _merge_same_source_records(remote_recs)

    fleet_recs = []
    if isinstance(fleet_snap, dict):
        for dev in fleet_snap.get("devices") or []:
            rec = _extract_device_record(dev, node_id=node_id, node_name=node_name, source="fleet")
            if rec:
                rec["normalized_serial"] = normalize_serial(rec["serial"])
                fleet_recs.append(rec)
    for key, rec in _merge_same_source_records(fleet_recs).items():
        prior = by_norm.get(key) or {}
        merged = {**prior, **{k: v for k, v in rec.items() if v is not None}}
        merged["online"] = rec["online"]
        merged["last_seen_at"] = latest_seen_at(prior.get("last_seen_at"), rec.get("last_seen_at"))
        merged["normalized_serial"] = key
        by_norm[key] = merged
    return by_norm


def evaluate(
    *,
    local_node_id,
    local_node_name="local",
    local_fleet=None,
    local_remote=None,
    remote_nodes=None,
    registered_devices=None,
    local_scopes_devices=None,
    remote_seen_store=None,
    now=None,
    low_battery_pct=DEFAULT_LOW_BATTERY_PCT,
    high_temp_c=DEFAULT_HIGH_TEMP_C,
    high_soc_temp_c=DEFAULT_HIGH_SOC_TEMP_C,
    node_stale_s=DEFAULT_NODE_STALE_S,
    include_retired=False,
    retired_node_age_s=DEFAULT_RETIRED_NODE_AGE_S,
    retired_device_age_s=DEFAULT_RETIRED_DEVICE_AGE_S,
):
    """Build unified health summary + actionable alerts across local and remote nodes."""
    now = time.time() if now is None else float(now)
    alerts = []
    nodes_out = []
    retired_nodes = []
    devices_out = []
    retired_devices = []
    retired_node_ids = set()
    retired_node_names = {}
    retired_device_keys = set()
    retired_serials = set()

    def _record_retired_entity(nid, node_name, serial, norm_s, peers, seen_at):
        for p in (peers or {norm_s}):
            retired_device_keys.add((nid, p))
            retired_serials.add(p)
        retired_device_keys.add((nid, norm_s))
        retired_serials.add(norm_s)
        retired_devices.append({
            "node_id": nid, "node_name": node_name,
            "serial": serial, "normalized_serial": norm_s,
            "online": False, "last_seen_at": seen_at, "retired": True,
        })

    # 1. Local node
    local_devs_raw = _merge_node_devices(local_fleet, local_remote, node_id=local_node_id, node_name=local_node_name)
    local_entity_of, local_peers_of, local_primary_of = _build_entity_map(
        local_node_id, is_local=True, scopes_devices=local_scopes_devices, registered_devices=registered_devices
    )
    local_last_seen = (local_fleet or {}).get("last_seen") if isinstance(local_fleet, dict) else {}
    local_last_seen_norm = {}
    for s, ts in (local_last_seen or {}).items():
        if isinstance(ts, (int, float)) and not isinstance(ts, bool):
            ns = normalize_serial(s)
            prev = local_last_seen_norm.get(ns)
            if prev is None or float(ts) > prev[1]:
                local_last_seen_norm[ns] = (s, float(ts))
    local_offline_alerts = []
    local_devs, local_live_aliases = _collapse_node_entities(
        local_node_id, local_node_name, local_devs_raw, local_last_seen_norm,
        entity_of=local_entity_of, peers_of=local_peers_of, primary_of=local_primary_of,
        now=now, include_retired=include_retired, retired_device_age_s=retired_device_age_s,
        record_retired_entity=_record_retired_entity, alerts=local_offline_alerts,
        missing_alert_prefix="设备 ",
    )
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
        local_status_zh = "采样失败" if local_status == "error" else ("快照已过期" if local_status == "stale" else local_status)
        alerts.append({
            "kind": "node_disconnected",
            "severity": "critical",
            "node_id": local_node_id,
            "node_name": local_node_name,
            "serial": None,
            "status": local_status,
            "age_s": round(float(local_age), 1) if isinstance(local_age, (int, float)) else None,
            "detail": f"本地节点 {local_node_name} 采样异常：{local_status_zh}"
            + (f"（{local_err}）" if local_err else "")
            + (f"（滞后 {format_duration_zh(local_age)}）" if isinstance(local_age, (int, float)) else ""),
        })
    alerts.extend(local_offline_alerts)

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
        is_retired_node = (status != "ready" and age_s is not None and age_s > retired_node_age_s)
        fleet_snap = snap.get("fleet") if isinstance(snap.get("fleet"), dict) else None
        remote_snap = snap.get("remote") if isinstance(snap.get("remote"), dict) else None
        devs = _merge_node_devices(fleet_snap, remote_snap, node_id=nid, node_name=name)
        node_entry = {
            "node_id": nid,
            "name": name,
            "local": False,
            "status": status,
            "retired": is_retired_node,
            "age_s": round(age_s, 1) if age_s is not None else None,
            "device_count": len(devs),
            "online_count": sum(1 for d in devs.values() if d["online"]),
        }
        if is_retired_node and not include_retired:
            retired_node_ids.add(nid)
            retired_node_names[nid] = name
            retired_nodes.append(node_entry)
            continue
        if remote_seen_store is not None and nid:
            remote_seen_store.observe(nid, [rec["normalized_serial"] for rec in devs.values() if rec["online"]], now)
        last_seen = {}
        if remote_seen_store is not None and nid:
            for s, ts in remote_seen_store.for_node(nid).items():
                ns = normalize_serial(s)
                prev = last_seen.get(ns)
                if prev is None or float(ts) > prev[1]:
                    last_seen[ns] = (s, float(ts))
        fleet_last_seen = (fleet_snap or {}).get("last_seen") if isinstance(fleet_snap, dict) else {}
        if isinstance(fleet_last_seen, dict):
            for s, ts in fleet_last_seen.items():
                if isinstance(ts, (int, float)) and not isinstance(ts, bool):
                    ns = normalize_serial(s)
                    prev = last_seen.get(ns)
                    if prev is None or float(ts) > prev[1]:
                        last_seen[ns] = (s, float(ts))
        remote_scopes_devs = ((((snap.get("queue") or {}).get("lease") or {}).get("device_scopes") or {}).get("devices") or [])
        rem_entity_of, rem_peers_of, rem_primary_of = _build_entity_map(
            nid, is_local=False, scopes_devices=remote_scopes_devs, registered_devices=registered_devices
        )
        rem_offline_alerts = []
        devs, rem_live_aliases = _collapse_node_entities(
            nid, name, devs, last_seen,
            entity_of=rem_entity_of, peers_of=rem_peers_of, primary_of=rem_primary_of,
            now=now, include_retired=include_retired, retired_device_age_s=retired_device_age_s,
            record_retired_entity=_record_retired_entity, alerts=rem_offline_alerts,
            missing_alert_prefix="远端设备 ",
        )
        node_entry["device_count"] = len(devs)
        node_entry["online_count"] = sum(1 for d in devs.values() if d["online"])
        remote_by_node[nid] = (name, devs, rem_live_aliases, status)
        nodes_out.append(node_entry)
        if status != "ready" or (age_s is not None and age_s > node_stale_s):
            remote_status_zh = {"disconnected": "离线", "stale": "快照过期", "error": "异常"}.get(status, status)
            alerts.append({
                "kind": "node_disconnected",
                "severity": "critical",
                "node_id": nid,
                "node_name": name,
                "serial": None,
                "status": status,
                "age_s": round(age_s, 1) if age_s is not None else None,
                "detail": f"远端节点 {name} ({nid[:8]}) 状态异常：{remote_status_zh}"
                + (f"（失联 {format_duration_zh(age_s)}）" if age_s is not None else ""),
            })
        alerts.extend(rem_offline_alerts)

    # 3. Cross-check registered expected devices against live devices
    all_live = {}
    for norm_s, rec in local_devs.items():
        all_live[(local_node_id, norm_s)] = rec
        devices_out.append(rec)
    for alias in local_live_aliases:
        all_live.setdefault((local_node_id, alias), True)
    for nid, (name, devs, rem_live_aliases, _st) in remote_by_node.items():
        for norm_s, rec in devs.items():
            all_live[(nid, norm_s)] = rec
            devices_out.append(rec)
        for alias in rem_live_aliases:
            all_live.setdefault((nid, alias), True)

    seen_missing = {(a["node_id"], normalize_serial(a["serial"])) for a in alerts if a["kind"] == "device_offline"}
    for reg in (registered_devices or []):
        if not isinstance(reg, dict):
            continue
        if reg.get("enabled") is False:
            continue
        raw_aliases = reg.get("aliases") if isinstance(reg.get("aliases"), list) else []
        candidates = []
        for cand in (reg.get("serial"), reg.get("device_id"), *raw_aliases):
            nc = normalize_serial(cand)
            if nc and nc not in candidates:
                candidates.append(nc)
        if not candidates:
            continue
        reg_nid = reg.get("node_id")
        if reg_nid:
            if not include_retired and reg_nid in retired_node_ids:
                continue
            if not include_retired and any((reg_nid, cand) in retired_device_keys for cand in candidates):
                continue
            is_live = any((reg_nid, cand) in all_live for cand in candidates)
            already_alerted = any((reg_nid, cand) in seen_missing for cand in candidates)
            nid = reg_nid
        else:
            if not include_retired and any(cand in retired_serials for cand in candidates):
                continue
            is_live = any(s in candidates for (_, s) in all_live)
            already_alerted = any(s in candidates for (_, s) in seen_missing)
            nid = local_node_id
        if not is_live and not already_alerted:
            display_serial = (raw_aliases[0] if raw_aliases else None) or reg.get("serial") or reg.get("device_id")
            if nid in remote_by_node:
                node_name = remote_by_node[nid][0]
            elif nid in retired_node_names:
                node_name = retired_node_names[nid]
            elif nid == local_node_id:
                node_name = local_node_name
            else:
                node_name = str(nid)[:8]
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
        norm_s = rec.get("normalized_serial") or normalize_serial(serial)
        if not rec["online"]:
            if not include_retired and (nid, norm_s) in retired_device_keys:
                continue
            if (nid, norm_s) not in seen_missing:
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
                "detail": (
                    f"设备 {serial}（节点 {name}）电量过低：{bat}% < {low_battery_pct}%"
                    f"（{'充电中' if rec.get('charging') else ('未充电' if rec.get('charging') is False else '充电状态未知')}）"
                ),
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
        "retired_nodes": retired_nodes,
        "retired_devices": retired_devices,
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
