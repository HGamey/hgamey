---
name: gi-ohos-gles-csm4-capture
version: "1.1.0"
review_points:
  - 同一视角比较远坡和树梢，分开核对阴影分辨率与深度偏移。
  - 用近远已知的表面检查深度方向，避免导出后再次翻转。
  - 冻结帧对照时同时核对相机位置、裁剪矩阵和世界时间。
  - 多档回放逐帧记录姿态与时间，界面是否独立以实际文件为准。
  - 检查掠射角的细小斑点，放大阴影贴图时保留 D16 常量偏移。
layer: game-platform
summary_20zh: "纯血鸿蒙原神4x阴影多档无损连拍"
tags:
  - game:gi
  - os:openharmony-7.1
  - api:gles
  - engine:unity
  - stage:capture
gates: [G-RT1, G-RT2, G-RT3, G-RT4, G-RT5, G-RT6, G-RT7, G-RT9, G-RT10]
description: "纯血 OpenHarmony 7.1 真机通过 GLES 3.2 灰层采集《原神》4096² 4× CSM 同帧多分辨率连续数据集的标准规范、通道口径与排坑手册。"
---

# 纯血鸿蒙 7.1 原神 GLES 3.2 多档连拍（4× CSM）

适用场景：OpenHarmony 7.1（`hdc:<serial>`）真机上的 Unity Deferred + OpenGL ES 3.2 管线，使用 `dataset/gi_gles_replay.py` 采集 `540/720/1080/1440p` 同帧原生多分辨率连续序列。

## 先读红线

- **合规边界**：不绕反作弊、不改客户端、不用私服或变速器；登录/协议/弹窗/不可跳过剧情（如永久宠物命名、锁传引导任务）**严禁代点**，立即停机熄屏升级人工处理。
- **温控与电量**：电池温度 `< 43 °C`、电量 `> 35%`；触及阈值立即停游熄屏降温，禁止带高温强采。
- **灰层隔离**：**严禁修改或覆盖平台默认灰层**；新灰层仅通过 `--so @<layer-id>` / `--gray-layer` 显式按次指定。
- **完整连续 + 精准打标（强制新规）**：严禁在连续连拍段中间挖洞剔除单帧（禁止把一段切碎成 `6+4` 破坏时序连续性），也不因偶发局部瑕疵整组弃用；遇单帧掠镜遮挡、远坡微纹、局部浮字时保留完整物理连续段，并在 `manifest.json` 中逐帧/整组标注「帧号 + 门禁 ID + 一句话不通过原因」。

## 8 通道对照与按需开关

每帧每档核心输出（Unity Deferred + GLES 3.2）：

| 通道 | 角色 / 紧凑格式 | 编码与约定 |
|---|---|---|
| `tonemapped` | `t_a0` / 8-bit **RGB** PNG | tonemap 后、UI 前成品；开启 `gles_replay_bypass_taa=1` 旁路原生 TAA，恒定 Alpha 剥离 |
| `lit_hdr` | `l_a0` / OpenEXR half RGB | 延迟光照 HDR 缓冲（`R11F_G11F_B10F`） |
| `albedo` | `g_a1` / 8-bit RGB PNG | G-Buffer 漫反射反照率（sRGB）+ 灰度 sidecar（`mode=L`） |
| `normal` | `g_a0` / 8-bit RGB PNG | G-Buffer 世界/视图法线 + 灰度 sidecar（`mode=L`） |
| `material` | `g_a2` / 8-bit RGB PNG | G-Buffer 材质/粗糙度编码 + 灰度 sidecar（`mode=L`） |
| `depth` | `g_a3` / OpenEXR float32 Y | **统一 Reverse-Z**（`0.0`=天空/远平面，越近值越大），导出层完成统一方向归一化 |
| `motion_vectors` (`mv`) | `v_a0` / OpenEXR half RG | 屏幕空间运动矢量（`RG16F`），与 Reverse-Z 深度配对验证重投影中位误差 `< 0.35 px` |
| `ui_layer` *(按需)* | `h_a0` / 8-bit **RGBA** PNG | 黑白双底解算的独立透明 HUD 层（仅 `--ui-layer` 开启；标准无 UI 训练集关闭，禁止混入 `ui.png`） |

- **坐标方向**：离屏 GLES 渲染目标均为底行在前，打包导出自动翻转 Y 轴；`ui_layer` 为顶行在前。
- **缺失通道口径**：无 UE4 75 骨 `dynamic_mask`（本引擎为 Unity Deferred 渲染路径，无统一 75 骨蒙皮 UBO 签名）。

## 关键 Knob 与遥测验收基线

| Knob / 遥测字段 | 推荐值 / 合格线 | 作用与失败信号 |
|---|---|---|
| `gles_replay_csm_scale` | `4`（`4096²`） | 4× 放大 2D D16 CSM；为 `1` 时 1440p 阴影退化为原生块状锯齿 |
| `gles_replay_mid_fullres` | `1` | 屏幕空间中段（SSAO/接触阴影等）升至目标全分辨率 |
| `gles_replay_bypass_taa` | `1` | 旁路原生低分 TAA 历史，避免多档模糊与重影 |
| `gi_csm.polygon_offset.policy` | `"preserve_slope_and_units"` | `gles-ohos-4511322` 输出；旧值 `"preserve_slope_scale_units"` 存在 D16 远坡粉刺风险 |
| `csm_warmup_complete` / `quadrants_mask` | `true` / `15`（`0b1111`） | 确认 4 个级联象限均已在当前纹理世代内完成预热绘制 |
| `gl_errors` / `gi_mid_fails` / `gi_csm_fails` | 全部 `0` | 任一非零即 fail-closed（`fence_ok=false`），不可强行入集 |
| `native_baseline_byte_identical` | `8/8` 全过 | 校验原生档与游戏渲染逐字节一致，排除灰层状态泄漏 |

## 源头治本优先级（优于事后补救）

1. **优先使用 `gles-ohos-4511322`（ES 3.2 `glPolygonOffset` 根治版）**：
   - 按 Khronos OpenGL ES 3.2（2022 §13.7.2 / 早期 §13.5.2），深度偏移 `o = m * factor + r * units`。XY 放大 4× 时每纹素斜率 `m` 已自动缩为 `1/4`，保留 `factor` 即可防 peter-panning；而 D16 深度量化步长 `r = 1/65535` 与 XY 分辨率无关，旧层把 `units` 除以 4 会使 `r * units < 1 LSB`，诱发远级联掠射角斜坡的 D16 斜向阴影粉刺。
   - `gles-ohos-4511322`（`policy: "preserve_slope_and_units"`）同时保留 `factor` 与 `units`，并在 `replay_summary.json` / `summary.json` 写出只读 `orig_factor_range` / `orig_units_range`（非有限浮点严格序列化为 JSON `null`）。
2. **强制开启 4096² CSM 4× 与中段全分重画**：
   - 必选 `--csm-scale 4 --mid-fullres --bypass-taa`（`gles_replay_csm_scale=4`、`gles_replay_mid_fullres=1`、`gles_replay_bypass_taa=1`）。
   - 每批连拍前预留 **4–5 帧预热余量**，确保进入交付窗口后 `csm_warmup_complete=true`、`csm_quadrants_mask=15`、`gl_errors=0`。
3. **客户端原生设置源头锁定**：开拍前确认关闭游戏内动态模糊（`motionBlur=False`），每批验 `8/8 native byte-exact` 与 `RESTORE ok=true`。

## 标准采集与质检步骤

1. **选景与防撞检查**：
   - 优先晴昼强方向光、主次清晰且由近中景 Cascade 0/1 主导的开阔建筑广场/街道/地貌；避开敌怪、浮空 NPC 名牌、高草贴脸与已封顶生态。
   - 进场景后先单帧探点，确认无敌怪/无 UI 污染、有清晰定向投影（`gi_csm.draws > 0`），并用 `dataset/spatial_proximity_fence.py` 确认与既有数据集 3D 距离无重叠。
2. **连拍执行（标准命令骨架）**：
   ```bash
   pf-node --experiment <commit> --resource device:hdc:<serial> experiment \
     dataset/gi_gles_replay.py --serial hdc:<serial> --so @gles-ohos-4511322 \
     --heights 540,720,1080,1440 --burst 18 --motion roam \
     --csm-scale 4 --mid-fullres --bypass-taa --max-battery-c 43
   ```
   - 保持持续角色位移与柔和转镜（保证 `engine_dt_s` 恒定零停滞、帧间真实视差 `dpos > 0.15 m`）；训练集单套有效帧数 `>= 12`。
3. **遥测复核与无损打包**：
   - 核对每批 `summary.json` 与逐帧 `f*.replay.json`：`layer_git_sha` 匹配、`8/8 byte-exact`、`csm_warmup_complete=true`、`quadrants_mask=15`、`gi_mid_fails=0`、`gi_csm_fails=0`、`gl_errors=0`、`knob_errors=[]`。
   - 用 `dataset/export_compact.py` 生成无损紧凑集（保持 `manifest.metrics[0].frames == dataset.frames`），**仅舍弃批首未预热前导帧，绝不在有效连续段中间删帧**。
4. **三层自检 + 1:1 视觉法证**：
   - 运行 `dataset/delivery_audit.py`、`dataset/adversarial_audit.py` 与 `dataset/spatial_proximity_fence.py`。
   - 核对关键量化基线：`540p` 相邻帧 Reverse-Z 重投影中位误差 `< 0.35 px`、`1440p/540p` 阴影拉普拉斯锐度增益显著（实测常见 `10×–20×`）、非天空 `albedo/normal` 零纯黑空洞、相邻帧零停滞重复。
   - 抽检 4 象限原生 **1:1 `tonemapped vs albedo`**（排查远坡 D16 菱形阴影块）与 **2×NN 脚底投影裁片**（排查 shadow acne / peter-panning / CSM 象限缝）。
   - 若存在偶发局部瑕疵，**按新规保留完整连续段，绝不中间删帧**，仅在 `manifest.json` 精准登记逐帧标签，示例：
     ```json
     {"frame": "f1816", "gate": "G-RT9", "status": "flagged", "reason": "单帧前景灌木短暂掠过屏幕右下角约8%，主体清晰"}
     ```

## 已知真机坑与纠偏记录

- **远坡巨型菱形阴影粉刺**：由旧层 `units /= 4`（违反 ES 3.2 `r` 分辨率不变性）+ 远级联低分静态阴影叠加掠射角曲面崖壁引发；切至 `gles-ohos-4511322` 从源头修复，并优先选平地建筑/街区。
- **`gi_csm_u4fv_patched=0` 属正常行为**：加固白名单（移除泛化 `ub_*` 并要求完整 4-float texelSize 匹配）消除了半向量误伤；原神 GLES 3.2 走归一化 `[0,1]` 硬件 PCF，`u4fv/ubo_patched=0` 下 `1440p/540p` 阴影锐度增益仍达 `11×–21×`。
- **地下矿区无定向太阳 CSM**：封闭地下区域没有太阳方向光级联阴影，无法满足 `G-RT4` 阴影锐度增益门禁；进新区域先探点核验再正式连拍。
- **OpenHarmony `hdc` 触控与锁屏细节**：`uinput -T` 单条命令仅支持一组 `-m`；横屏视角滑动必须起手**右半屏**（左滑逆时针、右滑顺时针），左半屏为摇杆/死区；息屏唤醒后先竖屏上滑解锁再切常亮。
- **禁止提前 `purge-raw`**：原始大包必须保留至三红队独立会签写入中控且负责人放行后再自助清理。
