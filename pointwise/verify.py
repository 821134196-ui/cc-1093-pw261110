"""校对恢复结果。

1. 名字：恢复树的相对路径集合 == oracle 快照前缀子树的路径集合
2. 内容：每个常规文件 sha256 与 oracle 一致；符号链接 target 一致
3. 硬链接：恢复树内同 id 的多个名字必须共享 inode；报告的目录外对端
   必须与全树 oracle 中的 inode 分组一致
4. 最小材料：清单链每一代都承载被选 id 的事件（缺一不可）；
   blob 集合中任意一个被拿走都会导致物化失败，且未被列入的 blob 拿走无影响
5. 缺代判定：UNPROVABLE 集合 == 真正受缺口影响的 id 集合（用全链真相交叉验证）
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import replay, selected_ids, under_prefix, sha256_file, read_manifest  # noqa: E402
import restore  # noqa: E402


def walk_relpaths(root: str) -> set[str]:
    out = set()
    for dp, dnames, fnames in os.walk(root):
        for n in dnames + fnames:
            full = os.path.join(dp, n)
            rel = os.path.relpath(full, root)
            out.add(rel)
    return out


def oracle_subtree(snap_root: str, gen: int, prefix: str) -> str | None:
    """oracle 快照里的对应子树路径；该时刻前缀不存在时返回 None。"""
    base = os.path.join(snap_root, f"gen{gen}")
    if prefix == "/":
        return base
    tree = os.path.join(base, prefix.strip("/"))
    return tree if os.path.isdir(tree) else None


def _strip_prefix(rel: str, prefix: str) -> str:
    p = prefix.strip("/")
    if not p:
        return rel
    if rel == p:
        return "."
    if rel.startswith(p + "/"):
        return rel[len(p) + 1:]
    # 祖先目录（前缀本身的父级路径）：恢复树里它只是承载目录，不参与比对
    return rel


def _strip_prefix(rel: str, prefix: str) -> str | None:
    """剥掉前缀；前缀的祖先承载目录返回 None（不参与比对）。"""
    p = prefix.strip("/")
    if not p:
        return rel
    if rel == p:
        return "."
    if rel.startswith(p + "/"):
        return rel[len(p) + 1:]
    return None


def check_names(restored: str, oracle_tree: str | None, prefix: str) -> tuple[bool, dict]:
    got = {x for x in (_strip_prefix(r, prefix) for r in walk_relpaths(restored)) if x is not None}
    want = walk_relpaths(oracle_tree) if oracle_tree else set()
    got.discard(".")
    want.discard(".")
    return got == want, {"missing": sorted(want - got), "extra": sorted(got - want)}


def check_contents(restored: str, oracle_tree: str | None, prefix: str) -> tuple[bool, list]:
    if oracle_tree is None:
        # 该时刻前缀不存在：恢复树也必须没有前缀目录
        p = prefix.strip("/")
        if os.path.lexists(os.path.join(restored, p)):
            return False, [f"{prefix}/ 在目标时刻不存在，但恢复树中存在"]
        return True, []
    errs = []
    p = prefix.strip("/")
    for rel in sorted(walk_relpaths(oracle_tree)):
        a = os.path.join(restored, p, rel)          # 恢复树保留前缀目录
        b = os.path.join(oracle_tree, rel)
        if not os.path.lexists(a):
            errs.append(f"{rel}: 恢复树中不存在")
            continue
        if os.path.islink(b):
            if not os.path.islink(a) or os.readlink(a) != os.readlink(b):
                errs.append(f"{rel}: 符号链接 target 不一致")
            continue
        if os.path.isdir(b):
            if not os.path.isdir(a):
                errs.append(f"{rel}: 应为目录")
            continue
        if sha256_file(a) != sha256_file(b):
            errs.append(f"{rel}: 内容 sha256 不一致")
    return not errs, errs


def check_hardlinks(restored: str, oracle_tree: str | None, report: dict) -> tuple[bool, list]:
    errs = []
    prefix = report["prefix"]
    if oracle_tree is None:
        # 前缀在目标时刻不存在：不应有任何被物化文件或跨边界关系
        if report["external_hardlink_peers"] or report["materialized_files"]:
            errs.append("前缀不存在却物化了条目")
        return not errs, errs
    # 树内：恢复报告里同 id 的 inside_names 必须共享 inode
    p = prefix.strip("/")
    for ext in report["external_hardlink_peers"]:
        local = [os.path.join(p, _strip_prefix(name, prefix)) for name in ext["inside_names"]]
        inodes = {os.stat(os.path.join(restored, x)).st_ino for x in local}
        if len(inodes) != 1:
            errs.append(f"id={ext['id']}: 恢复树内多个名字未共享 inode")
    # 全树 oracle 校对：inside 与 outside 名字在真实历史里确属同一 inode
    base = os.path.dirname(oracle_tree)
    for ext in report["external_hardlink_peers"]:
        inodes = set()
        for p in ext["inside_names"] + ext["outside_names"]:
            full = os.path.join(base, p)
            if os.path.exists(full):
                inodes.add(os.stat(full).st_ino)
        if len(inodes) != 1:
            errs.append(f"id={ext['id']}: 外部硬链接对端与 oracle inode 分组不符 {ext}")
    # 反向检查：oracle 中每个跨越前缀边界的硬链接组都必须出现在报告里
    reported_inside = {tuple(sorted(e["inside_names"]))
                       for e in report["external_hardlink_peers"]}
    groups: dict[int, list[str]] = {}
    for dp, _, fnames in os.walk(base):
        for n in fnames:
            full = os.path.join(dp, n)
            if os.path.islink(full):
                continue
            rel = os.path.relpath(full, base)
            groups.setdefault(os.stat(full).st_ino, []).append(rel)
    for paths in groups.values():
        in_names = tuple(sorted(p for p in paths if under_prefix(p, prefix)))
        out_names = [p for p in paths if not under_prefix(p, prefix)]
        if in_names and out_names and in_names not in reported_inside:
            errs.append(f"oracle 跨边界硬链接组 {sorted(paths)} 未出现在报告中")

    # 树内完整 inode 分组：恢复树（去掉前缀目录后）与 oracle 子树的分组必须一致
    def inode_groups(root: str) -> dict[int, set[str]]:
        g: dict[int, set[str]] = {}
        for dp, _, fnames in os.walk(root):
            for n in fnames:
                full = os.path.join(dp, n)
                if os.path.islink(full):
                    continue
                g.setdefault(os.stat(full).st_ino, set()).add(
                    os.path.relpath(full, root))
        return {ino: paths for ino, paths in g.items()}

    got_groups = inode_groups(restored)
    want_groups = inode_groups(oracle_tree)
    # 恢复树含前缀目录，剥掉后再比
    got_norm: dict[int, set[str]] = {}
    for ino, paths in got_groups.items():
        got_norm[ino] = {_strip_prefix(x, prefix) for x in paths}
    def partition(groups):
        return sorted(sorted(v) for v in groups.values() if len(v) > 1)
    if partition(got_norm) != partition(want_groups):
        errs.append(
            f"树内硬链接分组不一致: 恢复={partition(got_norm)} oracle={partition(want_groups)}"
        )
    return not errs, errs


def check_minimality(work: str, target_gen: int, prefix: str) -> tuple[bool, list, dict]:
    backup = os.path.join(work, "backup")
    state, prov, ids, manifests, blobs = restore.minimal_materials(
        backup, target_gen, prefix
    )
    notes = []

    # 清单最小性：最小集 = 真正承载被选 id 事件/出生记录的代（对子前缀可能少于 0..T）
    needed_gens = set()
    full_state, full_prov, _, _ = replay(backup, target_gen)
    for eid in ids:
        needed_gens.update(full_prov[eid]["events"])
        needed_gens.add(full_prov[eid]["born_gen"])
    if not ids:
        ok_man = True
        notes.append("目标时刻前缀下无身份（空恢复），所需材料为空集")
    else:
        # materialize 报告里声明要读的清单必须恰好等于 needed_gens
        declared = set()
        for m in manifests:
            mm = re.search(r"gen(\d+)", m)
            declared.add(int(mm.group(1)))
        ok_man = declared == needed_gens
        if not ok_man:
            notes.append(f"清单声明 {sorted(declared)} 与实际承载代 {sorted(needed_gens)} 不符")
        # 缺口可被后续 rename 自证跨过的代，标注为“理论上可由替代材料接续”
        for g in sorted(needed_gens):
            rep = restore.gap_analysis(backup, target_gen, prefix, [g])
            if rep["summary"]["UNPROVABLE"] == 0 and rep["summary"]["NAME-ONLY"] == 0:
                notes.append(f"gen{g} 的缺口可由后续 rename 自带旧名自证（跨缺口身份链仍闭合）")
    notes.append(f"被选 id={sorted(ids)}；承载其历史的代号={sorted(needed_gens)}")

    # blob 最小性：抽走清单中的每个 blob 都必须使物化失败；
    # 反之，未列入最小集的任意 blob 被抽走都不得影响物化
    tmp = tempfile.mkdtemp(dir=work)
    required = set(blobs)
    all_blobs = []
    for g in range(target_gen + 1):
        broot = os.path.join(backup, f"gen{g}", "blobs")
        if not os.path.isdir(broot):
            continue
        for dp, _, fnames in os.walk(broot):
            for n in fnames:
                rel = os.path.relpath(os.path.join(dp, n), broot)
                all_blobs.append((g, rel.replace(os.sep, "")))
    try:
        ok_blob = True
        for g, sha in sorted(required):
            src = os.path.join(backup, f"gen{g}", "blobs", sha[:2], sha[2:])
            hidden = os.path.join(tmp, f"need_{g}_{sha[:8]}")
            shutil.move(src, hidden)
            try:
                restore.materialize(backup, target_gen, prefix,
                                    os.path.join(tmp, "out_need"))
                ok_blob = False
                notes.append(f"blob gen{g}/{sha[:8]} 抽走后仍能恢复 → 不是最小集")
            except FileNotFoundError:
                pass
            finally:
                shutil.move(hidden, src)
        for g, sha in sorted(set(all_blobs) - required):
            src = os.path.join(backup, f"gen{g}", "blobs", sha[:2], sha[2:])
            if not os.path.exists(src):
                continue
            hidden = os.path.join(tmp, f"extra_{g}_{sha[:8]}")
            shutil.move(src, hidden)
            try:
                restore.materialize(backup, target_gen, prefix,
                                    os.path.join(tmp, "out_extra"))
            except FileNotFoundError:
                ok_blob = False
                notes.append(f"未列入的 blob gen{g}/{sha[:8]} 其实是必需的")
            finally:
                shutil.move(hidden, src)
    finally:
        shutil.rmtree(tmp)

    return ok_man and ok_blob, notes, {
        "required_manifests": manifests,
        "required_blobs": [{"gen": g, "sha": s} for g, s in blobs],
    }


def check_gap_classification(work: str, target_gen: int, prefix: str,
                             skip_gen: int) -> tuple[bool, list]:
    backup = os.path.join(work, "backup")
    rep = restore.gap_analysis(backup, target_gen, prefix, [skip_gen])

    # 真相（与恢复器同理论，独立从完整清单推导）：
    # 缺口后首条事件为 rename → 可接续（OK / NAME-ONLY）；
    # 否则（无事件、content/link/remove、dangling 身份）→ UNPROVABLE
    full_state, full_prov, _, _ = replay(backup, target_gen)
    _, _, _, dangling = replay(backup, target_gen, [skip_gen])
    dangling_ids = {d["event"]["id"] for d in dangling}
    truth_affected = set()
    for eid in selected_ids(full_state, prefix):
        if eid in dangling_ids:
            truth_affected.add(eid)
            continue
        later = [g for g in full_prov[eid]["events"] if g > skip_gen]
        if not later:
            truth_affected.add(eid)
            continue
        _, body = read_manifest(backup, later[0])
        first_ev = next(e for e in body if e.get("type") == "event" and e.get("id") == eid)
        if first_ev["op"] != "rename":
            truth_affected.add(eid)

    claimed = {r["id"] for r in rep["rows"] if r["verdict"] == "UNPROVABLE"}
    errs = []
    if claimed != truth_affected:
        errs.append(f"UNPROVABLE 判定偏差: 声明={sorted(claimed)} 真相={sorted(truth_affected)}")
    # 判为 OK 的行，其可证明路径必须与真相完全一致
    for r in rep["rows"]:
        if r["verdict"] == "OK":
            eid = r["id"]
            if eid in full_state:
                true_in = sorted(p for p in full_state[eid]["paths"]
                                 if under_prefix(p, prefix))
                if r["provable_paths"] != true_in:
                    errs.append(f"id={eid} 判 OK 但可证明路径 {r['provable_paths']} != 真相 {true_in}")
    # NAME-ONLY 行必须确实缺 blob
    for r in rep["rows"]:
        if r["verdict"] == "NAME-ONLY":
            p = os.path.join(backup, f"gen{r['blob_gen']}", "blobs",
                             r["blob"][:2], r["blob"][2:])
            if os.path.exists(p):
                errs.append(f"id={r['id']} 判 NAME-ONLY 但 blob 实际存在")
    return not errs, errs


def run(work: str, target_gen: int, prefix: str) -> dict:
    backup = os.path.join(work, "backup")
    snap = os.path.join(work, "snap")
    out = os.path.join(work, "restored")
    report = restore.materialize(backup, target_gen, prefix, out)
    oracle_tree = oracle_subtree(snap, target_gen, prefix)

    results = {}
    ok1, d1 = check_names(out, oracle_tree, prefix)
    ok2, d2 = check_contents(out, oracle_tree, prefix)
    ok3, d3 = check_hardlinks(out, oracle_tree, report)
    ok4, notes, mats = check_minimality(work, target_gen, prefix)
    gap_results = {}
    for g in range(1, target_gen + 1):
        okg, dg = check_gap_classification(work, target_gen, prefix, g)
        gap_results[f"skip_gen{g}"] = {"ok": okg, "errors": dg}

    results["names"] = {"ok": ok1, "detail": d1}
    results["contents"] = {"ok": ok2, "errors": d2}
    results["hardlinks"] = {"ok": ok3, "errors": d3}
    results["minimality"] = {"ok": ok4, "notes": notes, "materials": mats}
    results["gap_classification"] = gap_results
    results["all_ok"] = all([
        ok1, ok2, ok3, ok4,
        all(v["ok"] for v in gap_results.values()),
    ])
    return results


if __name__ == "__main__":
    if len(sys.argv) != 4:
        print("用法: python -I verify.py <work-dir> <target-gen> <prefix>", file=sys.stderr)
        raise SystemExit(2)
    res = run(os.path.abspath(sys.argv[1]), int(sys.argv[2]), sys.argv[3])
    print(json.dumps(res, ensure_ascii=False, indent=2))
    raise SystemExit(0 if res["all_ok"] else 1)
