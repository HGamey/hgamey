"""Local dashboard browser suite, including review captures and 304 telemetry.

Run with python3 harness-ops/node/tests/dash_e2e.py after installing Playwright
Chromium and Pillow. Uses a disposable node on loopback. For visual reviews set
MEDIA to a local previews.json frame directory (four resolutions with originals),
MEET to a local audit gallery. Otherwise use deterministic-size synthetic PNGs.
Set DASH_SHOTS to choose a directory for the artifacts outside the repository.
"""

import collections
import json
import os
import re
import shutil
import threading
import time
import traceback
from pathlib import Path
from unittest import mock
from urllib.parse import urlparse

from PIL import Image
from playwright.sync_api import sync_playwright
from test_all_phones import BLUE, AllPhonesTests
from test_command_direction_states import model
from test_core_flow_web_cli import VIEW
from test_dash_slim_pr2 import DashSlimPR2Tests, dataset_storage, redteam_signoff
from test_dataset_download import png


def populate(T):
    AllPhonesTests.fixture(T)
    # Keep the reachable simulated host alive across both viewports. The
    # disconnected host deliberately retains its one-hour-old reading.
    stop = threading.Event()

    def heartbeat():
        while not stop.wait(15):
            T.jobs.directory.report(BLUE)

    reporter = threading.Thread(target=heartbeat, daemon=True)
    reporter.start()
    T.addCleanup(reporter.join)
    T.addCleanup(stop.set)

    # Neither replica uses a real host. Both point at fresh temporary directories.
    targets = []
    for target in ("server-10t", "office-win"):
        (T.tmp / target).mkdir()
        targets.append(
            {
                "id": target,
                "name": target,
                "role": "replica",
                "kind": "directory",
                "modes": ["sync"],
                "layout": "dataset_tar",
                "path": str(T.tmp / target),
                "min_free_bytes": 0,
            }
        )
    cfg = T.tmp / "replicas.json"
    cfg.write_text(json.dumps({"schema": "hgamey/dataset-storage@1", "targets": targets}))
    # The HTTP handler already holds the service created by the test node.
    storage = T.jobs.dataset_storage
    storage.config_path = str(cfg)
    storage._targets = dataset_storage.load_storage_config(str(cfg))
    storage._by_id = {target["id"]: target for target in storage._targets}

    board = T.board
    board._command_model = mock.Mock(get=lambda **kwargs: model(time.time()))
    board.fails = collections.defaultdict(list)
    board._lan_plain = True
    board.goals = mock.Mock(list=list, harness_support=lambda: {"ok": False, "error": None})
    board.shot_dir = str(T.tmp / "screens")
    board.jobs_dir = str(T.jobs.dir)
    board.meeting_dir = str(T.tmp / "meeting")
    board.monitor.history = list
    devices = [
        {
            "serial": f"HV7T1280000{i}",
            "brand": b,
            "model": n,
            "online": True,
            "os": "Android 16",
            "state": "device",
            "battery": {"level_pct": 85 - i * 4, "temp_c": 32 + i},
            "thermal": {"soc_max_c": 35 + i},
            "installed_games": ["com.tencent.nrc"],
        }
        for i, (b, n) in enumerate([("OnePlus", "PLC110"), ("REDMAGIC", "NX809J"), ("HONOR", "AAP-AN00")])
    ]
    board.monitor.snapshot = lambda: {
        "devices": devices,
        "lock": {"status": "free"},
        "sampled_at": time.time(),
        "age_s": 0,
        "stale": False,
        "schema_version": 1,
    }
    T.jobs.fleet.snapshot.side_effect = board.monitor.snapshot
    # Use the same three local devices for discovery, registration and lease scopes.
    bindings = [{"device_id": d["brand"], "aliases": [d["serial"]]} for d in devices]
    registry = mock.patch(
        "device_registry.DeviceRegistry.read",
        return_value={
            "schema": "phonefarm/device-registry@1",
            "revision": 3,
            "updated_at": "2026-11-06T00:00:00Z",
            "devices": [dict(**b, label=b["device_id"], enabled=True) for b in bindings],
        },
    )
    registry.start()
    T.addCleanup(registry.stop)
    T.jobs.leases.snapshot.return_value["device_scopes"]["devices"] = [
        dict(**b, status="clear", error=None) for b in bindings
    ]
    board._tasks = lambda: [
        {
            "id": "item-" + str(i),
            "title": title,
            "owner": "QA",
            "state": "active" if i < 2 else "delivered",
            "jobs": [],
            "updated_at": time.time() - 260 * (i + 1),
        }
        for i, title in enumerate(("洛克王国 · 连续运镜核对", "原神 · 帧间位移", "异环 · 动态遮挡"))
    ]
    if os.getenv("MEET"):
        shutil.copytree(os.environ["MEET"], Path(board.meeting_dir) / "08-RedTeam-Audit-20261224")
    frames = sorted(Path(os.environ["MEDIA"]).glob("*/")) if os.getenv("MEDIA") else []
    if not os.getenv("MEET"):
        gallery = Path(board.meeting_dir) / "08-RedTeam-Audit-20261224"
        gallery.mkdir(parents=True)
        script = Path(__file__).resolve().parents[1] / "dash_static/meeting-tuesday.js"
        for file in re.findall(r"08-RedTeam-Audit-20261224/([\w.-]+)", script.read_text()):
            Image.effect_noise((900, 520), 60).convert("RGB").save(gallery / file)

    def make_media(i):
        jid = f"{i + 500:012x}"
        root = Path(T.jobs.path(jid, "out"))
        root.mkdir(exist_ok=True, parents=True)
        T.jobs._write_meta(jid, {"id": jid, "bin": "custom", "argv": ["capture"], "started": 1, "exit": 0})
        files = []
        doc = []
        labels = []
        for k in range(2):
            name = f"{jid[:8]}-{k + 1}"
            dest = root / name
            dest.mkdir()
            if frames:
                shutil.copyfile(frames[0] / "3168x1440.tonemapped.detail.png", dest / "crop.png")
            else:
                Image.effect_noise((320, 288), 80).convert("RGB").save(dest / "crop.png")
            tiers = {}
            for w, h in ((1188, 540), (1584, 720), (2376, 1080), (3168, 1440)):
                t = f"{w}x{h}"
                tiers[t] = {}
                for ch in ("tonemapped", "depth", "lit_hdr"):
                    for suffix in (".original", ""):
                        path = dest / f"{t}.{ch}{suffix}.png"
                        if frames:
                            shutil.copyfile(frames[(k + i) % len(frames)] / path.name, path)
                        elif suffix:
                            path.write_bytes(png((w, h), (33, 52, 82)))
                        else:
                            Image.effect_noise((640, 290), 80).convert("RGB").save(path)
                        rel = path.relative_to(root).as_posix()
                        if suffix:
                            tiers[t][ch] = {
                                "path": "job:" + jid + ":" + rel,
                                "bytes": path.stat().st_size,
                                "size": [w, h],
                                "format": "R8G8B8A8_UNORM",
                            }
                        else:
                            files.append(rel)
            labels.append({"key": name, "label": "第 " + str(k + 1) + " 帧"})
            doc.append({"job": jid, "name": name, "frame": k + 1, "tiers": tiers})
        if i == 3:
            doc[0].update(
                quality_pass=False,
                quality_flags=["occlusion"],
                quality_reason_zh="近景遮挡",
                quality_failed_gates=["G-RT9"],
            )
        (root / "previews.json").write_text(
            json.dumps({"files": files, "frames": labels, "channels": ["tonemapped", "depth", "lit_hdr"]})
        )
        (root / "dataset-manifest.json").write_text(
            json.dumps({"frames": doc, "missing_channels": {"ui_layer": "本批仅采集三维场景"}})
        )
        (root / "qa_report.json").write_text(json.dumps({"flagged": i == 3}))
        return jid

    media = [make_media(i) for i in range(4)]

    def register(i, name, game, device, status, version="v2", prev=None):
        jid = media[3 if status == "VETO" else (i // 6) % 3]
        rid = f"capture-{i:04}-compact"
        body = {
            "schema": "phonefarm/result@1",
            "result_id": rid,
            "title": name,
            "job_id": jid,
            "labels": {"game_id": game, "device": device},
            "origin": {"evidence_origin": "synthetic"},
            "limitations": ["fixture"],
            "sources": [
                {"name": n, "kind": "job_output", "job_id": jid, "path": p}
                for n, p in [
                    ("dataset-manifest", "dataset-manifest.json"),
                    ("previews", "previews.json"),
                    ("qa", "qa_report.json"),
                ]
            ],
            "dataset": {
                "name": name,
                "version": version,
                "pairing": "real",
                "frames": 2,
                "size_bytes": 120737241 + i * 51313,
                "capture_method": "GLES 连续帧"
                if game == "com.tencent.nrc" and i < 1048
                else ("GLES 1× 无 MSAA" if game == "com.tencent.nrc" else "战斗"),
                "purpose": "检查相邻帧的角色轮廓与远景细节，比较不同分辨率的原生边缘。",
            },
        }
        if prev:
            body["supersedes"] = prev
        code, val = T.cli("POST", "/results", body)
        assert code == 201, (code, val)
        if status:
            T.jobs.redteam_signoff.signoff(
                rid,
                {
                    "verdict": status,
                    "manifest_sha256": redteam_signoff.compute_manifest_sha256(T.jobs.results, rid),
                    "audit_git_commit": "2fa5cb4",
                    "gate_verdicts": {"G-RT1": "PASS", "G-RT9": "FAIL" if status == "VETO" else "PASS"},
                    "note": "前景遮挡" if status == "VETO" else "verified",
                },
                signer_actor="redteam-1",
            )
        return rid

    roco = ("com.tencent.nrc", "OnePlus PLC110 Android 16 GLES")
    games = [
        roco,
        ("com.miHoYo.Yuanshen", "REDMAGIC NX809J Android 16 Vulkan"),
        ("com.hottagames.yh.laohu", "HarmonyOS 4.3 Vulkan"),
        ("com.miHoYo.Yuanshen", "OpenHarmony 7.1 GLES"),
        ("com.hottagames.yh.laohu", "Android 16 Vulkan"),
        ("com.tencent.ig", "HarmonyOS 4.3 Vulkan"),
    ]
    titles = (
        "白崖石砌遗迹与潟湖峡湾 · 环绕漫游",
        "黄金沙滩与海岸遗迹断柱 · 沿岸追踪",
        "波罗斯海湾 · 帆船木栈桥与码头暮色",
        "古堡回廊 · 明暗交界与树影",
        "山麓营地 · 角色近景与植被遮挡",
    )
    count = 324
    old = [register(i, "历史采集 · " + str(i), *games[i % 6], None, "raw") for i in range(count - 1)]
    register(400, "传送门 · 战斗粒子", *games[1], "PASS", prev=old[:16])
    for i in range(80):
        register(i + 500, "待审场景 · " + str(i + 1), *games[i % 6], None)
    for i in range(12):
        register(i + 600, "山道遮挡复核 · " + str(i + 1), *games[i % 6], "VETO")
    v1 = register(900, titles[0], *roco, None, "v1")
    for i in reversed(range(66)):
        group = games[i % 6]
        title = titles[(i // 6) % 5] if i % 6 == 0 else ("林间光影与高速转向 · 战斗特效 " + str(i + 1))
        if i >= 30 and i % 6 == 0:
            title += " · " + str(i // 6)
        register(i + 1000, title, *group, "PASS", prev=v1 if i == 0 else (old[i * 16 : i * 16 + 16] or None))


routes = {
    "login": "/dash/login",
    "home": "/dash",
    "datasets": "/dash/datasets",
    "fleet": "/dash/fleet",
    "skills": "/dash/skills",
    "command": "/dash/command",
    "map": "/dash/command?view=map",
    "showcase": "/dash/showcase",
    "meeting": "/dash/meeting/",
    "requirements": "/dash/requirements",
}


def page(b, w, t, errors):
    p = b.new_page(viewport={"width": w, "height": 900 if w == 1440 else 844}, color_scheme=t)
    p.set_default_timeout(12000)
    p.on("console", lambda c: errors.append([p.url, c.text, c.location.get("url")]) if c.type == "error" else None)
    p.on("pageerror", lambda e: errors.append([p.url, e.stack]))
    p.on("response", lambda r: errors.append([r.status, r.url]) if r.status >= 400 else None)
    return p


def login(p):
    p.goto(base + "/nonexistent-page")
    assert p.url == base + "/dash/login", p.url
    p.goto(base + "/")
    assert "/dash/login" in p.url
    p.fill("[name=pw]", VIEW)
    p.press("[name=pw]", "Enter")
    p.wait_for_url(base + "/dash")
    p.wait_for_load_state("networkidle")
    r = p.request.get(base + "/dash/results?x=1", max_redirects=0)
    assert r.status == 302 and r.headers["location"] == "/dash/datasets?x=1", (r.status, r.headers)


def audit(p):
    return p.evaluate(r"""() => {
 const bad=[], boxes=[], broken=[], hits=[], modal=[...document.querySelectorAll('dialog:modal')].at(-1);
 const root=modal||document.body;
 if(document.documentElement.scrollWidth>document.documentElement.clientWidth)bad.push(['overflow',document.documentElement.scrollWidth]);
 for(const e of root.querySelectorAll('#ds-directory,#ds-canvas,.ds-version,.ds-detail [role=tabpanel]')) {
    if(e.clientWidth && e.scrollWidth>e.clientWidth)bad.push(['overflow',e.id||e.className,e.scrollWidth,e.clientWidth]);
 }
 if(modal && modal.id==='ds-drawer' && modal.scrollWidth>modal.clientWidth)bad.push(['drawer overflow',modal.scrollWidth]);
 const pinned=[...root.querySelectorAll(".shell-top,.ds-drawer-head,.m-topbar")].filter(e=>getComputedStyle(e).position==="sticky");
 const junk=/周二|审评|可选通道缺失说明待补|未提供|\bunknown\b|\b(PLC110|NX809J)\b[^\n]{0,32}\b\1\b|HV7T1280000\d/gi;
 for(const match of root.innerText.matchAll(junk)) bad.push(['copy',match[0]]);
 function clipped(e,r) {
    let {top:t,left:l,right:x,bottom:y}=r;
    l=Math.max(0,l);t=Math.max(0,t);x=Math.min(innerWidth,x);y=Math.min(innerHeight,y);
    for(let a=e;a && a!==root.parentNode;a=a.parentElement){
       const s=getComputedStyle(a);
       if(a.tagName==='DETAILS' && !a.open && !a.querySelector(':scope > summary')?.contains(e))return;
       if(s.display==='none'||s.visibility!=='visible'||+s.opacity<0.05||s.clipPath==='inset(50%)')return;
       if(s.display==='inline')continue;
       const b=a.getBoundingClientRect();
       if(s.overflowX!=='visible'){l=Math.max(l,b.left);x=Math.min(x,b.right)}
       if(s.overflowY!=='visible'){t=Math.max(t,b.top);y=Math.min(y,b.bottom)}
       if(s.position==='fixed') break;
    }
    for(const head of pinned)if(!head.contains(e)){const b=head.getBoundingClientRect();if(b.top<=1 && b.left<=l && b.right>=x)t=Math.max(t,b.bottom);}
    return x>l && y>t && {l,t,x,y};
 }
 for(const e of root.querySelectorAll('img'))if(e.getClientRects().length && !e.closest('[hidden]') && (!e.complete || !e.naturalWidth))broken.push(e.alt);
 const w=document.createTreeWalker(root,NodeFilter.SHOW_TEXT);
 while(w.nextNode()) {
   const n=w.currentNode,e=n.parentElement,txt=n.textContent.trim();
   if(!txt||!e||!e.checkVisibility({contentVisibilityAuto:true})||!e.getClientRects().length||e.closest('script,style,select'))continue;
   const r=document.createRange();r.setStart(n,n.textContent.indexOf(txt));r.setEnd(n,n.textContent.indexOf(txt)+txt.length);
   for(const b of r.getClientRects()){
      const box=clipped(e,b); if(!box)continue;
      const id=e.id||e.className?.baseVal||e.className||e.tagName;
      const label=txt.slice(0,29)+' @'+id;
      for(const a of boxes) {
        let dx=Math.min(a.x,box.x)-Math.max(a.l,box.l),dy=Math.min(a.y,box.y)-Math.max(a.t,box.t);
        if(a.node!==n && dx>2 && dy>3)hits.push([a.label,label,+dx.toFixed(1),+dy.toFixed(1)]);
      }
      boxes.push({...box,label,node:n});
   }
 }
 return {bad,hits,broken,textBoxes:boxes.length,images:root.querySelectorAll('img').length};
}""")


def loadimages(p):
    p.evaluate("""async()=>{const tick=()=>new Promise(r=>setTimeout(r,55));
 const stack=[...document.querySelectorAll('img')].filter(i=>i.getClientRects().length);
 const positions=new Map();
 for(const i of stack){
   if(i.complete && i.naturalWidth)continue;
   for(let e=i.parentElement;e;e=e.parentElement)if(!positions.has(e))positions.set(e,[e.scrollLeft,e.scrollTop]);
   i.scrollIntoView({behavior:'instant',block:'center'});await tick();
 }
 for(const [e,[x,y]] of positions)e.scrollTo({behavior:'instant',left:x,top:y});
 await Promise.race([Promise.allSettled(stack.map(i=>i.decode())),new Promise(r=>setTimeout(r,2500))]);}""")


def scan_scroll(p, report):
    """Sample each screenful, then restore the exact framing for review."""
    scroller = p.evaluate_handle("""() => document.querySelector('#ds-drawer[open]') ||
      document.querySelector('#ds-canvas') || document.scrollingElement""")
    try:
        pos, height, end = scroller.evaluate("e=>[e.scrollTop,e.clientHeight,e.scrollHeight-e.clientHeight]")
        if not height or end < 1:
            return
        step = max(1, int(height * 0.72))
        for y in range(step, end + step, step):
            scroller.evaluate(
                """async (e,y)=>{e.scrollTo({top:y,behavior:'instant'});
                await new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))}""",
                min(end, y),
            )
            more = audit(p)
            report["textBoxes"] += more["textBoxes"]
            for key in ("bad", "hits", "broken"):
                report[key].extend(item for item in more[key] if item not in report[key])
        scroller.evaluate(" (e,y)=>e.scrollTo({top:y,behavior:'instant'})", pos)
    finally:
        scroller.dispose()


def capture(p, name, errors, scan=True):
    p.wait_for_timeout(450)
    if scan:
        loadimages(p)
    p.wait_for_timeout(230)
    a = audit(p)
    p.screenshot(path=out / (name + ".png"), animations="disabled")
    if not p.locator("#zoom[open]").count():
        scan_scroll(p, a)
    print(
        name,
        a["textBoxes"],
        a["images"],
        " ".join(str((k, a[k][:8])) for k in ["bad", "hits", "broken"] if a[k]),
        flush=True,
    )
    if any(a[k] for k in ["bad", "hits", "broken"]):
        errors.append([name, a])
    return a


def matrix():
    errors = []
    report = {}
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        for w in [1440, 390]:
            for t in ["dark", "light"]:
                key = ("desktop" if w == 1440 else "mobile") + "_" + t
                p = page(b, w, t, errors)
                p.goto(base + "/")
                report[key + "_login"] = capture(p, key + "_login", errors)
                login(p)
                for route, path in list(routes.items())[1:]:
                    name = key + "_" + route
                    try:
                        p.goto(base + path, wait_until="domcontentloaded")
                        if route in ["command", "map", "showcase"]:
                            p.wait_for_selector(".chip" if route == "map" else "#title:not(:empty)")
                        elif route == "datasets":
                            p.wait_for_selector(".ds-sample img[src]")
                        elif route == "fleet":
                            p.wait_for_selector(".topology-host .phone-row")
                        elif route == "home":
                            p.wait_for_selector("#delivery-groups a img")
                            p.wait_for_selector('#kpi-fleet-val:has-text("4 / 5")')
                            p.wait_for_selector('#phones-more:has-text("4 / 5")')
                        elif route == "meeting":
                            p.wait_for_selector("#m-live-stamp[data-state=ok]")
                        elif route == "skills":
                            p.wait_for_selector("#tag-picks input")
                        p.wait_for_timeout(420)
                    except Exception as e:  # noqa: BLE001 - record all failed states and fail the run after capture
                        errors.append([name, str(e)[:200]])
                        print("ERROR", name, e)
                    report[name] = capture(p, name, errors)

                p.close()
        b.close()
    print("Total", len(report), "errors", len(errors), flush=True)
    (out / "matrix.json").write_text(json.dumps({"results": report, "errors": errors}, ensure_ascii=False, indent=2))
    for e in errors:
        print(str(e)[:280])
    assert not errors


errors = []
passes = []
timings = {}


def one(p, w, case):
    locate = p.locator
    click = p.click
    wait = p.wait_for_selector
    press = p.keyboard.press

    def shot(title, scan=True):
        capture(p, ("desktop" if w > 900 else "mobile") + "_dark_" + title, errors, scan)

    def go(route):
        p.goto(base + "/dash/" + route)

    def roco():
        if w >= 900:
            click(".level-os[data-system=Android] [data-game=洛克王国]")
        else:
            click("#ds-path .ds-root")
            click('.coverage-cell[aria-label^="Android 洛克王国"]')
        wait('.ds-version[data-result="capture-1000-compact"]')

    def esc():
        press("Escape")

    def tab(name):
        click("[data-filter-status=" + name + "]")

    def top():
        return locate("#ds-canvas").evaluate("e=>e.scrollTop")

    def pair():
        wait("#zoom .pixel-stage > div:nth-child(2) img")
        assert locate("#zoom img").evaluate_all("a=>a.map(i=>i.naturalHeight)") == [1440, 540]

    def checkreadonly(selector):
        assert locate(selector).count() > 0, selector
        a = locate(selector).evaluate_all("a=>a.filter(i=>!i.disabled).map(i=>i.outerHTML.slice(0,110))")
        assert not a, a

    if case == "navigation":
        go("datasets")
        wait(".ds-version")
        assert locate(".ds-filter-pill span").all_text_contents() == ["67", "12", "80", "324", "483"]
        assert not locate(".datasets-page details,#ds-drawer details").count()
        assert locate(".level-os").count() == 3 and locate(".level-game").count() == 12
        if w > 900:
            for i in range(3):
                locate(".level-os .system-label").nth(i).click()
                assert locate(".ds-column").count() == 1
                assert (
                    locate("#ds-path .ds-system").inner_text() in locate(".level-os .system-label").nth(i).inner_text()
                )
            click(".ds-overview")
        else:
            click("#ds-path .ds-root")
        assert locate(".coverage-cell").count() == 12
        click('.coverage-cell[aria-label^="Android PUBG"]')
        wait(".branch-note")
        roco()
        assert locate(".level-type").count() == 7
        click('.level-type:has-text("双目立体")')
        assert "双目立体" in locate(".branch-note").inner_text()
        click('.level-type:has-text("连续帧连拍")')
        assert locate(".ds-version").count() == 8
        y = locate("#ds-path").bounding_box()["y"]
        locate("#ds-canvas").evaluate("e=>e.scrollTo(0,e.scrollHeight)")
        p.wait_for_timeout(300)
        assert top() > 500 and locate("#ds-path").bounding_box()["y"] == y
        click("#ds-path .ds-game")
        assert top() == 0 and locate(".ds-version").count() == 11
        click("#ds-path .ds-system")
        assert locate(".ds-column").count() == 1
        click('.coverage-cell[aria-label^="Android 洛克王国"]')
        press("/")
        assert p.evaluate("document.activeElement.id") == "ds-search"
        p.fill("#ds-search", "林间光影")
        assert len(set(locate(".ds-tags .ds-system").all_inner_texts())) == 3
        assert locate(".ds-tags .ds-game").count() == locate(".ds-version").count()
        esc()
        assert not p.input_value("#ds-search")
        for s in ["pending", "archived", "all", "vetoed"]:
            tab(s)
            assert "?status=" + s in p.url
            assert locate(".ds-version").count() > 0
            if s != "all":
                assert not locate(".ds-version:not([data-status=" + s + "])").count()
        wait(".ds-version .ds-reason")
        shot("veto")
        locate(".ds-name").first.click()
        click("#channels-tab")
        wait(".frame-notes")
        assert "近景遮挡" in p.inner_text(".frame-notes")
        shot("annotations", False)
        p.reload()
        wait("#ds-drawer[open]")
        p.wait_for_load_state("networkidle")
        assert "?status=vetoed#result=" in p.url
        esc()
        tab("approved")
        press("/")
        p.fill("#ds-search", "白崖石砌")
        shot("search")
        go("datasets?evidence=1")
        wait("#open-register")
        assert "证据与比较" in p.inner_text("main")
    elif case == "drawer":
        go("datasets?status=approved")
        wait(".ds-version")
        roco()
        locate(".ds-open").nth(5).scroll_into_view_if_needed()
        before = top()
        assert before > 0
        locate(".ds-open").nth(5).click()
        wait("#ds-drawer[open]")
        p.wait_for_load_state("networkidle")
        esc()
        wait("#ds-drawer", state="hidden")
        assert abs(top() - before) <= 1, (top(), before)
        if w > 900:
            locate(".ds-open").nth(5).click()
            wait("#ds-drawer[open]")
            p.wait_for_timeout(440)
            p.mouse.click(30, 440)
            wait("#ds-drawer", state="hidden")
            assert abs(top() - before) <= 1
        locate(".ds-name").first.click()
        wait(".ds-pair-frame img")
        assert "#result=capture-1000-compact" in p.url, p.url
        assert locate("#ds-tabs button").count() == 3
        if w < 900:
            locate("#ds-drawer").evaluate("async e=>Promise.all(e.getAnimations().map(a=>a.finished))")
            assert locate("#ds-drawer").bounding_box()["width"] == 390
            shot("drawer", False)
        p.wait_for_load_state("networkidle")
        click('.ds-versions button:text-is("v1")')
        p.wait_for_load_state("networkidle")
        assert "#result=capture-0900-compact" in p.url
        click('.ds-versions button:text-is("v2")')
        wait(".originals select")
        p.select_option("[aria-label=选择原图帧]", index=1)
        p.select_option("[aria-label=原图通道]", "depth")
        click('.originals button:text-is("同区对照")')
        pair()
        assert "第 2 帧" in p.inner_text("#zoom-caption") and "深度" in p.inner_text("#zoom-caption")
        esc()
        click("#channels-tab")
        assert locate(".channel-list > div").count() >= 8
        click("#downloads-tab")
        wait(".ds-file pre")
        for name, expect in [("dataset-manifest.json", "frames"), ("qa_report.json", "flagged")]:
            click('#ds-downloads button:text-is("' + name + '")')
            wait('.ds-file pre:has-text("' + expect + '")')
        assert locate('#ds-downloads a[href*="download"]').count()
        for target in ("server-10t", "office-win"):
            wait('.ds-storage-row:has-text("' + target + '")')
        checkreadonly("#ds-downloads [data-write]")
        locate("#ds-drawer").evaluate("e=>e.scrollTo(0,0)")
        shot("download", False)
        click("[aria-label=关闭详情]")
        p.wait_for_url(base + "/dash/datasets?status=approved")
        wait("#ds-drawer", state="hidden")
        p.reload()
        wait(".ds-version")
        p.wait_for_load_state("networkidle")
        assert "?status=approved" in p.url and "#" not in p.url
    elif case == "zoom":
        go("datasets")
        wait(".ds-version")
        roco()
        orig = []
        p.on("request", lambda req: orig.append(req.url) if "/download?frame=" in req.url else None)
        wait(".ds-sample img[src]")
        locate(".ds-sample img").first.click()
        wait("#zoom-toggle:enabled")
        assert locate("#zoom img").evaluate("i=>i.naturalHeight") == 540
        esc()
        locate(".ds-compare").first.click()
        pair()
        assert len(orig) == 2, orig
        for name, selector, f in [
            ("zoom1", "#zoom-toggle", 1),
            ("zoom2", '[data-zoom="2"]', 2),
            ("zoom4", '[data-zoom="4"]', 4),
        ]:
            click(selector)
            assert locate("#zoom img").evaluate_all("a=>a.map(i=>i.offsetWidth)") == [3168 * f] * 2
            if f == 2:
                shot(name, False)
        locate(".pixel-stage>div").first.evaluate("e=>e.scrollTo(550,660)")
        p.wait_for_timeout(250)
        assert locate(".pixel-stage>div").last.evaluate("e=>[e.scrollLeft,e.scrollTop]") == [550, 660]
        esc()
        t = time.monotonic()
        locate(".ds-compare").first.click()
        pair()
        timings["second_open_" + str(w)] = round(1000 * (time.monotonic() - t), 1)
        assert len(orig) == 2
        click("#zoom-close")
    elif case == "fleet":
        go("fleet")
        wait(".topology-host .phone-row")
        assert locate("#fleet-access-note").is_visible()
        click("[data-layout-choice=list]")
        wait("#all-phones-list .phone-row")
        assert "5 台 · 4 台在线" in p.text_content("#all-phones-count")
        names = p.inner_text("#all-phones-list")
        assert "OnePlus Ace 5 Ultra" in names and "HV7T1280000" not in names
        shot("list")
        click("[data-layout-choice=tree]")
        wait(".topology-host .phone-row")
        click("#host-tools > summary")
        checkreadonly(
            "#zone-save, .st-zone-btn,#refresh-runtime,#tethering-relay-start,.tether-enable,.tether-disable,#invite-new,#save-entry"
        )
        assert locate(".st-zone-btn").count() > 0
        assert "HV7T1280000" not in p.inner_text("main")
    elif case == "skills":
        go("skills")
        wait("#tag-picks input")
        before = locate("#matched").inner_text()
        p.check('input[value="game:yh"]')
        assert locate("#matched").inner_text() != before
        p.check('input[value="mode:human-only"]')
        assert "人工操作" in p.inner_text("#match-status")
        assert locate("#active-gates a").count()
        locate("#active-gates a").first.click()
        wait("#gate-list > :target")
        click("#manual-link")
        wait("#human-fields")
        assert p.is_checked("input[value=human_only]") and p.is_disabled("#launch") and p.is_disabled("#burst")
        shot("manual")
    elif case == "command":
        go("command")
        wait('[data-channel="0"]')
        for n in range(8):
            click('[data-channel="' + str(n) + '"]')
            assert locate("[data-channel][aria-pressed=true]").get_attribute("data-channel") == str(n)
        click("#dots li:nth-child(2) button" if w < 900 and "/dash/command" in p.url else "#next")
        wait('#kicker:has-text("采集设备")')
        shot("devices")
        press("ArrowRight")
        wait('#kicker:has-text("通道覆盖")')
        press("End")
        wait('#kicker:has-text("门禁复核")')
        shot("gates")
        press("Home")
        click("#switch")
        assert "/dash/showcase" in p.url
        click("#dots li:nth-child(2) button" if w < 900 and "/dash/command" in p.url else "#next")
        wait('#kicker:has-text("采集设备")')
        click("#prev")
        wait('#kicker:has-text("交付总览")')
        click("#switch")
        assert "/dash/command" in p.url
    elif case == "map":
        go("command?view=map")
        wait(".chip")
        if w < 900:
            click("#rail-open")
        click("#rail-toggle")
        if w > 900:
            click("#rail-toggle")
        click("#b-wins")
        wait("#panel:not([hidden])")
        shot("wins")
        click("#panel-close")
        click("#b-fit")
        if w < 900:
            press("?")
        else:
            click("#b-help")
        wait("#help[open]")
        esc()
    elif case == "meeting":
        go("meeting/")
        wait("#m-live-stamp[data-state=ok]")
        assert "4 / 5" in p.inner_text("#m-kpi-fleet")
        assert "67" in p.inner_text("#m-kpi-approved") and "67" in p.inner_text("#m-live-gate")
        assert not re.search("53 套|60 套|2026-12-28", p.text_content("body"))
        click("#m-present")
        assert locate("#m-present").get_attribute("aria-pressed") == "true"
        shot("project")
        click("#m-present")
        click("#m-refresh")
        wait("#m-live-stamp[data-state=ok]")
        p.fill("#m-defect-search", "空间")
        assert 0 < locate("#m-defect-table tbody tr:visible").count() < 14
        locate("#m-gallery button").first.click()
        wait("#m-zoom:enabled")
        click("#m-zoom")
        click("#m-next")
        wait("#m-zoom:enabled")
        esc()
        go("meeting/tuesday")
        wait("#m-live-stamp[data-state=ok]")
    elif case == "cache":
        session = p.context.new_cdp_session(p)
        session.send("Network.enable")
        ids = {}
        req = {}
        res = {}
        session.on(
            "Network.requestWillBeSent",
            lambda ev: (
                ids.update({ev["requestId"]: urlparse(ev["request"]["url"]).path.split("/")[-1]})
                if "/api/datasets/" in ev["request"]["url"]
                else None
            ),
        )
        session.on(
            "Network.requestWillBeSentExtraInfo",
            lambda ev: req.update({ev["requestId"]: {k.lower(): v for k, v in ev["headers"].items()}}),
        )
        session.on("Network.responseReceivedExtraInfo", lambda ev: res.update({ev["requestId"]: ev["statusCode"]}))
        go("datasets")
        wait(".ds-sample img[src]")
        p.wait_for_load_state("networkidle")
        ids.clear()
        p.reload(wait_until="networkidle")
        wait(".ds-sample img[src]")
        cache = [(v, res.get(i), req.get(i, {}).get("if-none-match")) for i, v in ids.items()]
        print("cache", cache)
        timings["warm_reload"] = cache
        assert {"tree", "specs", "samples"} <= {v for v, c, h in cache if c == 304 and h}, cache
        for name in ("crop.png", "3168x1440.tonemapped.png"):
            path = base + "/dash/api/jobs/0000000001f4/out?path=00000000-1%2F" + name
            measures = []
            for suffix in ("", "&thumb=1", "&thumb=1"):
                t = time.monotonic()
                r = p.request.get(
                    path + suffix, headers={"X-Expected-Node-ID": p.evaluate("HGTarget.binding().node_id")}
                )
                assert r.ok, (r.status, r.text()[:120])
                measures.append([r.headers["content-type"], len(r.body()), round((time.monotonic() - t) * 1000, 2)])
            print(name, measures)
            timings[name] = measures
            assert measures[1][1] < measures[0][1] and measures[1][0] == "image/jpeg"


def run():
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        for w in (1440, 390):
            p = page(b, w, "dark", errors)
            login(p)
            for case in ["navigation", "drawer", "zoom", "fleet", "skills", "command", "map", "meeting", "cache"]:
                if w == 390 and case == "cache":
                    continue
                try:
                    print("start", case, w, flush=True)
                    one(p, w, case)
                    passes.append([case, w])
                except Exception as e:  # noqa: BLE001 - record all failed states and fail the run after capture
                    traceback.print_exc()
                    errors.append([case, w, str(e)[:400]])
                    p.screenshot(path=out / ("error_" + case + str(w) + ".png"))
            p.close()
        b.close()
    print("passes", passes, "timings", timings)
    (out / "interactions.json").write_text(
        json.dumps({"passes": passes, "errors": errors, "timings": timings}, ensure_ascii=False, indent=2)
    )
    for err in errors:
        print("ERR", str(err)[:220])
    assert not errors


def preview():
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        p = page(b, 1440, "dark", errors)
        login(p)

        def shot(name):
            capture(p, name, errors, "drawer" not in name)

        p.goto(base + "/dash/datasets", wait_until="networkidle")

        p.click(".level-os[data-system=Android] [data-game=洛克王国]")
        p.wait_for_selector(".ds-sample img")
        shot("01_desktop_dark_main")
        p.click(".shell-theme")
        shot("02_desktop_light_main")
        p.click(".shell-theme")
        p.locator(".ds-open").first.click()
        p.wait_for_selector(".ds-pair-frame img")
        shot("03_desktop_dark_drawer")
        p.keyboard.press("Escape")
        p.click(".ds-overview")
        shot("04_desktop_dark_overview")
        p.click('.coverage-cell[aria-label^="Android 洛克王国"]')
        p.set_viewport_size({"width": 390, "height": 844})
        shot("05_mobile_dark")

        p.close()
        b.close()
    assert not errors


if __name__ == "__main__":
    out = Path(os.environ.get("DASH_SHOTS", "/tmp/hgamey_fe_overhaul_e2e"))
    out.mkdir(exist_ok=True, parents=True)
    node = DashSlimPR2Tests()
    node.setUp()
    try:
        populate(node)
        base = f"http://{node.address[0]}:{node.address[1]}"
        assert re.fullmatch("http://127.0.0.1:[0-9]+", base)
        print("Loopback fixture ready", base, flush=True)
        matrix()
        run()
        preview()
    finally:
        node._drain_caches()
        node.doCleanups()
