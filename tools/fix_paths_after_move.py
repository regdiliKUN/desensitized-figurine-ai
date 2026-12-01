"""项目文件夹改名/搬家后，修复第三方环境里写死的旧路径。

用法（在新位置运行）：
    python tools/fix_paths_after_move.py "E:\\AI"        # 参数为旧的项目根目录
    python tools/fix_paths_after_move.py "E:\\AI" --dry-run

本项目自身代码都按文件所在目录定位，不需要修改；需要修复的只有：
  - garment/.venv 里 pip 可编辑安装留下的 .pth / finder / direct_url.json / activate 脚本
  - garment 设计文件（*.yaml）里记录的素体、立绘路径
  - garment/output 运行目录里的 job/result 记录（姿势过渡、layer_sweep 会读回绝对路径）
历史交付记录（print_ready/ 下的 *.json / *.log）被证据索引按 SHA256 登记，不能改写，保持原样。
"""
import argparse
import sys
from pathlib import Path

NEW_ROOT = Path(__file__).resolve().parent.parent
TARGETS = (
    'garment/.venv/Lib/site-packages/*.pth',
    'garment/.venv/Lib/site-packages/__editable__*finder.py',
    'garment/.venv/Lib/site-packages/*.dist-info/direct_url.json',
    'garment/.venv/Scripts/activate*',
    'garment/.venv/Scripts/*.ps1',
    'garment/designs/**/*.yaml',
    'garment/gc_pipeline/designs/**/*.yaml',
    # 解算运行目录里的 job/result 记录：姿势过渡、layer_sweep 会读回其中的绝对路径
    'garment/output/**/*.json',
    'garment/output/**/*.yaml',
)


def variants(path):
    """同一路径在文件里可能出现的几种写法：反斜杠、双反斜杠（JSON/Python 转义）、正斜杠、file:/// URL。"""
    raw = str(path)
    fwd = raw.replace('\\', '/')
    return [raw.replace('\\', '\\\\'), raw, fwd, 'file:///' + fwd]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('old_root')
    ap.add_argument('--dry-run', action='store_true')
    args = ap.parse_args()
    old = Path(args.old_root)
    pairs = list(zip(variants(old), variants(NEW_ROOT)))
    # URL 形式里的空格需要编码
    pairs[-1] = (pairs[-1][0].replace(' ', '%20'), pairs[-1][1].replace(' ', '%20'))
    changed = 0
    for pattern in TARGETS:
        for file in NEW_ROOT.glob(pattern):
            if not file.is_file():
                continue
            try:
                text = file.read_text(encoding='utf-8')
            except (UnicodeDecodeError, OSError):
                continue
            new = text
            for a, b in pairs:
                # 只替换完整的目录前缀，避免 E:\AI 误伤 E:\AIX
                for sep in ('\\', '/', '"', "'", '\n', ''):
                    if sep == '':
                        if new.endswith(a):
                            new = new[: -len(a)] + b
                        continue
                    new = new.replace(a + sep, b + sep)
            if new != text:
                changed += 1
                print(('[预览] ' if args.dry_run else '[修复] ') + str(file.relative_to(NEW_ROOT)))
                if not args.dry_run:
                    file.write_text(new, encoding='utf-8', newline='')
    print(f'共 {changed} 个文件{"需要" if args.dry_run else "已"}更新。')
    return 0


if __name__ == '__main__':
    sys.exit(main())
