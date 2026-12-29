---
name: game-frame-capture
version: "1.0.0"
layer: platform
summary_20zh: "真机同帧多分辨率原生配对采集主流程"
tags: [stage:capture, scope:all-games, baseline:8ch]
gates: [G-RT1, G-RT2, G-RT3, G-RT4, G-RT10]
description: 在 HGamey 的真机上采同帧多分辨率原生配对数据：同一帧在 540/720/1080/1440 等档各重画一次，读回成品、光照、本色、深度、运动矢量、带界面的成品；分批量（每段一帧）和连拍（连续帧）两种，逐帧质检后用 release.py 发布登记。目前支持原神（红魔）和 Megacity（荣耀）。另附备选做法：游戏按某个分辨率真实运行时的原生序列帧。
---

# 游戏多档帧采集

完整操作手册见 docs 的 [11-data-collection.md](https://github.com/HGamey/docs/blob/main/guide/11-data-collection.md)（下文简称「手册」），本文只写主路、取舍，以及手册里没有的经验。

脚本都在 HGamey/experiments 的 `dataset/` 下，用 `pf-node --experiment <完整提交号> experiment dataset/<脚本>` 跑。推送后等 1 分钟中心镜像同步了再提交。

## 先读红线

手册「三、红线」逐条遵守，最要紧的几条：

- 不绕反作弊，不改客户端，不用私服，不用变速器。
- 画面出现检测、警告、封禁提示就停下报告。
- 协议、隐私弹窗不要替人点。
- 电池 ≤40 °C。
- 原神大批量采集要先得到负责人同意，验证用的小批量（每次 ≤3 局）可以直接做。

## 能拿到什么

每帧每档一组 raw，文件名是 `f<帧>_replay_<角色>_a<附件>_<W>x<H>.raw`：

| 通道 | 文件 | 格式 | 说明 |
|---|---|---|---|
| 成品 tone | `t_a0` | R8G8B8A8_UNORM | tonemap 之后、界面之前；原神不经过游戏的 TAA |
| 光照 light | `l_a0` | B10G11R11_UFLOAT | HDR |
| 本色 albedo | `g_a1` | R8G8B8A8_SRGB | G-buffer |
| 深度 depth | `g_a3` | D24_UNORM_S8，取低 24 位 | reverse-Z，越近值越大 |
| 运动矢量 mv | `v_a0` | A2R10G10B10 | 原神才有；解码和方向约定见手册 4.4b |
| 带界面 ui | `u_a0` | R8G8B8A8_UNORM | 本档成品加上按档重画的 HUD |

- `u_a0` 是顶行在前，其余都是底行在前，读出后要上下翻转。
- 游戏自己渲染尺寸那一档（原神红魔上是 2140×968）另有对照用的读回：
  - `T_a0`：游戏自己的成品；
  - `A_a0`：tonemap 的输入；
  - `L_a0`：游戏自己的光照。
- 每帧还有一份 `replay.json`，记录每个 draw 实际读了哪张图，以及没出文件的原因。

## 准备

1. `pf-node checkin`，然后认领研究 `gi-native-multires-20261125`。每次提交都带方向 `gray-rerender-native-multires` 和 `--resource device:<串号>`。串号用 `pf-node phones` 查。
2. 层文件 `libVkLayer_refknobs.so` 向管理员领取，先核对 sha256，再用 `--so <本机路径>` 传。层不在公开仓库，不要用平台自带的灰层跑多档重画。
3. 账号要已登录。登录、验证码、维护公告都要人来处理：在研究页 `research note --ask`，然后去做别的事。
4. 手机上不能有别人留下的层、knobs 和 wm size。脚本发现残留会拒绝开始，用 `dataset/phone_state.py <串号> --restore` 清掉。

## 原神：批量（每段一帧）

命令见手册 4.4。

- 每局 `--batch 6–10`，`--nav-seed` 每局都要不同。
- 换了层的版本后，第一局前两段用 `--tone-check 2` 做诊断（层没换就用 0）：游戏渲染尺寸那一档的 tonemap 读游戏自己的输入，成品必须和游戏的逐字节相同。不一致脚本会停批；诊断段不进数据集。
- `--heights` 默认 `540,720,1080,1440`，加 `2160` 就有 4K。
- 加 `--ui` 会多出 ui 通道。诊断段里原生档的 ui 按送显尺寸画，在设备上和同一帧送显比字节，结果写进 report 的 `ui_present`。
- 上一局结束就立刻提交下一局，不等降温；温度只记日志，不设上限。

## 原神：连拍（连续帧）

```
pf-node --experiment <提交> --research gi-native-multires-20261125 --direction gray-rerender-native-multires \
  --resource device:<串号> --max-runtime-seconds 2400 --timeout-action graceful --detach \
  experiment dataset/gi_replay.py <串号> --so libVkLayer_refknobs.so --beauty --beauty-stage full \
  --heights 540,1080 --burst 240 --burst-read tone,depth,mv --burst-check 4 \
  --fan --enter-timeout 240 --att-rule "" --nav-seed <S> --roam --revive --max-battery-c 99
```

- 角色站着不动，脚本在采集期间来回拖镜头，拖到采完为止。每帧都记送显时间 `present_ns` 和帧间隔 `interval_ns`；连拍会拖慢游戏，相邻帧的真实间隔要看这两个字段。
- 灰层会话结束、游戏关掉之后才拉回整段，会话后拉回比会话中快。拉回后在节点上写 `burst/burst_manifest.json`，带每帧每个文件的 sha256。
- `--burst-check K`：收尾后在节点上跑 `gi_mv_check --stride K`，结果写进 `burst/mv_check.json`。它检查三项：变形误差明显低于不变形；跨档一致；运动矢量是按档原生的。
- 电池到 `--max-battery-c` 时，层在这一帧收尾（err 记 `stopped_by_request`），已采的帧照常拉回。
- 加 `--ui` 同样带界面。
- 诊断连拍：加 `--knob framedump_beauty_tone_check=1 --knob framedump_burst_present=1`，每帧都做 tone-check 并读回送显，清单里逐帧记 `tone_identical` 和 `ui_present_identical`。这样的连拍只用来回归，不进数据集。

## 质检规则

细节见手册 4.6。

- `tone_check`：诊断帧，不收。
- `native_history`：光照读到了游戏上一帧留下的原生分辨率画面，不是本档的历史。
  - 批量：约四分之一的帧会这样，这些帧不收。
  - 连拍：层把本档上一帧自己重画的结果当历史（reads 里标 `tier_history`），所以每段只有首帧（以及中途断开后的第一帧）会标 `native_history`。这些帧保留，但要标出来。
- `replayed: false` 的光照 draw：这一帧不收。
- `light_reads_native_gbuffer`、`tonemap_reads_native_input`、`ui_reads_native_tonemap`：这一档读到了游戏原生分辨率的输入，整帧不出文件。偶发可以不管，连续出现就停下报告。
- `beauty_no_<步>`：这一段里没凑齐这一步的渲染，比如进门页、过场动画。记进 `batch.missed`，接着采。

## 界面（ui）能保证什么

- 能保证的：
  - 原生档带界面的画面和游戏实际送显逐字节相同。原神 60/60 帧（experiments #46），Megacity 也一样。
  - 其余各档是同一套布局的等比缩放：原神 9 个 HUD 元素在各档的外接框最多差 0.75 个本档像素，不带界面的部分和本档成品逐字节相同。
- 不能保证的：游戏真在那个分辨率运行时的样子。真机会重新排版，像素取整、安全区、长文字换行都可能不同。Megacity 和真实窗口对照过，固定布局的 HUD 差 1–2 像素，长文字会重新换行。
- 声明和局限要照这个口径写。

## 发布和登记

用 `dataset/release.py` 按 manifest → previews → plan →（大数据集逐个发图片包，再 link）→ result 的顺序做，它只读写本地文件，发布和登记命令由它打印出来，操作者执行。详见手册 4.7。

- 原神作业在 manifest 这一步顺带质检，结果写进 `release-qc.json`。
- report 里带 `ui` 时会发布 ui 通道。
- 结果 ID 登记后不能改，写错了就登记一个新 ID 去取代它。
- 帧号会在不同作业之间重复，一律用（作业 ID，帧号）作键。

## 成本和上限

原神连拍，一台红魔，每 100 帧：

| 档位 | 手机采集 | 拉回到节点 | 数据量 | 节点 sha | 节点 MV 检验（每 16 对查一对） |
|---|---|---|---|---|---|
| 两档 540/1080 | 4.3 s（约 23 fps） | 49 s | 3.9 GB | 9 s | 11 s |
| 四档 540–1440 | 8.2 s（约 12 fps） | 163 s | 10.8 GB | 24 s | 22 s |

- 每局另有约 2.5 分钟固定开销（启动、进世界、恢复）。拉回最慢，瓶颈是 USB，约 66–79 MB/s。
- 单段最长先卡在发热：四档从 34 °C 开拍，约 1450 帧到 40 °C；两档估计约 3500 帧。写盘（约 1–1.6 GB/s）和内存都没成为瓶颈。按手机剩余存储算，两档约能存 1 万帧。
- 四档 1200 帧约 130 GB，开拍前确认中心磁盘够。
- ui 每帧每档多一张 RGBA8。四档带 ui、每帧还读送显、开 tone-check 时实测 8.2 fps。
- token：脚本跑起来不耗 token。agent 编排一局（提交、看报告、质检、发布）约 1 万 token；长段折合每 100 帧不到 1 千。

## Megacity

不用账号、不联网，可以随意采。脚本是 `dataset/megacity_replay.py`，第一次要先用飞行截图生成界面参考文件。`--channels` 可选 `depth,hdr,tone,ui`，单帧和连拍都支持，命令见手册 4.2、4.3。

## 备选：原生序列帧（游戏按某个分辨率真实运行）

主路是同一帧按各档重画，适合超分配对。下面这些需求它给不了，才用这条旧路：

- 要的是游戏在某个分辨率下真实的样子：真实的 TAA、按那个分辨率重新排版的界面、长文字换行。
- 要 60 fps 实时、角色跑动的长序列。
- 游戏还没接入多档重画。

做法是 `wm size <短边>x<长边>` 改逻辑分辨率，冷启动游戏，用平台自带灰层的 framedump 和 framedump_att 在送显时读回：带界面的画面、tonemap 输出（不带界面）、深度、运动矢量。脚本是 `dataset/gi_capture.py`，跑动导航是 `dataset/gi_nav.py`，登记用 `dataset/gi_manifest.py`。

它的限制：

- 各档来自不同的会话，不是同一帧，不能直接当超分配对。
- 原神的交换链按约 1920×1080 的像素预算定，2K 拿不到。
- 1080p 全部附件连续不丢帧只有约 500 帧，写盘跟不上。
- 运动达标（真的在跑）的段只有约一半，要靠导航和剔段。

找 pass、导航、运动标准、每百帧耗时等完整步骤见这一节改写前的版本：[SKILL.md @ da99a4bd](https://github.com/HGamey/hgamey/blob/da99a4bd/harness-ops/skills/game-frame-capture/SKILL.md)。

## 已知的坑

- 红魔的游戏助手和游戏悬浮窗每次会话开头各崩一次（同一秒两个墓碑），属正常，不要停用它们。崩完它们可能抢一下前台，所以点击前先确认前台是游戏。
- 红魔上 logcat 是空的：排查看层写的 `summary.json`、`replay.json` 和作业 report。
- 不要自己设全局 `debug.vulkan.layers`，层只通过会话挂到游戏上。RenderDoc 挂到原神上会让游戏自己退出，不要去绕。
- 一局进不了世界（网络、资源更新）时，用同一个种子重试；连续三次失败就停下报告。
- 中心部署会打断正在跑的作业，收尾不会执行。之后用 `dataset/phone_state.py <串号> --restore --recover-job <作业>` 查现场并还原。
- `phonefarm <子命令> --help` 在某些子命令上会真的提交任务，查用法看源码。
- `pf-node out` 偶尔返回 409 或 502，重试即可。整个作业很大，只下需要的文件或子目录。
- 本机 shell 里不要用 `pkill -f`，它会把自己的 shell 也杀掉。
