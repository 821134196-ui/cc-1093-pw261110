"""备份工具：对一个实时目录树做全量（gen0）或增量（genN）备份。

状态文件 backup/state.json 记录上一代的命名空间：
  id -> {paths:[...], kind, blob, target, dev, inode, nlink}
新一代 inode 优先沿用旧身份（同 dev,inode 的 id 保持不变），
新 inode 分配下一个未使用的整数 id。
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import (  # noqa: E402
    gen_dir,
    manifest_path,
    read_manifest,
    sha256_file,
    write_blob,
    write_jsonl,
)

STATE_NAME = "state.json"


def state_path(backup: str) -> str:
    return os.path.join(backup, STATE_NAME)


def load_state(backup: str):
    p = state_path(backup)
    if not os.path.exists(p):
        return None
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def save_state(backup: str, state: dict) -> None:
    tmp = state_path(backup) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, sort_keys=True, indent=1)
    os.replace(tmp, state_path(backup))


def scan_tree(root: str) -> dict:
    """扫描实时树，按 (dev,inode) 聚合所有路径（硬链接共享同一键）。"""
    found: dict[tuple, dict] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        filenames.sort()
        # 目录自身也要登记（根目录登记为 "."）
        names = [".", *dirnames, *filenames]
        for name in names:
            full = os.path.join(dirpath, name) if name != "." else dirpath
            st = os.lstat(full)
            rel = os.path.relpath(full, root)
            rel = "/" if rel == "." else rel
            key = (st.st_dev, st.st_ino)
            if os.path.isdir(full) and not os.path.islink(full):
                kind = "dir"
            elif os.path.isfile(full) and not os.path.islink(full):
                kind = "file"
            elif os.path.islink(full):
                kind = "symlink"
            else:
                raise AssertionError(f"演示场景不支持的文件类型: {rel}")
            found.setdefault(key, {"paths": set(), "kind": kind, "st": st})["paths"].add(rel)
    for item in found.values():
        item["paths"] = sorted(item["paths"])
    return found


def make_backup(source: str, backup: str) -> int:
    prev = load_state(backup)
    gen = 0 if prev is None else prev["gen"] + 1
    gdir = gen_dir(backup, gen)
    os.makedirs(gdir, exist_ok=False)
    found = scan_tree(source)

    # (dev,inode) -> 稳定 id
    key_to_id: dict[tuple, int] = {}
    next_id = 0
    if prev is not None:
        for eid, e in prev["entries"].items():
            key_to_id[(e["dev"], e["inode"])] = int(eid)
        next_id = max(map(int, prev["entries"].keys()), default=-1) + 1

    def id_of(key):
        nonlocal next_id
        if key not in key_to_id:
            key_to_id[key] = next_id
            next_id += 1
        return key_to_id[key]

    cur_entries: dict[str, dict] = {}
    lines: list[dict]
    is_full = prev is None

    if is_full:
        lines = [{"type": "header", "kind": "full", "gen": 0, "source": source}]
        for key, item in found.items():
            eid = id_of(key)
            st = item["st"]
            obj = {
                "type": "record",
                "id": eid,
                "paths": item["paths"],
                "kind": item["kind"],
            }
            if item["kind"] == "file":
                src0 = _first_path(source, item["paths"])
                sha = sha256_file(src0)
                obj["blob"] = sha
                write_blob(backup, gen, sha, src0)
            elif item["kind"] == "symlink":
                obj["target"] = os.readlink(_first_path(source, item["paths"]))
            lines.append(obj)
            cur_entries[str(eid)] = _state_entry(
                item, st, sha if item["kind"] == "file" else None, source
            )
    else:
        lines = [{"type": "header", "kind": "incr", "gen": gen, "source": gen - 1}]
        old_entries = prev["entries"]
        old_id_to_key = {(e["dev"], e["inode"]): int(i) for i, e in old_entries.items()}
        cur_id_to_key = {id_of(k): k for k in found}
        all_ids = sorted(set(old_id_to_key.values()) | set(cur_id_to_key.keys()))

        # 按 id 生成事件，事件按路径排序，保证清单确定性
        events: list[dict] = []
        for eid in all_ids:
            in_old = eid in old_id_to_key.values()
            in_new = eid in cur_id_to_key
            old_e = old_entries.get(str(eid))
            new_item = found[cur_id_to_key[eid]] if in_new else None

            if in_old and not in_new:
                for p in old_e["paths"]:
                    events.append({"type": "event", "op": "remove", "id": eid, "path": p})
                continue
            if not in_old and in_new:
                obj = {
                    "type": "event",
                    "op": "add",
                    "id": eid,
                    "paths": new_item["paths"],
                    "kind": new_item["kind"],
                }
                if new_item["kind"] == "file":
                    src0 = _first_path(source, new_item["paths"])
                    sha = sha256_file(src0)
                    obj["blob"] = sha
                    write_blob(backup, gen, sha, src0)
                elif new_item["kind"] == "symlink":
                    obj["target"] = os.readlink(_first_path(source, new_item["paths"]))
                events.append(obj)
                continue

            old_paths = set(old_e["paths"])
            new_paths = set(new_item["paths"])
            # 改名：旧路径消失、新路径出现且数量可配对（含整目录改名带来的成对变化）
            gone = sorted(old_paths - new_paths)
            appeared = sorted(new_paths - old_paths)
            if len(gone) == len(appeared) and gone:
                for a, b in zip(gone, appeared):
                    events.append({
                        "type": "event", "op": "rename", "id": eid,
                        "old_path": a, "path": b,
                    })
            else:
                for p in gone:
                    events.append({"type": "event", "op": "remove", "id": eid, "path": p})
                for p in appeared:
                    events.append({"type": "event", "op": "link", "id": eid, "path": p})

            if new_item["kind"] == "file":
                src0 = _first_path(source, new_item["paths"])
                sha = sha256_file(src0)
                if sha != old_e.get("blob"):
                    events.append({
                        "type": "event", "op": "content", "id": eid,
                        "blob": sha,
                    })
                    write_blob(backup, gen, sha, src0)
            elif new_item["kind"] == "symlink":
                src0 = _first_path(source, new_item["paths"])
                tgt = os.readlink(src0)
                if tgt != old_e.get("target"):
                    events.append({
                        "type": "event", "op": "target", "id": eid,
                        "target": tgt,
                    })

        events.sort(key=lambda e: (e["id"], e["op"], json.dumps(e, sort_keys=True)))
        lines.extend(events)

        for key, item in found.items():
            eid = id_of(key)
            src0 = _first_path(source, item["paths"])
            sha = sha256_file(src0) if item["kind"] == "file" else None
            cur_entries[str(eid)] = _state_entry(item, item["st"], sha, source)

    write_jsonl(manifest_path(backup, gen), lines)
    save_state(backup, {"gen": gen, "entries": cur_entries})
    return gen


def _first_path(root: str, paths: list[str]) -> str:
    return os.path.join(root, paths[0])


def _state_entry(item: dict, st, blob, source_root: str) -> dict:
    e = {
        "paths": item["paths"],
        "kind": item["kind"],
        "dev": st.st_dev,
        "inode": st.st_ino,
        "nlink": st.st_nlink,
        "blob": blob,
    }
    if item["kind"] == "symlink":
        e["target"] = os.readlink(os.path.join(source_root, item["paths"][0]))
    return e


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print("用法: python -I backup.py <source-dir> <backup-dir>", file=sys.stderr)
        raise SystemExit(2)
    g = make_backup(sys.argv[1], sys.argv[2])
    print(f"已写入第 {g} 代备份")
    # 自检：刚写入的清单必须可回放
    header, body = read_manifest(sys.argv[2], g)
    print(f"  header={header['kind']} 记录/事件数={len(body)}")
