# -*- coding: utf-8 -*-
"""GarmentCode 运行环境：定位仓库、切换工作目录、加入 sys.path。

GarmentCode 内部大量使用 './system.json'、'./assets/...' 相对路径，
所以所有调用都必须在仓库根目录下进行。本模块在 import 时完成这件事。
"""
import os
import sys
from pathlib import Path

# 子进程（每层解算、后处理、出件）一律 UTF-8 读写：参数/设计文件里有中文注释，
# Windows 默认 GBK 会读失败（直接命令行启动时实测；经 garment_cli 启动时它已设好）
os.environ.setdefault("PYTHONUTF8", "1")

PROJECT_ROOT = Path(__file__).resolve().parent.parent          # E:\Figure AI\garment
GC_ROOT = PROJECT_ROOT / "third_party" / "GarmentCode"
OUTPUT_ROOT = PROJECT_ROOT / "output"
BODIES_DIR = GC_ROOT / "assets" / "bodies"
DEFAULT_DESIGN = GC_ROOT / "assets" / "design_params" / "default.yaml"
# 手办默认解算参数（网格 0.7cm、15 子步、弯曲刚度 60），GarmentCode 原默认见 assets/Sim_props/default_sim_props.yaml
DEFAULT_SIM_PROPS = PROJECT_ROOT / "gc_pipeline" / "sim_props" / "figure_default.yaml"

if str(GC_ROOT) not in sys.path:
    sys.path.insert(0, str(GC_ROOT))
os.chdir(GC_ROOT)
OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
