---
name: roco-android-gles-ue4-capture
version: "1.1.0"
review_points:
  - 前向渲染按实际输出说明缺失通道，禁止用常量补齐几何缓冲。
  - 角色前景按深度核验遮挡，核对骨骼实例掩码与物体轮廓。
  - 切换单采样后核对渲染状态和实际边缘，防止把标签当作证据。
  - 双目检查同帧位姿偏移和可见范围，分别核验左右眼的掩码。
  - 近距离接近角色时放大检查单像素棋盘格，再回看相邻帧。
layer: game-platform
summary_20zh: "安卓洛克UE4前向多档采集与75骨掩码"
tags:
  - game:roco
  - os:android
  - api:gles
  - engine:ue4-forward
  - stage:capture
gates: [G-RT1, G-RT2, G-RT4, G-RT5, G-RT6, G-RT9, G-RT10]
description: "Android（ColorOS）真机通过 GLES 3.2 灰层采集《洛克王国：世界》UE4 Mobile Forward 多分辨率 6 通道（含 75 骨动态掩码与独立 UI 层）的标准规范、缺失通道口径与排坑手册。"
---

# Android（ColorOS）《洛克王国》UE4 Forward GLES 3.2 多档采集

适用场景：Android / ColorOS 真机上的 **UE4 Mobile Forward + OpenGL ES 3.2** 渲染管线，使用 `dataset/roco_replay.py` 采集 `540/720/1080/1440p` 同帧多分辨率连续序列。

## 先读红线

- **合规边界**：不绕反作弊、不改客户端、不用私服或变速器；账号登录、弹窗、协议与验证码一律停机交人工处理。
- **温控与电量**：电池温度 `<= 40 °C`（高负载硬上限 `< 43 °C`）、电量 `<= 30%` 立即停游熄屏保冷。
- **灰层隔离**：**严禁修改或覆盖平台默认灰层**；必须通过 `--so @<layer-id>` / `--gray-layer` 显式指定经验证的非默认 GLES 灰层（如 `@gles-1de902b` 及后续版本）。
- **完整连续 + 精准打标（强制新规）**：严禁在连续段中间挖洞剔除单帧，也不因偶发局部瑕疵整组弃用；保留物理连续序列，在 `manifest.json` 中逐帧/整组标注「帧号 + 门禁 ID + 一句话原因」。

## 6 通道对照与 UE4 Forward 缺失通道口径

本管线交付 6 路图像通道 + 逐帧相机位姿与引擎时间（`frame.json`）：

| 通道 | 角色 / 紧凑格式 | 编码与实测约定 |
|---|---|---|
| `tonemapped` | `t_a0` / 8-bit **RGB** PNG | 无 UI 成品；UE4 GLES 原始 `RGBA8` Alpha 恒为 `0`，打包自动剥离并写 `alpha_omitted_constant: 0` |
| `lit_hdr` | `l_a0` / OpenEXR half RGB | 前向主 pass 光照 HDR 缓冲（`B10G11R11_UFLOAT` 原值） |
| `depth` | `g_a3` / OpenEXR float32 Y | **UE4 Reverse-Z D24**（`0.0`=天空/远平面，值越大越近） |
| `ui` | `u_a0` / 8-bit RGBA PNG | 3D 成品叠加 HUD 的最终合成画面 |
| `ui_layer` *(按需)* | `h_a0` / 8-bit **RGBA** PNG | 黑白双底解算 premultiplied RGB + Alpha（不透明像素 100% 精确，按需加 `--ui-layer`） |
| `dynamic_mask` *(按需)* | `s_a0` / 8-bit 灰度（`mode=L`）PNG | `R8_UNORM`（1 B/px），`0`=静态场景，`1..255`=**75 骨蒙皮动态实例 ID**（按需加 `--dynamic-mask`） |
| 相机位姿 & 时间 | `frame.json` | UE4 行向量转置为平台列向量（`p_clip = P @ V @ p_world`，`P[1,1]>0`，`vp_err=0.0`）+ 单调递增 `engine_time_s` |

### 为何缺失 `albedo` / `normal` / `material` / `mv`（引擎管线原因，非漏采）

1. **无 `albedo` / `normal` / `material`（无 G-Buffer）**：游戏安卓端使用 **UE4 Mobile Forward（前向渲染）+ 4× MSAA**，着色器在单次主光照 pass 中直接将材质光照结果写入 `lit_hdr`（`B10G11R11_UFLOAT`）与 `depth`，引擎从未分配或写入独立延迟渲染 G-Buffer MRT 附件。
2. **无 `mv`（无屏幕空间运动矢量）**：该移动端前向管线未开启基于 Velocity Buffer 的 TAA 速度输出目标，因而不存在独立 `mv` 附件。跨帧几何一致性改由 `depth` + `frame.json` 相机位姿做 **3D 重投影误差检验**；`delivery_audit.py` Gate 3 自动记为 `SKIP`，必须在 `manifest.json` 局限项中明确声明。

## 关键 Knob 与遥测验收基线

| Knob / 遥测字段 | 推荐值 / 合格线 | 作用与失败信号 |
|---|---|---|
| `gles_replay_ext_msaa` | `1`（默认开启） | 启用 `EXT_multisampled_render_to_texture` 保持原生 4× MSAA 路径 |
| `gles_replay_force_samples` | `0`（跟随原生 4×） | 仅专项无 MSAA 对比时设 `1`；遇 A2C 场景设 `1` 会诱发 1px 棋盘格 |
| `gles_replay_char_mask` | `1`（`--dynamic-mask`） | P02 渲染期提取 75 骨蒙皮动态实例掩码（`s_a0`，`R8_UNORM`） |
| `alpha_to_coverage_seen` | 如实记录（`true/false`） | 为 `true` 时强烈建议保持 4× MSAA，严禁盲目降为 `force_samples=1` |
| `p02.samples` / `p02_direct_1x` | 与请求一致 / `false`（4×） | 核实是否被设备 `GL_MAX_SAMPLES` 钳制或走直连 1× 路径 |
| `ui_layer` 还原精度 | `opaque_exact = 100%` | 黑白双底解算校验；半透明误差 `<= 3/255` 应高于 `99.9%` |
| `frame.json` 位姿代数 | `vp_err = 0.0`, `det(R) = 1.0` | 校验 UE4 行向量→列向量转置与 `engine_time_s` 严格单调递增 |

## 源头治本优先级（4× MSAA vs 1× 与 75 骨掩码）

1. **默认保原生 4× MSAA，源头根除 1px 棋盘格伪影**：
   - UE4 移动端前向管线的草叶、毛发与半透明渐变普遍依赖 **`GL_SAMPLE_ALPHA_TO_COVERAGE`（A2C）+ 4× MSAA**（`EXT_multisampled_render_to_texture`）实现平滑覆盖。
   - 若强行指定 `--force-samples 1`（`gles_replay_force_samples=1`，走 `p02_direct_1x` 直连无 MSAA），会失去硬件多重采样覆盖率平滑，导致植被/发丝边缘退化为刺眼的 **1px 棋盘格抖动噪点**（遥测 `alpha_to_coverage_seen=true` 实时告警）。
   - **治本原则**：常规高质量采集保持 `--force-samples 0`（跟随原生 4× MSAA，配合 `gles_replay_ext_msaa=1`）；仅在专项做「无 MSAA 对比基线」且确认场景无 A2C 伪影时，才显式传 `--force-samples 1`（受硬件 `GL_MAX_SAMPLES` 钳制并在 `summary.json` 记录 `samples` / `requested_samples` / `p02_direct_1x`）。
2. **75 骨 `dynamic_mask` 硬件级渲染期提取（优于事后分割）**：
   - 开启 `--dynamic-mask`（`gles_replay_char_mask=1`）后，灰层在 P02 前向渲染期直接识别 UE4 75 骨蒙皮绘制并写入与目标档位同分辨率的 `R8_UNORM` 实例 ID 图；1440p 边缘像素级贴合角色与精灵轮廓，背景零误标。

## 标准采集与质检步骤

1. **环境检查**：确认设备电量 `> 30%`、温度 `<= 40 °C`，无残留全局灰层或分辨率覆写，目标游戏处于室外开阔晴朗强光场景（零弹窗/零战斗遮挡）。
2. **连拍执行（标准命令骨架）**：
   ```bash
   pf-node --experiment <commit> --resource device:<serial> experiment \
     dataset/roco_replay.py <serial> --so @gles-1de902b \
     --heights 540,720,1080,1440 --burst 24 \
     --ui-layer --dynamic-mask --force-samples 0
   ```
   - 采集中保持自然移动/运镜，避免完全静止导致帧间冗余；`--force-samples 0` 默认走原生 4× MSAA + `gles_replay_ext_msaa=1`。
3. **遥测与紧凑打包**：
   - 核查 `summary.json`：`gl_errors=0`、`samples` 与预期一致、`alpha_to_coverage_seen` 正常记录、`RESTORE ok=true`。
   - 用 `dataset/export_compact.py` 无损精简（自动剥离 `tonemapped` 恒 `A=0` 为纯 RGB PNG，保留物理连续帧不中间拆段）。
4. **全自动硬闸 + 1:1 视觉自证**：
   - 运行 `dataset/delivery_audit.py`（Gate 1 PNG 通道零黑屏 / Gate 2 位姿代数 `vp_err=0.0` + `engine_time_s` 严格递增 / Gate 3 Forward 无 MV 自动 `SKIP` / Gate 4 `1440p/540p` 清晰度增益）及 `dataset/adversarial_audit.py`。
   - 1:1 目视抽检：无 UI 成品（确认无 1px 棋盘格）、`ui_layer` 绿棋盘格叠合（无残影）、75 骨 `dynamic_mask` 角色三联图（原图 | 叠加 | 二值掩码，背景零误标）。
   - 若存在偶发局部瑕疵，**按新规保留完整连续段不删帧**，仅在 `manifest.json` 精确标注逐帧原因，示例：
     ```json
     {"frame": "f1128", "gate": "G-RT1", "status": "flagged", "reason": "远景草叶边缘轻微A2C噪点，主体角色与动态掩码正常"}
     ```

## 已知真机坑与纠偏记录

- **`tonemapped` 恒 `A=0` 导致下游黑屏/全透明**：UE4 GLES tonemap 写入 `RGBA8` 时 Alpha 固定为 `0`；必须在打包期剥离为纯 8-bit `RGB` PNG 并记录 `alpha_omitted_constant: 0`，切勿原样存 RGBA。
- **`--force-samples 1` 触发 1px 棋盘格**：由 A2C 失去 4× MSAA 硬件覆盖率引起；发现 `alpha_to_coverage_seen=true` 或草木/角色边缘 1px 噪点时，切回原生 4× MSAA（`--force-samples 0`）即刻根治。
- **UE4 行向量矩阵直接套列向量公式导致重投影发散**：UE4 引擎 UBO 为行向量左乘，必须经导出层转置为平台统一列向量（`p_clip = P @ V @ p_world`，`P[1,1]>0`）并通过 `vp_err=0.0` 与 `det(R)=1.0` 代数校验。
- **设备 `GL_MAX_SAMPLES` 钳制偏差**：低端或驱动限制设备可能把请求 4× 钳制为 2×；务必核对 `summary.json` 的 `p02.samples`、`requested_samples` 与 `p02_direct_1x`，避免误报采样倍率。
- **ColorOS 前台抢占与清理红线**：点击或连拍前确认游戏处于前台；单局异常中断后先恢复设备状态再重试；原始大包须待三红队会签放行后再清理。
