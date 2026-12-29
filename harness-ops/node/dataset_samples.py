"""A dataset's sample pictures for the 数据集 page, taken from files it already has, so agents owe nothing new: a
low-res / high-res pair when there is one, else one picture. Only files on this center's disk are used: nothing is
fetched from another computer, and a dataset with none shows no sample.

Where they come from, in order:
1. the dataset's registered picture sources: a pair named as one (lr/low/低清 and hr/high/gt/native/高清), else the first;
2. a registered previews.json index of pictures named <frame>/<W>x<H>.<channel>[.detail].<ext>: its first frame at the
   smallest and the largest tier, one channel, the detail region when there is one;
3. the folder of a registered frame manifest (…/manifest.jsonl): its lr/ and hr/ folders when it has both, else its
   first picture. A simulated pairing keeps only the high-res frames, so it shows that one."""
import json
import os
import posixpath
import re
from urllib.parse import quote, urlencode

PICTURE = re.compile(r".+\.(png|jpe?g|webp)\Z", re.I)
LOW = re.compile(r"(?:^|[^a-z0-9])(?:lr|low|lowres|低清)(?:[^a-z0-9]|$)", re.I)
HIGH = re.compile(r"(?:^|[^a-z0-9])(?:hr|high|highres|gt|native|高清|原生)(?:[^a-z0-9]|$)", re.I)
LISTED = 200   # entries looked at in a frame folder
INDEX, INDEX_LIMIT = "previews.json", 4 << 20
SHOT = re.compile(r"(?:(.+?)\.)?(\d+)x(\d+)\.([A-Za-z0-9_-]+?)(\.detail)?\.(?:png|jpe?g|webp)\Z", re.I)
JOB_REF = re.compile(r"job:([0-9a-f]{12}):(.+)\Z")


def _output(jobs, jid, rel):
    """A job's output file on this center's disk, by its path in the job's outputs (None when it is not here)."""
    path = jobs.path(jid, "out", *rel.split("/"))
    return path if os.path.isfile(path) and not os.path.islink(path) else None


def _output_url(jid, rel):
    return f"/dash/api/jobs/{quote(jid)}/out?" + urlencode({"path": rel, "thumb": "1"})


def _first_picture(folder):
    try:
        names = sorted(os.listdir(folder))[:LISTED]
    except OSError:
        return None
    return next((name for name in names if PICTURE.match(name) and os.path.isfile(os.path.join(folder, name))), None)


def _registered(jobs, source):
    """(name, url) of a registered picture source this center holds, else None."""
    if source["kind"] == "job_output" and PICTURE.match(source.get("path") or ""):
        return (source["path"], _output_url(source["job_id"], source["path"])) if _output(jobs, source["job_id"], source["path"]) else None
    if source["kind"] == "attachment" and PICTURE.match(source.get("filename") or source["name"]):
        held = os.path.isfile(os.path.join(jobs.data_root, "_research", "attachments", source["attachment_id"]))
        return (source.get("filename") or source["name"], "/dash/api/research-attachments/" + quote(source["attachment_id"]) + "?thumb=1") if held else None
    return None


def _indexed(jobs, source):
    """[{label, url}] for the first frame of a previews.json index: its smallest and largest tier, both on this disk."""
    path = _output(jobs, source["job_id"], source["path"])
    try:
        if path is None or os.path.getsize(path) > INDEX_LIMIT:
            return []
        with open(path, "rb") as stream:
            index = json.load(stream)
    except (OSError, ValueError):
        return []
    if not isinstance(index, dict):
        return []
    directory, shots = posixpath.dirname(source["path"]), []
    for entry in index.get("files") if isinstance(index.get("files"), list) else []:
        ref = JOB_REF.match(entry) if isinstance(entry, str) else None
        jid, rel = (ref.group(1), ref.group(2)) if ref else (source["job_id"], posixpath.join(directory, str(entry)))
        parts = rel.split("/")
        found = SHOT.match(parts[-1])
        if found:
            frame = found.group(1) or (parts[-2] if len(parts) > 1 else "")
            shots.append((frame, found.group(4), bool(found.group(5)), int(found.group(2)), int(found.group(3)), jid, rel))
    if not shots:
        return []
    listed = [f.get("key") for f in index.get("frames") if isinstance(f, dict)] if isinstance(index.get("frames"), list) else []
    frame = next((key for key in listed if any(shot[0] == key for shot in shots)), shots[0][0])
    channels = [c for c in index.get("channels") if isinstance(c, str)] if isinstance(index.get("channels"), list) else []
    for channel in channels + [shot[1] for shot in shots]:
        for detail in (True, False):
            tiers = sorted((shot for shot in shots if shot[:3] == (frame, channel, detail)), key=lambda shot: shot[3:5])
            if len(tiers) > 1 and all(_output(jobs, shot[5], shot[6]) for shot in (tiers[0], tiers[-1])):
                return [{"label": f"{shot[4]}p", "url": _output_url(shot[5], shot[6]),
                         "original": {"frame": frame, "tier": f"{shot[3]}x{shot[4]}", "channel": channel}} for shot in (tiers[0], tiers[-1])]
    return []


def samples(jobs, rid):
    """[{label, url}] for result `rid`; url is a dashboard API path (the page adds the target binding)."""
    manifest = jobs.results.manifest(rid)
    sources = manifest["sources"]
    named = [found for found in (_registered(jobs, s) for s in sources) if found]
    if named:
        low = next((url for name, url in named if LOW.search(name)), None)
        high = next((url for name, url in named if HIGH.search(name) and url != low), None)
        if low and high:
            return [{"label": "低清", "url": low}, {"label": "高清", "url": high}]
        return [{"label": "样例", "url": named[0][1]}]
    for source in sources:
        if source["kind"] == "job_output" and posixpath.basename(source.get("path") or "") == INDEX:
            found = _indexed(jobs, source)
            if found:
                return found
    for source in sources:
        path = source.get("path") or ""
        if source["kind"] != "job_output" or os.path.basename(path) != "manifest.jsonl":
            continue
        directory = os.path.dirname(path)
        folder = os.path.dirname(jobs.path(source["job_id"], "out", *path.split("/")))
        if not os.path.isdir(folder):   # on another computer and never brought home
            continue
        join = lambda *parts: "/".join(p for p in parts if p)   # noqa: E731
        split = {}
        for side, names in (("低清", ("lr", "low")), ("高清", ("hr", "high"))):
            found = next((join(directory, name, picture) for name in names
                          for picture in [_first_picture(os.path.join(folder, name))] if picture), None)
            if found:
                split[side] = found
        if len(split) == 2:
            return [{"label": side, "url": _output_url(source["job_id"], split[side])} for side in ("低清", "高清")]
        found = _first_picture(folder)
        if found:
            simulated = (manifest.get("dataset") or {}).get("pairing") == "simulated"
            return [{"label": "高清原图" if simulated else "样例", "url": _output_url(source["job_id"], join(directory, found))}]
    return []
