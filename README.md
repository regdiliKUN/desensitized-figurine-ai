# Figure AI · 手办 AI 工作台

已有环境的版本清单、离线恢复与权重校验见[环境复现](docs/环境复现.md)。


用中文描述或参考图生成手办图，重建三维模型，再按尺寸导出 OBJ、STL、3MF 或 PLY。控制中心还提供修图、扩图、参考图遮挡、纹理投影和服装解算。

默认的 Hunyuan3D 路径使用本机模型。选择 Meshy 会将参考图发送到云端并消耗账户积分；“自动”引擎在本地重建失败时可能转入 Meshy。首次安装软件和模型需要联网。

---

## 一、特性

- **本地生成路径**：ComfyUI（Pony / Flux 出图）+ Hunyuan3D（图生 3D）+ Ollama（文本大脑），离线运行
- **一键启动器**：运行 `一键启动.bat`，启动 ComfyUI 和本地控制中心
- **图生图 img2img**：参考图 + 提示词重绘，强度可调（`--strength`）
- **手板制作增强**：自动扶正、加底座、抽壳、水密/尺寸/朝向诊断
- **参考图处理**：按肤色和位置生成遮挡图；`restore` 可用参考图向模型投影纹理
- **姿势捕捉**：参考图上传 AnimChar 云端识别姿势（Mixamo 骨架，每张约 1 积分，Key 存 `animchar_config.json`），本地 Blender 自动绑定并套用到角色模型（`pose_capture.py` / `pose_apply_blender.py`）；OBJ 输入另出顶点顺序不变的 `*_ZBrush.obj`，供 ZBrush 转置大师 TPose > SubT 套回高模
- **控制中心**：通过本地服务操作出图、图生图、图生 3D、打印转换、打开文件夹、环境自检、参考图遮挡和纹理投影

---

## 二、环境要求

| 项目 | 说明 |
|------|------|
| 系统 | Windows 10 / 11 |
| GPU | NVIDIA，推荐 ≥ 16GB 显存（RTX 4090 24GB 实测流畅） |
| Python | 3.12+（ComfyUI 自带 venv） |
| 本地模型 | **本仓库不含模型权重**（约 31GB），需自行下载到 `ComfyUI/models` |
| 文本大脑 | Ollama + `dolphin-mixtral` / `qwen3:27b` 等本地模型 |

> 出图 / 出 3D 前请关闭占显存的软件（微信、QQ、Wallpaper Engine、Steam 等），24GB 显存里它们能占掉 20GB。

---

## 三、目录结构（本仓库）

```
E:\Figure AI\
├── Figure AI.exe           ← 桌面程序（原生窗口，本机构建，不入库）
├── desktop_app.py          ← 桌面程序源码（pywebview + WebView2）
├── build_exe.bat           ← 构建 Figure AI.exe
├── control_server.py       ← 本机控制服务（执行任务、文件选择、实时日志）
├── 启动器.html             ← 控制中心界面（总览页 + 各功能页，在桌面窗口中显示）
├── docs/                    ← 环境复现、补全指南、STL 精度报告等；legacy/ 存放已归档的旧文档
├── fig.py                  ← ★★ 统一入口（出图/图生3D/转换/脱敏/还原/自检）
├── convert_3d.py           ← GLB → OBJ/STL/3MF/PLY + 水密化 + 手板增强
├── FigureAI.ico            ← 程序图标
├── 一键启动.bat            ← 启动 ComfyUI 和控制中心
├── 启动ComfyUI.bat         ← 单独启动 ComfyUI 服务的 bat
├── .gitignore              ← 排除 ComfyUI/、模型、EXE、venv 等
└── README.md               ← 本文件
```

> `ComfyUI/` 目录（模型及 venv）和 `Figure AI.exe`（本机打包的桌面程序）已被 `.gitignore` 排除，不包含在本仓库中。

---

## 四、fig.py 命令速查

### 4.1 全自动流水线

```bash
python fig.py auto "银发红眼的少女，穿泳装，站在沙滩上"
```

一句话中文 → Ollama 编写提示词 → ComfyUI 出图 → 背景检测 → Hunyuan3D 重建 → 导出 GLB 及所选打印格式。

### 4.2 单步操作

| 子命令 | 用途 | 示例 |
|--------|------|------|
| `img` | 仅出图（txt2img） | `fig.py img "1girl, red eyes, swimsuit" --model pony` |
| `i2i` | 图生图（img2img） | `fig.py i2i "参考图.png" "1girl, swimsuit, beach" --strength 0.7` |
| `model` | 仅图生 3D | `fig.py model "output/img_001.png"` |
| `print` | GLB → 打印格式 | `fig.py print "model.glb" --model-height 100 --base 0.03 --strict-watertight` |
| `desensitize` | 图像脱敏过审 | `fig.py desensitize "敏感图.png" --strength auto` |
| `restore` | 还原脱敏模型 | `fig.py restore "model.glb" --original "原图.png"` |
| `doctor` | 环境自检 | `fig.py doctor` |
| `serve` | 启动 ComfyUI | `fig.py serve` |

### 4.3 img2img 强度指南

| `--strength` | 效果 |
|--------------|------|
| `1.0` | 完全重画（几乎不保留原图） |
| `0.7` | 大幅修改但保留构图 |
| `0.5` | 适度修改，保留大部分细节 |
| `0.3` | 轻微调整（默认值） |

### 4.4 参考图遮挡与纹理投影

```
敏感原图 ──fig.py desensitize──→ 遮挡后的参考图
                                      │
                                      ▼
                              Meshy / 建模 AI 生成 3D 模型
                                      │
                                      ▼
                              fig.py restore 还原纹理
                                      │
                                      ▼
                                  敏感样子手办模型
```

- **肤色检测**：HSV + YCbCr 双判据 + 二次元肤色扩展（浅粉/米白/小麦色）
- **区域分级**：按身体纵向比例分胸/腰/腹（高风险）和四肢（低风险）
- **遮挡方式**：马赛克 + 服装色覆盖，边缘柔化过渡
- **三档强度**：`auto`（自动）/ `full`（全覆盖）/ `minimal`（仅高风险区）

---

## 五、手板制作增强（convert_3d.py）

| 功能 | 参数 | 说明 |
|------|------|------|
| 自动扶正 | `--no-orient` 可关闭 | 检测模型最长轴，旋转对齐到 Z 轴竖立 |
| 加底座 | `--base 0.03`（默认开） | 底部生成圆柱底座，厚度比例可调 |
| 抽壳 | `--hollow 0.03`（默认实心） | 壁厚按模型包围盒对角线的比例设置，示例为 3% |
| 诊断 | `--no-diagnose` 可关闭 | 水密/尺寸/朝向/底面/锐边诊断报告 |

```bash
python fig.py print "model.glb" --model-height 100 --base 0.03 --strict-watertight
```

---

## 六、一键启动器

### 使用方式

双击 `Figure AI.exe`（或 `一键启动.bat`）在独立窗口中打开控制中心并启动 ComfyUI。界面左侧是功能导航，首页是功能总览；切换页面不会丢失已填写的内容，任务在后台进程中运行，切页或关闭窗口都不会中断。作品库或结果预览里的图片可以一键「送去」图生图、修图、多视图或生成 STL。修改 `desktop_app.py` 后运行 `build_exe.bat` 重新打包（需要装有 pywebview 与 pyinstaller 的 Python）。`打开扩图补全.bat` 可直接打开扩图页。三个入口共用同一个控制服务、任务记录和运行锁；控制服务意外退出后，重新打开即可查看仍在运行的任务。浏览器须通过启动器生成的本机 HTTP 地址连接。

“释放显存”仅操作本实例启动且队列空闲的 ComfyUI。控制中心重启后会把此前仍在运行的 ComfyUI 当作外部服务，保留其进程。其他程序启动的 Ollama 模型和 llama.cpp 服务由各自程序管理。

控制中心的打印成品优先保存到 `I:\AI\最终成品`，也可通过环境变量 `FIG_FINAL_DIR` 指定目录。单独运行 `fig.py print` 时可用 `--out-dir` 选择成品目录。

---

## 七、本地部署指南

### 7.1 安装 ComfyUI

```bash
cd "E:\Figure AI"
git clone https://github.com/comfyanonymous/ComfyUI
cd ComfyUI
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
```

### 7.2 下载模型

将以下模型放到 `ComfyUI/models/checkpoints/` 或 `ComfyUI/models/unet/`：

- **Pony Diffusion V6 XL** — 二次元出图主力模型
- **Flux.1-dev** — 高质量出图（可选）
- 各自配套的 VAE、CLIP 文本编码器

### 7.3 安装 Ollama

```bash
# 从 ollama.com 下载安装
ollama pull dolphin-mixtral
# 或
ollama pull qwen3:27b
```

### 7.4 Hunyuan3D 2.1（无需安装）

ComfyUI 0.43 起**原生内置** Hunyuan3D 2.1 节点（`Hunyuan3Dv2Conditioning` / `VoxelToMesh` / `RemeshMesh` 等），**不要**再往 `custom_nodes/` 装 Hunyuan3D-2 仓库。只需把权重放到 `ComfyUI/models/checkpoints/hunyuan_3d_v2.1.safetensors`（7.37 GB，SHA-256 见 `deployment/environment.json`）。`python fig.py doctor` 会检查这些节点是否存在。

所有权重的完整清单（路径 / 字节数 / SHA-256）见 [deployment/environment.json](deployment/environment.json)；`python fig.py setup --check` 可一键核对缺失与损坏。

---

## 八、License

本仓库的原创代码与文档采用 [MIT 许可证](LICENSE)。

ComfyUI、Hunyuan3D、Ollama、Pony Diffusion 及其他第三方软件和模型权重仍适用各自的原始许可证。

---

## 九、致谢

- [ComfyUI](https://github.com/comfyanonymous/ComfyUI) — 节点式图像生成界面
- [Hunyuan3D-2](https://github.com/Tencent/Hunyuan3D-2) — 腾讯图生 3D 模型
- [Ollama](https://ollama.com) — 本地 LLM 运行时
- Pony Diffusion V6 XL — 二次元扩散模型
