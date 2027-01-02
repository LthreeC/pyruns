# pyruns

<img src="https://raw.githubusercontent.com/LthreeC/pyruns/main/docs/assets/pyruns_logo2.png" alt="Pyruns" width="180" align="right">

[English](https://github.com/LthreeC/pyruns/blob/main/README-en.md) | 简体中文

[![PyPI version](https://img.shields.io/pypi/v/pyruns.svg)](https://pypi.org/project/pyruns/)
[![Python versions](https://img.shields.io/pypi/pyversions/pyruns.svg)](https://pypi.org/project/pyruns/)
[![License](https://img.shields.io/pypi/l/pyruns.svg)](https://github.com/LthreeC/pyruns/blob/main/LICENSE)
[![Docs](https://img.shields.io/badge/docs-GitHub%20Pages-2563eb.svg)](https://lthreec.github.io/pyruns/)

**GPU 空出来就自动开跑，跑完能查到当时的参数。** 用 `pyr exec` 提交已有的训练命令，在后台等卡，按任务名查日志、重跑。Python 配置任务还会保留每次启动的输入快照，方便用 `pyr diff` 对比两次实验。

```bash
pyr exec -n baseline -d --gpu-queue 1-20GiB-70%-15s-2h \
  -c "python train.py --lr 0.0003 --seed 42"
```

等 1 张 GPU 空出至少 20 GiB 显存、空闲率达到 70%，连续满足 15 秒后启动。最多排队 2 小时。用 `pyr -w shell show baseline` 就能看到还在等什么。[查看实测输出和可在 CPU 上跑的参数对比示例](https://lthreec.github.io/pyruns/showcase)

## 30 秒开始

用 Python 3.10+ 在空目录里试跑，无需 GPU 或训练脚本。`pyr` 和 `pyruns` 是等价入口。

```bash
python -m pip install pyruns
pyr exec -n smoke -c "python -V"
pyr -w shell run smoke
pyr -w shell show smoke@2
pyr -w shell log smoke@1
```

在 `show` 的输出里找 `Run status: completed` 和 `Exit code:  0`。`exec` 创建任务，`run` 重跑已有任务。`smoke@2` 是第二轮，`smoke@1` 仍能读到第一轮的 Python 版本。命令和日志保存在当前目录的 `_pyruns_` 下。

| 接下来想做什么 | 用法 |
| --- | --- |
| 给新任务自动加时间戳 | `pyr exec -nt check -c "python -V"` |
| 保存完整的 Bash 脚本，在后台运行 | `pyr exec -n train -d --stdin < train.sh` |
| 等待结果，查看第一轮日志 | `pyr -w shell wait train`，然后 `pyr -w shell log train@1` |
| 在 Python 里记录成绩和曲线 | `pyr help record`、`pyr help track`，或[试跑完整示例](https://lthreec.github.io/pyruns/cli-guide#agent-quickstart) |
| 让 Agent 或 CI 提交并核验实验 | `pyr help agent` · [回执和结果字段](https://lthreec.github.io/pyruns/cli-guide#automation) |
| 打开网页查看任务 | `pyr ui shell`。`ui` 和 `dev` 会持续运行，按 Ctrl+C 退出服务 |

**`-d` 返回成功只表示后台进程接受了任务。** 用 `wait` 确认运行结果。等待超时或在 `wait`、`log -f` 中按 Ctrl+C 只停止观察。在前台 `exec`、`run` 中按 Ctrl+C 会请求取消本次提交的任务。取消已有任务用 `pyr -w shell stop TASK`。

下文示例使用 Linux/Bash。其他平台见[引用、路径和标准输入的差异](https://lthreec.github.io/pyruns/cli-guide#exec-platform-notes)。运行 `pyr --help` 查看命令列表，`pyr COMMAND --help` 查看具体参数。

## GPU 队列

在已有多卡训练脚本的目录执行下面两行。`exec` 负责提交和保存脚本，`show` 显示还在等哪张卡、哪项条件。

```bash
pyr exec -n gpu-train -d --gpu-queue 2-20-70-15-2 --stdin < train.sh
pyr -w shell show gpu-train
```

`2-20-70-15-2` 表示 **2 张卡**同时达到每卡至少 **20 GiB** 空闲显存、**70%** 空闲率，持续 **15 秒**。最多排队 **2 小时**，训练时长不限。多卡训练由 `train.sh` 中的启动命令负责。

- **确认结果**用 `pyr -w shell wait gpu-train`。第一轮结束后，如需再跑一次，用 `pyr -w shell run gpu-train --gpu-queue 2-20-70-15-2`。
- **CLI 规则**只覆盖本次提交。省略 `--gpu-queue` 时，重跑使用任务已保存的规则。没有任务规则就直接启动。
- **网页项目默认**只影响在网页上选择继承的任务。任务详情可保存独立规则，填 `off` 可关闭该任务的默认排队。

[指定 GPU、设置单位和查看阻塞原因](https://lthreec.github.io/pyruns/cli-guide#gpu-queue)

## Git 式 CLI

```text
pyr [GLOBAL OPTIONS] COMMAND [COMMAND OPTIONS]
```

全局参数必须写在命令前：

```text
-C, --directory PATH
-w, --workspace NAME|PATH|SCRIPT.py
--debug
--version
```

子命令自己的参数写在命令后。把每种位置分开看更直观：

```text
pyr -C path/to/project ls             # -C 在命令前：从另一个目录发现项目
pyr -w train ls --json                # -w 在命令前；--json 属于 ls
pyr ui shell -p 8099                  # -p/--port 只属于 ui/dev
pyr exec -n check -c "python -V"      # -c 后是完整命令字符串
```

`-w` 只在 `ls`、`run`、`show`、`log` 等任务命令需要消除多 workspace 歧义时使用；项目只有一个 workspace 时可以省略。`exec` 固定使用 shell workspace，Web UI 则直接写成 `pyr ui shell`、`pyr ui train` 或 `pyr ui train.py`，不要写成 `pyr -w shell ui`。`ui` / `dev` 还提供 `-p, --port`、`--browser` 和 `--no-browser`，它们同样必须写在命令后。`--json` 不是全局模式，只在支持它的具体命令后使用，例如 `pyr status --json`。

先记住一条层级即可：`project -> workspace -> task -> run`。项目拥有 `_pyruns_` 数据目录；workspace 收纳一组相关任务；task 是有精确名称的命令或配置；每次执行 task 都产生一个带编号的 run 历史。

正式命令集：

| 命令 | 用途 |
| --- | --- |
| `init` | 初始化 shell 或 Python script workspace |
| `exec` | 创建并运行一个受跟踪的终端命令或 Shell 脚本 |
| `add` | 从 YAML 添加不可变任务快照 |
| `run` | 运行精确任务，或从 YAML 创建并立即运行 |
| `ls` | 稳定过滤和排序任务 |
| `status` | 查看 workspace 状态汇总 |
| `show` | 查看任务元数据和路径 |
| `diff` | 比较两轮输入快照，或用 `--results` 比较记录的参数和成绩 |
| `log` | 打印、跟随或定位日志 |
| `wait` | 等待已提交任务，返回其最终结果 |
| `stop` | 向拥有任务的 runner 请求停止；正常停止记为 `cancelled`，失联任务可记为 `failed` |
| `rm` / `restore` | 软删除与恢复任务 |
| `mv` / `pin` | 管理任务名称与置顶状态 |
| `export` | 导出 CSV 或 JSON 记录 |
| `config` | 查看或修改项目设置 |
| `metrics` | 查看系统资源，或用 `--record` 手动开始记录 |
| `doctor` | 检查依赖、Shell、搜索工具和可选 GPU 支持 |
| `ui` / `dev` | 显式启动 Web UI |
| `help` | 查看总帮助或子命令帮助 |

每个命令都提供独立的场景化帮助；例如 `pyr exec --help` 会直接说明 `-c`、`--stdin`、
脚本执行和环境变量持久化。完整说明见
[CLI 详细指南](https://lthreec.github.io/pyruns/cli-guide)。

## 两种工作区

### Shell Workspace

`exec` 自动创建命令工作区。省略名称会生成 `task_YYYY-MM-DD_HH-MM-SS`。`-nt PREFIX` 自动追加时间戳，`-n NAME` 指定唯一名称，两者互斥。

| 记录方式 | 示例 | 重跑时读取什么 |
| --- | --- | --- |
| 一条完整命令 | `pyr exec -nt train -c "python train.py --lr 0.001"` | 保存的命令和磁盘上的 `train.py` |
| 调用已有脚本 | `pyr exec -nt setup -c 'bash setup.sh "dataset A"'` | 保存的调用命令和磁盘上的 `setup.sh` |
| 保存脚本正文 | `pyr exec -nt pipeline -d --stdin < pipeline.sh` | 任务里保存的脚本，原始 `pipeline.sh` 可变更 |

`-c` 和 `--stdin` 二选一。`-c` 接收一个带引号的字符串，程序参数、管道和重定向都写在引号内，Pyruns 选项可以放在它前后。不要使用 `pyr exec -- PROGRAM ARGS`。任务会自动保存日志，手写 `> metrics.txt` 可能覆盖同一目录下的旧文件。

长命令或多行脚本优先用 `--stdin`。下面直接在 Bash 中提交，无需先创建脚本文件。假设项目里已有两个 Python 程序。

```bash
pyr exec -n pipeline -d --stdin <<'BASH'
set -euo pipefail
DATA_ROOT=${DATA_ROOT:-./data}
python preprocess.py --data "$DATA_ROOT"
python train.py --data "$DATA_ROOT" \
  --epochs 10 --lr 0.001
BASH
pyr -w shell wait pipeline
pyr -w shell show pipeline@1 --json
```

`<<'BASH'` 保留变量、引号、续行和换行，直到任务运行时才展开变量。`--stdin` 接受文件重定向、管道或 heredoc，最多 4 MiB UTF-8 文本，由工作区 Shell 执行。`show` 的 `payload` 指向保存的脚本。外部文件和变量展开后的值不会自动保存。详见[多行脚本和平台差异](https://lthreec.github.io/pyruns/cli-guide#通过标准输入提交多行脚本)。

Shell task 使用跨平台伪终端捕获颜色：Linux/macOS 使用系统 PTY，Windows 在已有控制台时使用原生 ConPTY。没有已附着的 Windows 控制台时，会回退到隐藏的 stdout/stderr 管道，避免弹出控制台窗口，此时颜色可能丢失。伪终端捕获的 SGR 颜色序列会写入日志并在前台还原；清屏、光标定位和窗口标题等界面控制序列会被过滤。

未指定工作区路径时，`exec` 使用 `<当前目录>/_pyruns_/_shell_`，不会复用父目录中的 shell workspace。启动横幅和 Source 状态会先写入日志，随后才转存命令输出。Source 采集与子进程并行执行；期间 stdout/stderr 会持续读入可落盘缓冲，不会通过休眠或阻塞子进程来换取日志顺序。

少量任务环境变量只需写一次 `-e`，后面连续列出多个 `KEY=VALUE`，再用 `-c` 提供完整命令：

```bash
pyr exec -nt train -e CUDA_VISIBLE_DEVICES=0 TOKENIZERS_PARALLELISM=false SEED=42 -c "python train.py"
```

`-e` / `--env` 是可重复选项，也可以按变量组分开书写。

Pyruns 已自动为子进程设置 `PYTHONUNBUFFERED=1`、`PYTHONIOENCODING=utf-8` 和 `PYTHONUTF8=1`，通常不需要重复传入。

在 POSIX shell 中，`CUDA_VISIBLE_DEVICES=0 pyr exec ...` 的当前这次运行也会把变量继承给子进程；但该值不会写入任务元数据，之后从另一个终端、Web UI 或 `pyr run` 重跑时不保证仍然存在。需要可复现、可由 `show` 检查的任务配置时使用 `-e` 或 `--env-file`。

变量较多时使用 UTF-8 env 文件：

```dotenv
# .env.train
CUDA_VISIBLE_DEVICES=0
TOKENIZERS_PARALLELISM=false
```

```bash
pyr exec -nt train --env-file .env.train -e SEED=42 -c "python train.py"
```

`--env-file` 可重复，后面的文件覆盖前面的文件，命令行 `-e` 最后覆盖所有文件。文件只接受空行、整行 `#` 注释和 `KEY=VALUE`，不会执行 shell 插值。任务环境会明文保存在元数据并由 `show` 显示，因此不要在其中保存密钥。

执行前可做真正无副作用的预览；加入 `--json` 可得到稳定计划对象：

```bash
pyr exec --dry-run -n report -c "python eval.py"
pyr exec --dry-run -n report --json -c "python eval.py"
```

预览不会创建 `_pyruns_`、任务或设置文件，也不会启动用户命令；`--dry-run` 与 `--detach` 互斥。

Shell 任务保存在：

```text
<project>/_pyruns_/_shell_/tasks/<task>/
├── task_info.json
├── config.sh | config.ps1 | config.cmd
├── run_logs/runN.log
└── artifacts/runN/    调用 artifact_dir() 时创建
```

### Script Workspace

用于 `argparse`、`pyruns.load()`、YAML 配置、batch 展开和参数化实验：

```bash
pyr init train.py
pyr -w train add configs/quick.yaml
pyr -w train run quick
```

创建并立即运行：

```bash
pyr -w train run --config configs/sweep.yaml -n sweep -j 4 --dry-run
pyr -w train run --config configs/sweep.yaml -n sweep -j 4
```

`run --config ... --dry-run` 会验证 YAML 并列出展开后的候选任务，但不创建或运行它们。

Script 任务保存在：

```text
<project>/_pyruns_/train/tasks/<task>/
├── task_info.json
├── config.yaml
├── run_logs/runN.log
└── artifacts/runN/    调用 artifact_dir() 时创建
```

## 工作区选择

查询和管理命令会从当前目录向父目录寻找最近的 `_pyruns_`。只有一个 workspace 时自动选择；存在多个时必须显式传 `-w`，不会猜测。`exec` 是例外：未传显式 workspace 路径时，它固定使用当前目录的 `_pyruns_/_shell_`：

```bash
pyr -w shell ls
pyr -w train status
pyr -w ./train.py show baseline
pyr -w ./_pyruns_/train log baseline
```

任务必须使用精确名称，不支持序号和模糊匹配。`show` 与 `log` 支持 `TASK --run RUN`，也可用短写 `TASK@RUN` 选择历史运行，因此 `@` 不能出现在新任务名中。

## Python 脚本接入

### 零侵入 `argparse`

```python
import argparse

parser = argparse.ArgumentParser()
parser.add_argument("--lr", type=float, default=1e-3)
parser.add_argument("--epochs", type=int, default=10)
args = parser.parse_args()
```

```bash
pyr init train.py
pyr ui train.py
```

Pyruns 会解析脚本参数并建立默认配置模板。

### `pyruns.load()` 配置

```python
import os

import pyruns

cfg = pyruns.load()
print(cfg.training.lr)
```

首次初始化时传入 YAML：

```bash
pyr init train.py --config configs/default.yaml
pyr -w train add configs/default.yaml -n baseline
pyr -w train run baseline
```

## 脚本内 API

| API | 用途 |
| --- | --- |
| `pyruns.load()` | 加载当前任务配置并返回点号访问对象 |
| `pyruns.read(file_path=None)` | 显式读取 YAML / JSON 配置 |
| `pyruns.record(*values, **kwargs)` | 像 `print` 一样传入字符串和变量，按空格拼成一条 Notes；命名字段更新本轮摘要 |
| `pyruns.track(...)` | 记录单步指标或导入多行历史数据 |
| `pyruns.get_task_dir()` | 返回当前 Shell 或 Python 配置任务的目录 |
| `pyruns.get_run_index()` | 返回本次运行编号，从 1 开始 |
| `pyruns.artifact_dir()` | 创建并返回当前任务的 `artifacts/runN/`，按任务和轮次隔离文件 |

从 0.4.0 起，Shell 任务的 `artifact_dir()` 也位于任务目录。旧版保存在工作目录的文件不会移动。脚本自行指定的输出路径保持原样。

```python
import os
import pyruns

cfg = pyruns.load()

for epoch in range(cfg.training.epochs):
    loss = train_one_epoch()
    pyruns.track(epoch=epoch, loss=loss, title="训练损失")

model.save(os.path.join(pyruns.artifact_dir(), "model.pt"))
pyruns.record("训练完成，最终损失", loss, final_loss=loss, seed=cfg.training.seed)
```

`record` 和 `track` 都可以在 Pyruns 启动的 Shell 任务的 Python 子进程中使用。上例将消息写入 **Notes → 脚本记录**，按运行轮次分组，同时更新本轮摘要里的 `final_loss` 和 `seed`。保存或清空 **我的笔记** 都会保留这些记录。两个人同时修改笔记时，页面保留双方版本。分别修改不同位置时，可预览合并结果，确认后再保存。改到同一行时，可对照已保存版本修改草稿。

在 **日志监控 → 图表** 中按需加载 `track()` 曲线。悬停查看步数和指标值，开启平滑后可对照同一步的原值和平滑值。图表设置支持叠加训练和验证指标、切换对数轴或直方图。拖动分隔线调整布局，点击图例显隐曲线，框选放大后可导出 PNG。

**比较运行** 默认按 `loss` 等指标键叠加曲线，`title` 只设置图名。不同脚本使用不同键时，在 **图表设置 → 对比指标** 中手选对应曲线。可以联动查看同一步的多个指标，或比较不同 seed 在共同训练步的均值与标准差。

用 `pyruns.record(lr=lr, score=score)` 保存参数和成绩，在 **任务管理 → 运行结果** 按列筛选，按 Enter 固定条件，导出筛选后的 CSV。勾选 2～6 轮打开 **参数与结果**，切换基准、只看差异或绘制散点图和平行坐标图。参见 [图表指南](https://lthreec.github.io/pyruns/ui-guide#实时图表) 和 [CPU 示例](https://github.com/LthreeC/pyruns/tree/main/examples/8_live_metrics)，或运行 `pyr help track`。

在 [examples/8_live_metrics](https://github.com/LthreeC/pyruns/tree/main/examples/8_live_metrics) 目录运行 `python run_examples.py`，再用 `pyr ui shell` 查看 5 个 CPU 示例任务，试用多轮笔记、异名指标对比和两万点长曲线。

训练时每步调用 `track()`，后台会自动合并写入。Python 正常退出时会提交剩余数据，强制结束可能丢失尚未写入的点。已有历史数据时，直接用 `pyruns.track(rows)` 传入字典列表，每批最多 1,024 行、16 MiB。

```bash
pyr help record
pyr help track
pyr -w train show baseline@1
pyr -w train show baseline@1 --json
```

`show TASK@N --json` 选择第 N 轮。`notes` 是整个任务的笔记，`selected_run.record` 是本轮摘要，`selected_run.track` 是本轮曲线。各指标独立追加，验证时同时写入 `val_step` 和 `val_loss`，方便对应实际步数。

### 从曲线到结果

- **任务管理 → 运行结果** 按成绩排序，按方法和数据集分组，查看多次运行的均值 ± 总体标准差。选择最多 6 轮比较曲线。
- **图表 → 统计与导出** 查看原始统计量、定位最高或最低点、保存 SVG，或下载原始曲线。命令行用 `pyr -w shell export --tracks train@1 -o curves.csv`。
- 保存模型后，用 `pyr.record(checkpoint=path, step=step, score=score)` 将文件路径与当时的步数和成绩关联。开启 [运行提醒](https://lthreec.github.io/pyruns/ui-guide#run-alerts) 可以在任务结束或指标异常时收到通知。提醒默认关闭。
- 支持常用 NumPy 标量。分布式训练默认只记录全局 rank 0，设置 `PYRUNS_METRIC_RANKS=all` 可分进程记录。一个脚本内想分开两段实验时，自己指定 `A/loss`、`B/loss` 和 `A_score`、`B_score`。见 [API 和示例](https://lthreec.github.io/pyruns/api-reference#track)。


## 查询、日志和生命周期

```bash
pyr -w train ls -s running -s queued
pyr -w train status
pyr -w train show baseline
pyr -w train show baseline@2
pyr -w train show baseline --run 2
pyr -w train diff baseline@1 baseline@2
pyr -w shell diff baseline@1 candidate@1 --results
pyr -w train log baseline -f
pyr -w train log baseline --tail 100 -f
pyr -w train log baseline@2
pyr -w train wait baseline --timeout 600
```

`ls` 会用 `PIN` 标记置顶任务并始终将其排在普通任务之前；`--reverse` 只反转两组各自内部的顺序。JSON 列表和 `show` 都包含明确的 `pinned` 字段。

`diff` 默认对比保存的输入。`diff --results` 直接对比两轮的 `pyr.record` 命名字段，差值为右侧减左侧。Shell 任务也可用。加 `--json` 可读取 `metric_rows` 和 `changed_fields`。

`log --tail N` 只看最后 N 行，可配合 `-f` 继续跟随。`--tail 0 -f` 仅输出新增内容。省略 `--tail` 则打印完整日志。

`wait --json` 返回 `{"schema_version": 1, "tasks": [...]}`；每个最终任务项都带有本次等待的 `run_index`、
`exit_code` 和 `exit_code_source`。有记录的运行使用 `"selected_run"`，未启动的旧任务使用
`"unavailable"`，脚本不必从历史数组推断退出码。

| 要对任务执行的操作 | 命令 |
| --- | --- |
| 取消正在运行或排队的任务 | `pyr -w train stop baseline` |
| 重命名未运行的任务 | `pyr -w train mv baseline new-name` |
| 置顶或取消置顶 | `pyr -w train pin baseline`，取消时加 `--off` |
| 移入回收站，立即生效且不询问 | `pyr -w train rm baseline` |
| 查看回收站并恢复 | `pyr -w train ls --trash`，然后 `pyr -w train restore baseline` |

## JSON 与自动化

`--json` 是给脚本、CI 和 agent 使用的机器输出开关，只放在明确支持它的子命令后。
对象类结果是严格 JSON，顶层包含 `"schema_version": 1`；`export -f json` 保持兼容的原始 JSON 数组格式，每个元素对应一轮运行，不额外包裹 schema。YAML 日期和时间戳会转换为 ISO 8601 字符串，NaN、Infinity 和不支持的对象会被拒绝，不会生成标准解析器无法读取的伪 JSON：

```bash
pyr -w shell ls --json
pyr -w shell status --json
pyr -w shell show smoke --json
pyr -w shell show smoke@2 --json
pyr -w shell show smoke --run 2 --json
pyr -w shell log smoke --path --json
pyr -w shell log smoke@2 --path --json
pyr config list --json
pyr metrics --json
pyr doctor --json
```

日志默认原样写 stdout；需要结构化引用时使用 `log --path`。导出默认写 stdout：

```bash
pyr -w train export -f csv
pyr -w train export baseline --format json
pyr -w train export -s completed -o results.csv
```

导出记录的格式只由 `--format`（或 `-f`）选择；文件名后缀不会隐式改变格式。

退出码：

```text
0    命令和等待的任务全部成功
1    工作区、目标、运行时或任务失败
2    命令行用法错误
130  命令被 Ctrl+C 中断
```

## Web UI

![Home](https://raw.githubusercontent.com/LthreeC/pyruns/main/docs/assets/tab_home.png)

![Generator](https://raw.githubusercontent.com/LthreeC/pyruns/main/docs/assets/tab_generator.png)

![Manager](https://raw.githubusercontent.com/LthreeC/pyruns/main/docs/assets/tab_manager.png)

```bash
pyr ui
pyr ui train.py
pyr ui train.py --config configs/default.yaml
pyr ui train
pyr ui shell
pyr ui shell -p 8099
pyr ui shell --no-browser
pyr dev train.py
```

这些入口分别对应明确场景：

- `pyr ui` 打开工作区选择器，不会猜测要进入哪个工作区。
- `pyr ui shell` 打开或创建当前项目的 shell workspace。
- `pyr ui train.py` 初始化或打开该 Python 脚本的 workspace；首次需要模板时可加 `--config`。
- `pyr ui train` 或 `pyr ui PATH` 打开已有的精确 workspace 名称或路径。
- `pyr dev SCRIPT.py` 为 Python 后端启用自动重载；前端热更新需要另外启动 Vite，日常使用选择 `ui`。

`-p, --port` 选择监听端口；`--no-browser` 只启动服务并打印 URL；`--browser` 强制自动打开浏览器。

UI 只监听本机回环地址。每次启动都会生成新的随机访问令牌；启动 URL 首次打开后，
令牌会换成持久的 `HttpOnly` 会话 cookie，并从地址栏移除。该会话会在使用时续期，
同一主机、端口和工作区的正常更新或重启不会令其过期。清除浏览器数据或本地
`~/.pyruns/sessions` 状态后，需要重新打开终端打印的最新完整 URL。不要分享该 URL；
这个机制用于隔离同机其他进程，不是远程多用户部署的身份系统。

Pyruns 不是代码沙箱。任务命令和 Python 脚本会继承当前用户的系统权限；只运行你信任
的脚本、配置和命令。

- Home / Dashboard：查看当前 workspace 的 GPU 与系统状态、任务统计和最近任务。
- Generator：在脚本 workspace 中用 Grid、Tree 或 YAML 编辑配置，或在 shell workspace 中编辑命令正文并创建任务。
- Manager：搜索、筛选、排序和批量控制任务，也可运行、停止、重命名、置顶或移入回收站。
- Monitor：查看实时或历史日志、搜索日志、运行或停止任务，并打开详情或导出记录。
- 侧栏 Workspace 用于切换工作区；Runtime 用于设置 Python、环境变量、GPU 与运行方式。
- 侧栏底部的语言图标切换简体中文 / English，太阳或月亮图标切换日间 / 夜间主题；也可在偏好设置中选择，刷新后保留。

![Monitor](https://raw.githubusercontent.com/LthreeC/pyruns/main/docs/assets/tab_monitor.png)

## 磁盘是最终状态源

```text
<project>/_pyruns_/
├── _pyruns_settings.yaml
├── _shell_/
│   ├── script_info.json
│   └── tasks/
└── <script_name>/
    ├── script_info.json
    ├── config_default.yaml
    └── tasks/
```

CLI 和 Web UI 共用磁盘数据。每个任务在 `tasks/<任务名>/` 中保存脚本或配置、`task_info.json` 和 `run_logs/runN.log`。大曲线自动转存到 `tracks.sqlite3`。见[完整目录与恢复文件说明](https://lthreec.github.io/pyruns/configuration#layout)。

## 文档

- [安装与快速开始](https://lthreec.github.io/pyruns/getting-started)
- [CLI 详细指南](https://lthreec.github.io/pyruns/cli-guide)
- [配置说明](https://lthreec.github.io/pyruns/configuration)
- [Web UI 指南](https://lthreec.github.io/pyruns/ui-guide)
- [批量配置语法](https://lthreec.github.io/pyruns/batch-syntax)
- [脚本 API](https://lthreec.github.io/pyruns/api-reference)
- [架构说明](https://lthreec.github.io/pyruns/architecture)

## License

MIT
