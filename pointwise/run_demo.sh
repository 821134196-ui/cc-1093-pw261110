#!/usr/bin/env bash
# 一键演示：构造历史 → 按点恢复 → 三重校对 → 最小材料证明 → 缺代/缺 blob 分析 → 朴素法对照
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
WORK="${1:-$HERE/data/demo}"
TARGET=6
PREFIX=d

echo "############ 1. 构造 7 代备份历史（live/ + backup/ + snap/ 实况快照） ############"
python3 -I "$HERE/make_history.py" "$WORK"

echo
echo "############ 2. 按点恢复 gen6 的 $PREFIX/ 子树（身份级回放，非前缀截取） ############"
python3 -I "$HERE/restore.py" "$WORK/backup" "$TARGET" "$PREFIX" \
    --out "$WORK/restored" --report "$WORK/report.json" > "$WORK/restore_report.json"
echo "恢复树："; (cd "$WORK/restored" && find . -type f -o -type l | sort)

echo
echo "############ 3. 校对：名字 / 内容(sha256) / 硬链接 / 最小材料 / 缺代分类 ############"
python3 -I "$HERE/verify.py" "$WORK" "$TARGET" "$PREFIX" | tee "$WORK/verify.json" >/dev/null
python3 - "$WORK/verify.json" <<'PY'
import json, sys
r = json.load(open(sys.argv[1]))
for k in ("names", "contents", "hardlinks", "minimality"):
    print(f"  {k:<11}: {'PASS' if r[k]['ok'] else 'FAIL'}")
for k, v in r["gap_classification"].items():
    print(f"  {k:<11}: {'PASS' if v['ok'] else 'FAIL'} {v['errors']}")
print("  ALL:", "PASS" if r["all_ok"] else "FAIL")
PY

echo
echo "############ 4. 最小材料清单（缺一不可，已由 minimality 抽走测试证明） ############"
python3 - "$WORK/restore_report.json" <<'PY'
import json, sys
r = json.load(open(sys.argv[1]))
print("  清单（7 份，每份都承载被选身份的事件）:")
for m in r["manifests_read"]:
    print("   ", m.replace("\\", "/"))
print("  blob（5 个；注意 d/hot 的内容来自 gen0，d/new1 来自 gen1）:")
for b in r["blobs_read"]:
    print("   ", b["path"].replace("\\", "/"))
print("  目录外硬链接对端:")
for e in r["external_hardlink_peers"]:
    print(f"    id={e['id']} 内={e['inside_names']} 外={e['outside_names']} blob@gen{e['blob_gen']}")
PY

echo
echo "############ 5. 缺代：缺 gen4（整目录改名代）仍可证明；缺 gen1/gen6 列明不可证明路径 ############"
for g in 1 4 6; do
  echo "--- 缺 gen$g ---"
  python3 -I "$HERE/restore.py" "$WORK/backup" "$TARGET" "$PREFIX" \
      --out "$WORK/gap$g" --skip-gen "$g" | python3 -c "
import json,sys
r=json.load(sys.stdin)
for row in r['rows']:
    print(f\"   id={row['id']:<2} {row['verdict']:<10} {row['provable_paths'] or row['true_paths_at_T']}\")
print('   汇总:', r['summary'])
"
done

echo
echo "############ 6. 缺 blob：清单全在但 d/hot 的 gen0 内容丢失 → NAME-ONLY ############"
NB="$HERE/data/demo_noblob"
rm -rf "$NB"
cp -r "$WORK" "$NB"
find "$NB/backup/gen0/blobs" -type f -name '*963f21*' -delete
python3 -I "$HERE/restore.py" "$NB/backup" "$TARGET" "$PREFIX" \
    --out "$NB/out" --skip-gen 3 | python3 -c "
import json,sys
r=json.load(sys.stdin)
for row in r['rows']:
    if row['verdict'] != 'OK':
        print(f\"   id={row['id']} {row['verdict']}: {row['reason']}\")
"

echo
echo "############ 7. 对照：朴素前缀法（不做身份跟踪）的失败清单 ############"
python3 -I "$HERE/restore.py" "$WORK/backup" "$TARGET" "$PREFIX" \
    --out "$WORK/naive_out" --naive | python3 -c "
import json,sys
r=json.load(sys.stdin)
print('  失败/丢失事件数:', len(r['problems']))
for p in r['problems'][:6]:
    print('   -', p)
print('   ...')
"
echo
echo "全部产物位于: $WORK"
