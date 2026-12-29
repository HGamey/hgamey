---
name: hgamey-remote
version: "1.0.0"
layer: platform
summary_20zh: "远程授权设备会话、操控与诊断协议"
tags: [stage:remote-ops, os:android, scope:platform]
gates: []
description: 通过 HGamey 节点操作已授权的远程 Android 设备：显式绑定节点身份、取得持久会话，提交截图、点击、滑动、输入、按键和应用启停，以及 shell、安装、推文件、日志和诊断，并查询原请求结果。适用于本机与子节点的远程操作。研究目标与反馈接续可另用 hgamey-research。
---

# HGamey 远程设备操作

此入口使用当前 `node/pf-remote` 或同协议 MCP 工具。先确认用户授权的节点、设备和动作范围；安装 skill、持有令牌或动作不消耗模型 token，都不扩大授权。

## 显式选择节点

需要中心 URL、预期 `node_id` 和自己的 agent 凭据文件，与研究和任务使用同一个 token。没有 token 时向管理员拿邀请码，运行 `pf-node join`；不另签远控 token，不写入仓库或命令正文。

```bash
# NODE_URL、NODE_ID、AGENT_TOKEN_FILE 均来自本次明确选择的目标。
# 以下在 harness-ops checkout 中运行；不是某个生产节点的默认配置。
remote() {
  python3 node/pf-remote --url "$NODE_URL" --node-id "$NODE_ID" \
    --token-file "$AGENT_TOKEN_FILE" "$@"
}
remote node
remote devices
```

首次只读发现可用 `pf-remote --url … --token-file … node`；确认目标后保存其 ID，后续读写都带原 ID。URL、主机显示名或存储路径不是身份替代品。身份变化或缺少 `node.target-v1` 时停止写入，不接受新 ID 来绕过拒绝。当前 CLI 拒绝自动重定向，并发送 `X-Expected-Node-ID`；非 loopback 连接要求 HTTPS。显式环境变量 `PF_NODE_URL`、`PF_NODE_ID` 和 `PF_NODE_TOKEN_FILE` 也可使用，没有隐式生产 URL 或祖先目录凭据搜索。

`devices` 返回所有电脑的手机、持有者和能力；`serial` 是带执行电脑的 `node_id/raw_serial`，将这个完整值保存给后续动作使用。`raw_serial` 是原串号，不可拿它丢掉节点部分。还要检查 `capabilities.available`、设备动作列表及 `ownership: strong-lease-v1`。设备在目录中出现，不代表可取得租约。当前动作仅支持 Android/ADB；HDC 设备可能列出，但不支持此远程控制协议。

## 会话、动作与原 ID 续查

为每次新接管和新动作分配不同的 `request_id`，在发送前保存它与 URL、node ID、serial。ID 为 1–64 个 ASCII 字母、数字、点、下划线或连字符。接管 ID 后续称 `acquisition_id`；从接管结果保存 `session_id`。

```bash
remote acquire "$SERIAL" --request-id "$ACQUISITION_ID" --max-minutes 30
remote session "$SERIAL" --acquisition-id "$ACQUISITION_ID"

# 设备动作等原会话 ready 后再提交；starting 时可 release 取消等待。OUT_FILE 必须不存在。
remote action "$SERIAL" screenshot --session-id "$SESSION_ID" \
  --request-id "$SCREENSHOT_ID" --params '{"max_side":1280}' --out "$OUT_FILE"
remote receipt "$SERIAL" "$SCREENSHOT_ID" --session-id "$SESSION_ID"

# 仅当该截图仍具输入资格时，用原图像素提交一次点击。
remote action "$SERIAL" tap --session-id "$SESSION_ID" --request-id "$TAP_ID" \
  --frame-id "$SCREENSHOT_ID" --params '{"x":100,"y":200}'

# 用单独的动作 ID 取消等待或请求关闭，再查询原会话。
remote action "$SERIAL" release --session-id "$SESSION_ID" --request-id "$RELEASE_ID"
remote session "$SERIAL" --session-id "$SESSION_ID"
```

- 手机被占用时，`acquire` 返回 `starting` 并等待 PF 锁；不同手机可并行，同一手机的别名和全场锁仍互斥。保留原 ID 查询，等 `ready` 再提交设备动作；不想等时对该 `session_id` 发 `release`；还没有 session ID 时用 `remote action "$SERIAL" release --acquisition-id "$ACQUISITION_ID" --request-id "$RELEASE_ID"`。
- `accepted` / `started` 只表示待定；继续只读查询原 acquisition/session/request ID。截图尚未完成时，之后可用 `receipt … --out NEW_FILE` 获取已完成原件，不会重新截屏。
- 超时、断线、`unknown` 或 `recovery_required` 不证明动作未执行。保留原 ID，只读续查，不换 ID 重放。409 也不统一等于“别人占用”；按原会话与回执判断，不能绕过冲突抢占。
- `release` 在 `starting` 时终止等待，结束后不会再取得手机；在 `ready` 时先关闭新动作准入，此前已开始的一条有界动作可结束，其余未开始动作应为 `not_executed`。回执已接受不等于已释放，以会话 `phase: closed` 为准。
- 心跳 TTL 和最长时长在拿到锁后触发有序关闭。owner 退出会释放其 fd 锁；节点退出、owner 丢失或未决传输仍可能需要核验设备状态，按原 session／adb 恢复，不以锁已释放证明设备已还原。
- 正常关闭只证明该会话的命令已收束，不恢复应用/UI 状态。若状态保留 `original_outcome: unknown`，不能因人工退休后 `closed` 就改称原动作成功或未开始。

CLI 退出码：`0` 为正常返回，`1` 为拒绝/失败/未执行或输入错误，`3` 为仍待定，`4` 为未知或恢复所需。结合 JSON 的动作状态和会话 phase 判断，不把进程退出码替代设备恢复证据。

## 当前动作

动作都使用 `action SERIAL ACTION --session-id … --request-id … --params JSON`：

| ACTION | 参数 |
| --- | --- |
| `tap` | `frame_id`, `x`, `y` |
| `swipe` | `frame_id`, `x1`, `y1`, `x2`, `y2`, `ms`（默认 300，范围 1–10000） |
| `text` | `text`，1–1000 个非控制字符；实际输入支持仍取决于设备 |
| `key` | `key`，Android keycode 0–400，或服务端支持的按键名 |
| `screenshot` | `max_side`，默认 1280，范围 0–8192；0 请求原尺寸 PNG |
| `app_start` / `app_stop` | `package`；start 可带 `activity` |
| `shell` | `cmd`；`timeout_s` 默认 20，最多 120 秒 |
| `install` | `--file APK`，安装或替换（adb install -r） |
| `push` | `--file FILE`，`params.path` 指定设备目标路径 |
| `logcat` / `diagnostics` | 日志快照或只读诊断，参数见 CLI help |
| `renew` / `release` | `{}` |

`tap/swipe` 必须明确指定源截图：可用 `--frame-id` 或 `params.frame_id`，两处同时给出时必须相同。会话 descriptor 必须声明 `input_contract: frame-bound-v1`，且当前 `input_frame_id` 对应所选截图；节点总能力不能升级旧 owner。缺此合同的会话仍可读取原图和原回执，坐标 POST 返回 `input_contract_unavailable`，不能改用旧 raw API。

截图 `result` 保留 `frame_id`、`session_id`、`serial`、`captured_at` 和 `rotation`。原图尺寸是 `original_size` / `source_width` / `source_height`，`width/height` 是传输图尺寸；图片响应的 `X-Meta` 另含顶层 `size`。坐标用原图像素并须在图内，不能直接用预览像素或猜测旋转。方向未知（`rotation: null`）的图片可看但不能输入；截图须在会话的 `frame_max_age_seconds` 内，当前为 30 秒，重读图片或续期不刷新采集时间。开始截图或任何输入/应用动作会取消原图输入资格；下一次坐标动作需显式取得新截图。PF 在注入前再次核图像尺寸和方向，命令完成不证明应用已响应。

截图原件上限 8 MiB。安装上限 300 MiB，推文件上限 16 MiB；两者使用 HTTP PUT 上传到所选节点，在当前 owner 内执行，回执记录字节数和 sha256。MCP 的 install/push 分别使用 apk_base64/data_base64，仅适合 64 KiB 请求内的小文件；普通文件用 CLI 的 --file。uninstall/pull 尚无独立动作；shell 可运行设备端命令。未知结果只查原动作 ID，不自动截图或换 ID 重放。

## MCP、网页和进一步资料

`/remote/mcp` 使用同一个中心 agent token。工具包括 `hgremote_devices`、`hgremote_acquire`、`hgremote_status`，以及 `hgremote_` 前缀的上表动作。接管必须带 `request_id`；动作必须带 `serial`、`session_id`、`request_id`，tap/swipe 另须 `frame_id`。MCP 客户端也需固定 `X-Expected-Node-ID`、确认节点/动作能力并拒绝跨重定向转发凭据；不能满足这些条件时使用当前 CLI，不照搬旧的仅 Authorization 配置。

人可使用节点的 `/dash/control`。共享研究目标、方向、协助与反馈接续见可选的 [hgamey-research](../hgamey-research/SKILL.md)，无需把一次 UI 操作扩展成研究流程。

- [目标身份合同](https://github.com/HGamey/docs/blob/main/plans/2026-10-22-agent-platform/FLEET-TARGET.md)
- [远程所有权与恢复边界](https://github.com/HGamey/docs/blob/main/plans/2026-10-22-agent-platform/REMOTE-OWNERSHIP-REPAIR.md)
- [截图绑定输入合同](https://github.com/HGamey/docs/blob/main/plans/2026-10-22-agent-platform/CONTROL-FRAME.md)
- 精确参数以当前 `python3 node/pf-remote --help`、子命令 help 和实例返回能力为准；文档存在不代表该节点已部署对应版本。
