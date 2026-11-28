"""构造一棵“文件反复进出目标目录 d/”的 7 代备份历史。

每代先在 live/ 上做改动，再对 live/ 做一次备份；同时把每代实况快照到
snap/genN/（硬链接感知的整树拷贝），作为校对用的 oracle。

身份与材料看点：
  d/hot     四代进出（rename 进出 + 整目录改名带出带回 + 移出移回），
            gen6 的内容来自 gen0 的旧 blob（中间内容全部丢失后又被写入）
  d/hard    硬链接，另一个名字始终在目录外（d 内外两个名字同一 inode）
  d/inside  内容在 gen6 变化，blob 在 gen6
  d/renamed 整目录 subtree/ 改名进出 d/ 的子树成员
  out/ghost gen5 才在目录外诞生，不进 d（噪声，证明选择逻辑会排除它）
  out/retired 在 d 内出生、最终移出（gen6 不在 d，但其历史占着 gen0 材料）
  d/linky   指向目录外的符号链接（无 blob 的条目类型）
"""
from __future__ import annotations

import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import backup  # noqa: E402


def w(root: str, rel: str, data: str) -> None:
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(data)


def rm(root: str, rel: str) -> None:
    os.unlink(os.path.join(root, rel))


def mv(root: str, src: str, dst: str) -> None:
    dp = os.path.join(root, os.path.dirname(dst))
    os.makedirs(dp, exist_ok=True)
    os.replace(os.path.join(root, src), os.path.join(root, dst))


def ln(root: str, src: str, dst: str) -> None:
    os.makedirs(os.path.dirname(os.path.join(root, dst)), exist_ok=True)
    os.link(os.path.join(root, src), os.path.join(root, dst))


def build(work: str) -> None:
    live = os.path.join(work, "live")
    bdir = os.path.join(work, "backup")
    snap = os.path.join(work, "snap")
    if os.path.exists(work):
        shutil.rmtree(work)
    os.makedirs(live)

    # ---------- gen0：全量 ----------
    w(live, "d/hot", "hot-v0\n")
    w(live, "d/inside", "inside-v0\n")
    w(live, "d/retired", "retire-v0\n")
    w(live, "subtree/renamed", "tree-v0\n")
    w(live, "out/keeper", "keep-v0\n")
    w(live, "out/hard_ext", "hard-v0\n")          # 外部先落盘
    ln(live, "out/hard_ext", "d/hard")            # 同一 inode 的第二个名字
    w(live, "d/hl_a", "hl-v0\n")
    ln(live, "d/hl_a", "d/hl_b")                  # 两个名字都在 d 内的硬链接
    os.symlink("../out/keeper", os.path.join(live, "d/linky"))
    _snapshot_and_backup(live, bdir, snap, 0)

    # ---------- gen1：hot 改名移出 d；d 内新增文件 ----------
    mv(live, "d/hot", "out/hot")
    w(live, "d/new1", "new1-v1\n")
    _snapshot_and_backup(live, bdir, snap, 1)

    # ---------- gen2：hot 改名移回 d；subtree 整目录改名进 d ----------
    mv(live, "out/hot", "d/hot")
    mv(live, "subtree", "d/subtree")
    _snapshot_and_backup(live, bdir, snap, 2)

    # ---------- gen3：hot 改名再移出；硬链接外部对端改内容（两个名字同变） ----------
    mv(live, "d/hot", "out/hot")
    w(live, "out/hard_ext", "hard-v3\n")
    _snapshot_and_backup(live, bdir, snap, 3)

    # ---------- gen4：整个 d 改名移出（子树整体跨边界） ----------
    mv(live, "d", "parked")
    _snapshot_and_backup(live, bdir, snap, 4)

    # ---------- gen5：parked 改名回 d；hot 用 mv 回 d 并被旧内容覆写；
    #                  retired 移出；目录外新文件 ghost（噪声） ----------
    mv(live, "parked", "d")
    mv(live, "out/hot", "d/hot")
    w(live, "d/hot", "hot-v0\n")      # 与 gen0 blob 相同 → 本代不新增 blob
    mv(live, "d/retired", "out/retired")
    w(live, "out/ghost", "ghost-v5\n")
    _snapshot_and_backup(live, bdir, snap, 5)

    # ---------- gen6（目标时刻）：inside 改内容；hard 在 d 内的名字改内容 ----------
    w(live, "d/inside", "inside-v6\n")
    w(live, "d/hard", "hard-v6\n")
    _snapshot_and_backup(live, bdir, snap, 6)


def _snapshot_tree(src: str, dst: str) -> None:
    """整树快照：同代内保留硬链接分组（按源 inode 跟踪），代与代之间字节独立。"""
    os.makedirs(dst, exist_ok=True)
    inode_map: dict[tuple[int, int], str] = {}
    for dp, dnames, fnames in os.walk(src):
        dnames.sort()
        fnames.sort()
        rel_dir = os.path.relpath(dp, src)
        out_dir = dst if rel_dir == "." else os.path.join(dst, rel_dir)
        os.makedirs(out_dir, exist_ok=True)
        for n in dnames:
            os.makedirs(os.path.join(out_dir, n), exist_ok=True)
        for n in fnames:
            s = os.path.join(dp, n)
            t = os.path.join(out_dir, n)
            if os.path.islink(s):
                os.symlink(os.readlink(s), t)
                continue
            st = os.stat(s)
            key = (st.st_dev, st.st_ino)
            if key in inode_map:
                os.link(inode_map[key], t)          # 同代硬链接：共享 inode
            else:
                shutil.copy2(s, t)                  # 新 inode：独立字节
                inode_map[key] = t


def _snapshot_and_backup(live: str, bdir: str, snap: str, gen: int) -> None:
    dst = os.path.join(snap, f"gen{gen}")
    _snapshot_tree(live, dst)
    g = backup.make_backup(live, bdir)
    assert g == gen, f"代次错位: {g} != {gen}"


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("用法: python -I make_history.py <work-dir>", file=sys.stderr)
        raise SystemExit(2)
    build(os.path.abspath(sys.argv[1]))
    print("历史构造完成：gen0..gen6")
