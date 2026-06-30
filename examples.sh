#!/usr/bin/env bash
# btrfs-crop-cleaner 使用示例

# 1. 清理所有超过 7 天的快照（默认）
sudo python3 btrfs-crop-cleaner.py --rule-file rules/example.yaml /mnt/snapshots/

# 2. 只清理指定的快照
sudo python3 btrfs-crop-cleaner.py \
    --rule-file rules/example.yaml \
    --snapshot snap_home_20260601 \
    /mnt/snapshots/

# 3. 先 dry-run 查看将要删除的内容
sudo python3 btrfs-crop-cleaner.py \
    --rule-file rules/example.yaml \
    --dry-run --show-matched \
    /mnt/snapshots/

# 4. 多线程并行扫描（使用 4 个线程）
sudo python3 btrfs-crop-cleaner.py \
    --rule-file rules/example.yaml \
    --threads 4 \
    /mnt/snapshots/

# 5. 指定标记数据库位置
sudo python3 btrfs-crop-cleaner.py \
    --rule-file rules/example.yaml \
    --marker-file /var/lib/btrfs-crop-marker.json \
    /mnt/snapshots/

# 6. 清理超过 30 天的旧快照，跳过确认
sudo python3 btrfs-crop-cleaner.py \
    --rule-file rules/example.yaml \
    --older-than 30 --yes \
    /mnt/snapshots/
