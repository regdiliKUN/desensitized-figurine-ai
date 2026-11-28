# 手办服装自动解算（garment）

目标：素体 OBJ + 角色立绘多视图 → 自动生成洛丽塔类服装版片 → Warp 布料解算 → 后处理 → 可打印 STL，
接入 `E:\Figure AI` 手办 AI 流水线。方案与决策见交接文档《服装解算自动化_对话交接.md》。

## 目录

```
E:\Figure AI\garment\
├── .venv\                     Python 3.9 虚拟环境（pygarment + 自编译 Warp）
├── gc_pipeline\               ★ 本项目代码
│   ├── gcenv.py               GarmentCode 运行环境（切工作目录/sys.path）
│   ├── run_design.py          设计参数 → 版片 → Warp 解算（一条命令）
│   ├── body_measure.py        阶段1：素体自动分区 + 26 项尺寸测量（mean_all 标定）
│   ├── body_measure_calib.json  测量标定因子（calibrate 自动生成）
│   ├── make_anime_proxy.py    把 mean_female 变形成动漫比例代理素体（压力测试用）
│   ├── lolita\                洛丽塔模板：petticoat.py（钟形撑裙）、sim_body.py（解算碰撞体+关键帧+内层）、lace.py（程序化花边）
│   ├── designs\               设计参数覆盖文件（只写与默认值不同的项；lolita_v1 = 当前洛丽塔模板）
│   ├── sim_props\             解算参数变体（steps_30/120：提前截停，看中间过程）
│   ├── export_print.py        阶段5 出件：GPU 精确距离场 → 加厚/填实/花边并入 → 水密 STL（mm，Z 向上）
│   ├── gpu_dist.py            4090 上 Warp：点/整网格到网格的精确距离、射线测壁厚
│   ├── qc.py                  阶段6 质检：壁厚（GPU 射线）、水密/连通、解算穿模、视觉模型找缺陷/比对立绘 → 得分+修改建议
│   ├── qc_loop.py             质检闭环：生成→质检→改参数→重跑（上限 3 轮）→ BEST_*.stl
│   ├── fill_params.py         阶段2 立绘填参：多视图 → 本地视觉模型分组提问 → 加权投票 → designs/auto_<名>.yaml
│   ├── lolita	emplate.py     洛丽塔窄参数模板（12 个离散选项）↔ 多层设计文件
│   ├── tools\                 maya_export_obj / preview_body / render_layers / blender_decimate / cpu_consistency
│   └── test_bodies\           测试素体
├── output\                    每次运行一个子目录：版片 svg/png、spec json、解算 obj、渲染图
└── third_party\
    ├── GarmentCode\           官方仓库（有 1 处本地补丁，见下）
    ├── NvidiaWarp-GarmentCode\  GarmentCode 定制版 Warp 1.0.0-beta.6（有本地补丁）
    ├── cuda-12.8\             便携 CUDA 12.8（NVIDIA 官方分组件包合并，未系统安装）
    ├── winsdk\                指向 Windows SDK 10.0.26100 的目录联接（Warp 编译用）
    └── build_warp.bat         重新编译 Warp
```

## 常用命令

```powershell
cd "E:\Figure AI\garment\gc_pipeline"
$py = "E:\Figure AI\garment\.venv\Scripts\python.exe"

# 新素体：自动测量 + 分区 + 安装到 GarmentCode（会统一缩放到 1.65m 解算）
& $py body_measure.py measure D:\path\body.obj --name anime01

# 生成版片并解算（--no-sim 只出版片）
& $py run_design.py designs\lolita_v0.yaml --body anime01

# 重新标定测量（改了 body_measure.py 的测量定义后）
& $py body_measure.py calibrate
```

## 本地补丁（升级上游时要重做）

- `NvidiaWarp-GarmentCode/warp/build_dll.py`：`WARP_GENCODE` 环境变量只编本机架构；
  nvcc 加 `-allow-unsupported-compiler`；vswhere 加 `-products *` 以找到 BuildTools。
- `GarmentCode/pygarment/meshgen/sim_config.py`：存在 `<body>_segmentation.json` 时使用素体自带分区。
- `GarmentCode/assets/garment_programs/bodice.py`：后片腰省位置限制在腰宽 85% 内（动漫素体背窄时外侧省落到侧缝，版片退化）。
- `GarmentCode/pygarment/meshgen/garment.py`：续算 `GC_WARM_START`（见“姿势过渡解算”）；碰撞体关键帧动画——存在 `<body>_anim.npz`（frames, verts）时，
  解算中按帧线性插值替换碰撞体顶点并重建 BVH，最少解算帧数自动延到最后关键帧之后。撑裙撑开、手臂加粗收回都靠它，以后的姿势过渡也用它。

## 素体导入

- Maya `.mb`：`mayapy`（用 Maya 2026；2023 的 standalone 加载失败）跑 `tools\maya_export_obj.py`。
  Maya 不认中文路径，先复制到英文路径。退出时报 GIL 错误无影响。
- `tools\preview_body.py`：三视图点云，检查姿势朝向。

## 环境要点

- Warp 用 CUDA 12.8 + MSVC 14.41（VS2022 BuildTools）编译。VS 2026 的 MSVC 14.51 标准库与 CUDA 12.8 不兼容，不要用。
- 依赖 numpy<2。DNS 偶尔解析失败，pip 带 `--retries 15`。

## 洛丽塔模板（第 3 步，进行中）

设计文件里 `design:` 是 GarmentCode 参数，`lolita:` 是本项目扩展：

```yaml
lolita:
  petticoat: {fullness: 0.8, bell_power: 2.2}   # 隐形钟形撑裙
  inflate_arms_cm: 1.5                          # 解算初期手臂临时加粗（默认 1.5）
```

每次解算都会生成派生碰撞体 `<body>__sim`（`lolita/sim_body.py`）：
- 帧 0–120：手臂沿法线加粗 1.5cm、撑裙贴身；120–420：手臂收回真实粗细、撑裙撑开成钟形。
- **为什么加粗手臂**：开始几帧缝合力快速拉拢前后袖片，动漫上臂半径仅 ~2.7cm（真人 ~4.5cm），布料直接穿过手臂，
  袖子掉到手臂下方并扯坏上衣（第 120 帧截图可见）。加粗后泡泡袖从 700–980 处穿模降到 0。
- **撑裙轮廓**：从腰下 4cm 起（贴身 0.4cm，避免布料挂在上沿），钟形最大半径 = fullness × 第一层裙布宽 / 2π，
  在第一层裙长 80% 内扩张完，以下直筒；下面的裙层布更多，自然散开。最早按每层布宽分别限幅，层间出现台阶，裙子坐在“架子”上，已弃用。
- 撑裙顶点在分区里归为左右腿，裙子仍按腿部规则过滤手臂碰撞。

泡泡袖 = 短袖（length 0.28）+ 袖身放宽（end_width 1.8）+ 袖山抽褶（connect_ruffle 1.6）+ 袖口带（CuffBand，top_ruffle 1.8）。
裙身 = 腰围 3.3 倍抽褶矩形 + 两层荷叶（level_ruffle 1.5）。

| 洛丽塔 v1 解算 | 穿模 | 自碰撞 | 用时 |
| --- | --- | --- | --- |
| maya_female（真实动漫素体） | 0 | 13 | ~90s |
| anime_proxy | 0 | 48 | 41s |
| mean_all | 0 | 127 | 60s |

回归：v0（喇叭袖）在 maya_female 上开了手臂加粗后从 0 变 5 处穿模（阈值 35 内）。

### 里外多层（lolita_v2）

`lolita.layers` 由内到外列出各层，每层在公共 `design:` 上再覆盖（见 designs/lolita_v2.yaml：内层长荷叶衬裙 + 外层连衣裙）。
- 逐层解算：第 k 层的碰撞体 = 素体 + 撑裙 + 前 k-1 层解算结果。
- 内层作为碰撞体时也做关键帧：开始压到“贴身半径 + 0.6cm×层号”，120–420 帧恢复真实形状
  （外层裙片初始摆在身体前后 z≈+25/−20，不压缩会一开始就在内层钟形里面）。
- 撑裙按最内层的第一层裙布计算；外层裙布要多于内层（v2：内 3.3×腰围，外 3.8×）。
- 内层必须有腰带：无腰带时抽褶矩形顶边不收拢，整条裙掉到地上；sim_body 会检查并报错。
- 输出：各层 `<层>_sim/*_sim_sim.obj`、`layers_combined.obj`、`layers.png`（Blender 分层着色四视图）。

| lolita_v2 | 内层 穿模/自碰撞 | 外层 穿模/自碰撞 |
| --- | --- | --- |
| maya_female | 0 / 4 | 5 / 120 |
| anime_proxy | 0 / 43 | 8 / 280 |
| mean_all | 0 / 232 | 22 / 389（自碰撞超 300 阈值，被标失败） |

外层在标准体上自碰撞偏高，可降外层 skirt.ruffle 试试。

### 偶发崩溃与自动重试

长时间满负荷后会随机崩溃（python39.dll 访问冲突、"unknown opcode"），位置各不相同（版片积分、warp 导入时的 ast、碰撞过滤）。
2 进程确定性计算一致性检查 150s 出现 1 次结果不一致 → **硬件计算错误**（全核 90s 0 错误）。
本机 4 条 DDR5-6000 XMP + Z690 + i9-13900K（微码 0x12F 已是最新），最可疑是四条内存跑 6000。
应对：`run_design.py` 每层在独立子进程运行，崩溃或无产出则清理后重试（最多 3 次），日志 `log_<k>_<层>.txt`。
检查脚本：`gc_pipeline/tools/cpu_consistency.py`（`python cpu_consistency.py 150 2`，健康机器 mismatches 应为 0）。

### 程序化花边（lolita/lace.py）

```yaml
lolita:
  lace:   # 每项：layer 层名，edge = hem|sleeve|neck|waist，其余为花边参数（解算尺度厘米）
    - {layer: under, edge: hem, width_cm: 4.0, scallop_cm: 3.5}
    - {layer: dress, edge: sleeve, width_cm: 2.0, scallop_cm: 2.0, flare: 0.4, hole_cm: 0.35}
```
- 解算网格各版片独立，先按 0.2cm 焊接缝合点，再取边界环自动分类（居中最低=hem，居中最高=neck，靠腰=waist，偏离中线=sleeve）。
- 带状网格沿“布料延伸方向”向外长出：扇形下沿（整数个，首尾闭合）、细褶（ruffle_cm/pleat_cm）、外扩（flare）、扇形中心打圆孔。
- 上沿伸进布里 0.5cm 并内收 0.15cm（打印时与布料融合，又不露出锯齿）；只有垂下部分会被推离素体/内层（推重叠区会翘出碎片）。
- 孔径默认 0.9cm（1/7 打印约 1.3mm），更小的孔打印不出来，所以默认不打小孔。网格步长 0.12cm 才能打出圆孔。
- 输出单面网格 `lace_<层>.obj`（cm），加厚放到出件后处理。花边步骤也在子进程里跑并自动重试。
- 特写渲染：`render_layers.py ... zoom=0.36,0.66`（米）。

### 出件（export_print.py）

设计文件加 `lolita.export: {wall_mm: 1.0, lace_wall_mm: 0.8, fill_cm: 1.2, target_faces: 600000}` 即在流程末尾出件；
也可单独跑 `python export_print.py <run_dir> [--height-mm 195]`。产出 `figure_<高>mm.stl`、`export_report.json`、`print.png`。

1. **精确距离场（GPU）**：整个体素网格（0.25cm ≈ 打印 0.3mm，约 8 千万体素）在 4090 上用 Warp 网格 BVH 求到素体/布料/花边的精确距离，约 3.6s
   （CPU KD 树做同样的事要几分钟；300 万点对比：GPU 0.64s vs CPU 156s，结果中位差 0.004mm）。
   素体符号：贴近表面用最近面法线，远处用“表面壳 + 填洞”的体素内外判断（法线符号远处不可靠，曾导致 8.9 万碎块）。
2. 布料/花边 = 距离 − 半壁厚（打印 1.0 / 0.8mm）；并集取最小值。
3. **层间填实**：对 素体∪布料 做半径 1.2cm 闭运算，把“闭运算后的整体”只从外表面往里收 1.5 体素再与精确场取并
   ——缝隙内部填满、光滑表面上的体素级台阶缺口不会鼓包（之前腿上满是小疙瘩）。
   注意不能只收缩“填料本身”：那样填料与身体/布料的接触面也被收掉，留下 0.45mm 内部窄缝，上衣变成薄壳（质检测出来的）。
   花边在填实之后并入，孔眼不会被填。
4. 封闭空腔填满 → marching cubes（在连续距离场上取等值面，没有体素“木纹”）→ 去碎块 → Taubin 3 次。
5. **减面用 Blender Collapse**（`tools/blender_decimate.py`）：quadric 减面（fast-simplification）到 60 万面会破坏水密，Blender 能保持水密。
6. 坐标转为打印约定：mm、Z 向上、脸朝 −Y、脚底 z=0。打印高度默认恢复素体原始尺寸（按原文件单位猜 cm/mm/m，取落在 80–400mm 的）。

maya_female 上的 lolita_v2：195.4mm 高、60 万面、水密、单一实体、树脂 96.9cm³，出件约 70s。
注意 fast-simplification 0.1.9 要求 numpy≥2，但实测在 numpy 1.26 下可用；**不要升级 numpy**（GarmentCode 需要 <2）。

### 质检与闭环（qc.py / qc_loop.py）

```powershell
& $py qc.py <run_dir> [--ref 立绘正面.png 立绘侧面.png] [--no-vision]      # 单次质检 → qc_report.json、qc_thin.png（薄壁标红）
& $py qc_loop.py designs\lolita_v2.yaml --body maya_female [--ref ...]     # 闭环，输出 output\qcloop_*\BEST_*.stl
```
- **壁厚**：每个面中心沿 −面法线在 4090 上射线测到对面距离（60 万面 <0.2s），薄于 0.6mm 的面积 >2% 判不合格；
  薄壁按连通性聚类，并用 GPU 距离判断**归属**：离素体 <0.6mm 算素体细部（指尖/耳廓/脚趾，加厚布料无效，只提示），
  否则归最近的布料层或花边（出件时记录了坐标变换 export_report.json → transform）。导出外偏 0.1mm 的红色薄壁面叠加渲染。
  （最初按高度猜部位，把内衬裙花边当成“腿脚”，闭环一直去加厚布料、白跑三轮。）
- **解算**：各层 body_collisions 超过 35（与 GarmentCode 自己的失败阈值一致）扣分；自碰撞 >300 扣分。
- **视觉缺陷**：本地 Ollama `qwen2.5vl:7b` 看正面渲染找破洞/尖刺/碎片/撕裂；严重度 ≥5 才算问题（灰模型上“穿模”常误报）。
- **与立绘比对**：用填参的同一套分组问题（27B）判读成品的分层着色渲染（正/侧），与立绘的模板参数逐项对比 →
  相似度 + 带方向的修改（成品比立绘短一档 → skirt_longer +1 等）。闭环据此把**模板参数挪一档**、用模板重新生成设计。
  （最初让 7B 直接给“相似度+四个建议”，四项全答“要”，一次改 11 个参数，第 2 轮没有任何改善。）
  立绘参数存在设计文件 `template_meta.art_params`，闭环中不变；`template_params` 是当前用来生成的参数。
- Ollama 需先启动（模型目录 E:\ollama\models）；视觉模型用完自动卸载（27B 占 18GB 显存，会和解算抢）。
- **通过条件**：没有任何问题（包括与立绘不符）。
- **修改规则**：花边薄 → lace_wall_mm +0.2、布料薄 → wall_mm +0.2（只重新出件）；某轮改完得分没提高就停；穿模 → inflate_arms_cm、petticoat.margin_cm +0.5（重新解算）；
  立绘建议 → skirt.length ±0.05、ruffle ±0.3、撑裙 fullness ±0.05、袖 end_width/connect_ruffle ±0.2、裙层数 ±1。
- 验证：`QC_LIMITS='{"fail_mm":1.0,"max_thin_area":0.03}'` 调严后，第 1 轮 70 分（内衬裙花边薄）→ 花边 0.8→1.0mm 仅重出件 → 第 2 轮 100 分。
  正常阈值下 lolita_v2@maya_female 第 1 轮 94 分通过。
- 首次质检就抓到了真实问题：上衣与身体之间的内部窄缝（薄壳 3.7% 面积），修正填实算法后降到只剩指尖/耳廓的零星小点，得分 54.6 → 83。

### 立绘自动填参（fill_params.py + lolita/template.py）

```powershell
& $py fill_params.py 正面.png 侧面_left.png 背面_back.png --name chara01                       # 只填参
& $py fill_params.py 正面.png 侧面_left.png 背面_back.png --name chara01 --run --body maya_female  # 填参后直接跑闭环
```
- **窄参数模板**（12 个离散选项）：外裙长度 mini/above_knee/knee/below_knee、蓬度 flat/a_line/bell/cupcake、
  衬裙 none/short/long + 层数 0–3、外裙层数 0–2、袖型（无袖/短泡泡/短直/长直/长泡泡带袖口）、领型、
  外裙摆/衬裙摆/袖口花边 + 宽度、腰带。规则换算成多层设计（内层自动带腰带、外层抽褶 ≥ 内层×1.15、撑裙 fullness 等）。
- **视觉模型**：默认 `qwen3.8:27b`（本地 Ollama，原生多模态，每次约 12s），不可用时退回 `qwen2.5vl:7b`。
- **一定要分组提问**：一次问 12 道题时 7B 会套模板（两张完全不同的立绘答案几乎一样）；拆成 裙子/衬裙/上身/花边 4 组
  针对性问题后，“下摆下面是衬裙还是灯笼裤”“外裙几层”“长短袖”都答对。
- **按视图加权投票**：袖型/领口/腰带主要看正面，长度/蓬度看侧面；有无花边平票取“有”。
  （等权多数票时，侧面+背面两票“无袖”压过了正面的“泡泡袖”。）文件名含 left/right/side=侧面、back=背面，否则第一张为正面。
- 输出 `designs/auto_<名>.yaml`，里面 `template_params` 是最终选项，`template_meta` 记录每个视图的回答、置信度、低置信项。
- 测试立绘用手办流水线生成：`python fig.py img "<tags>" --model pony`、`python fig.py multiview <主图> --views left back`
  （ComfyUI 要用 `ComfyUIenv\Scripts\python.exe main.py` 启动；跑解算前把 27B 模型卸载：`keep_alive: 0`，否则占 18GB 显存）。

| 测试立绘 | 关键判读 | 结果 |
| --- | --- | --- |
| A 黑粉甜系（正/侧/背三视图） | 膝上、钟形、长衬裙 2 层、短泡泡袖、全花边、无腰带（系带束腰） | ✅（领口判圆，实为方领；花边宽度低置信） |
| B 黑白哥特（单张） | 膝上、**无衬裙（是灯笼裤）**、外裙 2 层、长袖、只有裙摆花边、有腰带 | ✅（分组提问前三项全错） |

**端到端（立绘 A → 填参 → 闭环 → STL）**：
- 首版裙长档位偏长：模板已挪到最短的 mini，渲染仍被判“膝下”（对照图确实到膝盖）→ 按 maya_female 重新标定
  `_LEN` mini/above_knee/knee/below_knee = 0.16/0.22/0.30/0.40（原 0.24/0.32/0.40/0.50），衬裙露出 0.04/0.08（原 0.08/0.16）。
- 标定前闭环：85.6 → 91.3（蓬度、外裙层数被修正）→ 长度到边界无可改，停止。
- 标定后：**第 1 轮 93.4 分通过**，与立绘相似度 8.8/10，两层 0 穿模，薄壁 0.08%。
  `output\qcloop_auto_charaA_maya_female_261120-180157\BEST_figure_195mm.stl`
- 仍偏窄：立绘是夸张的蓬蓬裙，受素体腰围 47cm 能挂的布量限制，cupcake 已是模板最大档。
- 裙长标定只在一个素体上做过，换素体后可能要再标定。

### 姿势过渡解算（pose_transition.py）

```powershell
& $py pose_transition.py <A-pose 运行目录> poses\stand_hands_front.json [--amp 1.0] [--auto-amp]
```
- **姿势来源**：Maya 素体的 Advanced Skeleton 绑定（324 骨骼，FK/IK 控制器）。`poses/*.json` 写 FK 控制器旋转增量（度），
  `tools/maya_pose_frames.py` 用 mayapy 从 A-pose 线性插值导出 N 帧蒙皮顶点（腿自动切到 FK；OpenMaya 直接读世界坐标）。
  轴向（`tools/maya_axis_test.py` 实测）：肩 +Y 手臂下放、+Z 前抬；肘 +Z 前弯；髋 +Z 前迈；膝 −Z 后弯。
- **对齐**：`lolita/pose.py` 用第 0 帧按 body_measure 同样规则规范化，再按最近点映射到解算素体的顶点顺序（误差 0）。
- **续算**（GarmentCode 本地补丁 `GC_WARM_START`）：模型仍用平铺版片构建（保留真实原长），粒子位置换成该层 A-pose 结果。
  姿势过渡时关掉腰/领固定约束和参考形状拖拽（它们按 A-pose 身体位置工作）。
- **碰撞体动画**：第 0–20 帧 A-pose，之后每 40 帧推进一个姿势帧（9 帧 → 第 340 帧到终态），再静置到稳定；
  撑裙静止；内层衣服作为外层碰撞体时从它的 A-pose 结果线性过渡到它的终态。
- **终态**：安装 `<body>__posed`，在终态衣服上重新生成花边 → 出件 → 质检。`--auto-amp` 质检不过时按 ×0.7、×0.5 幅度重跑。

| 立绘 A 成品 + 站姿（双臂下放 15°、前抬 10°、肘前弯 35°，右腿前迈 12°、膝弯 15°） | 结果 |
| --- | --- |
| 过渡位移 | 最大 35.7cm（手部），9 帧 |
| 内层 / 外层 | 0 / 0 穿模，自碰撞 38 / 100 |
| 出件 | 195mm 高、宽 78mm（原 A-pose 122mm），水密 60 万面，树脂 93.6cm³ |
| 质检 | 100 分 |

注意：裙子的布料仍按“腿部”规则忽略手臂碰撞（A-pose 时手垂在裙子高度需要这样）；姿势里让手压到裙子上时手会穿过裙子，
需要时再给姿势过渡单独关掉这个过滤。

## 成型质量改进（2026-11-20 用户反馈后）

用户在 3D Builder 里看首版 STL：碎面、孔洞、表面不规则凹凸、大片斜向明暗块、服装和素体融为一体 —— 不可用。
原因与改法（都是流程级默认，不针对单件）：

| 问题 | 原因 | 改法 |
| --- | --- | --- |
| 斜向明暗块 | Blender 减面 140 万→60 万，平缓处变成大块细长三角 | **不减面**（分件模式不减；融合模式 target_faces 默认 0） |
| 皱巴巴、褶边一团 | 解算网格 1cm 太粗；弯曲刚度 1（“非常软”）；解算结果直接用 | `sim_props/figure_default.yaml`：网格 0.7cm、15 子步、刚度 60；解算后统一后处理 |
| 孔洞 | 花边孔眼打在乱皱的褶边上像破洞 | 孔眼默认关闭（`hole_cm=0`） |
| 软边、塌 | 体素融合把边缘磨圆 | 锐利边加厚：内外两层表面 + 平直侧壁 → 直角棱边（手办做法） |
| 和素体融为一体 | 按交接文档做了“合并单一实体” | **分件出件**：素体 / 各层服装（含该层花边）各一个 STL，同一坐标系叠放即原位 |

解算参数对比（lolita 两层，maya_female）：0.5cm 网格无论刚度都大面积自相交（5000–10000 处，需更多子步也压不住）；
0.7cm + 15 子步稳定（自碰撞 0/136）；刚度 60 比 20 更“有型”（袖子更鼓、衬裙更挺），单件约 140 秒。

**后处理**（`lolita/finish.py`，`run_design` 的 post 步骤，姿势过渡同样）：
- 按 OBJ 原始顶点编号读取（`load_obj_raw`）：GarmentCode 输出的缝合点本来共用顶点编号，trimesh 默认按 UV 把它们拆开，
  版片才“看起来”各自独立；按距离焊接会误焊（腰口被焊到别处、产生非流形边），所以不再按距离焊接。
- 法线统一朝外（背离身体）→ 中点细分 → 保边 Taubin 平滑（边界顶点固定，下摆轮廓不被磨圆）。
- 花边在后处理后的网格上生成。

**分件出件**（`export_print.py`，`mode: parts` 默认；`fused` 为原体素融合，`both` 两者都出）：
- 每层：`finish.solidify` 加厚到 wall_mm（打印尺度），厚度先往里长（不超过到身体/内层的距离，GPU 计算），不够再往外长。
- 花边每条带单独加厚（lace_wall_mm）后并入该层。输出 `part_body_*.stl`、`part_<层>_*.stl`、`figure_*.stl`（全部叠放）、
  `parts_detail/`（每层布料/每条花边的子实体，供质检）。实测全部水密，加厚+导出约 10 秒。

**质检**（分件模式）：按层把布料和花边拼起来做“并集测厚”（GPU 射线按进出计数，打到相邻重叠褶子不算变薄），
并剔除埋在其它实体里的面（打印并集里不存在）；新增“服装穿进素体”比例（>2% 判问题）。
（普通测厚在抽褶处把“打到相邻褶子”误算成 15% 薄壁。）

### 第二轮反馈修正（平直着色检查）

用户在 3D Builder（按面平直着色）里看到：袖子内侧异常拉伸、花边厚重且互相挤压、胸口“地膜”网格纹、腰部抽褶破面、裙面疙瘩。
`render_layers.py` 加了 `flat`（平直着色，与 3D Builder 一致）、`yaw=`/`pitch=`/`at=`（自定义视角、仰视、取景中心），之后都用平直着色检查。

| 问题 | 原因 | 修正 |
| --- | --- | --- |
| 袖子内侧被拉成板状 | 花边“推离碰撞体”用“环中心→外”的半径方向；袖口内侧的半径方向正指向躯干，花边被推进躯干 | 改为沿碰撞体表面法线推（`finish.Collider`），位移沿花边平滑、上限 1cm |
| 裙面疙瘩、腰部破面 | 只在细分后平滑 12 次，解算网格 1–2cm 的抖动还在 | 先在解算分辨率上 Taubin 30 次（去抖动，3–8cm 大褶保留），再细分两次（面数 ×16，每次后轻平滑），最后沿法线推离素体/内层 |
| 胸口方格纹 | 上衣贴身，被推离时“拓印”了素体的低面数棱角（素体本身 2.4 万顶点，导出 STL 也是一块块面片） | `finish.smooth_body`：素体细分两次 + 平滑（相当于 Maya 平滑预览），碰撞体和导出素体都用它（缓存 `<body>__smooth.obj`） |
| 花边厚重 | 0.8mm + 单侧加厚在褶顶翻折自交 | 花边默认 0.6mm、两侧对称加厚、褶距 3cm；质检薄壁线改 0.5mm（树脂可靠下限） |
| 渲染“破洞” | 特写时相机距离按取景高度算，进到模型里被近裁剪 | 相机距离按整个模型尺寸算 |

结果（全幅度站姿）：连衣裙 69 万面、衬裙 53 万面（加厚后 139/107 万面），全部水密，质检 100 分，薄壁 0.74%，服装进素体 0.15%；
后处理 15 秒、分件出件 25 秒。

### 领口与腰线

| 问题 | 原因 | 修正 |
| --- | --- | --- |
| 领口正下方前片的一团塌皱 | `Collider.push_out` 只看最近点：领口处最近的素体点在锁骨/脖子侧面，沿那里的法线把布料横着推，挤成一团 | 推离加切向限制 `max_tangent=0.6cm`：最近点不在正下方（切向偏移大）的不推 |
| 腰线下方抽褶处一颗颗小方块 | 拆开渲染加厚件：外表面干净，碎块全是**内表面**。褶顶曲率半径小于向内加厚量，内偏移面翻折、从布料外侧穿出 | ① 偏移方向用平滑 40 次的法线场；② `finish._fix_inner_poke`：GPU 求内表面各点到布料中面的带符号距离，落到外侧（本应在内侧）的点及一圈邻点的向内厚度逐步 ×0.6 收缩，直到不穿出；③ 紧贴素体处原本全部向内加厚（外侧≈0），收回后总厚度不足 30% 的缺口补到外侧，先扩散成平缓鼓包（≤0.3mm）再加 |

试过但撤回的：按净空限制加厚量（褶面出现麻绳状扭曲）；按偏移面三角形翻转缩小偏移（内表面大面积变薄，出现裂缝）；把收回的厚度不经扩散直接转到外侧（外表面堆出 1mm 台阶，更糟）；保底厚度留在内侧（这些点内表面收不回去，残留小碎块）。

结果：质检 100，水密，薄壁 0.7%，出件 29 秒；腰线加厚残留已清除。极近特写下背面腰缝有一处约 1mm 的窄折，来自解算布面本身（加厚前的外表面就有）。

### 第三轮反馈：裙面棱线、胸部贴身、袖口花边穿进胳膊

| 问题 | 原因 | 修正 |
| --- | --- | --- |
| 斜看裙子，褶棱凹凸不平 | 各向同性平滑去不掉沿棱线方向 2–6cm 的起伏（再加大会把褶本身抹平） | `finish.fold_smooth`：腰线以下只沿“重力在布面上的投影”方向（≈褶走向）做 Taubin 150 次，棱线顺直、褶的横截面不动 |
| 胸部像贴着素体的胸型 | ① 解算本身：GarmentCode `FittedShirt` 胸围零放量、胸下省收到正好腰围，布料像紧身衣（原始解算与后处理剖面一致，不是后期改的）；② 出件加厚：贴身处外加厚量≈1mm、离开素体处为 0，交界正好在胸型轮廓上，外表面被“印”出一道胸型棱 | ① `finish.taut_membrane`：胸前（腰线到胸点上方 6cm、乳头外侧 9cm 内）分别沿竖向/横向做“只向外”的拉普拉斯，凹处填平、胸点不动——胸点到腰拉成直面、乳沟撑平（马鞍面上各向同性版本不动，实测）；② `solidify` 外加厚量先扩散再平滑成缓变场 |
| 袖口花边穿进胳膊（最深 1.4cm） | 推离单轮、上限 1cm、推完平滑把位移摊薄、伸进袖里的几排不推 | 多轮推离（每轮后平滑，最后一轮不平滑），伸进袖里的几排也保证不在皮肤里 |

结果：质检 100，水密，薄壁 0.9%，服装进素体 0.03%，花边进素体 0。

### 上衣胸围放量（版型层面，重新解算）

GarmentCode 本地补丁（`patches/GarmentCode_local.patch`）：设计参数 `shirt.bust_ease`（cm，总量，只加在前片，模板默认 3）。

| 试验 | 原始解算（加厚、张紧膜之前）的结果 |
| --- | --- |
| 放量 6cm | 前片侧缝上方挤出 ~1cm 短边，0.7cm 网格下两端缝成同一点，`StitchingError`；>3cm 都会这样 |
| 放量 3cm，底省随宽度变宽（原逻辑） | 多出的布全被收进底省，变成更深的罩杯，仍然贴身（胸下沿甚至更低） |
| **放量 3cm，底省按放量前宽度算**（采用） | 乳沟处布料撑起 0.2–0.5cm、胸点到腰自然垂下，胸下有少量松量褶；腰缝多出的 3cm 由裙子抽褶吸收 |

代价：连衣裙自碰撞计数 336（旧版 269），超过质检上限 300，质检 95 分（不通过，仅此一项）；渲染检查没有可见穿插。

### 自碰撞调查与“末段择优”（2026-11-21）

v7 质检唯一不过：连衣裙自碰撞 336（上限 300）。

- **位置**：`tools/self_collision_map.py` 复现 GarmentCode 计数（与日志一致），几乎全在裙子腰口抽褶带（腰缝下 0–7cm）。GarmentCode 缝合时两边取同样顶点数，3.3 倍抽褶的裙片上沿在缝线处被压成 0.21cm 一格（网格 0.7cm），只能折成“手风琴”互相穿插；藏在褶里，渲染看不到。
- **计数是随机的**：布料从不静止（跑满 2400 帧），同一次解算内在 30–200 间跳；同参数重跑末帧 215 / 47 / 95。起点低也不代表姿势过渡后低（47 → 230）。
- **调参无效**：弯曲刚度 120/200、阻尼、子步 25、碰撞厚度，差异都在随机波动内（`tools/layer_sweep.py`，结果在 `output\sweep_dress_*`）。粒子间碰撞太慢。
- **末段择优（采用为默认）**：GarmentCode 补丁，`sim.config.selfcol_best_from`（`figure_default.yaml` 设 1200）起每 `selfcol_best_every`（50）帧数一次“自相交 + 8×穿模”，没达到静止时输出最少的那一帧。实测 198→111、122→78。姿势过渡沿用 A-pose 的参数文件，自动继承。
- **胸前张紧膜限定到上衣前片**：原来只按位置圈区域，把袖子/腋下也算进去，前片被推进袖子，腋下新增约 118 处自相交（质检只看原始解算，没统计到）。现在用 `<层>_sim_sim_segmentation.txt` 的版片标签（`finish.front_panel_weight`），只作用于 `*_ftorso` 和前片之间的缝线顶点。实测张紧膜前后自相交 204→204、腋下 0（旧：204→339、腋下 118）；胸下抬升略小（约 0.2–0.4cm）。

v8（以上两项 + 姿势用 `test_bodies\raw\body_e2e2_charaA.mb` 骨骼）：连衣裙自碰撞 A-pose 69、姿势后 122（v7 为 215→336），腋下穿插消失；质检 100 分。两层仍都报 `static_equilibrium`（布料 2400 帧内没静止，本项目每一次解算都如此），用户决定这一项只记录不扣分（`qc.py` 里单独排除），其它解算失败仍扣 5 分。

新工具：`tools/self_collision_map.py`（定位穿插）、`tools/layer_sweep.py`（只重算单层扫参，**必须 `--parallel 1`**，多个解算抢 4090 会饿死）、`tools/deliver.py`（复制分件 + 5 张平直着色检查图）。

另：`gcenv.py` / `pose_transition.py` 给子进程设 `PYTHONUTF8=1`——解算参数文件有中文注释，直接命令行启动时子进程按 GBK 读会失败。

## 接入手办 AI 流水线

**命令行**（在 `E:\Figure AI` 下，系统 Python 即可；内部会切到 garment 自己的 `.venv`）：
```powershell
python fig.py garment "I:/建模资产库/02_模型库/maya女性素体.mb" --art 正面.png 侧面_left.png 背面_back.png --pose stand_hands_front
python fig.py doctor      # 第 [7] 项检查 Warp/GarmentCode、Blender、mayapy
```
参数：`--pose`（poses 目录下的名字，不写=A-pose）、`--model-height`（mm，0=素体原尺寸）、`--name`、`--out-dir`（默认最终成品目录）、`--max-rounds`。

**控制中心**（启动器.html）：导航“👗 服装解算”卡片 —— 选素体（.mb/.obj）、选立绘（可多选）、选姿势、成品高度、角色名 → 开始。
后端 `control_server.py`：`/api/run` 的 `garment` 模式（白名单 + 参数校验：素体扩展名、立绘存在、姿势名只能取 poses 目录、.obj 不能做姿势过渡、高度 50~500mm），
`/api/garment_poses` 列姿势，文件对话框新增 `kind: body`。

**统一入口** `gc_pipeline/garment_cli.py`：素体（.mb 自动用 mayapy 导出 OBJ，中文路径先复制）→ 测量/分区/安装 → 自动启动 Ollama → 填参 →
质检闭环 →（可选）姿势过渡（`--auto-amp`）→ 交付 `服装_<名>_<时间>_<高度>.stl` + `print.png` / `layers.png` / `qc_report.json`。
最后一行 `[GARMENT_RESULT] {json}` 供程序解析。`fig.py garment` 启动前会请求 ComfyUI 释放显存。

**仓库**：`E:\Figure AI` 的 `.gitignore` 已忽略 garment 的 `.venv`、`third_party`、`output`、`test_bodies`（含素体原文件）、自动生成的设计文件；
对第三方仓库的本地修改导出在 `garment/patches/`（`git apply` 回去即可）。

待做：镂空省树脂、配饰支线。

## 进度（落地路线第 1 步：素体披衣验证）

| 项 | 状态 |
| --- | --- |
| Warp/GarmentCode 在 Windows + 4090 跑通 | ✅ 官方衬衫 56s，0 穿模 |
| 洛丽塔 v0（贴身上衣+袖+腰带+两层抽褶裙）在标准人体上 | ✅ 22s，0 穿模 |
| 素体自动测量 | ✅ 男女标准体验证中位误差 1.4–1.9%；裆-臀距、肩斜偏差可达 20% |
| 素体自动分区 | ✅ 与官方分区 IoU 0.91–0.99 |
| 动漫比例代理素体（头身比≈5.4、长腿、细腰）解算 | ✅ 35s，0 穿模（裙摆少量顶点未完全静止） |
| 真实动漫素体 maya_female（头身比≈6，腰 47cm，头身分开两个网格） | ✅ 带袖 0 穿模（制版修正后）；腋下仍有少量布料堆积（自碰撞 128），留到第 3 步泡泡袖重做 |

制版修正（`run_design.py: adapt_body_for_drafting`）：动漫素体胸部很深，按实际侧缝量出的后片只占胸围 38%，
前片袖窿横切 12.6cm、后片 3.8cm，袖山歪斜 → 腋下拉丝、59 处穿模。改为后片至少占 47%（大胸量交给省道），穿模降为 0。
袖子静止角试过 30°（93 处穿模），保持 10°。

| Hana.avt（MD）/ Body11.ztl（ZBrush） | ⏳ 需在 MD / ZBrush 中导出 OBJ |
