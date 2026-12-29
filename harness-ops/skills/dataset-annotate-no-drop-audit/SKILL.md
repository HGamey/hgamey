---
name: dataset-annotate-no-drop-audit
version: "1.1.0"
review_points:
  - 通道复核直接读 PNG、EXR 和帧清单，逐档对照尺寸与编码。
  - 按同游戏跨集比较相机位姿与视野，复核换平台重拍的同场景。
  - 逐段检查视差、连续静止与贴墙遮挡，异常位置保留帧号和证据。
  - 盲审分别核对通道、跨集重复和画面质量，签审绑定同一清单摘要。
  - 分开统计训练集与功能样本，复核交付目录和归档目录的边界。
layer: universal
summary_20zh: "门禁只打标不剔除，全保连续帧与8通道核对"
tags: [stage:audit, policy:annotate-no-drop, baseline:8ch, scope:all-games]
gates: [G-RT1, G-RT2, G-RT3, G-RT4, G-RT5, G-RT6, G-RT7, G-RT8, G-RT9, G-RT10, SPATIAL_FENCE, CHANNEL_BASELINE]
description: >
  全平台全游戏通用的非破坏性数据质检打标、统一 8 通道缺失归因、存储淘汰优先级与坏 Skill 反向纠偏工程规范。
  基于 HGamey/experiments#144 (f7345de) 落地的 hgamey/quality-annotations@1 协议执行。
---

# 非破坏性打标门禁与存储留存规范

## 适用范围与设计目标

本规范适用于所有游戏、所有图形后端（Vulkan / OpenGL ES）与所有采集批次的自动化审计、打包导出、清单发布及冷热存储治理。核心目标是在保留连续时序完整性的前提下，让每一个缺陷与每一项缺失通道都具备机器可读、可回溯的确定性记录，彻底替代「发现局部问题就整组丢弃或中间删帧」的破坏性做法。

## 铁律一：治理优先级（源头解决 > 非破坏性打标 > 剔除）

1. **源头修复最高优先**：凡属渲染 Hook、抓帧时机、管线开关或压缩导出缺陷（如 TAA/历史缓冲泄漏、Alpha 黑块、深度方向反转、1px 棋盘格淡出），第一时间定位代码与采集配置根因，在代码仓与采集 Skill 中彻底修复并补齐回归单测，确保后续批次不再复发。
2. **存量与偶发瑕疵降级为标签**：对已落盘、仅局部帧或单一维度未过门禁的数据集，不得一刀切整组移除；统一由审计工具输出结构化质量标签，清晰标注「为什么不通过」，保留全部连续帧交由下游训练 DataLoader 按需过滤或切片。
3. **剔除仅作兜底**：仅在明确合同要求产出无瑕疵精选子集、或存储水位告急按优先级清理重复冗余数据时，才执行物理移除或过滤，且不得静默抹除原始归因记录。

## 铁律二：绝不中间挖洞、绝不整组移除（`hgamey/quality-annotations@1`）

以 `HGamey/experiments#144`（commit `f7345de`）合入的 `dataset/quality_annotations.py` 为唯一协议真源（`schema: "hgamey/quality-annotations@1"`，`policy: "annotate_no_drop"`）：

- **保持时序连续，严禁中间删帧**：任何 `burst` / 连续采集段均须完整保留全部帧序号（含首尾帧与中间异常帧），绝不在段中挖洞破坏运动矢量（`motion_vectors`）与帧间时间步长（`engine_time_s`）连续性。
- **双层无截断标注契约**：
  - **数据集级（`dataset`）**：记录 `passed`、`verdict`、`failed_gates`、`incomplete_gates`、`pending_vlm_gates`、规范 `tags`、`dataset_level_tags`、`baseline_channels`、`present_channels`、`missing_channels`、`unexplained_missing_channels`、`total_frames` / `passed_frames` / `flagged_frames` 及简明中文 `summary_zh`。
  - **逐帧级（`frames[i]`）**：按严格优先级一对一帧身份绑定（完整 `job:frame` → 精确 `name` → 全局唯一 `basename` → 非歧义短别名），全量无截断记录 `pass`、`flags`、`failed_gates`、`reason_zh`（以及局部掉通道时的 `missing_channels` 来源列表）。
- **常用规范标签与门禁映射速查**：

| 门禁 / 规则 | 典型规范标签（`tags` / `flags`） | 典型缺陷说明 |
| --- | --- | --- |
| `G-RT1` | `alpha_channel_defect`, `black_hole_or_blank`, `world_text_or_ui` | 非 `ui_layer` PNG 含 RGBA/A<255、局部黑洞或 `ui_layer` 3D 渗透 |
| `G-RT2` | `depth_corrupt`, `depth_convention_mismatch` | 深度 NaN/越界/常值，或 Reverse-Z / Standard-Z 约定未声明/冲突 |
| `G-RT3` | `taa_or_history_leak`, `engine_replay_anomaly` | `native_history` 非空、TAA 泄漏、`gl_errors>0`、`restore!=ok` 或 tar 重名成员 |
| `G-RT4` | `shadow_artifact`, `edge_blur_or_ghosting` | 1440p 阴影区马赛克/低频糊化，或外围 10% 边框重影发糊 |
| `G-RT5` | `static_or_duplicate` | 静止灌水、近重复占比过高或跨时间循环重复帧 |
| `G-RT6` / `SPATIAL_FENCE` | `cross_set_overlap`, `catalog_index_invalid` | 跨集画面或同游戏 3D 相机空间高度重合，或查重目录索引缺失/无效 |
| `G-RT7` | `role_bucket_mismatch`, `visual_redteam_defect`, `vlm_check_incomplete` | 样本/训练桶错配、视觉复核硬缺陷或视觉服务未就绪 |
| `G-RT8` | `low_parallax` | 立体左右眼零视差、均匀偏移伪视差、反号视差或缺失深度对 |
| `G-RT9` | `wall_clip`, `checkerboard_dither`, `motion_or_defocus_blur`, `tail_frame_collapse`, `exposure_clip` | 穿岩/贴墙死角、1px 棋盘格淡出、糊帧、尾帧崩坏或死黑死白 |
| `G-RT10` | `orphan_segment`, `timing_anomaly` | 训练桶单帧孤段，或帧号/`engine_time_s` 倒退、停滞、异常跳变 |
| `CHANNEL_BASELINE` / 人工 | `missing_channel_unexplained`, `manual_excluded`, `translucent_occluder` | 缺 8 基准通道未写原因、人工标记或半透明前景遮挡 |

- **标准无洞接入命令**（全链路幂等并集合并，保留既有 `manual_excluded` 与复合 QC 标签）：

```bash
# 1. 审计并导出逐帧与集级质量标注（--annotate-only 降级为标签并返回 0；不传保持原有 0/1/2 门禁退出码）
python3 dataset/adversarial_audit.py <dataset_dir_or_tar> \
  --catalog-index <catalog.json> \
  --missing-channel-reasons <missing_channels.json> \
  --write-annotations quality_annotations.json \
  --annotate-only

# 2. 非破坏性写入 dataset-manifest.json（不删帧、不挖洞，--strict-match 拒绝歧义与串标）
python3 dataset/quality_annotations.py \
  --annotations quality_annotations.json \
  --merge-manifest dataset-manifest.json \
  --missing-channel-reasons <missing_channels.json> \
  --out dataset-manifest.json --strict-match

# 3. 打包 / 重压 / 发布全链路原生透传（不传新开关时 100% 保持历史兼容）
python3 dataset/export_compact.py <input> --out <out_dir> \
  --quality-annotations quality_annotations.json --missing-channel-reasons <missing_channels.json>
python3 dataset/repack_compact.py ... --quality-annotations quality_annotations.json --missing-channel-reasons <missing_channels.json>
python3 dataset/release.py manifest ... --keep-excluded-as-tags --quality-annotations quality_annotations.json --missing-channel-reasons <missing_channels.json>
```

## 铁律三：全平台全游戏统一 8 通道基准与 `missing_channels` 强制说明

1. **统一 8 通道基准（`STANDARD_BASELINE_CHANNELS`）**：
   `tonemapped`、`lit_hdr`、`depth`、`motion_vectors`、`albedo`、`normal`、`material`、`ui_layer`。
   无损 `*_alpha` sidecar 与 `dynamic_mask`、`right_*` 等扩展通道可额外并存，但不得替代基准 8 通道核对。
2. **严禁静默缺失**：任意数据集（含单帧局部掉通道）若缺少上述 8 通道中的任意一项，必须在 `dataset-manifest.json`（或 `template.json`、`--missing-channel-reasons`）显式声明 `missing_channels: {"<channel>": "<简明中文技术原因>"}`（例如：前向渲染管线无 G-Buffer/MV、特定批次未开启 `ui_layer` 开关、老驱动未开启 `force_store` 等）。
3. **白名单与严格校验**：
   - 键名严格限制为 8 通道精确小写名，拒绝大小写变体（如 `UI_LAYER`）、拼写错误或未知键；
   - 原因拒绝空串、纯空白及无意义占位符（须 >= 2 个有效字符且含字母/数字/中文）；
   - 未写明原因的缺失通道自动记入 `unexplained_missing_channels` 并打标 `missing_channel_unexplained`（局部单帧掉通道精确落到对应帧 `frames[i]`）；开启 `--require-missing-channel-reasons` 时在写盘/发布前 fail-closed 拦截。

## 铁律四：存储淘汰优先级与坏 Skill 反向归因纠偏闭环

### 存储留存与容量淘汰优先级

1. **默认全量留存独特数据**：绝不主动删除带局部异常标签（单帧穿岩/棋盘格/局部糊帧/缺通道但已打标）的独特场景数据；下游可通过 `quality_pass` / `quality_flags` 精准跳过单帧或用于特定鲁棒性训练。
2. **仅在存储水位告警时按序淘汰**：
   - **第一优先淘汰（最先删）**：经 `G-RT5`、`G-RT6` 或 `SPATIAL_FENCE` 判定高度重复的冗余批次（同机位重拍、长时间静止灌水、可由更高质量完整集完全覆盖的重复副本）；
   - **第二优先淘汰**：已无损归档后的原始未压缩中间产物（`.raw` / 临时预览缓存），前提是归档 SHA-256 校验通过；
   - **最后审慎评估**：仅在人工复核确认零训练价值（如整段全黑损坏、通道彻底错乱）且留存归因审计记录后，方可归档清理。

### 坏 Skill 反向归因与纠偏闭环

当某一门禁（`failed_gates`）或缺陷标签（`tags`）在同一游戏/平台反复触发时，严禁只靠下游打标掩盖，必须执行四步单向纠偏：

1. **异常聚类定位**：按 `(game_id, platform, failed_gates, tags)` 汇总 `quality_annotations.json`，识别重复触发的模式性缺陷（如缺失 `ui_layer` 开关、相机贴墙路径、特定场景棋盘格淡出）。
2. **反向追责对应 Skill**：回溯触发该批次的采集/回放/打包 Skill，检查其前置参数、机位走位约束、通道开关核对清单是否存在盲区或过期指令。
3. **先修 Skill 与确定性门禁**：更新对应 Skill 的防错步骤与硬检查条款，并在 `HGamey/experiments/dataset/` 同步补齐确定性规则与 `pytest` 回归单测（遵循双审 + 双 CI 流程）。
4. **回归验证闭环**：用更新后的 Skill 采集验证批次并通过全套 `G-RT1..G-RT10` + `SPATIAL_FENCE` + `CHANNEL_BASELINE` 核验，确保旧问题不再复发，历史批次保持标注留存可追溯。
