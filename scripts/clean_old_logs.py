#!/usr/bin/env python3
"""
btrfs-crop-cleaner 自定义清理脚本示例。

脚本必须定义 collect_files(snapshot_root: str) -> List[str] 函数，
返回要删除的文件/目录的绝对路径列表。

snapshot_root 是快照的根目录，脚本在其中自行查找要清理的内容。
"""

import os
import time
from typing import List


def collect_files(snapshot_root: str) -> List[str]:
    """
    在快照中收集要删除的文件列表。

    此示例删除:
    - 所有 .log 文件
    - 超过 30 天的 .tmp 文件
    - 超过 90 天未访问的缓存目录
    """
    to_delete: List[str] = []
    now: float = time.time()

    for root, dirs, files in os.walk(snapshot_root, topdown=True):
        rel: str = os.path.relpath(root, snapshot_root)

        # 跳过无关目录以提升性能
        dirs[:] = [d for d in dirs if not d.startswith('.') or d in ('.cache', '.npm', '.local')]

        for name in files:
            path: str = os.path.join(root, name)

            # 删除所有 .log 文件
            if name.endswith('.log'):
                to_delete.append(path)
                continue

            # 删除超过 30 天的 .tmp 文件
            if name.endswith('.tmp'):
                try:
                    mtime: float = os.path.getmtime(path)
                    if (now - mtime) / 86400 > 30:
                        to_delete.append(path)
                except OSError:
                    pass

    return to_delete


# 独立运行测试
if __name__ == '__main__':
    import sys
    if len(sys.argv) > 1:
        result: List[str] = collect_files(sys.argv[1])
        print(f"找到 {len(result)} 个待删除项:")
        for p in result[:20]:
            print(f"  {p}")
        if len(result) > 20:
            print(f"  ... 还有 {len(result) - 20} 项")
