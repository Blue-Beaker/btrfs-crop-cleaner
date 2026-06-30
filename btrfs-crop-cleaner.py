#!/usr/bin/env python3
"""
btrfs-crop-cleaner — Rule-based btrfs snapshot cleaner
基于规则的 btrfs 快照清理工具

Scans btrfs snapshots and deletes old cache/temp files based on YAML rules.
扫描 btrfs 快照，根据 YAML 规则清理旧缓存/临时文件。

For each snapshot older than a given age:
- 对超过指定天数的快照：
  - Collects all matching items across snapshots, asks for confirmation once
    先收集所有快照中的待删除项，一次性询问确认
  - Calculates total size of items to be deleted
    计算待删除文件/目录的总大小，以易读格式展示
  - Supports exporting CSV list of items to delete
    支持导出 CSV 格式的待删除列表，便于分析
  - Converts readonly snapshots to read-write and deletes after confirmation
    确认后统一将只读快照改为可读写并删除
  - Special glob: trailing "/" deletes entire directory, "/**" clears contents
    特殊 glob：以 "/" 结尾删除整个目录，以 "/**" 结尾清空目录内容
  - Marker file tracks cleaned rules per snapshot, skips already-done rules
    标记文件跟踪：对每个已清理的快照记录已清理过的规则，下次跳过
"""

import os
import sys
import re
import argparse
import subprocess
import datetime
import fnmatch
import shutil
import hashlib
import importlib.util
from typing import List, Optional, Tuple, Callable, Set, Union, Dict

# ---------- argcomplete 可选集成 ----------
try:
    import argcomplete
except ImportError:
    argcomplete = None  # type: ignore[assignment]

# ---------- btrfs 工具函数 ----------
def run_cmd(cmd: List[str], check: bool = True) -> Tuple[int, str, str]:
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    stdout: str
    stderr: str
    stdout, stderr = proc.communicate()
    if check and proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, cmd, stdout, stderr)
    return proc.returncode, stdout.strip(), stderr.strip()


def is_btrfs_subvolume(path: str) -> bool:
    try:
        run_cmd(["btrfs", "subvolume", "show", path], check=True)
        return True
    except subprocess.CalledProcessError:
        return False


def get_subvolume_creation_time(path: str) -> Optional[datetime.datetime]:
    try:
        _, stdout, _ = run_cmd(["btrfs", "subvolume", "show", path], check=True)
    except subprocess.CalledProcessError:
        return None
    for line in stdout.splitlines():
        line = line.strip()
        if line.startswith("Creation time:"):
            time_str = line.split(":", 1)[1].strip()
            parts = time_str.split()
            if len(parts) >= 2:
                dt_str = f"{parts[0]} {parts[1]}"
                try:
                    return datetime.datetime.strptime(dt_str, "%Y-%m-%d %H:%M:%S")
                except ValueError:
                    pass
    return None


def is_readonly_subvolume(path: str) -> bool:
    try:
        _, stdout, _ = run_cmd(["btrfs", "property", "get", path, "ro"], check=True)
        return "ro=true" in stdout
    except subprocess.CalledProcessError:
        return False


def set_readonly_subvolume(path: str, readonly: bool) -> bool:
    val = "true" if readonly else "false"
    try:
        run_cmd(["btrfs", "property", "set", "-f", path, "ro", val], check=True)
        return True
    except subprocess.CalledProcessError:
        return False


# ---------- 辅助：计算大小 ----------
def get_size(path: str) -> int:
    """返回文件或目录占用的磁盘字节数（遵循符号链接）"""
    if not os.path.exists(path):
        return 0
    if os.path.isfile(path) or os.path.islink(path):
        return os.path.getsize(path)
    elif os.path.isdir(path):
        try:
            result: subprocess.CompletedProcess[str] = subprocess.run(['du', '-sb', path], capture_output=True, text=True, check=True)
            return int(result.stdout.split()[0])
        except Exception:
            total: int = 0
            for root, dirs, files in os.walk(path):
                for name in files:
                    fp: str = os.path.join(root, name)
                    if os.path.isfile(fp) or os.path.islink(fp):
                        try:
                            total += os.path.getsize(fp)
                        except OSError:
                            pass
            return total
    return 0


def human_size(size_bytes: int) -> str:
    """将字节数转换为人类可读的字符串"""
    if size_bytes == 0:
        return "0 B"
    units: List[str] = ['B', 'KB', 'MB', 'GB', 'TB', 'PB']
    i: int = 0
    size_f: float = float(size_bytes)
    while size_f >= 1024 and i < len(units) - 1:
        size_f /= 1024.0
        i += 1
    return f"{size_f:.2f} {units[i]}"


# ---------- 标记文件 / 规则跟踪 ----------
# 标记文件为 JSON 格式，存储每个子卷已清理的规则行。
# 键：子卷绝对路径，值：规则行列表。
# 只增不减：规则从配置中移除后，标记文件中的对应行仍然保留。

# 旧子卷内标记文件名，用于自动迁移到 JSON
MARKER_FILENAME_OLD_V1 = ".btrfs_crop_done"
MARKER_FILENAME_OLD_V2 = ".btrfs_crop_done2"

DEFAULT_MARKER_FILE = ".btrfs_crop_marker.json"


class MarkerDB:
    """统一的标记文件数据库 (JSON)，记录每个子卷已清理的规则行。"""

    def __init__(self, file_path: str) -> None:
        self.file_path: str = file_path
        self._data: Dict[str, List[str]] = {}
        self._loaded: bool = False

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if os.path.isfile(self.file_path):
            try:
                with open(self.file_path, 'r', encoding='utf-8') as f:
                    import json
                    self._data = json.load(f)
            except (OSError, ImportError):
                self._data = {}

    def _save(self) -> None:
        import json
        with open(self.file_path, 'w', encoding='utf-8') as f:
            json.dump(self._data, f, ensure_ascii=False, indent=2, sort_keys=True)

    def get_cleaned_rules(self, snapshot_path: str) -> Set[str]:
        """获取指定子卷已清理的规则行集合。"""
        self._load()
        return set(self._data.get(snapshot_path, []))

    def mark_cleaned(self, snapshot_path: str, rule_lines: Set[str]) -> None:
        """将规则行标记为已清理（只增不减）。"""
        self._load()
        existing: List[str] = self._data.get(snapshot_path, [])
        existing_set: Set[str] = set(existing)
        new_items: Set[str] = rule_lines - existing_set
        if not new_items:
            return
        existing_set.update(new_items)
        self._data[snapshot_path] = sorted(existing_set)
        self._save()

    def migrate_from_subvol_markers(self, base_dir: str, snapshots: List[Tuple[str, str, datetime.datetime]],
                                     dry_run: bool = False) -> None:
        """扫描所有快照，将子卷内的旧标记文件迁移到 JSON 数据库。
        先检查 V2 (.btrfs_crop_done2)，再检查 V1 (.btrfs_crop_done)。
        迁移后删除子卷内的旧标记文件。
        """
        self._load()
        any_migrated: bool = False

        for snap_name, snap_path, _ in snapshots:
            old_lines: Optional[Set[str]] = None
            old_version: Optional[str] = None

            # 优先检查 V2
            v2_path: str = os.path.join(snap_path, MARKER_FILENAME_OLD_V2)
            if os.path.isfile(v2_path):
                try:
                    with open(v2_path, 'r', encoding='utf-8') as f:
                        raw = [line.strip() for line in f if line.strip()]
                    old_lines = set(raw)
                    old_version = MARKER_FILENAME_OLD_V2
                except OSError:
                    pass

            # 再检查 V1
            if old_lines is None:
                v1_path: str = os.path.join(snap_path, MARKER_FILENAME_OLD_V1)
                if os.path.isfile(v1_path):
                    try:
                        with open(v1_path, 'r', encoding='utf-8') as f:
                            raw = [line.strip() for line in f if line.strip()]
                        # V1 格式需要去除子卷名前缀
                        migrated_set: Set[str] = set()
                        for line in raw:
                            m = _strip_snapshot_prefix(line)
                            if m:
                                migrated_set.add(m)
                        old_lines = migrated_set
                        old_version = MARKER_FILENAME_OLD_V1
                    except OSError:
                        pass

            if old_lines is None:
                continue

            assert old_version is not None  # old_lines 非 None 时 old_version 也一定有值

            # 合并到 JSON
            existing: Set[str] = set(self._data.get(snap_path, []))
            new_rules: Set[str] = old_lines - existing

            if dry_run:
                print(f"  [DRY RUN] 快照 {snap_name}: 检测到旧标记文件 {old_version}")
                print(f"    {len(old_lines)} 条规则, {len(new_rules)} 条新规则将合并到 {self.file_path}")
                print(f"    将删除子卷内 {old_version}")
                continue

            if new_rules:
                existing.update(new_rules)
                self._data[snap_path] = sorted(existing)

            # 删除旧文件
            old_file: str = os.path.join(snap_path, old_version)
            try:
                os.remove(old_file)
            except OSError:
                pass

            any_migrated = True
            print(f"  快照 {snap_name}: 已迁移 {old_version} ({len(old_lines)} 条规则)")

        if any_migrated:
            self._save()
            print(f"  标记数据库已保存到 {self.file_path}")


def _compile_snapshot_pattern(pattern: str) -> re.Pattern:
    """将快照匹配模式（glob）编译为正则，加 ^$ 锚定确保完整匹配。"""
    return re.compile(f"^{fnmatch.translate(pattern)}$")


def _strip_snapshot_prefix(rule_line: str) -> str:
    """从旧格式规则行中去除子卷名匹配段（第一段含通配符的路径部分）。
    例如:
      "glob > @debian_home*/bekr/.cache/" -> "glob > /bekr/.cache/"
      "@debian_home*/bekr/.miniconda3/"   -> "/bekr/.miniconda3/"
      "glob > /bekr/.npm/"                -> "glob > /bekr/.npm/" (无变化)
      "regex > .*\\.tmp$"                 -> "regex > .*\\.tmp$" (无变化)
    """
    line = rule_line.strip()
    if not line:
        return line

    # 提取类型和值
    rule_type: Optional[str] = None
    rule_value: str = line
    if '>' in line:
        parts = line.split('>', 1)
        type_part = parts[0].strip().lower()
        if type_part in ('glob', 'regex', 'script'):
            rule_type = type_part
            rule_value = parts[1].strip()

    # 仅 glob 类型且值以通配段开头才需要处理
    if rule_type != 'glob':
        return line

    # 尝试去除第一段（含通配符的段）
    if '/' in rule_value:
        segments: List[str] = rule_value.split('/')
        first_seg: str = segments[0]
        if any(c in first_seg for c in ('*', '?', '[')):
            # 去掉第一段，前面加 /
            remainder: str = '/'.join(segments[1:])
            if remainder:
                return f"glob > /{remainder}"
            else:
                return f"glob > /"
    return line


# ---------- 规则组 ----------
class RuleGroup:
    """一个规则组：子卷名匹配模式 + 一组文件匹配规则"""
    snapshot_pattern: str
    _snapshot_regex: re.Pattern
    matcher: 'CompositeMatcher'

    def __init__(self, snapshot_pattern: str, matcher: 'CompositeMatcher') -> None:
        self.snapshot_pattern = snapshot_pattern
        self._snapshot_regex = _compile_snapshot_pattern(snapshot_pattern)
        self.matcher = matcher

    def matches_snapshot(self, snapshot_name: str) -> bool:
        return bool(self._snapshot_regex.search(snapshot_name))

    def get_rule_lines(self) -> Set[str]:
        """返回此规则组中所有规则行的原文集合。"""
        return {_rule_line(m) for m in self.matcher.matchers}


# ---------- 匹配器 ----------
class Matcher:
    def matches(self, rel_path: str, full_path: str, root_dir: str) -> bool:
        raise NotImplementedError

    def get_static_prefixes(self) -> Set[str]:
        return set()

    def get_special_action(self, rel_path: str, is_dir: bool) -> Optional[str]:
        return None


class RegexMatcher(Matcher):
    regex: re.Pattern

    def __init__(self, pattern: str) -> None:
        self.regex = re.compile(pattern)

    def matches(self, rel_path: str, full_path: str, root_dir: str) -> bool:
        return bool(self.regex.search(rel_path))


class GlobMatcher(Matcher):
    original_pattern: str
    special_action: Optional[str]
    base_pattern: str
    pattern: str
    _static_prefix: Set[str]
    _is_literal: bool  # 纯路径（无通配符），使用精确匹配

    def __init__(self, pattern: str) -> None:
        self.original_pattern = pattern
        if pattern.endswith('/**'):
            self.special_action = 'delete_content'
            self.base_pattern = pattern[:-3]
        elif pattern.endswith('/'):
            self.special_action = 'delete_dir'
            self.base_pattern = pattern[:-1]
        else:
            self.special_action = None
            self.base_pattern = pattern
        self.pattern = self.base_pattern
        # 判断是否为纯路径（不含通配符）
        self._is_literal = not any(c in self.pattern for c in ('*', '?', '['))
        self._static_prefix = self._extract_prefix(self.pattern)

    def _extract_prefix(self, pattern: str) -> Set[str]:
        """
        提取静态前缀用于目录剪枝。
        跳过开头的通配段和空段（由前导 / 导致），从第一个完全静态的路径段开始提取。
        例如:
          /bekr/.*/**/cache/  -> 提取 'bekr'
          /bekr/.npm/         -> 提取 'bekr/.npm'
          bekr/.npm/          -> 提取 'bekr/.npm'
          **/node_modules/**  -> 提取 '' (纯通配，无法剪枝)
        """
        parts: List[str] = pattern.split('/')
        start_idx: int = 0
        # 跳过开头的空段（前导 /）和通配段
        while start_idx < len(parts):
            part = parts[start_idx]
            if part == '' or any(c in part for c in ('*', '?', '[')):
                start_idx += 1
            else:
                break

        prefix_parts: List[str] = []
        for i in range(start_idx, len(parts)):
            part: str = parts[i]
            if any(c in part for c in ('*', '?', '[')):
                break
            prefix_parts.append(part)

        if prefix_parts:
            return {'/'.join(prefix_parts)}
        return set()

    def get_static_prefixes(self) -> Set[str]:
        return self._static_prefix

    def matches(self, rel_path: str, full_path: str, root_dir: str) -> bool:
        if self._is_literal:
            # 纯路径：精确前缀匹配
            # 例如 pattern=/bekr/.cache, rel_path=/bekr/.cache -> True
            #       pattern=/bekr/.cache, rel_path=/bekr/.cache/foo -> False（文件匹配用 fnmatch）
            # 对于目录匹配，rel_path 不带末尾 /
            return rel_path == self.pattern or rel_path.startswith(self.pattern + '/')
        return fnmatch.fnmatch(rel_path, self.pattern)

    def get_special_action(self, rel_path: str, is_dir: bool) -> Optional[str]:
        if not is_dir:
            return None
        if self._is_literal:
            # 纯路径：精确匹配目录路径
            if rel_path == self.base_pattern:
                return self.special_action
            return None
        if fnmatch.fnmatch(rel_path, self.base_pattern):
            return self.special_action
        return None


class ScriptMatcher(Matcher):
    script_path: str
    func: Callable[[str], List[str]]

    def __init__(self, script_path: str) -> None:
        self.script_path = os.path.abspath(script_path)
        self.func = self._load_function()

    def _load_function(self) -> Callable[[str], List[str]]:
        spec = importlib.util.spec_from_file_location("custom_matcher", self.script_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"无法加载脚本: {self.script_path}")
        module = importlib.util.module_from_spec(spec)  # type: ignore[name-defined]
        spec.loader.exec_module(module)
        if not hasattr(module, "collect_files"):
            raise AttributeError(
                f"脚本 {self.script_path} 必须定义 collect_files(snapshot_root: str) -> List[str] 函数"
            )
        func: Callable[[str], List[str]] = getattr(module, "collect_files")
        if not callable(func):
            raise TypeError("collect_files 必须是可调用函数")
        return func

    def matches(self, rel_path: str, full_path: str, root_dir: str) -> bool:
        return False  # ScriptMatcher 不走逐项匹配

    def collect(self, snapshot_root: str) -> List[str]:
        """在快照根目录中运行脚本，返回要删除的文件绝对路径列表。"""
        return self.func(snapshot_root)


class CompositeMatcher(Matcher):
    matchers: List[Matcher]

    def __init__(self, matchers: List[Matcher]) -> None:
        self.matchers = matchers

    def matches(self, rel_path: str, full_path: str, root_dir: str) -> bool:
        for m in self.matchers:
            if m.matches(rel_path, full_path, root_dir):
                return True
        return False

    def get_static_prefixes(self) -> Set[str]:
        prefixes: Set[str] = set()
        for m in self.matchers:
            prefixes.update(m.get_static_prefixes())
        return prefixes

    def get_special_action(self, rel_path: str, is_dir: bool) -> Optional[str]:
        for m in self.matchers:
            action: Optional[str] = m.get_special_action(rel_path, is_dir)
            if action is not None:
                return action
        return None


# ---------- 规则解析 ----------
def _parse_rule_line(line: str) -> Matcher:
    """解析单条规则行（glob > ..., regex > ..., script > ...），返回 Matcher。"""
    line = line.strip()
    if '>' in line:
        parts = line.split('>', 1)
        type_part = parts[0].strip().lower()
        pattern_part = parts[1].strip()
        if type_part not in ('regex', 'glob', 'script'):
            raise ValueError(f"未知规则类型 '{type_part}'")
        rule_type = type_part
        rule_value = pattern_part
    else:
        rule_type = 'glob'
        rule_value = line

    if rule_type == 'regex':
        return RegexMatcher(rule_value)
    elif rule_type == 'glob':
        return GlobMatcher(rule_value)
    elif rule_type == 'script':
        if not os.path.isfile(rule_value):
            raise FileNotFoundError(f"脚本文件不存在: {rule_value}")
        return ScriptMatcher(rule_value)
    raise ValueError(f"无法解析规则: {line}")


def load_rule_file(rule_file: str) -> List[RuleGroup]:
    """
    加载规则文件。
    支持 YAML 格式（.yaml/.yml）和旧式 cfg 格式。
    返回 RuleGroup 列表。
    """
    ext: str = os.path.splitext(rule_file)[1].lower()

    if ext in ('.yaml', '.yml'):
        return _load_yaml_rule_file(rule_file)
    else:
        return _load_cfg_rule_file(rule_file)


def _load_yaml_rule_file(rule_file: str) -> List[RuleGroup]:
    """加载 YAML 格式规则文件。"""
    try:
        import yaml
    except ImportError:
        print("错误：需要 PyYAML 库来解析 YAML 格式规则文件。", file=sys.stderr)
        print("请安装: pip install pyyaml", file=sys.stderr)
        sys.exit(1)

    with open(rule_file, 'r', encoding='utf-8') as f:
        data = yaml.safe_load(f)

    if not isinstance(data, list):
        raise ValueError("YAML 规则文件顶层必须是一个列表（规则组数组）")

    groups: List[RuleGroup] = []
    for idx, group_data in enumerate(data):
        if not isinstance(group_data, dict):
            raise ValueError(f"规则组 #{idx+1} 必须是一个字典")

        subvol: Optional[str] = group_data.get('subvol')
        if not subvol or not isinstance(subvol, str):
            raise ValueError(f"规则组 #{idx+1} 缺少 'subvol' 字段或格式错误")

        raw_rules: List[str] = group_data.get('rules', [])
        if not isinstance(raw_rules, list) or not raw_rules:
            raise ValueError(f"规则组 #{idx+1} (subvol={subvol}) 的 'rules' 为空或格式错误")

        matchers: List[Matcher] = []
        for rule_line in raw_rules:
            if isinstance(rule_line, str):
                rule_line = rule_line.strip()
                if rule_line and not rule_line.startswith('#'):
                    matchers.append(_parse_rule_line(rule_line))
            else:
                raise ValueError(f"规则组 #{idx+1} (subvol={subvol}) 的规则项必须是字符串")

        if not matchers:
            raise ValueError(f"规则组 #{idx+1} (subvol={subvol}) 中没有有效规则")

        groups.append(RuleGroup(subvol, CompositeMatcher(matchers)))

    if not groups:
        raise ValueError("规则文件中没有定义任何规则组")

    return groups


def _load_cfg_rule_file(rule_file: str) -> List[RuleGroup]:
    """
    加载旧式 cfg 格式规则文件（兼容模式）。
    将整个文件作为一个规则组，snapshot_pattern 从第一段提取或使用 --snapshot-match。
    返回包含一个 RuleGroup 的列表。
    """
    matchers: List[Matcher] = []
    with open(rule_file, 'r', encoding='utf-8') as f:
        for line_num, raw_line in enumerate(f, 1):
            line = raw_line.strip()
            if not line or line.startswith('#'):
                continue
            try:
                matchers.append(_parse_rule_line(line))
            except Exception as e:
                raise ValueError(f"规则文件第{line_num}行: {e}")

    if not matchers:
        raise ValueError("规则文件中没有定义任何有效规则")

    # 旧格式没有 subvol 信息，使用占位符，由 --snapshot-match 参数控制
    groups: List[RuleGroup] = [RuleGroup("*", CompositeMatcher(matchers))]
    return groups


def _rule_line(m: Matcher) -> str:
    """从 Matcher 对象中提取原始规则行。"""
    if isinstance(m, GlobMatcher):
        return f"glob > {m.original_pattern}"
    elif isinstance(m, RegexMatcher):
        return f"regex > {m.regex.pattern}"
    elif isinstance(m, ScriptMatcher):
        return f"script > {m.script_path}"
    return str(m)


# ---------- 收集与删除核心 ----------
def collect_all_children(dirpath: str) -> List[str]:
    """返回 dirpath 下所有文件和子目录的绝对路径（不包括 dirpath 本身），深度优先后序"""
    result: List[str] = []
    for root, dirs, files in os.walk(dirpath, topdown=False):
        for name in files + dirs:
            result.append(os.path.join(root, name))
    return result


class _TrieNode:
    """路径前缀树节点"""
    __slots__ = ('children', 'wild_child', 'wild_pattern', 'starstar', 'actions')
    def __init__(self) -> None:
        self.children: Dict[str, '_TrieNode'] = {}       # 静态段 -> 子节点
        self.wild_child: Optional['_TrieNode'] = None     # 通配段子节点
        self.wild_pattern: Optional[str] = None            # 通配段模式（如 *、.*）
        self.starstar: Optional['_TrieNode'] = None        # ** 子节点
        self.actions: List[Tuple[Optional[str], Optional[str]]] = []  # (special_action, rule_line)


def _build_trie(matchers: List[Matcher]) -> _TrieNode:
    """为所有 GlobMatcher 构建前缀树。"""
    root = _TrieNode()

    for m in matchers:
        if not isinstance(m, GlobMatcher):
            continue
        pattern: str = m.pattern
        raw_segs: List[str] = pattern.split('/')
        segs: List[str] = [s for s in raw_segs if s != '']
        if not segs:
            continue

        node = root
        for i, seg in enumerate(segs):
            is_last: bool = (i == len(segs) - 1)
            if seg == '**':
                if node.starstar is None:
                    node.starstar = _TrieNode()
                node = node.starstar
                if is_last:
                    node.actions.append((m.special_action, m.original_pattern))
                continue

            is_wild: bool = any(c in seg for c in ('*', '?', '['))
            if is_wild:
                if node.wild_child is None:
                    node.wild_child = _TrieNode()
                    node.wild_pattern = seg
                node = node.wild_child
            else:
                if seg not in node.children:
                    node.children[seg] = _TrieNode()
                node = node.children[seg]

            if is_last:
                node.actions.append((m.special_action, m.original_pattern))

    return root


def _walk_trie(base_path: str, node: _TrieNode, snapshot_abs: str,
               show_matched: bool) -> List[str]:
    """基于前缀树遍历文件系统。"""
    matches: List[str] = []

    # 处理当前节点的动作（匹配到完整路径）
    for special_action, rule_line in node.actions:
        rel_path: str = '/' + os.path.relpath(base_path, snapshot_abs)
        if special_action == 'delete_dir':
            if show_matched:
                print(f"匹配目录(删除): {rel_path}")
            matches.append(base_path)
        elif special_action == 'delete_content':
            try:
                for child_name in os.listdir(base_path):
                    matches.append(os.path.join(base_path, child_name))
            except PermissionError:
                pass
            if show_matched:
                print(f"匹配目录(清空): {rel_path}")
        else:
            if show_matched:
                print(f"匹配: {rel_path}")
            matches.append(base_path)

    # 如果没有子节点，返回
    if not node.children and node.wild_child is None and node.starstar is None:
        return matches

    # 如果当前节点有 delete_dir 动作，整个目录将被删除，不需要遍历子节点
    has_delete_dir: bool = any(a == 'delete_dir' for a, _ in node.actions)
    if has_delete_dir:
        return matches

    try:
        entries: List[str] = os.listdir(base_path)
    except PermissionError:
        return matches

    # 处理 ** 子节点：递归所有子目录
    if node.starstar is not None:
        star_matches = _walk_starstar(base_path, node.starstar, snapshot_abs, show_matched)
        matches.extend(star_matches)

    # 处理通配段子节点
    if node.wild_child is not None:
        wild_pattern = node.wild_pattern
        assert wild_pattern is not None
        for name in entries:
            if not fnmatch.fnmatch(name, wild_pattern):
                continue
            sub_path = os.path.join(base_path, name)
            if not os.path.isdir(sub_path):
                continue
            deeper = _walk_trie(sub_path, node.wild_child, snapshot_abs, show_matched)
            matches.extend(deeper)

    # 处理静态段子节点
    for seg, child_node in node.children.items():
        if seg in entries:
            sub_path = os.path.join(base_path, seg)
            if os.path.isdir(sub_path):
                deeper = _walk_trie(sub_path, child_node, snapshot_abs, show_matched)
                matches.extend(deeper)

    return matches


def _walk_starstar(base_path: str, starstar_node: _TrieNode,
                   snapshot_abs: str, show_matched: bool) -> List[str]:
    """处理 ** 节点：递归遍历所有子目录。"""
    matches: List[str] = []

    # 先处理 ** 节点自身的动作
    for special_action, rule_line in starstar_node.actions:
        rel_path: str = '/' + os.path.relpath(base_path, snapshot_abs)
        if special_action == 'delete_dir':
            if show_matched:
                print(f"匹配目录(删除): {rel_path}")
            matches.append(base_path)
        elif special_action == 'delete_content':
            try:
                for child_name in os.listdir(base_path):
                    matches.append(os.path.join(base_path, child_name))
            except PermissionError:
                pass
            if show_matched:
                print(f"匹配目录(清空): {rel_path}")
        else:
            if show_matched:
                print(f"匹配: {rel_path}")
            matches.append(base_path)

    # 如果 ** 后面还有子节点，对每个子目录继续遍历
    # 但如果 ** 节点自身有 delete_dir 动作，不需要继续
    has_delete_dir: bool = any(a == 'delete_dir' for a, _ in starstar_node.actions)
    has_children: bool = not has_delete_dir and (
        bool(starstar_node.children or
             starstar_node.wild_child is not None or
             starstar_node.starstar is not None)
    )

    if has_children:
        try:
            for root, dirs, files in os.walk(base_path, topdown=True):
                for name in dirs:
                    sub_path = os.path.join(root, name)
                    deeper = _walk_trie(sub_path, starstar_node, snapshot_abs, show_matched)
                    matches.extend(deeper)
        except PermissionError:
            pass

    return matches


def collect_matching_items(root_dir: str, snapshot_abs: str, matcher: CompositeMatcher,
                           show_pruned: bool = False, show_matched: bool = False) -> List[str]:
    """扫描快照内的文件，收集匹配项。
    使用基于前缀树的精确遍历引擎，共享前缀只遍历一次。
    """
    matches: List[str] = []

    # 分离 glob 和非 glob 规则
    glob_matchers: List[Matcher] = []
    other_matchers: List[Matcher] = []
    for m in matcher.matchers:
        if isinstance(m, GlobMatcher):
            glob_matchers.append(m)
        else:
            other_matchers.append(m)

    # 非 glob 规则（regex/script）：单独处理
    for m in other_matchers:
        if isinstance(m, ScriptMatcher):
            # 脚本规则：脚本自行收集文件列表
            script_matches: List[str] = m.collect(snapshot_abs)
            if show_matched:
                for p in script_matches:
                    rel: str = '/' + os.path.relpath(p, snapshot_abs)
                    print(f"匹配(脚本): {rel}")
            matches.extend(script_matches)
        else:
            # regex 规则：回退到 os.walk 全量扫描
            for dirpath, dirnames, filenames in os.walk(snapshot_abs, topdown=True):
                rel_dir: str = os.path.relpath(dirpath, snapshot_abs)
                if rel_dir == '.':
                    rel_dir = '/'
                for name in filenames:
                    full_path: str = os.path.join(dirpath, name)
                    rel_file: str = rel_dir + '/' + name if rel_dir != '/' else '/' + name
                    if m.matches(rel_file, full_path, root_dir):
                        if show_matched:
                            print(f"匹配: {rel_file}")
                        matches.append(full_path)
                for name in list(dirnames):
                    subdir_path: str = os.path.join(dirpath, name)
                    rel_subdir: str = rel_dir + '/' + name if rel_dir != '/' else '/' + name
                    if m.matches(rel_subdir, subdir_path, root_dir):
                        if show_matched:
                            print(f"匹配目录: {rel_subdir}")
                        matches.append(subdir_path)

    # Glob 规则：构建前缀树，统一遍历
    if glob_matchers:
        trie_root: _TrieNode = _build_trie(glob_matchers)
        trie_matches: List[str] = _walk_trie(snapshot_abs, trie_root, snapshot_abs, show_matched)
        matches.extend(trie_matches)

    return matches


def _scan_single_snapshot(name: str, path: str, new_lines: Set[str],
                           matched_groups: List[RuleGroup], new_matcher: CompositeMatcher,
                           show_pruned: bool, show_matched: bool) -> Tuple[List[str], int]:
    """在单线程/线程池中扫描单个快照。返回 (匹配项列表, 匹配数)。"""
    cur_matches = collect_matching_items(
        path, path, new_matcher,
        show_pruned=show_pruned, show_matched=show_matched
    )
    return cur_matches, len(cur_matches)


def delete_items(item_paths: List[str], dry_run: bool) -> None:
    for full_path in item_paths:
        if dry_run:
            print(f"[DRY RUN] 将删除: {full_path}")
            continue
        try:
            if os.path.isfile(full_path) or os.path.islink(full_path):
                os.remove(full_path)
                print(f"已删除文件: {full_path}")
            elif os.path.isdir(full_path):
                result: subprocess.CompletedProcess[str] = subprocess.run(['rm', '-r', full_path], capture_output=True, text=True, check=True)
                if result.returncode != 0:
                    shutil.rmtree(full_path)
                print(f"已删除目录: {full_path}")
        except Exception as e:
            print(f"删除失败 {full_path}: {e}", file=sys.stderr)


# ---------- 导出 CSV ----------
def export_csv(export_data: List[Tuple[str, str, int]], total_size: int, filename: str) -> None:
    """
    export_data: 列表，每个元素为 (快照名, 路径, 大小字节)
    total_size: 所有待删除项的总字节数
    filename: 输出 CSV 文件路径
    """
    import csv
    with open(filename, 'w', newline='', encoding='utf-8') as f:
        writer = csv.writer(f)
        writer.writerow(['snapshot', 'path', 'size_bytes', 'size_human'])
        for snap, path, sz in export_data:
            writer.writerow([snap, path, sz, human_size(sz)])
        writer.writerow([])
        writer.writerow(['# Total size', '', total_size, human_size(total_size)])
    print(f"已导出 CSV 列表到文件: {filename}")


# ---------- 主程序 ----------
def main() -> None:
    parser = argparse.ArgumentParser(description="清理 btrfs 快照中超过指定天数的旧文件，批量确认。")
    parser.add_argument("directory", help="包含 btrfs 快照的目录")
    parser.add_argument("--older-than", type=int, default=7,
                        help="快照创建超过此天数才处理，默认 7 天")
    parser.add_argument("--rule-file", required=True,
                        help="规则文件（YAML 格式，或旧式 cfg 格式）")
    parser.add_argument("--snapshot-match", help="[旧格式兼容] 筛选快照名称的模式")
    parser.add_argument("--snapshot-match-type", choices=["glob", "regex"], default="glob",
                        help="[旧格式兼容] --snapshot-match 的类型，默认为 glob")
    parser.add_argument("--snapshot", nargs="*", default=None,
                        help="只处理指定名称的快照（可指定多个），未指定时处理所有匹配的快照")
    parser.add_argument("--marker-file", default=DEFAULT_MARKER_FILE,
                        help=f"标记数据库文件路径，默认: {DEFAULT_MARKER_FILE}")
    parser.add_argument("--show-skipped", action="store_true", default=False,
                        help="显示被跳过的快照（名称不匹配、非子卷、天数不够等）")
    parser.add_argument("--show-pruned", action="store_true", default=False,
                        help="显示被剪枝跳过的子卷目录")
    parser.add_argument("--show-matched", action="store_true", default=False,
                        help="显示匹配到的文件/目录路径")
    parser.add_argument("--dry-run", action="store_true",
                        help="只打印将要执行的操作，不实际修改任何内容")
    parser.add_argument("--yes", action="store_true",
                        help="跳过所有交互确认，直接执行改动")
    parser.add_argument("--threads", type=int, default=1,
                        help="扫描子卷时使用的线程数（默认 1，设为 0 使用 CPU 核心数）")
    # argcomplete 自动补全（可选）
    if argcomplete is not None:
        argcomplete.autocomplete(parser)

    args = parser.parse_args()

    # 加载规则文件
    try:
        rule_groups: List[RuleGroup] = load_rule_file(args.rule_file)
    except Exception as e:
        print(f"加载规则文件失败: {e}", file=sys.stderr)
        sys.exit(1)

    # 旧格式兼容：如果只有一个规则组且 snapshot_pattern="*"，使用 --snapshot-match
    if args.snapshot_match and len(rule_groups) == 1 and rule_groups[0].snapshot_pattern == "*":
        if args.snapshot_match_type == "glob":
            rule_groups[0]._snapshot_regex = _compile_snapshot_pattern(args.snapshot_match)
            rule_groups[0].snapshot_pattern = args.snapshot_match
        else:
            rule_groups[0]._snapshot_regex = re.compile(args.snapshot_match)
            rule_groups[0].snapshot_pattern = args.snapshot_match

    # 打印规则组详情
    print("\n" + "="*60)
    print(f"规则文件: {args.rule_file}")
    print(f"共 {len(rule_groups)} 个规则组:")
    for idx, g in enumerate(rule_groups, 1):
        print(f"  组 {idx}: subvol={g.snapshot_pattern} ({len(g.matcher.matchers)} 条规则)")
        for m in g.matcher.matchers:
            if isinstance(m, GlobMatcher):
                suffix = ""
                if m.special_action == 'delete_dir':
                    suffix = " (删除整个目录)"
                elif m.special_action == 'delete_content':
                    suffix = " (清空目录内容)"
                print(f"    glob > {m.original_pattern}{suffix}")
            elif isinstance(m, RegexMatcher):
                print(f"    regex > {m.regex.pattern}")
            elif isinstance(m, ScriptMatcher):
                print(f"    script > {m.script_path}")
    print("="*60 + "\n")

    # 快照名称筛选（旧格式兼容）
    snapshot_filter: Optional[re.Pattern] = None
    if args.snapshot_match and len(rule_groups) == 1 and rule_groups[0].snapshot_pattern != "*":
        # YAML 格式已有 subvol，不需要额外筛选
        pass
    elif args.snapshot_match:
        if args.snapshot_match_type == "glob":
            snapshot_filter = _compile_snapshot_pattern(args.snapshot_match)
        else:
            snapshot_filter = re.compile(args.snapshot_match)
        print(f"快照名称筛选: {args.snapshot_match_type} 模式 '{args.snapshot_match}'\n")

    base_dir: str = os.path.abspath(args.directory)
    if not os.path.isdir(base_dir):
        print(f"错误：目录不存在 {base_dir}", file=sys.stderr)
        sys.exit(1)

    # 扫描子卷
    print(f"扫描目录: {base_dir}")
    snapshots: List[Tuple[str, str, datetime.datetime]] = []
    for entry in os.listdir(base_dir):
        if snapshot_filter and not snapshot_filter.search(entry):
            if args.show_skipped:
                print(f"跳过(名称不匹配): {entry}")
            continue
        path: str = os.path.join(base_dir, entry)
        if not is_btrfs_subvolume(path):
            if args.show_skipped:
                print(f"跳过(非子卷): {entry}")
            continue
        ctime: Optional[datetime.datetime] = get_subvolume_creation_time(path)
        if ctime is None:
            if args.show_skipped:
                print(f"警告：无法获取 {entry} 的创建时间，跳过", file=sys.stderr)
            continue
        snapshots.append((entry, path, ctime))

    if not snapshots:
        print("未找到任何匹配的 btrfs 子卷。")
        return

    # 初始化标记数据库，并迁移子卷内的旧标记文件
    marker_db: MarkerDB = MarkerDB(args.marker_file)
    print(f"\n标记数据库: {args.marker_file}")
    marker_db.migrate_from_subvol_markers(base_dir, snapshots, args.dry_run)
    print()

    # --snapshot 参数过滤：只处理指定的快照
    if args.snapshot is not None:
        snapshot_set: Set[str] = set(args.snapshot)
        before: int = len(snapshots)
        snapshots = [s for s in snapshots if s[0] in snapshot_set]
        filtered: int = before - len(snapshots)
        if filtered > 0:
            print(f"--snapshot 过滤: 移除了 {filtered} 个未指定的快照")
        if not snapshots:
            print("指定的快照均未找到。")
            return

    # 为每个快照分配匹配的规则组，并过滤已清理的规则行
    # snapshot_plan: List[Tuple[name, path, age, ctime, new_rule_lines, matched_groups]]
    now: datetime.datetime = datetime.datetime.now()
    snapshot_plan: List[Tuple[str, str, int, datetime.datetime, Set[str], List[RuleGroup]]] = []
    skipped_no_group: int = 0
    skipped_all_done: int = 0

    for name, path, ctime in snapshots:
        age: int = (now - ctime).days
        if age < args.older_than:
            if args.show_skipped:
                print(f"快照 {name} 创建于 {ctime}, 仅 {age} 天 (<{args.older_than}) -> 跳过")
            continue

        # 找出匹配此快照的规则组
        matched_groups: List[RuleGroup] = [g for g in rule_groups if g.matches_snapshot(name)]
        if not matched_groups:
            if args.show_skipped:
                print(f"快照 {name} 无匹配规则组 -> 跳过")
            skipped_no_group += 1
            continue

        # 收集所有适用的规则行，过滤已清理的
        cleaned_lines: Set[str] = marker_db.get_cleaned_rules(path)
        all_applicable_lines: Set[str] = set()
        for g in matched_groups:
            all_applicable_lines.update(g.get_rule_lines())
        new_lines: Set[str] = all_applicable_lines - cleaned_lines

        if not new_lines:
            if args.show_skipped:
                print(f"快照 {name} 所有规则均已清理过 -> 跳过")
            skipped_all_done += 1
            continue

        total_count = len(all_applicable_lines)
        new_count = len(new_lines)
        if new_count < total_count:
            print(f"快照 {name} 创建于 {ctime}, 已存在 {age} 天 -> 将处理 {new_count}/{total_count} 条新规则")
        else:
            print(f"快照 {name} 创建于 {ctime}, 已存在 {age} 天 -> 将处理 {new_count} 条规则")

        snapshot_plan.append((name, path, age, ctime, new_lines, matched_groups))

    if skipped_no_group > 0 and not args.show_skipped:
        print(f"已跳过 {skipped_no_group} 个无匹配规则组的快照（使用 --show-skipped 查看详情）。")
    if skipped_all_done > 0 and not args.show_skipped:
        print(f"已跳过 {skipped_all_done} 个所有规则均已清理过的快照（使用 --show-skipped 查看详情）。")

    if not snapshot_plan:
        print("没有需要处理的快照。")
        return

    # 扫描前确认
    if not args.yes:
        print(f"\n即将扫描 {len(snapshot_plan)} 个快照目录，收集待删除文件（可能耗时较长）。")
        resp = input("是否继续？(y/N): ").strip().lower()
        if resp != 'y':
            print("已取消。")
            return

    # 收集匹配项（多线程扫描）
    from concurrent.futures import ThreadPoolExecutor, as_completed
    import threading

    # 确定线程数
    max_workers: int = args.threads
    if max_workers == 0:
        max_workers = os.cpu_count() or 4

    # 准备扫描任务
    scan_tasks: List[Tuple[str, str, Set[str], List[RuleGroup], CompositeMatcher]] = []
    for name, path, age, ctime, new_lines, matched_groups in snapshot_plan:
        # 为 new_lines 构建临时 matcher
        new_matchers: List[Matcher] = []
        for g in matched_groups:
            for m in g.matcher.matchers:
                if _rule_line(m) in new_lines:
                    new_matchers.append(m)
        new_matcher: CompositeMatcher = CompositeMatcher(new_matchers)

        scan_tasks.append((name, path, new_lines, matched_groups, new_matcher))

    # 多线程执行扫描（捕获中断以标记已完成的无匹配项子卷）
    snapshot_data: List[Tuple[str, str, List[str], Set[str], List[RuleGroup]]] = list()
    scan_interrupted: bool = False
    executor_ref: Optional[ThreadPoolExecutor] = None
    stop_event: Optional[threading.Event] = None

    try:
        if max_workers > 1 and len(scan_tasks) > 1:
            print(f"\n使用 {max_workers} 个线程并行扫描 {len(scan_tasks)} 个子卷...")
            scan_status: Dict[int, str] = {}
            status_lock: threading.Lock = threading.Lock()
            stop_event = threading.Event()

            def _scan_with_status(name: str, path: str, new_lines: Set[str],
                                   matched_groups: List[RuleGroup], new_matcher: CompositeMatcher,
                                   show_pruned: bool, show_matched: bool,
                                   thread_id: int) -> Tuple[List[str], int]:
                with status_lock:
                    scan_status[thread_id] = name
                    status_line: str = "扫描中: " + ", ".join(
                        f"T{t}={s}" for t, s in sorted(scan_status.items())
                    )
                    # 使用线程安全的 print
                    sys.stdout.write(status_line + "\n")
                    sys.stdout.flush()
                try:
                    if stop_event.is_set():
                        return [], 0
                    return _scan_single_snapshot(
                        name, path, new_lines, matched_groups,
                        new_matcher, show_pruned, show_matched
                    )
                finally:
                    with status_lock:
                        scan_status.pop(thread_id, None)

            executor_ref = ThreadPoolExecutor(max_workers=max_workers)
            with executor_ref as executor:
                future_map = {}
                thread_counter = 0
                for name, path, new_lines, matched_groups, new_matcher in scan_tasks:
                    thread_counter += 1
                    future = executor.submit(
                        _scan_with_status, name, path, new_lines, matched_groups,
                        new_matcher, args.show_pruned, args.show_matched,
                        thread_counter
                    )
                    future_map[future] = (name, path, new_lines, matched_groups)

                for future in as_completed(future_map):
                    name, path, new_lines, matched_groups = future_map[future]
                    try:
                        cur_matches, matched_count = future.result()
                        snapshot_data.append((name, path, cur_matches, new_lines, matched_groups))
                        if cur_matches:
                            print(f"  ✓ {name}: {len(cur_matches)} 个匹配项")
                        else:
                            print(f"\n  ✓ {name}: 无匹配项")
                    except Exception as e:
                        print(f"\n  ✗ {name}: 扫描失败 - {e}", file=sys.stderr)
                        snapshot_data.append((name, path, [], new_lines, matched_groups))
                    # 不需要额外刷新
                    pass
        else:
            # 单线程串行扫描（默认）
            for name, path, new_lines, matched_groups, new_matcher in scan_tasks:
                print(f"\n处理快照: {name} ({path})")
                print(f"  正在收集需要删除的文件（{len(new_lines)} 条新规则）...")
                cur_matches, matched_count = _scan_single_snapshot(
                    name, path, new_lines, matched_groups,
                    new_matcher, args.show_pruned, args.show_matched
                )
                snapshot_data.append((name, path, cur_matches, new_lines, matched_groups))
                if cur_matches:
                    print(f"  发现 {len(cur_matches)} 个需要删除的项。")
                else:
                    print("  没有需要删除的文件，保持快照原样。")
    except KeyboardInterrupt:
        scan_interrupted = True
        print("\n\n扫描被用户中断，正在停止所有扫描线程...")
        # 设置停止信号，让正在运行的线程尽快退出
        if stop_event:
            stop_event.set()
        # 立即关闭线程池：取消所有未启动的任务，中断正在运行的线程
        if executor_ref is not None:
            # Python 3.9+ 支持 cancel_futures
            if hasattr(executor_ref, 'shutdown'):
                try:
                    executor_ref.shutdown(wait=False, cancel_futures=True)
                except TypeError:
                    executor_ref.shutdown(wait=False)
        print("所有扫描线程已停止。")
        return
    all_matches: List[Tuple[str, str, List[str], Set[str], List[RuleGroup]]] = [
        x for x in snapshot_data if x[2]
    ]
    if not all_matches:
        print("\n所有快照中均没有需要删除的文件。")
        # 无匹配项的快照也更新标记文件（标记新规则为已清理）
        for name, path, _, new_lines, _ in snapshot_data:
            if new_lines:
                cleaned = marker_db.get_cleaned_rules(path)
                if not new_lines.issubset(cleaned):
                    if args.dry_run:
                        print(f"  [DRY RUN] 将更新标记数据库 {args.marker_file} 到 {name}")
                    else:
                        marker_db.mark_cleaned(path, new_lines)
                        if args.show_skipped:
                            print(f"快照 {name} 无匹配项，已更新标记数据库")
        return

    # 计算总大小（同时构建导出数据）
    print("\n正在计算待删除项的总大小...")
    export_data: List[Tuple[str, str, int]] = []
    total_size: int = 0
    for name, _, cur_matches, _, _ in all_matches:
        for full_path in cur_matches:
            sz: int = get_size(full_path)
            export_data.append((name, full_path, sz))
            total_size += sz
    human_total: str = human_size(total_size)

    # 显示汇总信息（含大小）
    print("\n" + "="*60)
    print(f"汇总：共 {len(all_matches)} 个快照中发现了 {len(export_data)} 个待删除项。")
    for name, _, cur_matches, _, _ in all_matches:
        print(f"  - {name}: {len(cur_matches)} 项")
    print(f"总大小: {human_total} ({total_size} 字节)")
    print("="*60)

    # 删除前确认（一次性询问）
    if not args.dry_run and not args.yes:
        while True:
            choice: str = input("\n请选择: [y] 确认删除所有  [n] 取消全部  [v] 导出完整列表到 CSV 文件: ").strip().lower()
            if choice == 'y':
                break
            elif choice == 'n':
                print("已取消。")
                return
            elif choice == 'v':
                timestamp: str = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
                csv_filename: str = f"deletelist_all_{timestamp}.csv"
                export_csv(export_data, total_size, csv_filename)
            else:
                print("无效输入，请输入 y/n/v。")
    elif args.yes:
        print("\n--yes 已指定，自动确认删除。")

    # 执行删除（修改属性 + 删除）
    for name, path, cur_matches, new_lines, _ in all_matches:
        print(f"\n处理快照: {name} ({path})")
        # 确保可写
        if is_readonly_subvolume(path):
            print("  快照当前为只读，改为可读写...")
            if not args.dry_run:
                if not set_readonly_subvolume(path, False):
                    print(f"  错误：修改只读属性失败，跳过删除", file=sys.stderr)
                    continue
                print("  已改为可读写")
            else:
                print("  [DRY RUN] 将改为可读写")
        else:
            print("  快照已经是可读写状态")

        if args.dry_run:
            print("  [DRY RUN] 将删除以下项目：")
            for item in cur_matches:
                print(f"    {item}")
            if new_lines:
                print(f"  [DRY RUN] 将更新标记数据库 {args.marker_file}")
        else:
            delete_items(cur_matches, dry_run=False)
            print(f"  已删除 {len(cur_matches)} 个文件/目录")
            if new_lines:
                marker_db.mark_cleaned(path, new_lines)
                print(f"  已更新标记数据库 {args.marker_file}")

    # 无匹配项的快照也更新标记文件（只增不减）
    for name, path, _, new_lines, _ in snapshot_data:
        if not new_lines:
            continue
        # 如果已在上面的 all_matches 循环中处理过，跳过
        already_handled: bool = any(n == name for n, _, _, _, _ in all_matches)
        if already_handled:
            continue
        existing_final: Set[str] = marker_db.get_cleaned_rules(path)
        if not new_lines.issubset(existing_final):
            if args.dry_run:
                print(f"  [DRY RUN] 将更新标记数据库 {args.marker_file} 到 {name}")
            else:
                marker_db.mark_cleaned(path, new_lines)
                if args.show_skipped:
                    print(f"快照 {name} 无匹配项，已更新标记数据库")

    print("\n完成。")


if __name__ == "__main__":
    main()