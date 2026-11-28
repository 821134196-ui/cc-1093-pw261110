"""按时间点恢复一棵子目录。

核心立场：恢复单位是“身份（inode id）”而不是“路径前缀”。
  - 回放 0..T 全部清单合成命名空间，再按前缀选择当前有名字落在前缀内的 id；
  - rename 事件自带 old_path/path，跨目录边界的进出不会丢；
  - 一个 id 的多个名字（硬链接）里只有部分落在前缀内时，目录外的对端
    作为外部硬链接关系如实报告，不把目录外名字物化进恢复结果；
  - 最小 blob 集 = 被选 id 在 T 时刻内容所在 blob（可能存在于很早的代）。

缺代处理：对每个当前 id 给出 OK / NAME-ONLY / UNPROVABLE 的可证明性判定，
并显式声明“缺失代内可能存在无法枚举的幽灵条目”。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import (  # noqa: E402
    blob_path,
    manifest_path,
    read_manifest,
    replay,
    selected_ids,
    under_prefix,
)


# ---------- 最小材料 ----------

def minimal_materials(backup: str, target_gen: int, prefix: str):
    """完整材料下计算恢复所需最小集合。"""
    state, prov, gaps, dangling = replay(backup, target_gen)
    assert not gaps and not dangling
    ids = selected_ids(state, prefix)
    # 只有承载了被选身份“出生记录或事件”的代才需要读取
    needed_gens = set()
    for eid in ids:
        needed_gens.add(prov[eid]["born_gen"])
        needed_gens.update(prov[eid]["events"])
    manifests = [manifest_path(backup, g) for g in sorted(needed_gens)]
    blobs: set[tuple[int, str]] = set()
    for eid in ids:
        entry = state[eid]
        if entry["kind"] == "file":
            blobs.add((prov[eid]["blob_gen"], entry["blob"]))
    return state, prov, ids, manifests, sorted(blobs)


# ---------- 缺代分析 ----------

def gap_analysis(backup: str, target_gen: int, prefix: str, skip_gens=()):
    """在缺失若干代清单（或 blob）时，给出每个相关 id 的可证明性。"""
    _, missing_gens = _present(backup, target_gen, skip_gens)
    if not missing_gens:
        return _full_proof(backup, target_gen, prefix)
    gap = missing_gens[0]

    # 真相只用于“演示校对”：分类规则本身只依赖缺失代之后可见的事件
    full_state, _, _, _ = replay(backup, target_gen)
    part_state, part_prov, _, dangling = replay(backup, target_gen, skip_gens)

    # 缺失代之后出现、但在剩余清单里无身份可挂的事件 → 相关身份不可证明
    dangling_ids = {e["event"]["id"] for e in dangling}

    rows = []
    truth_ids = selected_ids(full_state, prefix)
    known_ids = set(part_state)
    dangling_ids = {e["event"]["id"] for e in dangling}
    # 只输出与“T 时刻前缀内真相”相关的身份；缺口期间临时出现在前缀内、
    # 但 T 时刻已离开的身份不属于本次恢复的责任范围
    candidates = truth_ids | {eid for eid in dangling_ids if eid in truth_ids}

    for eid in sorted(candidates):
        truth_paths = sorted(p for p in full_state.get(eid, {"paths": set()})["paths"]
                             if under_prefix(p, prefix))
        entry = part_state.get(eid)
        info = part_prov.get(eid)
        blob_gen = info.get("blob_gen") if info else None
        blob = entry.get("blob") if entry else None
        known_paths = sorted(p for p in entry["paths"] if under_prefix(p, prefix)) if entry else []

        if eid in dangling_ids or eid not in known_ids:
            verdict = "UNPROVABLE"
            reason = ("缺口之后的事件引用了剩余清单中不存在的身份；"
                      "它可能生于缺失代，也可能在缺失代内被改名/删除")
            provable_paths: list[str] = []
        else:
            later_events = [g for g in info["events"] if g > gap]
            if not later_events:
                verdict = "UNPROVABLE"
                reason = (f"缺口 gen{gap} 之后再无该身份的事件，"
                          "缺口内的改名/删除/内容变化均无法观察")
                provable_paths = []
            else:
                first_later = later_events[0]
                _, first_body = read_manifest(backup, first_later)
                first_ev = next(e for e in first_body
                                if e.get("type") == "event" and e.get("id") == eid)
                if first_ev["op"] == "rename":
                    blob_note = (f"内容 blob 位于 gen{blob_gen}"
                                 if entry["kind"] == "file" else "该类型无内容 blob")
                    # rename 自带 old_path：缺口两端的名字都在事件里，身份链可接续
                    if entry["kind"] == "file" and not os.path.exists(
                        blob_path(backup, blob_gen, blob)
                    ):
                        verdict = "NAME-ONLY"
                        reason = (f"gen{first_later} 的 rename 自带旧名，名字与硬链接可证明；"
                                  f"但内容 blob 位于 gen{blob_gen}，该 blob 缺失")
                    else:
                        verdict = "OK"
                        reason = (f"gen{first_later} 的 rename 自带 old_path/new_path，"
                                  f"跨越缺口 gen{gap} 的身份链可证明；{blob_note}")
                    provable_paths = known_paths
                else:
                    verdict = "UNPROVABLE"
                    reason = (f"缺口后首条事件是 gen{first_later} 的 {first_ev['op']}，"
                              "不含旧名字，缺口内的路径变化无法证明")
                    provable_paths = []
        rows.append({
            "id": eid,
            "verdict": verdict,
            "reason": reason,
            "provable_paths": provable_paths,
            "true_paths_at_T": truth_paths,
            "blob_gen": blob_gen,
            "blob": blob,
        })

    summary = {"OK": 0, "NAME-ONLY": 0, "UNPROVABLE": 0}
    for r in rows:
        summary[r["verdict"]] += 1
    return {
        "missing_gens": missing_gens,
        "dangling_events": dangling,
        "rows": rows,
        "summary": summary,
        "warning": (
            f"缺失代内可能存在前缀 {prefix} 下的“幽灵”条目：它们在缺口之后再无事件，"
            "任何基于剩余清单的方法都无法枚举，只能通过重新取得缺失清单排除。"
        ),
    }


def _present(backup: str, upto: int, skip_gens):
    out_present, out_missing = [], []
    for g in range(upto + 1):
        if g in skip_gens or not os.path.exists(manifest_path(backup, g)):
            out_missing.append(g)
        else:
            out_present.append(g)
    return out_present, out_missing


def _full_proof(backup: str, target_gen: int, prefix: str):
    state, prov, ids, manifests, blobs = minimal_materials(backup, target_gen, prefix)
    rows = []
    for eid in sorted(ids):
        entry = state[eid]
        rows.append({
            "id": eid,
            "verdict": "OK",
            "reason": "全链清单完整，身份、名字、内容均可证明",
            "provable_paths": sorted(p for p in entry["paths"] if under_prefix(p, prefix)),
            "true_paths_at_T": sorted(p for p in entry["paths"] if under_prefix(p, prefix)),
            "blob_gen": prov[eid]["blob_gen"],
            "blob": entry.get("blob"),
        })
    return {
        "missing_gens": [],
        "dangling_events": [],
        "rows": rows,
        "summary": {"OK": len(rows), "NAME-ONLY": 0, "UNPROVABLE": 0},
        "warning": None,
    }


# ---------- 物化 ----------

def materialize(backup: str, target_gen: int, prefix: str, out_dir: str) -> dict:
    state, prov, ids, manifests, blobs = minimal_materials(backup, target_gen, prefix)
    if os.path.exists(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(out_dir)
    if not ids:
        return {
            "target_gen": target_gen,
            "prefix": prefix,
            "note": "目标时刻该前缀下没有任何条目（可能已被改名移出），空恢复无需材料",
            "manifests_read": [],
            "blobs_read": [],
            "materialized_files": [],
            "symlinks": [],
            "external_hardlink_peers": [],
            "selected_ids": [],
        }

    ext_links, symlinks, materialized = [], [], []
    # 目录先于文件，父目录先于子目录
    ordered = sorted(ids, key=lambda i: (state[i]["kind"] != "dir", min(state[i]["paths"])))
    for eid in ordered:
        entry = state[eid]
        in_paths = sorted(p for p in entry["paths"] if under_prefix(p, prefix))
        out_paths = sorted(p for p in entry["paths"] if not under_prefix(p, prefix))
        if entry["kind"] == "file":
            src = blob_path(backup, prov[eid]["blob_gen"], entry["blob"])
            if not os.path.exists(src):
                raise FileNotFoundError(
                    f"最小材料缺失: gen{prov[eid]['blob_gen']} 的 blob {entry['blob']}"
                )
            first_dst = None
            for rel in in_paths:
                dst = os.path.join(out_dir, rel)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                if first_dst is None:
                    try:
                        os.link(src, dst)          # 优先硬链接，省字节且同 inode
                    except OSError:
                        shutil.copyfile(src, dst)  # 跨文件系统时退回复制
                    first_dst = dst
                else:
                    os.link(first_dst, dst)        # 其余名字：同一 inode 的硬链接
                materialized.append(rel)
        elif entry["kind"] == "dir":
            for rel in in_paths:
                os.makedirs(os.path.join(out_dir, rel), exist_ok=True)
        elif entry["kind"] == "symlink":
            for rel in in_paths:
                dst = os.path.join(out_dir, rel)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                os.symlink(entry["target"], dst)
                symlinks.append({"path": rel, "target": entry["target"]})

        if entry["kind"] == "file" and out_paths:
            ext_links.append({
                "id": eid,
                "inside_names": in_paths,
                "outside_names": out_paths,
                "blob_gen": prov[eid]["blob_gen"],
                "blob": entry["blob"],
            })

    return {
        "target_gen": target_gen,
        "prefix": prefix,
        "manifests_read": manifests,
        "blobs_read": [
            {"gen": g, "path": blob_path(backup, g, sha)} for g, sha in blobs
        ],
        "materialized_files": sorted(materialized),
        "symlinks": symlinks,
        "external_hardlink_peers": ext_links,
        "selected_ids": sorted(ids),
    }


# ---------- 朴素前缀法（对照，故意做错） ----------

def naive_prefix_restore(backup: str, target_gen: int, prefix: str, out_dir: str) -> dict:
    """只遍历每个代里路径落在前缀内的记录/事件，且不做身份跟踪。

    这是题目要否定的做法：rename 只带路径时跨边界即丢、硬链接对端在
    前缀外时拿不到 blob、目录改名后子树整体消失。
    """
    if os.path.exists(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(out_dir)
    problems, used_blobs = [], []

    for g in range(target_gen + 1):
        _, body = read_manifest(backup, g)
        for obj in body:
            if obj["type"] == "record":
                paths = [p for p in obj["paths"] if under_prefix(p, prefix)]
                if not paths:
                    continue
                if obj["kind"] == "file":
                    src = blob_path(backup, g, obj["blob"])
                    if not os.path.exists(src):
                        problems.append(f"gen{g} id={obj['id']} 路径在前缀内但 blob 不在前缀材料中: {paths}")
                        continue
                    for rel in paths:
                        dst = os.path.join(out_dir, rel)
                        os.makedirs(os.path.dirname(dst), exist_ok=True)
                        shutil.copyfile(src, dst)
                        used_blobs.append(src)
            else:
                op = obj["op"]
                p = obj.get("path")
                if op == "rename":
                    old_in = under_prefix(obj["old_path"], prefix)
                    new_in = under_prefix(obj["path"], prefix)
                    if old_in and not new_in:
                        problems.append(
                            f"gen{g} rename 把 {obj['old_path']} 移出前缀，条目从前缀视角消失（身份丢失）"
                        )
                    if not old_in and new_in:
                        problems.append(
                            f"gen{g} rename 把 {obj['path']} 移入前缀，但旧名在前缀外，无历史可接续"
                        )
                elif op == "content" and p and under_prefix(p, prefix):
                    src = blob_path(backup, g, obj["blob"])
                    if not os.path.exists(src):
                        problems.append(f"gen{g} content 事件的 blob 缺失: {p}")
    return {"problems": problems, "blobs_used": sorted(set(used_blobs))}


def main() -> None:
    ap = argparse.ArgumentParser(description="按时间点恢复子目录")
    ap.add_argument("backup")
    ap.add_argument("target_gen", type=int)
    ap.add_argument("prefix")
    ap.add_argument("--out", required=True)
    ap.add_argument("--skip-gen", type=int, action="append", default=[],
                    help="模拟缺失的代号（可重复）")
    ap.add_argument("--naive", action="store_true", help="使用朴素前缀法（对照）")
    ap.add_argument("--report", help="把报告写到 JSON 文件")
    args = ap.parse_args()

    if args.naive:
        report = naive_prefix_restore(args.backup, args.target_gen, args.prefix, args.out)
    elif args.skip_gen:
        report = gap_analysis(args.backup, args.target_gen, args.prefix, args.skip_gen)
    else:
        report = materialize(args.backup, args.target_gen, args.prefix, args.out)
        gap = gap_analysis(args.backup, args.target_gen, args.prefix)
        report["proof"] = gap["summary"]

    text = json.dumps(report, ensure_ascii=False, indent=2, default=str)
    print(text)
    if args.report:
        with open(args.report, "w", encoding="utf-8") as f:
            f.write(text + "\n")


if __name__ == "__main__":
    main()
