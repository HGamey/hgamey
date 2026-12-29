---
name: gi-android-vulkan-capture
version: "1.1.0"
review_points:
  - 画质对照时在相同机位检查投影抖动、曝光与历史帧。
  - 切换抗锯齿前后，按档核对投影与逆矩阵是否仍然互逆。
  - 双目先检查零扰动基线，再对照左右眼视差和深度。
  - 战斗特效按连续帧查看，静帧容易漏掉短暂重影。
  - 自动开图先验证设备独占，再由短程控制执行路线，异常交给路线规划复核。
layer: game-platform
summary_20zh: "安卓Vulkan原神8通道标杆无糊连拍"
tags:
  - game:gi
  - os:android
  - api:vulkan
  - engine:unity
  - stage:capture
gates:
  - G-RT1
  - G-RT2
  - G-RT3
  - G-RT4
  - G-RT5
  - G-RT6
  - G-RT7
  - G-RT8
  - G-RT9
  - G-RT10
description: Android Vulkan 原神多分辨率原生重渲染标杆采集 Skill。覆盖加固灰层 1e4c1c7 TAA 截断、动态模糊关闭硬闸、8 通道全齐与独立透明 UI 层分离、0.00ms 同帧双目立体、单向长连拍运镜、非破坏性逐帧打标与温控避坑规范。
---

# Android Vulkan 原神 8 通道标杆采集规范

> 适用条件：Android Root 旗舰机 + Unity Vulkan 渲染后端 + 平台显式指定非默认加固灰层（如 `1e4c1c7`）。按标签匹配注入，不与 GLES/OpenHarmony 采集规范混用。

## 1. 源头硬闸与灰层基线（采集前必验）

1. **显式指定加固灰层**：始终通过 `--gray-layer <layer_id>`（基线 `1e4c1c7`）挂载，严禁修改平台默认灰层。`1e4c1c7` 提供三项源头保障：
   - 截断跨档/跨眼 TAA 时域历史读取，保证交付帧 `native_history = []`；
   - 按 `(height, is_pair_extra)` 严格隔离 `g_history` 生命周期；
   - 异常 knob 与立体位移零命中一律 fail-closed，绝不静默产假数据。
2. **动态模糊关闭硬闸**：开拍前自动校验游戏设置（`entryType=11, index=0`），动态模糊未关闭立即拒采（禁止绕过 `--allow-motion-blur`）。
3. **光照与时间校准**：外景优先晴昼强投影时段（游戏内 `09:30–15:30`）或高灯火对比夜景；避开黎明/薄暮低方差灰雾（易导致 `lap14 < 120` 触发 `G-RT9`）。

## 2. 8 通道全齐标杆与独立透明 UI 层

多档原生重渲染固定四档 `540,720,1080,1440`（`--heights 540,720,1080,1440`），同帧零时差输出全栈通道：

| 通道 | 格式与规范 | 关键门禁 |
| --- | --- | --- |
| `tonemapped` | 纯 RGB PNG，0 HUD / 0 悬浮文字 / 0 UID | `G-RT1`、`G-RT4`、`G-RT7` |
| `lit_hdr` | 线性 HDR 光照输出（按任务口径启用） | `G-RT3` |
| `depth` | 原生 Reverse-Z EXR，值域 `[0,1]`，零 NaN/Inf | `G-RT2` |
| `albedo` / `normal` / `material` | 纯 RGB PNG + 非退化灰度 `*_alpha.png` sidecar | `G-RT1`（禁非天空纯黑洞） |
| `motion_vectors` | 稠密 2D 光流 EXR，与相机重投影误差 `< 1 px` | `camera_reproj_vs_mv` |
| `ui_layer` | 独立透明 RGBA PNG（`--ui-layer`） | 严格禁止残留合并 `ui.png` |
| 元数据与位姿 | 每帧 `camera_view/proj/vp/pos` + 严格递增 `engine_time_s` | `G-RT10`、`time_proj_consistency` |

- **UI 分离铁律**：必须使用 `--ui-layer` 且不启用 `--keep-composited-ui`，确保主图 `tonemapped.png` 完全无界面叠加，透明界面独立落盘于 `ui_layer.png`。

## 3. 0.00ms 同帧双目立体采集

启用立体采样时，在同一提交帧内对主 3D pass 注入相机位姿偏移，实现 **0.00ms 零时间差真双目配对**：

- 通过 `--knob framedump_cam_delta=dx,dy,dz,yaw,pitch,pair` 触发双目 `pair` 模式（右眼以 `is_pair_extra=true` 独立隔离 `g_history`）；
- 若任意档位 UBO 位移未命中（`cam_delta_zero_tiers > 0`），灰层按 fail-closed 中止并报错，杜绝「左右眼零视差/仅亮度偏移」伪立体；
- 交付前必过 `G-RT8`（验证有限非零 `cam_delta`、左右 `tonemapped` 与 `depth` 真视差及水平视差符号一致）。

## 4. 单向长连拍运镜与标准采集命令

采用**单向平滑横摇长连拍**替代原地来回晃镜，确保偏航零折返（`sign_flips = 0`）、相邻帧运动充足且无近重复簇：

```bash
pf-node --detach --resource device:<DEVICE_ID> \
  --gray-layer <HARDENED_LAYER_ID> --experiment <COMMIT_SHA> \
  experiment dataset/gi_replay.py <SERIAL> \
  --so @layer --beauty --fan --ui-layer --settle 20 \
  --heights 540,720,1080,1440 \
  --burst 48 --burst-at 0 --burst-pan 0.24 --burst-pan-s 15 --burst-pan-lead 1.0 --nav-seed 0 \
  --burst-read tone,depth,mv,albedo,normal,material \
  --burst-check 16 --max-battery-c 43 \
  --knob framedump_beauty_post=1 --scene <SCENE_TAG> --out @out
```

- 目标成片 **60–75 帧、真 2 超长段、0 孤段**；跨批采用不同机位/高差或互补光照，确保跨批 `min_MAE >= 30/255`、全对 `C(N,2)` 零 `PSNR > 25 dB`（`G-RT5` `near_dup_ratio = 0.0`）。
- 秘境/副本等重启会踢回大世界的场景，需结合 `--pre-tap X,Y[:WAIT]` 在灰层注入进世界后自动进门再开拍。

## 5. 质量治理优先级：不中间挖洞 + 逐帧非破坏性打标

遵循 **源头根治 > 非破坏性逐帧标注 > 端侧裁剪** 铁律：

1. **禁止在连续长段中间挖洞**：中间随意删帧会割裂时序连续性、破坏光流/重投影链并催生孤段（触发 `G-RT10`）。
2. **仅允许段首/段尾洁净修剪**：冷启第 1 帧若带 `native_history` 可在 `exclude` 清单中段首剔除，并在 `limitations` 透明披露原采与交付口径；其余异常优先在采集源头重选机位解决。
3. **非破坏性逐帧打标契约**：交付清单严格遵循结构化契约——顶层记录 `missing_channels` 与 `quality_annotations`，逐帧写入 `quality_pass`、`quality_flags`、`quality_failed_gates`、`quality_reason_zh`，让下游训练可按标签过滤而不丢失原始连续性。

## 6. 温控安全与高频避坑清单

- **热与电量红线**：强制开启机身主动散热（`--fan`）、`--max-battery-c 43`、电量低于 `35%` 停止新批；每次作业结束后必须核验 `restore.ok=true`（`layer_removed=true`、`gpu_debug_layers=null`、`enable_gpu_debug_layers=0`、游戏已强停、风扇已关闭并熄屏保冷）。
- **高频避坑库（红队实证沉淀）**：
  1. **世界空间烘焙浮字（P0 高发）**：商铺/NPC 头顶中文气泡、敌怪亮黄 `Lv.xx` 等级字会直接烘焙进 `tonemapped.png` 而 `ui_layer` 同区域 `alpha=0`、`albedo` 缺失；登前必做全帧 1:1 亮黄/纯白区域扫描与 `qlook` 边缘核验。
  2. **跨集空间撞车（`G-RT6`）**：同一地标换昼夜/微移重拍仍会触发 3D 坐标围栏与语义去重否决；已饱和区域严禁复拍，开拍前核对全库场景覆盖清单。
  3. **低对比与前景遮挡（`G-RT9`）**：避开黎明灰雾、纯草坡俯视与近距贴墙/柱体遮挡角色；确认 `lap14`、非天空 `dP50` 与外围 10% `border_gain` 均远离门禁红线。
  4. **原采留存铁律**：`dataset_compact` 精简后严禁提前 `purge-raw`，必须等三方独立盲审全部 `PASS` 落库并获批后再回收原始存储。

## 7. 交付前验收与 Skill 质量闭环

1. **发布与精简**：通过 `release.py center-publish` 校验精确帧数、段结构与 `0 native_history` → 登记原版结果 → 运行 `dataset_compact --supersede` 完成全文件 SHA-256 逐位核验。
2. **全量硬闸自检**：对全部精简帧运行 `delivery_audit.py --adversarial --dataset-role training`，确认 `failed_gates = []`、`camera_reproj_vs_mv` 误差中位数 `< 0.5 px`、`G-RT4` 阴影/外缘增益稳定达标，并对全部 `adversarial_target_indices` 完成 1:1 原生视觉核查。
3. **Skill 版本归因**：每次采集作业记录所引用 `gi-android-vulkan-capture` 版本号；若红队盲审检出同类新缺陷，先将确定性断言下沉至 `adversarial_audit.py` 或灰层单测，再同步更新本 Skill 避坑条文并升级版本号。
