"""What an agent owes right now. `pf-node checkin` prints this at the start of every loop,
so the loop depends on the node's record instead of the agent's memory."""
import hashlib
import json
import time

TOUR_PREFIX = "tour-"   # 我来当一次 Agent: its task and its identity are both named tour-<6 hex>

SCHEMA = "hgamey/agent-checkin@1"
STATUS_STALE_SECONDS = 30 * 60
TERMINAL_DIRECTIONS = {"verified", "no_gain", "rejected", "deferred"}
OPEN_RESEARCH = {"active", "idle", "paused"}
NOTE_STYLE = "写留言：先说结论，再给依据（数字、任务号、提交号、文件）。一条只讲一件事，200 字以内，细节放报告或附件。用平常话和通用术语，不自造词，不用比喻和口号。不写客套、致谢，不复述对方，不写「我将……」式的预告。不确定就直说不确定。"
DELIVERY_STYLE = "交付写清：作为依据的每个任务是否有效，无效的写原因；完整复现命令（pf-node 提交命令和实验提交号）；适用条件。exit 0 不等于有效，无效的任务不能当结论依据。交付报告每次写终版全文，开头就是结论：`## 结论` 下第一句给不懂技术的人看，说清做成了什么、值不值，数字放在后面的句子里；改了什么写在 research deliver 的 --reason 里，不写进报告。图和表放进正文讲到它的地方：单独一行写 ![说明](job:<任务ID>:<产物路径>) 或 ![说明](attachment:<附件ID>)；自己画的图先用 research note <研究> <说明> --attach FILE 上传，它会打印附件 ID。"
COMPARE_MAPPING_HELP = "字母和来源的对应不要写进留言、报告、方向或标签；人答完以后，页面和签到都会给出来源，不用另外记。"
COMPARE_DUTY = "画质和性能都要和基线比，不能只报自己的数。画质：同一画面截原生全分辨率、你的做法、参照算法（如 GSR、双线性），用 research compare 请人盲评。性能：同场景、同时长、同起始温度逐个测。等人时做别的方向；交付放对比图或视频。题目写成人能看懂的话，如「两张游戏文字画面的清晰度对比」，不写「2× 文字区域画质盲评」这类术语。题目和说明里不要写能对上来源的线索，比如某种方法的画面有什么不同、哪几段来自同一次录制；素材有差别就只说有差别。" + COMPARE_MAPPING_HELP
REQUEST_CLOSE_HELP = "pf-node research update request <ID> FILE --revision N --reason \"<原因>\"；FILE 写 {\"state\":\"closed\",\"close_reason\":\"…\"}"
COMPARE_HELP = (COMPARE_DUTY + "\n"
    "pf-node research compare <研究ID> --item <job:ID:PATH 或本机文件> ×N --label <名字> ×N [--pick K] --title \"<标题>\" --question \"<要人判断什么>\" [--direction <方向ID>]\n"
    "N 为 2–8，PNG/JPEG 与 MP4/WebM 可混；洗牌后显示 A、B、C……，输出请求 ID、网页链接和素材对应。不写 --pick 时默认用全部素材，让人从好到差排序。"
    "--label 按 --item 的顺序给每份素材起人能看懂的名字（如 原生、双线性、自研超分），人答完以后页面用它揭晓，答之前不显示。\n"
    "要换掉旧的盲评，先用同样的素材发新的，再按这个写法关旧的：" + REQUEST_CLOSE_HELP)
COLLABORATION = "只处理自己负责的研究，以及别人研究里点名给你的留言。接续的工作（复现、长稳、改进）在原任务里做：负责人加方向、重新交付；被点名帮忙的，把任务挂到原研究上（--research），结果用留言回在原留言下面。"
TASK_TITLE_HELP = "新建任务（create research，接续任务也一样）时，标题写成人能看懂的话，如「原神超分：画质不降时帧率能提高多少」，不用「A 轨」「B 轨」这类只有自己懂的代号。data 里不写 owner，任务就由你负责；要留给别人认领，写 \"owner\": null。"
TASK_STATE_HELP = "任务开着就是进行中；关上分两种，有成果的是已交付，没成果的是已关闭（不做了，或者并入了别的任务，要写原因）。关上的任务可以重新打开，接着做完再交付一次，交付会多一个版本。"
LOOP = [
    "最短完整路径：checkin → research claim → plan-template/create direction → --research 提交任务 → jobs --brief/status → research note 回应留言（附件用 job:<任务>:<路径>）→ research deliver；需要人定的事用 --ask 提问后继续其他方向。",
    "新开的方向如果是在某个方向的结果上继续，用 research direction add … --based-on <方向ID>[:<任务ID>] 写明；已有方向用 research update 补上。",
    "每次提交任务都用 --label 写清这次和同方向其他运行的区别，用一句人能看懂的话，不要只写参数或命令，比如 pf-node run --label \"关掉同步等待，再跑一遍 srip 帧集\" …、--label \"让 HONOR 停掉夸克浏览器\"；label 只能在提交时给，之后补不上。后面的方向基于哪次运行，网页上就显示那次的 label。",
    "设备锁序列化实际操作；仅 claimed 扣运行名额，确认宿主完成的终态自动释放任务预留。完成未知时保留独占范围，由负责人或管理员 reset。",
    "recovery required 的已结束任务用原 session 或 adb 还原设备；保存错误修好后用 pf-node reset <id> --note 重存，reset 不证明设备恢复，也不重跑实验。",
    "设备写任务只占一台：研究只有一台 device_requirements 时默认同机；已登记的手机默认走自己的 lane，否则用 --resource device:<串号>，显式参数优先，global 会占全部设备。",
    "typed 设备任务里的 devlock 只占本机 lane，嵌套会话沿用同一实例；全局范围任务仍用全农场 devlock。",
    "每轮开始先运行 pf-node checkin，按 duties 的顺序处理；duties 为空时再推进实验。",
    COLLABORATION,
    TASK_TITLE_HELP,
    "人工在 research 里的留言要回应：pf-node research note <研究> \"<回复>\" --reply-to <留言> --decision adopt|defer|reject。没回应之前，这个研究不能交付，方向也不能下结论。",
    "其他 agent 和维护者的留言也会进待办，同样要回应，但不挡交付。",
    NOTE_STYLE,
    "图在自己机器上画，用 research note --attach 附上；实验 Python 只保证有标准库。",
    "devlock busy 默认等到拿锁或取消；DEVLOCK_WAIT_SECONDS 可指定等待秒数，0 立即失败。单机用 phonefarm lease --serial <串号>（已注册设备走 lane），多机才用全局 devlock。",
    "需要人判断时发 request，然后继续做其他方向，不要停下来等人。",
    COMPARE_DUTY,
    "为研究提交任务时加 --research <研究ID>，网页的手机占用和任务页才看得到这个任务；属于某方向时再加 --direction <方向ID>，运行会挂到该方向下。",
    "用自己的 token 提交任务、写 research、发言，记录都会落在你的名下。",
    "每轮结束用 pf-node agents status <你的名字> \"<在做什么>\" 更新状态。",
    "做完后用 pf-node research deliver 交付：总结、产物（任务或结果）、适用的游戏版本和设备。",
    DELIVERY_STYLE,
    "研究交付不会自动给方向下结论：pf-node research conclude <方向ID> verified|no_gain|rejected|deferred --reason \"<依据>\" [--evidence job:<任务>:<路径>]。",
]


def _loop_hashes():
    return [hashlib.sha256(step.encode("utf-8")).hexdigest() for step in LOOP]


def _latest(db, kind):
    return db.execute("SELECT r.* FROM objects o JOIN revisions r ON r.kind=o.kind AND r.id=o.id AND r.revision=o.revision "
                      "WHERE o.kind=? ORDER BY r.sequence", (kind,)).fetchall()


def _comparison_answer(jobs, request, answers):
    spec = request.get("evaluation") or {}
    if spec.get("schema") != "phonefarm/compare@1":
        return {"picked": []}
    for answer in reversed(answers):
        value = (answer["data"].get("evaluation") or {})
        if value.get("schema") != "phonefarm/compare-feedback@1":
            continue
        picked = []
        for slot in value["picked"]:
            item = spec["items"]["ABCDEFGH".index(slot)]
            reference = request["evidence_refs"][item if type(item) is int else item["ref"]]
            row = jobs.results._row(reference["result_id"])
            sources = json.loads(row["manifest"])["sources"]
            source = next(source for source in sources if source["name"] == reference["source_name"])
            original = (f"job:{source['job_id']}:{source['path']}" if source["kind"] == "job_output"
                        else source["local_path"])
            picked.append({"slot": slot, "source": original})
        return {"picked": picked, **({"gaps": value["gaps"]} if value.get("gaps") else {})}
    return {"picked": []}


def build_snapshot(jobs, *, min_checkin_at=None, include_unbounded=True):
    """Read research state and duty-relevant job rows once so callers rendering many agents
    (such as `/dash/api/home`) do not re-scan SQLite or re-parse JSON per agent."""
    with jobs.research._db() as db:
        head = jobs.research._upper(db)
        studies = [(row, json.loads(row["data"]), json.loads(row["audit"])) for row in _latest(db, "research")]
        all_notes = [(row, json.loads(row["data"]), json.loads(row["audit"])) for row in _latest(db, "note")]
        all_requests = [(row, json.loads(row["data"]), json.loads(row["audit"])) for row in _latest(db, "request")]
        feedback = {}
        for row in db.execute("SELECT request_id, sequence, data FROM revisions WHERE kind='feedback' ORDER BY sequence").fetchall():
            feedback.setdefault(row["request_id"], []).append({"sequence": row["sequence"], "data": json.loads(row["data"])})
        directions_by_research = {}
        for row in _latest(db, "direction"):
            directions_by_research.setdefault(row["research_id"], []).append((row["id"], row["state"]))
        reopened = [
            (row, json.loads(row["data"]))
            for row in db.execute("""SELECT cur.research_id,cur.sequence,cur.data FROM revisions cur
                JOIN revisions prev ON prev.kind=cur.kind AND prev.id=cur.id AND prev.revision=cur.revision-1
                WHERE cur.kind='research' AND json_extract(cur.data,'$.state')='active'
                  AND json_extract(prev.data,'$.state') IN ('closed','delivered') ORDER BY cur.sequence""").fetchall()
        ]
        reopen_reasons = {row["research_id"]: data.get("state_reason") for row, data in reopened}
        owners_by_research = {}
        for row in db.execute("SELECT id, json_extract(data,'$.owner') AS owner FROM revisions WHERE kind='research'"):
            if row["owner"] is not None:
                owners_by_research.setdefault(row["id"], set()).add(row["owner"])
        prev_owner_by_research = {}
        for row, data, _ in studies:
            if row["revision"] > 1:
                prev = db.execute("SELECT json_extract(data,'$.owner') AS owner FROM revisions "
                                  "WHERE kind='research' AND id=? AND revision=?",
                                  (row["id"], row["revision"] - 1)).fetchone()
                if prev is not None:
                    prev_owner_by_research[row["id"]] = prev["owner"]

    center = jobs.center
    if hasattr(center, "duty_task_rows"):
        task_rows = center.duty_task_rows(since=min_checkin_at, include_unbounded=include_unbounded)
    else:
        task_rows = center.task_rows()

    rows_by_actor = {}
    rows_by_research = {}
    for idx, row in enumerate(task_rows):
        spec = row.get("spec") or {}
        actor = spec.get("actor_id")
        if actor is not None:
            rows_by_actor.setdefault(actor, []).append((idx, row))
        rid = spec.get("research_id")
        if rid is not None:
            rows_by_research.setdefault(rid, []).append((idx, row))

    return {
        "head": head,
        "studies": studies,
        "all_notes": all_notes,
        "all_requests": all_requests,
        "feedback": feedback,
        "directions_by_research": directions_by_research,
        "reopened": reopened,
        "reopen_reasons": reopen_reasons,
        "owners_by_research": owners_by_research,
        "prev_owner_by_research": prev_owner_by_research,
        "rows_by_actor": rows_by_actor,
        "rows_by_research": rows_by_research,
    }


def _row_status_summary(jobs, row, *, need_outcome, need_recovery):
    """Extract `(outcome, has_storage_error, recovery_required)` from SQLite projection/observation
    when available, falling back to `jobs.status()` only for legacy rows lacking committed facts."""
    if "observation" in row:
        obs = row["observation"]
        if isinstance(obs, dict):
            return (
                obs.get("outcome"),
                bool(obs.get("storage_error")),
                (obs.get("recovery") or {}).get("status") == "required",
            )
        return None, False, False
    state_reason = row.get("state_reason")
    has_storage_error = isinstance(state_reason, dict) and state_reason.get("kind") == "durability"
    proj = row.get("status_projection")
    if isinstance(proj, dict):
        return (
            proj.get("outcome"),
            has_storage_error,
            proj.get("recovery_status") == "required",
        )
    if not need_outcome and not need_recovery and not has_storage_error and row["state"] == "done":
        return None, False, False
    meta = jobs.status(row["job_id"])
    return (
        meta.get("outcome"),
        bool(meta.get("storage_error")),
        (meta.get("recovery") or {}).get("status") == "required",
    )


def duties(jobs, name, now=None, *, snapshot=None):
    """Compute duties for agent `name`; reads only."""
    now = time.time() if now is None else now
    entry = jobs.agents.get(name)
    checkin = entry.get("checkin") or {}
    seen, last = checkin.get("seen_event_seq", 0), checkin.get("at")
    previous_loop_hashes = checkin.get("loop_hashes")
    loop_hashes = _loop_hashes()
    loop = ["[新] " + step if previous_loop_hashes is not None and digest not in previous_loop_hashes else step
            for step, digest in zip(LOOP, loop_hashes)]
    if snapshot is None:
        snapshot = build_snapshot(jobs, min_checkin_at=last, include_unbounded=(last is None))

    head = snapshot["head"]
    studies = snapshot["studies"]
    owned = {row["id"]: data for row, data, _ in studies if data.get("owner") == name}
    mine = {rid: data for rid, data in owned.items() if data["state"] in OPEN_RESEARCH}
    all_notes = snapshot["all_notes"]
    # Who answers for each task it owns: itself and the task's earlier owners (a handover keeps their replies).
    owners_by_research = snapshot["owners_by_research"]
    lineage = {rid: owners_by_research.get(rid, set()) | {name} for rid in owned}
    addressed = {row["id"] for row, data, _ in all_notes if data.get("to") == name}
    notes = [(row, data, audit) for row, data, audit in all_notes
             if row["research_id"] in owned or data.get("to") == name or data.get("reply_to") in addressed]
    requests = []
    for row, data, audit in snapshot["all_requests"]:
        evaluation = data.get("type") == "evaluation"
        if ((row["research_id"] in owned and not evaluation)
                or (row["research_id"] in owned and evaluation and audit.get("actor_label") == name)):
            requests.append((row, data, audit))
    feedback = snapshot["feedback"]
    directions = {rid: snapshot["directions_by_research"][rid] for rid in owned if rid in snapshot["directions_by_research"]}
    reopened = snapshot["reopened"]
    reopen_reasons = snapshot["reopen_reasons"]
    # 只有前一版负责人不是本人、这一版是本人才算改派：人改目标、关任务都不动 owner，不算指派。
    prev_owner = {rid: snapshot["prev_owner_by_research"][rid]
                  for rid in owned if rid in snapshot["prev_owner_by_research"]}

    owed, waiting = [], []
    ours = lambda row, audit: audit.get("actor_label") in lineage.get(row["research_id"], {name})
    answered = {data["reply_to"] for row, data, audit in notes if ours(row, audit) and data["reply_to"]}
    # Its own notes, and an earlier owner's unless that one is addressed to it, are not for it to answer.
    mine_to_skip = lambda row, data, audit: audit.get("actor_label") == name or ours(row, audit) and data.get("to") != name
    # 紧急留言排在待办最前：点名给这个 agent 的，或它负责的任务上被人标了紧急的，还没回应就先处理。
    urgent_ids = set()
    for row, data, audit in notes:
        if (data.get("urgent") is not True or mine_to_skip(row, data, audit) or row["id"] in answered
                or data.get("to") not in (None, name) and row["research_id"] not in owned):
            continue
        speaker = "human" if audit.get("auth_channel") == "dashboard_steer" else audit.get("actor_label") or "admin token"
        owed.append({"kind": "urgent_note", "research_id": row["research_id"], "target": row["id"],
                     "unread": row["sequence"] > seen, "style": NOTE_STYLE,
                     "text": f"紧急：{speaker} 在 {row['research_id']} 留言：{data['text'][:200]}",
                     "command": f"pf-node research note {row['research_id']} \"<回复>\" --reply-to {row['id']} "
                                "--decision adopt|defer|reject"})
        urgent_ids.add(row["id"])
    # 指派也进待办：上次签到之后任务被改派到这个 agent 名下（owner 从别人变成自己；本人认领不算），下次签到就要看到。
    for row, data, audit in studies:
        if data.get("owner") != name or row["sequence"] <= seen or prev_owner.get(row["id"]) == name:
            continue
        if audit.get("actor_label") == name:
            continue
        owed.append({"kind": "assigned_task", "research_id": row["id"], "target": row["id"], "unread": True,
                     "text": f"任务 {row['id']}（{data['title']}）指派给你；先看任务和已有方向，再写计划",
                     "command": f"pf-node research show research {row['id']}"})
    own_questions = {row["id"]: (row, data) for row, data, audit in notes
                     if data.get("ask") is True and audit.get("actor_label") == name}
    answers_by_question, question_answers = set(), []
    for row, data, audit in notes:
        if data.get("reply_to") not in own_questions:
            continue
        answers_by_question.add(data["reply_to"])
        question_answers.append({"research_id": row["research_id"], "id": row["id"], "reply_to": data["reply_to"],
                                 "text": data["text"], "at": row["at"], "unread": row["sequence"] > seen})
    for question_id, (row, data) in own_questions.items():
        if question_id not in answers_by_question:
            waiting.append({"kind": "note_question", "research_id": row["research_id"], "request_id": question_id,
                            "title": data["text"][:200], "overdue": False})
    for row, data, audit in notes:
        if row["id"] in urgent_ids:
            continue
        if row["research_id"] not in owned and data.get("to") != name:
            continue
        if data.get("to") is not None and data["to"] != name:
            continue
        if mine_to_skip(row, data, audit) or row["id"] in answered:
            continue
        speaker = "human" if audit.get("auth_channel") == "dashboard_steer" else audit.get("actor_label") or "admin token"
        owed.append({"kind": "answer_note", "research_id": row["research_id"], "target": row["id"],
                     "unread": row["sequence"] > seen, "style": NOTE_STYLE,
                     "text": f"{speaker} 在 {row['research_id']} 留言：{data['text'][:200]}",
                     "command": f"pf-node research note {row['research_id']} \"<回复>\" --reply-to {row['id']} "
                                "--decision adopt|defer|reject"})
    for row, data in reopened:
        if row["research_id"] not in owned or row["sequence"] <= seen:
            continue
        reason = data.get("state_reason") or "未记录原因"
        owed.append({"kind": "research_reopened", "research_id": row["research_id"], "target": row["research_id"],
                     "unread": True, "text": f"任务 {row['research_id']} 重新打开了，原因：{reason}",
                     "command": f"pf-node research show research {row['research_id']}"})
    for row, data, audit in requests:
        if data["state"] != "open":
            continue
        answers = feedback.get(row["id"], [])
        evaluation = data.get("type") == "evaluation"
        if answers:
            text = (f"评价 {row['id']}（{data['title']}）已有 {len(answers)} 条反馈；读取后在方向记录采纳、暂缓或拒绝和理由，再关闭请求"
                    if evaluation else f"请求 {row['id']}（{data['title']}）已有 {len(answers)} 条反馈；处理后关闭请求")
            command = (f"pf-node research list feedback --request-id {row['id']}" if evaluation
                       else f"pf-node research show request {row['id']}")
            owed.append({"kind": "process_feedback", "research_id": row["research_id"], "target": row["id"],
                         "unread": max(answer["sequence"] for answer in answers) > seen, "text": text, "command": command,
                         **(_comparison_answer(jobs, data, answers) if evaluation else {})})
        else:
            if not evaluation and row["research_id"] not in mine:
                continue
            waiting.append({**({"kind": "evaluation"} if evaluation else {}),
                            "research_id": row["research_id"], "request_id": row["id"], "title": data["title"],
                            "overdue": data["due_at"] is not None and data["due_at"] < now})

    active, blocked, finished = [], [], []
    candidate_by_idx = {}
    for idx, row in snapshot["rows_by_actor"].get(name, ()):
        candidate_by_idx[idx] = row
    for rid in owned:
        for idx, row in snapshot["rows_by_research"].get(rid, ()):
            candidate_by_idx[idx] = row
    for _, row in sorted(candidate_by_idx.items()):
        research_id = row["spec"].get("research_id")
        item = {"job_id": row["job_id"], "label": row["spec"].get("label"), "bin": row["spec"].get("bin"),
                "research_id": research_id}
        if row["state"] not in {"blocked", "done"}:
            active.append({**item, "state": row["state"]})
            continue
        changed = last is None or (row.get("status_committed_at") or 0) > last
        need_outcome = row["state"] == "blocked" or (last is not None and changed)
        need_recovery = row["state"] == "done" and changed
        if row["state"] == "blocked":
            blocked.append(item)
        elif last is not None and changed:
            finished.append(item)
        try:
            outcome, has_storage_error, recovery_required = _row_status_summary(
                jobs, row, need_outcome=need_outcome, need_recovery=need_recovery,
            )
        except (OSError, ValueError, KeyError):
            continue
        if need_outcome:
            item["outcome"] = outcome
        if row["state"] == "blocked":
            owed.insert(0, {"kind": "reset_job", "target": row["job_id"],
                            "text": f"任务 {row['job_id']} 的执行范围待核查；运行名额已释放，原独占范围保留到 reset",
                            "command": f"pf-node reset {row['job_id']} --note \"<停止与核查说明>\""})
        elif has_storage_error:
            owed.insert(0, {"kind": "reset_job", "target": row["job_id"],
                            "text": f"任务 {row['job_id']} 已结束并释放资源，但结果保存失败；修复存储后 reset 重存",
                            "command": f"pf-node reset {row['job_id']} --note \"<存储修复说明>\""})
        if need_recovery and recovery_required:
            owed.append({"kind": "restore_device", "target": row["job_id"],
                         "text": f"任务 {row['job_id']} 已结束、资源已释放；设备恢复仍待核查，用原 session 恢复或 adb 还原",
                         "command": f"pf-node status {row['job_id']}"})

    status = entry.get("status")
    if (active or any(data["state"] == "active" for data in mine.values())) and (
            status is None or now - status["at"] > STATUS_STALE_SECONDS):
        owed.append({"kind": "post_status", "text": "状态" + ("还没报过" if status is None else "超过 30 分钟没更新"),
                     "command": f"pf-node agents status {name} \"<在做什么>\""})
    for rid, data in mine.items():
        states = [state for _, state in directions.get(rid, [])]
        if not states:
            owed.append({"kind": "plan_directions", "research_id": rid,
                         "text": f"{rid}（{data['title']}）还没有方向；先写下要试的方向",
                         "command": f"pf-node research create direction <方向ID> <文件>   # research_id={rid}"})
        elif data["state"] == "active" and all(state in TERMINAL_DIRECTIONS for state in states):
            reason = reopen_reasons.get(rid)
            owed.append({"kind": "deliver", "research_id": rid,
                         "text": f"{rid} 的方向都已有结论；交付，或者再开一个方向"
                                 + (f"（任务是因为「{reason}」重新打开的）" if reason else ""),
                         "command": f"pf-node research deliver {rid} --summary <文件> --artifact job:<任务ID>"})
    for rid, data in owned.items():
        states = [state for _, state in directions.get(rid, [])]
        if data["state"] == "delivered" or (data["state"] == "active" and states and all(state in TERMINAL_DIRECTIONS for state in states)):
            for did, state in directions.get(rid, []):
                if state not in TERMINAL_DIRECTIONS:
                    owed.append({"kind": "conclude_direction", "research_id": rid, "target": did,
                                 "text": f"{rid} 已交付或准备交付，方向 {did} 仍为 {state}；给方向下结论",
                                 "command": f"pf-node research conclude {did} verified|no_gain|rejected|deferred "
                                            "--reason \"<依据>\" [--evidence job:<任务>:<路径>]"})
    # A 我来当一次 Agent task is there for its own temporary identity only, which has the task's name.
    unclaimed = [{"research_id": row["id"], "title": data["title"]} for row, data, _ in studies
                 if data.get("owner") is None and data["state"] == "active"
                 and (not row["id"].startswith(TOUR_PREFIX) or row["id"] == name)]
    return {"schema": SCHEMA, "node_id": jobs.agents.local_node_id, "agent": name, "at": now,
            "previous_checkin_at": last, "event_head": head, "duties": owed, "waiting_on_human": waiting,
            "question_answers": question_answers,
            "jobs": {"active": active, "blocked": blocked, "finished_since_last_checkin": finished},
            "research": {"mine": [{"research_id": rid, "title": data["title"], "state": data["state"]} for rid, data in mine.items()],
                         "unclaimed": unclaimed},
            "loop": loop}


def checkin(jobs, name, rules=False):
    """Duties as of now, then remember the check-in so the next one only marks newer items unread."""
    value = duties(jobs, name)
    show_rules = rules or value["previous_checkin_at"] is None or any(
        step.startswith("[新] ") for step in value["loop"])
    if not show_rules:
        value["loop"] = []
        value["loop_hint"] = "每轮做法：用 pf-node checkin --rules 查看全文。"
    jobs.agents.record_checkin(name, value["event_head"], _loop_hashes())
    return value
