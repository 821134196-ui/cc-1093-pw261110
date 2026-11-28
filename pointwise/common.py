"""共享数据模型与清单回放逻辑。

备份格式（每代一个目录 backup/genN/）：
  manifest.jsonl  每行一个 JSON：首行 header，其后是 record（全量）或 event（增量）
  blobs/ab/cdef…  内容寻址的文件 blob，仅存放“本代新出现”的内容

身份模型：
  每个真实 inode 有一个稳定 id（跨代不变），一个 id 可同时拥有多个路径
  （硬链接）。目录改名时，目录本身及其每个子条目各产生一条 rename 事件，
  事件始终携带完整的旧路径与新路径——因此只拿到部分代的清单时，
  每条事件自身仍是自洽的。
"""
from __future__ import annotations

import hashlib
import json
import os


# ---------- 路径与 blob ----------

def gen_dir(backup: str, gen: int) -> str:
    return os.path.join(backup, f"gen{gen}")


def manifest_path(backup: str, gen: int) -> str:
    return os.path.join(gen_dir(backup, gen), "manifest.jsonl")


def blob_relpath(sha: str) -> str:
    return os.path.join("blobs", sha[:2], sha[2:])


def blob_path(backup: str, blob_gen: int, sha: str) -> str:
    return os.path.join(gen_dir(backup, blob_gen), blob_relpath(sha))


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def write_blob(backup: str, gen: int, sha: str, src_path: str) -> None:
    dst = blob_path(backup, gen, sha)
    if os.path.exists(dst):
        return
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with open(src_path, "rb") as fsrc, open(dst, "wb") as fdst:
        fdst.write(fsrc.read())


# ---------- 清单读写 ----------

def write_jsonl(path: str, lines: list[dict]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for obj in lines:
            f.write(json.dumps(obj, ensure_ascii=False, sort_keys=True) + "\n")
    os.replace(tmp, path)


def read_manifest(backup: str, gen: int) -> tuple[dict, list[dict]]:
    path = manifest_path(backup, gen)
    header: dict | None = None
    body: list[dict] = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            if obj.get("type") == "header":
                header = obj
            else:
                body.append(obj)
    assert header is not None, f"{path} 缺少 header"
    return header, body


def available_gens(backup: str, upto: int, skip_gens=()) -> tuple[list[int], list[int]]:
    skip = set(skip_gens)
    present, missing = [], []
    for g in range(upto + 1):
        if g in skip or not os.path.exists(manifest_path(backup, g)):
            missing.append(g)
        else:
            present.append(g)
    return present, missing


# ---------- 回放 ----------

def _new_entry(obj: dict) -> dict:
    return {
        "paths": set(obj["paths"]),
        "kind": obj["kind"],
        "blob": obj.get("blob"),
        "target": obj.get("target"),
    }


def replay(backup: str, upto: int, skip_gens=()):
    """回放 0..upto 代清单，合成当前命名空间。

    返回：
      state   id -> {paths:set, kind, blob, target}
      prov    id -> {born_gen, last_event_gen, blob_gen, events:[...]}
      gaps    缺失的代号列表
      dangling 缺失代之后引用了未知 id 的事件（信息不全的旁证）
    """
    present, gaps = available_gens(backup, upto, skip_gens)
    state: dict[int, dict] = {}
    prov: dict[int, dict] = {}
    dangling: list[dict] = []

    for g in present:
        header, body = read_manifest(backup, g)
        if header["kind"] == "full":
            for obj in body:
                assert obj["type"] == "record"
                eid = obj["id"]
                state[eid] = _new_entry(obj)
                prov[eid] = {
                    "born_gen": g,
                    "last_event_gen": g,
                    "blob_gen": g if obj.get("blob") else None,
                    "events": [g],
                }
            continue

        for obj in body:
            assert obj["type"] == "event"
            op = obj["op"]
            eid = obj["id"]
            if op == "add":
                state[eid] = _new_entry(obj)
                prov[eid] = {
                    "born_gen": g,
                    "last_event_gen": g,
                    "blob_gen": g if obj.get("blob") else None,
                    "events": [g],
                }
                continue

            entry = state.get(eid)
            if entry is None:
                # id 诞生或变动于某个缺失代，本代事件无法落到已知身份上
                dangling.append({"gen": g, "event": obj})
                continue
            prov[eid]["last_event_gen"] = g
            prov[eid]["events"].append(g)

            if op == "link":
                entry["paths"].add(obj["path"])
            elif op == "remove":
                entry["paths"].discard(obj["path"])
                if not entry["paths"]:
                    state.pop(eid, None)
                    prov.pop(eid, None)
            elif op == "rename":
                entry["paths"].discard(obj["old_path"])
                entry["paths"].add(obj["path"])
            elif op == "content":
                entry["blob"] = obj["blob"]
                prov[eid]["blob_gen"] = g
            elif op == "target":
                entry["target"] = obj["target"]
            else:
                raise AssertionError(f"未知事件类型 {op}")
    return state, prov, gaps, dangling


# ---------- 前缀选择 ----------

def under_prefix(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix.rstrip("/") + "/")


def selected_ids(state: dict, prefix: str) -> set[int]:
    return {
        eid
        for eid, entry in state.items()
        if any(under_prefix(p, prefix) for p in entry["paths"])
    }
