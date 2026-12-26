"""Shared multi-node fleet/directory fixture helpers for node tests."""
import time
from unittest import mock

import node_directory

BLUE, CHENGDU = "b" * 32, "c" * 32


def snapshot(hostname, platform, revision, serial, brand, model, os_name):
    return {
        "identity": {"host": {"hostname": hostname, "platform": platform}, "service": {"revision": revision}},
        "fleet": {
            "stale": False,
            "sampled_at": time.time(),
            "devices": [{
                "serial": serial, "transport": "adb", "platform": "android", "state": "device",
                "online": True, "brand": brand, "model": model, "os": os_name, "root": True,
            }],
        },
        "queue": {"items": []},
    }


def setup_multi_node_fixture(self):
    directory = self.jobs.directory
    directory.join({"invite": directory.invite()["code"], "name": "office", "node_id": BLUE, "tags": ["zone:华为蓝区"]})
    directory.report(BLUE, snapshot("thinkcentre", "Linux", "95f55e5c72ae", "RM1", "REDMAGIC", "NX809J", "Android 16 (SDK 36)"))
    directory.join({"invite": directory.invite()["code"], "name": "chengdu", "node_id": CHENGDU, "tags": ["zone:成都公网"]})
    with mock.patch.object(node_directory.time, "time", return_value=time.time() - 3600):
        directory.report(CHENGDU, snapshot("kamico-mac", "Darwin", "e0005d4a11", "OP1", "OnePlus", "PHK110", "Android 15 (SDK 35)"))
    local = {
        "stale": True, "sampled_at": time.time() - 5 * 3600,
        "devices": [{"serial": "HN1", "transport": "adb", "online": True, "brand": "HONOR", "model": "AAP-AN00", "os": "Android 16 (SDK 36)", "root": False}],
    }
    registered = (("HONOR", "HN1", True), ("HUAWEI", "HD1", True), ("REDMAGIC", "retired-RM1", False))
    scopes = {
        "schema": "phonefarm/device-scopes@1", "registry_revision": 3, "unknown": False, "queue_waiting": False,
        "global": {"status": "clear", "error": None},
        "devices": [{"device_id": d, "aliases": [a], "status": "clear", "error": None} for d, a, _ in registered],
    }
    registry = {
        "schema": "phonefarm/device-registry@1", "revision": 3, "updated_at": "2026-11-06T00:00:00Z",
        "devices": [{"device_id": d, "label": d, "aliases": [a], "enabled": on} for d, a, on in registered],
    }
    for patch in (
        mock.patch.object(self.jobs.fleet, "snapshot", return_value=local),
        mock.patch.object(self.jobs.leases, "snapshot", return_value={"status": "clear", "error": None, "device_scopes": scopes}),
        mock.patch("device_registry.DeviceRegistry.read", return_value=registry),
    ):
        patch.start()
        self.addCleanup(patch.stop)
    self.assertEqual(self.cli("POST", "/agents", {"name": "agent-a", "tags": ["glm", "zone:华为蓝区"]})[0], 201)
    self.assertEqual(self.cli("POST", "/agents", {"name": "agent-b", "tags": ["zone:公网"]})[0], 201)
