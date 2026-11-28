# 按时间点恢复一棵子目录（身份级增量合成）

从「全量备份 + 连续差异」中恢复指定时刻 `T` 的一棵子目录 `d/`。核心难点：

- **改名会把文件移入/移出目标目录**——只按路径前缀遍历，会丢掉跨边界的身份；
- **硬链接的另一个名字可能在目录外**——只取前缀内记录拿不到内容 blob，也会丢失链接关系；
- **当前内容可能只存在于很早的代**（文件内容被改写多轮后又写回旧值）。

本项目用一个显式格式的小型备份系统把这些情形做成可运行、可校对的演示。

## 核心立场：恢复单位是「身份」，不是「路径前缀」

每个真实 inode 有一个跨代稳定的整数 `id`。一个 id 可以同时拥有多个路径
（硬链接）。增量清单记录的是**身份上的事件**，而不是路径上的文件：

| 事件 | 含义 | 是否自带旧名字 |
|---|---|---|
| `record`（全量代） | 出生，含全部当前路径 + blob/类型 | — |
| `add` | 新身份出现 | — |
| `rename` | 身份的一个名字 `old_path → path` | **是** |
| `link` / `remove` | 增加/去掉一个名字 | 否 |
| `content` | 内容变化，指向新 blob | 否 |
| `target` | 符号链接 target 变化 | 否 |

恢复流程（`restore.materialize`）：

1. 回放 `gen0..genT` 的**全部**清单，合成 T 时刻的完整命名空间
   `id -> {paths, kind, blob, target}`；
2. 再按前缀选择「当前有名字落在 `d/` 内」的 id（`common.selected_ids`）；
3. 目录外的硬链接对端不物化进恢复树，但在报告里如实给出
   `external_hardlink_peers`；树内的多个名字用同一 inode 的硬链接重建；
4. 每个文件的内容按 `(blob_gen, sha)` 从内容寻址仓库读取——
   **blob 可能在很早的代**，与文件当前路径无关。

对照实现 `restore.naive_prefix_restore` 故意只遍历前缀内记录、不做身份跟踪，
在本历史上产生 25 处丢失/失败（见运行结果第 7 节）。

## 最小材料（缺一不可）

对 T=6、前缀 `d/`：

- **清单**：只需要「实际承载被选 id 出生或事件」的代。本历史中被选身份在
  每一代都有事件，所以是 7 份 `manifest.jsonl`；对子前缀（如 `d/subtree`）
  或某些时刻，这个集合会小于 `0..T`。
- **blob**：5 个，且每个都被抽走测试证明必需、其余 blob 抽走无影响：
  - `d/hot` 的内容来自 **gen0**（gen5 写回了与 gen0 相同的旧值，本代不新增 blob）；
  - `d/new1` 来自 **gen1**；`d/inside`、`d/hard` 来自 **gen6**；
  - `d/hard` 与目录外 `out/hard_ext` 是同一身份，内容只有一份。

`verify.check_minimality` 会逐个抽走清单中的 blob 断言物化失败、
抽走未列入的 blob 断言物化不受影响，并核对声明清单与实际承载代一致。

## 缺一代时哪些路径「无法证明正确」

判定基于**缺口后第一条事件的类型**（`restore.gap_analysis`）：

- 缺口后首条事件是 `rename`：事件自带 `old_path` 和 `path`，缺口两端的名字
  都写在事件里，身份链可跨过缺口接续 → **OK**（内容 blob 缺失则降为
  **NAME-ONLY**：名字/硬链接可证，内容不可证）；
- 首条是 `content`/`link`/`remove` 等不含旧名字的事件：缺口内的路径变化
  无法观察 → **UNPROVABLE**；
- 缺口之后再无该身份的事件，或缺口后的事件引用了剩余清单里不存在的 id
  （dangling，身份可能生于缺失代）→ **UNPROVABLE**。

并显式声明：缺失代内可能存在前缀下的「幽灵」条目——它们在缺口之后再无事件，
任何基于剩余清单的方法都无法枚举，只能重新取得缺失清单来排除。

实测（T=6，前缀 `d/`）：

| 缺失代 | 结果 |
|---|---|
| gen4（整目录 `d→parked` 改名代） | 全部 OK：gen5 的 rename 自带 `parked/...` 旧名，身份链闭合 |
| gen1 | 2 个 UNPROVABLE：`d/new1`（生于缺口，dangling）、`d/hard`（缺口后首条是 content） |
| gen6（最后一代） | 全部 UNPROVABLE：缺口后无任何事件 |

`verify.check_gap_classification` 用独立推导的真相交叉验证每一类判定，
并检查 OK 行的可证明路径与全链真相完全一致。

## 目录

- `common.py`：数据模型、清单读写、全链回放、前缀选择
- `backup.py`：扫描实时树（按 dev,inode 聚合硬链接），生成全量/增量清单与 blob
- `make_history.py`：构造 7 代「文件反复进出 d/」的历史，并生成硬链接感知的实况快照（oracle）
- `restore.py`：按点恢复、最小材料计算、缺代/缺 blob 可证明性分析、朴素前缀对照
- `verify.py`：名字 / 内容(sha256) / 硬链接(inode 分组) / 最小材料 / 缺代分类 校对
- `run_demo.sh`：一键跑通全部环节

## 运行

```bash
./run_demo.sh                 # 默认产物在 data/demo/
# 或分步
python3 -I make_history.py data/demo
python3 -I restore.py data/demo/backup 6 d --out data/demo/restored
python3 -I verify.py  data/demo 6 d
```

所有读取备份数据的 Python 都用 `-I`（隔离模式）运行，脚本与数据分目录存放，
避免备份目录中被植入的同名模块被解释器加载。
