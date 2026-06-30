# btrfs-crop-cleaner

> ⚠️ **DISCLAIMER / 免责声明**
>
> This script is AI-generated (GitHub Copilot / DeepSeek).
> The author assumes **NO responsibility** for any data loss, system damage,
> or other consequences arising from its use.
>
> 本脚本由 AI (GitHub Copilot / DeepSeek) 生成。
> 作者**不对**脚本产生的任何数据丢失、系统损坏或其他损失负责。
>
> **PLEASE READ BEFORE USE / 使用前请务必:**
> 1. Always run with `--dry-run` first to preview what will be deleted
>    先用 `--dry-run` 预览将要删除的内容
> 2. Double-check all paths in your rule file for correctness
>    仔细检查规则文件中的路径是否正确
> 3. Ensure snapshots have independent backups or can be restored
>    确认快照有独立备份，或 btrbk 等工具可恢复
> 4. Understand what each rule does before executing
>    理解每条规则的含义后再执行

基于规则的 btrfs 快照清理工具。自动扫描快照目录，根据 YAML 规则文件匹配并删除快照中的旧缓存、临时文件等无用数据。

## 特性

- **YAML 规则文件** — 每个规则组独立指定子卷匹配和文件匹配规则
- **精确遍历引擎** — 基于前缀树，只进入规则涉及的目录，避免全量扫描
- **多线程扫描** — 支持并行扫描多个子卷
- **标记数据库** — 只增不减，已清理的规则不会重复执行
- **多种匹配方式** — glob、正则、自定义 Python 脚本
- **安全** — dry-run 模式预览，确认后才执行
- **中断安全** — Ctrl+C 时自动标记已完成的无匹配项子卷

## 安装

```bash
git clone <repo-url>
cd btrfs-crop-cleaner
pip install pyyaml
```

## 快速开始

```bash
# 编辑规则文件
vim rules/example.yaml

# dry-run 预览
sudo python3 btrfs-crop-cleaner.py \
    --rule-file rules/example.yaml \
    --dry-run --show-matched \
    /path/to/snapshots/

# 确认后执行
sudo python3 btrfs-crop-cleaner.py \
    --rule-file rules/example.yaml \
    /path/to/snapshots/
```

## 规则文件格式

```yaml
- subvol: "snap_home_*"       # 子卷名匹配模式 (glob)
  rules:
    - glob > /home/user/.cache/        # 删除整个目录
    - glob > /home/user/Trash/**       # 清空目录内容（保留目录）
    - glob > /home/user/**/*.tmp       # 通配匹配文件
    - regex > .*\.tmp$                 # 正则匹配
    - script > scripts/my_cleaner.py   # 自定义 Python 脚本
```

### 路径规则说明

- **以 `/` 结尾** — 匹配目录，删除整个目录及其所有内容
- **以 `/**` 结尾** — 匹配目录，清空目录下所有内容（保留目录本身）
- **含通配符**（`*`、`?`、`[`）— 使用 glob 匹配
- **纯路径**（无通配符）— 使用精确路径匹配，性能最优

### 自定义脚本

脚本必须定义 `collect_files(snapshot_root) -> List[str]` 函数，返回要删除的文件绝对路径列表：

```python
def collect_files(snapshot_root: str) -> List[str]:
    to_delete = []
    for root, dirs, files in os.walk(snapshot_root):
        for name in files:
            if name.endswith('.log'):
                to_delete.append(os.path.join(root, name))
    return to_delete
```

## 命令行参数

| 参数 | 说明 |
|------|------|
| `directory` | 包含 btrfs 快照的目录（必选） |
| `--rule-file` | 规则文件路径（YAML 格式，必选） |
| `--older-than N` | 只处理超过 N 天的快照（默认 7） |
| `--snapshot NAME` | 只处理指定的快照名 |
| `--marker-file PATH` | 标记数据库路径（默认 ./.btrfs_crop_marker.json） |
| `--threads N` | 扫描线程数（默认 1，0=CPU 核心数） |
| `--dry-run` | 只预览，不实际删除 |
| `--show-matched` | 显示匹配到的文件/目录 |
| `--show-skipped` | 显示被跳过的快照 |
| `--yes` | 跳过确认提示 |
| `--snapshot-match` | （旧格式兼容）筛选快照名称 |
| `--snapshot-match-type` | （旧格式兼容）匹配类型 glob/regex |

## 工作原理

1. **加载规则** — 解析 YAML 规则文件，构建规则组
2. **匹配子卷** — 每个规则组的 `subvol` 模式匹配快照名
3. **构建前缀树** — 所有 glob 规则路径构建 Trie，共享前缀只遍历一次
4. **精确遍历** — 纯路径 O(1) 查找，通配段 fnmatch 过滤，`**` 递归
5. **收集匹配项** — 收集所有待删除文件/目录路径
6. **确认并删除** — 显示汇总大小，确认后将只读快照改为可读写并删除
7. **更新标记** — 已清理的规则记入标记数据库，下次跳过

## 许可证

MIT
