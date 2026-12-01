#!/usr/bin/env python3
"""把内置十章演示文本写入 examples/chapters/（供 `wntrans run` 使用）。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from wntrans.demo_data import write_demo_chapters  # noqa: E402

if __name__ == "__main__":
    target = ROOT / "examples" / "chapters"
    paths = write_demo_chapters(target)
    for p in paths:
        print(p.relative_to(ROOT))
    print(f"wrote {len(paths)} chapters to {target}")
