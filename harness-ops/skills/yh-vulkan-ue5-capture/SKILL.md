---
name: yh-vulkan-ue5-capture
version: "1.1.0"
review_points:
  - 把相机运动和物体速度分开核对，静态像素需用深度和矩阵重投影。
  - 对照走动和静止时的 B 分量，确认角色轮廓与写入速度的区域一致。
  - 把材质附加字节单独保存为灰度图，核对拆分前后逐字节一致。
  - 移动端回放逐附件核对落盘，排查瓦片缓存丢弃导致的空通道。
layer: game-platform
summary_20zh: "异环UE5全栈8通道与皮肤ID连拍"
tags: [game:yh, os:android, os:harmonyos-4.3, api:vulkan, engine:ue5, gpu:tbdr, stage:capture]
gates: [G-RT1, G-RT2, G-RT3, G-RT4, G-RT5, G-RT6, G-RT8, G-RT9, G-RT10]
description: "End-to-end Vulkan capture, TBDR G-Buffer force-store unlock, unidirectional burst motion, 8-channel + skin ShadingModelID export, and gate verification for UE5 Mobile Deferred (Neverness to Everness / YH) on Android and HarmonyOS 4.3."
---

# UE5 Vulkan & Android TBDR 全栈 8 通道及皮肤 ID 采集指南

面向 UE5 Mobile Deferred（《异环》Vulkan 路径，覆盖 Android TBDR 与 HarmonyOS 4.3 显式延迟），使用非默认统一 Vulkan 灰层 **`ea7c418`**（绝不动默认层 `df601e2d`）与 `HGamey/experiments@db6faed7+`，一站式完成探针、真原生 4 档 8 通道连拍、无损精简与红队硬闸验收。

## 1. 核心架构与灰层选型（TBDR vs 显式延迟）

| GPU 渲染架构 | 典型主 3D Pass 特征 | 解锁全栈 8 通道关键参数 |
|---|---|---|
| **Android TBDR 合并延迟**（Immortalis / Adreno） | 单 pass 3-subpass（`sp=3`），`a1/a2/a3` 为 `storeOp=DONT_CARE` + `TRANSIENT` + `LAZILY_ALLOCATED` | `--gray-layer ea7c418 --atts 0,1,2,3,4 --knob framedump_replay_force_store=1` |
| **显式 3-pass 延迟**（如 Maleoon 920） | `sp=1` 三段独立 pass（`Base → Decal → Light`），`a1/a2/a3` 原生 `storeOp=STORE` | `--gray-layer ea7c418 --atts 0,1,2,3,4 --chain-decal <DECAL> --chain-light <LIGHT>` |

- `framedump_replay_force_store=1`（默认 OFF，严格 opt-in）仅对重放副本创建独立 twin `VkRenderPass`（兼容 RP1/RP2/KHR，活体游戏渲染零侵入），自动剥离重放目标 `TRANSIENT_ATTACHMENT_BIT`、排除 `LAZILY_ALLOCATED/PROTECTED` 内存堆；twin 缺失或掩码不足直接 fail-closed（`force_store_twin_missing`），杜绝静默落盘全零 G-Buffer。

## 2. 标准 3 步采集流程

### Step 1：一键探针 `dataset/yh_fa_probe.py`（严禁混用原神 `fa_probe.py`）
```bash
./bin/pf-node --device "<DEVICE_REF>" --gray-layer ea7c418 \
  --experiment <EXP_COMMIT> --label "yh-fa-probe" \
  experiment dataset/yh_fa_probe.py --so @layer \
  --enter-wait 60 --ingame-wait 28 --audit-wait 45 --out @out @serial
```
- 内置 `--keep-prop` 与完整 JSON 落盘校验；离线可复跑 `python3 dataset/yh_fa_probe.py --analyze <OUT_DIR>/knobs_frameaudit.json`。
- 核对报告 `yh_fa_probe_report.json` 五项：① 硬件 GPU（非软件渲染）；② `architecture` 决定是否加 `force_store=1`；③ `tonemap_mode=="split"` 时必加 `--chain-pretone`；④ `depth.format_name` 非 `D24S8(129)` 时显式传 `--depth-format`；⑤ 直接复用 `recommended_yh_replay_args`。

### Step 2：1 帧冒烟 → 单向连拍大集（`--burst-motion orbit` / `pan_right`）
```bash
./bin/pf-node --device "<DEVICE_REF>" --gray-layer ea7c418 \
  --experiment <EXP_COMMIT> --label "yh-burst-9ch" \
  experiment dataset/yh_replay.py --so @layer \
  --scene "<SCENE_TAG>" --sig <MAIN_SIG> --heights 540,720,1080,1440 \
  --atts 0,1,2,3,4 --knob framedump_replay_force_store=1 \
  --chain-mv <MV_SIG> --chain-taa <TAA_SIG> \
  --chain-pretone <PRETONE_SIG> --chain-tone <TONE_SIG> --chain-ui <UI_SIG> \
  --frames 20 --burst-motion orbit --out @out @serial
```
- **单向运镜铁律**：正式连拍必须用 `--burst-motion orbit`、`pan_right` 或 `pan_left`（零折返），**严禁默认往返 `pan`**（防触发 G-RT5/G-RT10 高 PSNR 重复帧否决）。
- 可选 0.00 ms 双视角立体：追加 `--cam-delta 0.15,0,0,0,0,pair`，`ea7c418` 在 UBO 矩阵未命中时自动 fail-closed 拒写假立体帧。

### Step 3：精简导出与门禁验收
- 走 `dataset/release.py` → `dataset/export_compact.py`（纯 8-bit RGB + 灰度 `*_alpha.png` sidecar，`FORCE_RGBA8=("ui_layer",)`）→ `dataset/delivery_audit.py` → `dataset/adversarial_audit.py`（G-RT1..G-RT10 全绿）。
- 必检项：`restored==true`、`fence_ok==true`、`knob_errors==[]`、`tone_draws.kept==1`、TBDR `force_store_applied==true`、全档 `best_grid_offset_xy==[0,0]`、`1440p parity_h/v > 0.98`、`540→1440p` LapVar 比 `> 4×`、`checker_frac==0`、全帧位姿与严格单调 `engine_time_s`、经视觉检查 0 HUD/UID/贴墙/穿模。

## 3. 全栈 8 通道与掩码对照表

| 通道文件 | 格式与编码 | 核心特性（≤20 字）与验收要点 |
|---|---|---|
| `tonemapped.png` | PNG 8-bit RGB | 无 HUD 成品色，1440p 奇偶比 `>0.98` |
| `lit_hdr.exr` | EXR ZIP RGB half/fp32 | 线性高动态光照，无 NaN/Inf 截断 |
| `depth.exr` | EXR ZIP `Y` (+`S`) fp32 | Reverse-Z 深度；仅 D24S8 附 stencil `S` |
| `motion_vectors.exr` | EXR ZIP RGB fp32 | 动态像素位移，**MV B=1 动体掩码**标定 |
| `albedo.png` + `albedo_alpha.png` | RGB PNG + L8 sidecar | 固有色与独立灰度 AO 逐位无损拆分 |
| `normal.exr` | EXR ZIP 10-bit RGBA | 10-bit 世界空间法线高精度保留 |
| `material.png` + `material_alpha.png` | RGB PNG + L8 sidecar | 材质与**皮肤/眼球/头发 ID 掩码**（22/16/18/6/34） |
| `ui_layer.png`（可选第 8/9 路） | PNG 8-bit 预乘 RGBA | 黑白底重画剥离独立透明界面层 |

- `material_alpha.png` 无损保存 UE5 GBufferB 离散 ShadingModelID：`22` 脸部皮肤、`16` 躯干皮肤、`18` 侧脸/颈部、`6` 眼球、`34` 头发（角色展示/近景特写占比最高，可用 `dataset/decode_ue5_masks.py` 统计逐帧掩码占比）。
- `motion_vectors.exr` 由 UE5 `R16G16_UNORM` 解码，静态背景保持哨兵 0，动态骨骼/特效像素以 `B=1` 标记。

## 4. 对应红队门禁速查（G-RT1..G-RT10）

| 门禁 | 关键硬线（采前自检与交付审计对齐） |
|---|---|
| `G-RT1 / G-RT2` | 纯 8-bit RGB PNG（仅 `ui_layer` 保留 RGBA）+ L8 灰度 sidecar；EXR 零 NaN/Inf 且 `D32` 禁含 `S` |
| `G-RT3` | 全帧位姿 + 严格单调 `engine_time_s`；原采日志确认灰层 SHA-256、`fence_ok==true`、`restored==true` |
| `G-RT4 / G-RT9` | 真原生 1440p（`parity_h/v > 0.98`、LapVar 跨档增益达标）+ 0 帧 1px 棋盘格（`checker_frac==0`） |
| `G-RT5 / G-RT6 / G-RT10` | 单向运镜 0 静止/折返高 PSNR 帧；跨集 0% 场景重合；每段 `>= 4` 帧零孤帧、0 HUD/贴墙/穿模 |
| `G-RT8` | 独立透明 `ui_layer` 无 3D 渗透；0.00 ms 立体模式左右眼位姿重投影一致、0 假立体帧（`L!=R`） |

## 5. 源头治本与数据完整性新规

1. **源头治本优先**：遇到假 1440p、G-Buffer 全零、高 PSNR 折返、1px 棋盘格或 UI 渗漏，必须在采集/灰层源头修复（补 `--chain-pretone`、开 `force_store=1`、切单向 `orbit`、避开近景高草），绝不靠后处理糊弄过关。
2. **禁止中间挖洞，降级为逐帧标签（`annotate_no_drop`）**：发现坏帧/静止帧/贴墙帧时，**严禁从连拍段中间抠洞删除**导致时间与运动跳变，也不因偶发局部问题整组丢弃；统一按 `hgamey/quality-annotations@1` 保留完整连续序列并写明逐帧 `quality_flags` 与 `quality_reason_zh`，仅在源头重拍或确需纯净子集时于段首/段尾洁净修剪。
3. **如实打标（G-RT7）与零自审放行**：`scene`/文案/标签必须与实拍地貌 100% 吻合，不靠改名充数；生产侧只跑自检与精简，不直推交付盘，须经独立红队盲审全绿签字。

## 6. 已知真机避坑库

- **两段 Tonemap 假 1440p**：TAA 后经中间 `pretone`（如 `a830d7da`）再进终段 `tone`（如 `58dd0f15`）时，漏传 `--chain-pretone` 会产出 2× 最近邻假高分（`parity_h/v < 0.98`）；必须先跑 `yh_fa_probe.py` 确认。
- **TBDR `sp=3` 丢 G-Buffer**：Android TBDR 设备漏传 `--knob framedump_replay_force_store=1` 会导致 `a1/a2/a3` 在片上 SRAM 丢弃全零；需配灰层 `ea7c418` 并核验 `force_store_applied==true`。
- **深度格式与伪 Stencil**：遇到 `D32_SFLOAT(126)` 或 `D32_SFLOAT_S8_UINT(130)` 时必须显式传 `--depth-format`，`db6faed7+` 对格式名/枚举号冲突、非有限 `Y` 与矛盾 `D32+S` 一律 fail-closed。
- **角色菜单 `BGRA8_SRGB(50)`**：非跑图 3D 角色界面可能使用 `B8G8R8A8_SRGB(50)`，须使用含 R↔B 往返校验的 `experiments@db6faed7+`。
- **UE5 多 Activity 与 Android 15/16 页对齐**：冷启首实例常为 `frames=0` HWUI，须保留 `--keep-prop`；Android 15/16 需 16KB 页对齐 `.so`（`ea7c418` 4/4 `LOAD Align=0x4000`，仅依赖系统库）。
- **`persist.sys.force_sw_gles=1` 假警报**：部分 Android 16 机型自带该遗留属性但不影响硬件 Vulkan ICD；严禁盲改 `persist.*`，查 `vk_gpu.log` 确认硬件 GPU 名称即可。
- **温控与设备安全**：采前确认电量 `>35%`、温度 `<45°C`；遇异常或超温立即 `force-stop` 并熄屏，不盲走硬扛。
