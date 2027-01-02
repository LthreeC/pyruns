# Pyruns CLI 详细指南

第一次使用？从[快速开始](./getting-started.md)跑通一条命令。已有训练项目时，按要做的事选择入口。

| 目标 | 命令或示例 |
| --- | --- |
| 运行并记录一条命令 | `pyr exec -n smoke -c "python -V"` |
| [保存完整脚本](#通过标准输入提交多行脚本) | `pyr exec -nt train -d --stdin < train.sh` |
| [等待 GPU](#gpu-queue) | 在 `exec` 或 `run` 后加 `--gpu-queue 2-20-70-15-2` |
| [记录曲线和模型](#agent-quickstart) | `pyr help track`、`pyr help record` |
| [重跑已保存任务](#_7-运行现有任务-run) | `pyr -w shell run smoke` |
| [批量运行 Python 配置](./batch-syntax.md) | `pyr -w train run --config sweep.yaml -j 2` |
| [让 Agent 或 CI 提交并核验](#automation) | `pyr help agent` |

`pyr` 与 `pyruns` 等价。项目选项 `-C`、`-w` 放在子命令前，`--json` 放在支持它的子命令后。示例使用 Bash，其他环境见[跨平台差异](#exec-platform-notes)。

## 从提交脚本到读取结果 {#agent-quickstart}

已有 Shell 脚本时，优先用 `--stdin` 保存完整正文。只跑一条命令可用 `pyr exec -n smoke -c "python -V"`。通过 Shell 启动 Python 也能记录指标，无需 YAML。

在空目录运行下面这段 Bash 示例。它用带引号的 heredoc 把脚本和 Python 正文一起交给 Pyruns，不依赖项目里的训练文件。

```bash
pyr exec -n demo -d --stdin <<'SH'
set -eu
python - <<'PY'
from pathlib import Path
import pyruns as pyr

for step in range(1, 5):
    loss = 1 / step
    pyr.track(step=step, loss=loss, title="Training loss")
pyr.record("Final loss", loss, final_loss=loss, steps=step)
(Path(pyr.artifact_dir()) / "score.txt").write_text(str(loss), encoding="utf-8")
PY
SH
pyr -w shell wait demo
pyr -w shell show demo@1 --json
pyr -w shell export --tracks demo@1 -o curves.csv
```

| 要做什么 | 用法 | 上例的结果 |
| --- | --- | --- |
| 记录重要过程 | 在循环里用 `track` 成对追加横坐标和指标 | `selected_run.track.step` 为 `[1, 2, 3, 4]`，`loss` 有四个点 |
| 记录关键参数和结果 | 在开始或结束时用 `record` 写命名字段，本轮同名字段取最后一次 | `selected_run.record.final_loss` 为 `0.25` |
| 留下结论 | `record` 的文本和变量按空格拼接，逐条追加 | 顶层 `notes` 包含 `[Run #1]` 和 `Final loss 0.25` |
| 保存模型或文件 | 用 `Path(pyr.artifact_dir())` 取得本轮目录 | `<任务目录>/artifacts/run1/score.txt` 的内容为 `0.25` |
| 核验运行 | 用 `TASK@N` 选择第 N 轮，检查 `selected_run.status`、`exit_code` 和 `log` | 第 1 轮为 `completed`，退出码为 `0` |

重跑用 `pyr -w shell run demo`，再用 `pyr -w shell show demo@2 --json` 读取第二轮。顶层 `payload` 指向任务当前保存的脚本，`selected_run.log` 指向所选轮次的日志。Shell 任务各轮共用当前脚本。要复现实验，还需保留外部程序和数据版本，建议用 `pyr.record(seed=seed, lr=lr)` 记录实际参数。

核验实验时，还要检查 `selected_run.metric_warnings`、训练和验证各自的点数、最终成绩与产物路径。一个脚本包含多组实验时，用 `A/step`、`A/loss` 给曲线命名。只记摘要可用 `A_score`。[关联模型与成绩](./api-reference.md#将检查点与成绩关联)时，同一次调用写入 `A/checkpoint`、`A/step` 和 `A/score`。分布式任务默认仅全局 rank 0 记录。见[文件布局](./configuration.md#layout)和 [Python API](./api-reference.md#python-api)。

## 1. 设计约定

### 一次调用，一次操作

一次性 CLI 命令执行完都会退出。`ui` 和 `dev` 是有意保持运行的 Web 服务，直到用户停止进程；它们也不提供交互式终端。人、Shell 脚本、CI 和 AI agent 使用的是同一套一次性接口，不需要识别提示符或维护 CLI 会话状态。

### 默认行为必须安全且可预测

- 裸 `pyr`、`pyruns` 或 `pyr help` 列出全部命令及快速示例。用 `pyr COMMAND --help` 查看命令选项。
- `run` 默认等待全部任务结束。
- 批量任务中任意一个失败，命令退出码就是 `1`。
- `--detach` 只改变等待方式，不改变任务语义；它不能和 `--dry-run` 同时使用。
- `rm` 立即执行且不确认，但只是可恢复的软删除。
- Web UI 只能由 `pyr ui` / `pyruns ui` 或对应的 `dev` 命令显式启动。
- Windows 后台 runner、任务进程和环境探测不会创建额外控制台窗口。

### 输出属于接口的一部分

- 正常数据写 stdout。
- 进度提示和错误写 stderr。
- 用法错误返回 `2`。
- `--json` 提供严格、版本化的机器输出，只能放在明确支持它的子命令后；对象结果顶层包含 `schema_version: 1`。`export -f json` 保持原始 JSON 数组格式，每个元素是一轮运行。
- `log` 默认原样输出日志，不混入表格或装饰文本。

## 2. 全局选项

```text
-C, --directory PATH              从 PATH 目录执行
-w, --workspace NAME|PATH|SCRIPT  精确选择工作区
--debug                           内部异常时显示 traceback
--version                         输出版本并退出
```

项目上下文选项放在子命令前；需要稳定机器输出时，在支持的命令后加 `--json`：

```bash
pyr -w train ls --json
pyr -C /home/user/work/project -w shell status
```

每个子命令都有独立帮助：

```bash
pyr exec --help
pyr run --help
```

命令帮助统一从 `pyr COMMAND --help` 进入。
每份命令帮助都包含用途、参数、典型示例和关键注意事项；其中 `pyr exec --help` 是选择
`-c` 命令字符串、`--stdin` 多行脚本、环境变量和后续任务操作的完整决策指南。帮助命令
只读，不会创建工作区。

默认帮助列出全部命令及一句用途说明，包括恢复、导出和项目配置；`help -a` 仍兼容，并额外显示命令分组摘要。

## 3. 工作区发现

Pyruns 从当前目录开始向父目录查找最近的 `_pyruns_`。找到后按以下规则选择工作区：

1. 显式传入 `-w` 时，只使用该精确选择。
2. 项目只有一个工作区时，自动选择它。
3. 项目存在多个工作区时，拒绝猜测并要求 `-w`。
4. 没找到项目时，提示先执行 `pyr init`。

上述向上查找规则用于查询和管理已有任务。`exec` 默认固定使用 `<当前目录>/_pyruns_/_shell_`，不会复用父目录的 shell workspace；`-C PATH` 可以显式改变这个当前目录。只有传入 workspace 的绝对或相对路径时，`exec` 才会写入其他位置。

`-w` 支持四种值：

```bash
pyr -w shell ls                       # shell workspace
pyr -w train ls                       # _pyruns_/train
pyr -w ./train.py ls                  # 由脚本定位 workspace
pyr -w ./_pyruns_/train ls            # workspace 绝对或相对路径
```

Shell workspace 保存任意终端命令；script workspace 保存某个 Python 入口脚本的参数快照与运行记录。

## 4. 初始化：`init`

初始化当前项目的 shell workspace：

```bash
pyr init
```

初始化 Python 脚本工作区时，按脚本读取参数的方式选择一种。`init` 只创建工作区并输出路径，不运行任务或启动网页。

- **使用 `argparse`** 时运行 `pyr init train.py`。Pyruns 静态提取参数到 `_pyruns_/train/config_default.yaml`。默认值和 `choices` 支持字面量 `*` / `**` 展开。无法静态推断的值会保留为 `null`，请在配置中填入。可跟做[比较两组学习率的例子](./showcase.md#compare-runs)。
- **使用 `pyruns.load()`** 时，首次初始化用 `--config` 指定模板。下面是一个独立的 Bash 示例，在空目录运行。

```bash
cat > read_config.py <<'PY'
import pyruns

cfg = pyruns.load()
print(cfg.training.lr)
PY
printf 'training:\n  lr: 0.001\n' > default.yaml
pyr init read_config.py --config default.yaml
pyr -w read_config run --config default.yaml -n quick
```

日志应显示 `0.001`。这里 `init --config` 设置工作区模板，`run --config` 从指定文件创建任务并运行。下次重跑该任务用 `pyr -w read_config run quick`。

## 5. 运行终端命令：`exec`

`exec` 创建并立即运行一个新的 **Shell 类型任务**，目标可以是 Bash 脚本、Python 程序
或其他可执行命令。通过 `exec` 跑 `python train.py`，保存的仍是 Shell workspace 中的
命令任务。

`run` 用于运行已有任务，支持 Shell 任务和 Python 配置任务；还可用 `--config` 在
Python 脚本工作区批量生成并运行任务。因此 `exec` 与 `run` 不是按 Shell/Python 语言划分：

```bash
pyr exec -n train -c "python train.py"  # 创建一个命令任务并运行
pyr -w shell run train                    # 重跑这个命令任务
pyr init train.py --config default.yaml   # 创建 Python 参数配置工作区
pyr -w train run --config sweep.yaml      # 从配置生成并运行 Python 任务
```

### 任务命名

`exec` 不要求手动命名。省略名称时，每次会以当前本地时间生成任务名：

```bash
pyr exec -c "python -V"  # task_YYYY-MM-DD_HH-MM-SS
```

需要可读前缀并希望自动区分每次执行时，使用 `-nt` / `--name-timestamp`：

```bash
pyr exec -nt smoke -c "python -V"  # smoke_YYYY-MM-DD_HH-MM-SS
```

需要之后用固定名称执行 `show`、`log` 或 `run` 时，继续使用 `-n` / `--name`：

```bash
pyr exec -n smoke -c "python -V"  # 精确名称 smoke
```

`-n` 与 `-nt` 互斥。自动名称若在同一秒冲突，会安全追加唯一后缀；精确名称冲突仍直接报错，
不会覆盖已有任务。

任务启动时，Pyruns 会先把 START 横幅和 Source 状态写入 run log，再转存命令的 stdout/stderr，确保框架元数据不会夹在命令输出中间。Source 采集与子进程并行；采集期间输出线程持续排空 stdout/stderr，并使用超过阈值后自动落盘的临时缓冲，因此不需要人为休眠，也不会因等待 Source 而堵塞子进程。

`exec` 新建任务只接受 `-c "完整命令"` 或 `--stdin`。普通程序的参数放在命令字符串内；
需要记录长命令的全部正文、变量赋值、引号和换行时，使用 `--stdin`。

### 无副作用预览

在真正创建 workspace、task 或启动 runner 前，可以查看完整执行计划：

```bash
pyr exec --dry-run --name preview -c "python -V"
pyr exec --dry-run --name preview --json -c "python -V"
```

计划会说明目标 workspace 是否需要创建、任务名是否可精确使用、工作目录、Shell 命令、解释器和环境变量。`--dry-run` 不创建 `_pyruns_`、设置文件或任务目录，也不会执行用户命令。它与 `--detach` 互斥，因为预览不会产生可供后台接管的任务。显式任务名已存在时仍会像真实执行一样报错；自动时间戳名称冲突时，计划会说明真实执行需要生成唯一后缀。

### 直接运行 Shell 脚本文件

执行已有脚本时，把解释器和脚本路径一起放入 `-c` 命令字符串：

```bash
pyr exec --name setup-once -c "bash ./scripts/setup.sh"
```

路径中的空格应按工作区 Shell 规则引用；脚本自己的参数也放在命令字符串内。
任务保存的是完整调用命令和创建时的工作目录，重跑会重新读取原脚本文件。
需要保存提交时的脚本正文时使用 `--stdin`，源文件之后的修改不会影响重跑。
每次运行都会记录 stdout/stderr 日志、开始/结束时间、运行时长和原始退出码。

`--detach`、`run`、`wait`、`stop`、`show` 和 `log` 对这类任务没有特殊规则，和普通 Shell 任务完全一致：

```bash
pyr exec --name setup --detach -c "bash ./scripts/setup.sh"
pyr -w shell wait setup
pyr -w shell run setup
pyr -w shell log setup
```

### Shell command string：`-c`

短命令和管道、重定向、变量展开、通配符或 `&&` 等 Shell 表达式，可使用
`-c` / `--command`，将完整命令作为一个带引号的参数传入：

```bash
pyr exec --name report -c "python eval.py > metrics.txt"
pyr exec --name prep-train -c "python preprocess.py && python train.py"
pyr exec -c "python train.py --epochs 10" -n train -d
```

同一工作目录内，`> metrics.txt` 会覆盖同名文件。Pyruns 已按轮次保存终端日志。需要单独保存模型或结果文件时，在 Python 中用 `Path(pyr.artifact_dir())` 拼接文件名。

`-c` 只接收一个命令字符串。目标程序的选项放在引号内，Pyruns 选项放在
`-c "命令"` 前面或后面。引号外多余的参数会触发用法错误，任务不会启动。
表达式含 `;`、`|`、重定向或变量时，要按调用端 Shell
的规则引用整段，否则调用端会在 Pyruns 启动前先拆分它。表达式由工作区解析到的 Shell
执行，引用规则和可用命令可能因 Bash、PowerShell 与 cmd.exe 而不同。单引号和双引号由
调用端解析；反引号在 Bash 中执行命令替换，在 PowerShell 中用于转义，不是跨平台的
脚本包裹符。复杂或多行命令使用 `--stdin`。

### 通过标准输入提交多行脚本

对于已有的 `pipeline.sh`，在 Bash 终端中执行以下命令。`--stdin` 保存完整正文，`-nt pipeline` 生成带时间戳的任务名，
`-d` 提交后返回；去掉 `-d` 就会跟随日志并等待结果。重跑使用提交时保存的正文。

```bash
pyr exec -nt pipeline -d --stdin < pipeline.sh
```

也可以直接用 heredoc 提交另一段脚本，省去创建文件的步骤。`exec` 没有交互式脚本录入模式。

```bash
pyr exec -n pipeline -d --stdin <<'BASH'
#!/usr/bin/env bash
set -euo pipefail

REPO_DIR=${TRAIN_REPO_DIR:-"$PWD"}
CONFIG="$REPO_DIR/configs/train.yaml"
export CUDA_VISIBLE_DEVICES="${CUDA_VISIBLE_DEVICES-0,1}"
cd "$REPO_DIR"

python validate.py --config "$CONFIG"
python train.py --config "$CONFIG" \
  --epochs 10 --lr 0.001
BASH
```

这里的 `0,1` 只在启动环境未设置 `CUDA_VISIBLE_DEVICES` 时生效。通过 `-e` 传入的卡号、调度器分配的卡号，以及显式设置的空值都会保留。

需要完整记录命令中的显式参数、变量赋值、引号、续行和换行时，优先使用 `--stdin`，
尤其适合由自动化程序或 AI agent 提交长命令。它保存收到的脚本文本，不会自动保存运行时
展开后的实参、外部配置文件内容或调用端隐式继承的环境变量。重跑需要的变量请在脚本内
显式赋值/export，或通过 `-e` / `--env-file` 保存。

Pyruns 先读取完整的 UTF-8 文本，再保存为任务 Shell 脚本并交给 runner；后台运行和重跑
都使用保存的正文。`<<'BASH'` 的引号让调用端保留 `$变量`、引号、反斜杠和正文换行，
到任务执行时才展开；结束标记 `BASH` 必须独占一行。也可先用
`pyr exec -nt pipeline --dry-run --json --stdin < pipeline.sh` 检查执行计划，预览不会创建
工作区、任务或进程。

`--stdin` 使用与 `-c` 相同的工作区 Shell，并保存解析到的解释器；脚本首行的 shebang
不会覆盖这个设置。Bash 脚本应从 Bash 终端提交，或将工作区 Shell 配置为 Bash。输入
支持 UTF-8 BOM，CRLF 会统一为 LF，其他正文空格与空行保留；大小上限与任务脚本一致，
为 4 MiB。`--stdin` 不能与 `-c` 同用，且在终端直接运行时会
报错，必须提供重定向、管道或 heredoc。任务进程不继承调用端的标准输入。

标准输入是常见的 CLI 约定：[Git `commit --file -`](https://git-scm.com/docs/git-commit)
从 stdin 读取提交正文；[Docker build](https://docs.docker.com/build/building/context/#empty-context)
支持从重定向或 heredoc 读取 Dockerfile。Pyruns 的 `--stdin` 使用同一输入方式，额外将
脚本文本保存到任务内。

### 调用端引用规则

所有平台都遵循同一命令契约：普通程序、变量、管道、分号、重定向、通配符和命令链
放在一个引用后的 `-c` 字符串中，或通过 `--stdin` 提交完整脚本。

Bash 示例：

```bash
pyr exec -c 'printf "%s\n" "$HOME" | sed "s/home/HOME/"'
```

这是调用端 shell 的固有限制：它会在启动 `pyr` 前解析自己的控制符，因此外部 CLI 无法在启动后找回未引用的剩余文本。颜色捕获使用伪终端：Linux/macOS 通过系统 PTY，Windows 在已有控制台时通过原生 ConPTY。没有已附着的 Windows 控制台时，会回退到隐藏管道，避免弹出控制台窗口，此时颜色可能丢失。伪终端捕获的 SGR 颜色进入 `runN.log`，清屏、光标定位和窗口标题等界面控制序列会被过滤。

命令由工作区 Shell 执行，可直接使用该 Shell 的内建命令。
命令失败时保留 Bash、PowerShell 或 cmd 自己产生的完整错误。

### 其他平台的操作差异 {#exec-platform-notes}

Pyruns 的选项相同，脚本语法由实际执行的 Shell 决定；默认跟随调用端 Shell。
其他平台应选择与脚本匹配的解释器，并按该 Shell 的规则引用命令和路径。

| 写法 | Bash | PowerShell | cmd |
| --- | --- | --- | --- |
| 读取环境变量 | `$NAME` | `$env:NAME` | `%NAME%` |
| 将完整命令作为一个参数传给 `-c` | 单引号或双引号 | 单引号或双引号 | 双引号；单引号是普通字符 |
| 行末续行符 | `\` | 反引号 | `^` |
| 成功后执行下一条命令 | `&&` | PowerShell 7+ 支持 `&&`，Windows PowerShell 5.1 不支持 | `&&` |

`< pipeline.sh` 和 heredoc 是 Bash 用法。PowerShell 使用管道或单引号 here-string；
记录已有脚本可读取整个 UTF-8 文件：

```powershell
Get-Content -Raw -Encoding UTF8 .\pipeline.ps1 |
  pyr exec -nt pipeline -d --stdin
```

PowerShell 管道可能在末尾多加一个换行。用 `pyr -w shell show TASK --json` 的 `command` 核对实际保存的正文。
Windows PowerShell 5.1 提交前需设置 UTF-8 管道编码：
`$OutputEncoding = [System.Text.UTF8Encoding]::new($false)`。
WSL 使用 Linux 路径和程序，例如 Windows 的 `D:\data` 在默认挂载下通常是 `/mnt/d/data`。

多步脚本需自行控制遇错停止；Pyruns 按最终进程退出码判断结果。Bash 示例使用
`set -euo pipefail`；PowerShell 可用 `$ErrorActionPreference = 'Stop'` 控制 cmdlet 错误，
外部程序失败时检查 `$LASTEXITCODE` 并 `exit $LASTEXITCODE`；cmd 需检查 `errorlevel` 并退出。

### 环境变量

直接运行 `pyr exec` 时，脚本继承调用终端的环境，在脚本中执行的赋值对后续命令生效。网页侧栏的 Runtime Env 只用于网页提交。用 `pyr run` 重跑已有任务时，会在当前终端环境上应用该任务保存的 Env。

少量变量用 `-e` / `--env` 后接一个或多个 `KEY=VALUE`，再用 `-c` 提供完整命令；
`-e` 也可以按变量组重复使用：

```bash
pyr exec --name gpu0 -e CUDA_VISIBLE_DEVICES=0 TOKENIZERS_PARALLELISM=false SEED=42 -c "python train.py"
```

Pyruns 已自动为子进程设置 `PYTHONUNBUFFERED=1`、`PYTHONIOENCODING=utf-8` 和 `PYTHONUTF8=1`，一般无需再写入任务环境。

在 Bash/sh 等 POSIX shell 中，`CUDA_VISIBLE_DEVICES=0 pyr exec ...` 对当前这次运行通常有同样的注入效果，因为 runner 和任务进程会继承调用端环境。但它不会保存到任务元数据；换终端、从 Web UI 启动或稍后执行 `pyr run` 时可能不同。需要稳定重跑和 `show` 可见时使用 `-e` 或 `--env-file`。

变量较多时使用可重复的 `--env-file PATH`。文件是 UTF-8 文本，只接受空行、整行 `#` 注释和 `KEY=VALUE`：

```dotenv
# .env.train
CUDA_VISIBLE_DEVICES=0
TOKENIZERS_PARALLELISM=false
```

```bash
pyr exec --name gpu0-file --env-file .env.train -e SEED=42 -c "python train.py"
```

合并顺序是：前面的 env 文件 < 后面的 env 文件 < 命令行 `-e`。文件不会执行 `export`、变量插值、命令替换或行内注释；`VALUE` 可以包含额外的 `=`。所有任务环境值都会明文保存到 `task_info.json` 并由 `show` 显示，不要放入密码、token 或其他密钥。

### 前台与 detach

默认情况下，`exec` 会跟随日志并等待结果。任务成功返回 `0`，任务失败返回 `1`。

任务结果以启动的命令为准。脚本内部若启动后台作业，应在退出前使用 Shell 的 `wait`
或 Python 的 `join()` 等待它们，并传播失败结果；命令退出后仍存活的后台进程不会延长任务。

```bash
pyr exec --name smoke -c "python smoke.py"
```

此时按 Ctrl+C 会向这次 `exec` 提交的任务请求取消，并在完成清理后返回 `130`。这与单独执行 `wait` 或 `log -f` 不同：后两者只观察已有任务，中断观察不会停止任务。

长任务使用 `--detach`。Pyruns 会在隐藏 runner 接受任务后返回：

```bash
pyr exec --name train --detach -c "python train.py --epochs 100"
pyr -w shell wait train
```

### GPU 队列 `--gpu-queue` {#gpu-queue}

给 `pyr exec` 或 `pyr run` 加上 `--gpu-queue`，等指定数量的 GPU 同时满足显存、空闲率和持续时间要求后再启动。命令行规则只对本次提交生效，不会改写任务卡片默认值。

`exec` 和 `run` 使用同一条规则，必须完整填写五项；裸数字的单位与 Web UI 一致：

```text
卡数-每卡空闲GiB-最低GPU空闲率%-连续满足秒数-最长等待小时
```

假设 `pipeline.sh` 已能启动多卡训练。在 Bash 中提交脚本，然后用同一个精确名称查看排队原因。

```bash
pyr exec -n gpu-train -d --gpu-queue 2-20-70-15-2 --stdin < pipeline.sh
pyr -w shell show gpu-train
```

队列负责选卡和等待。训练进程如何使用这些卡由脚本决定，例如在脚本中调用 `torchrun` 或 `accelerate launch`。

`2-20-70-15-2` 表示需要两张卡，每张至少空闲 20 GiB、GPU 空闲率至少 70%，连续满足
15 秒后开始，最多等待 2 小时。请求的每张卡都必须达标；任意一张不达标就继续等待，
该卡恢复后重新计算连续满足时长。空闲率等于 `100 - GPU 利用率`；70% 空闲对应利用率
不超过 30%。超时仅限制启动前的排队时间，不限制命令执行时长，也不会自动退回 CPU。

`--gpu-queue` 是本次运行的最高优先级。省略它时，CLI 重跑会使用任务卡片中保存的 GPU Queue 默认规则；CLI 仍不会继承 Web Runtime 的项目默认规则。
在 Manager → Details → GPU Queue 中可以为单个任务选择使用项目默认，或保存自定义五段规则。需要跳过队列时，在自定义规则输入 `off`。选择项目默认时，网页提交使用项目 Runtime 默认规则，CLI 提交在没有任务规则时保持关闭。
网页侧栏的 GPU 队列开关只影响选择继承的网页任务，不会改写已经保存的任务规则，也不会替代本次 `--gpu-queue`。

- 五项都必须提供；`1-8` 等不完整规则会报用法错误。
- 持续时间 `0` 表示一旦满足条件即启动；超时 `0` 表示无限等待。
- `device=0,1-20-70-15-2` 指定两张物理卡的索引。
- 显式单位不区分大小写：`G/GiB`、`M/MiB` 为二进制，`GB/MB` 为十进制；时间接受
  `s/sec`、`m/min`、`h/hr`，例如 `2-20480MiB-70%-15SEC-120MIN`。
- 调度尊重 `CUDA_VISIBLE_DEVICES`，只选择请求的卡数。需要保存可见卡范围时使用 `-e`。
  每张卡在同一工作区只分配给一个 Pyruns 任务，外部任务通过实时指标检测。

```bash
pyr -w shell show gpu-train --json   # 本次规则、当前等待原因与时间
pyr -w shell log gpu-train -f        # 跟随排队和执行日志
pyr metrics                        # 当前 GPU 指标
pyr ui shell                       # GPU 设置和任务监控面板
```

UI 使用 `GPUs required`、`Minimum free memory (GiB)`、`Minimum GPU idle (%)`、
`Stable for (sec)`、`Maximum wait (hr)`。旧配置的最大利用率会迁移为最低空闲率；
显存占用百分比和每卡任务数已停用。UI 的最小空闲显存默认值为 `8 GiB`，可在 Runtime 中按任务需要调整。

等待输出会逐项对照当前值与要求，显示 `ready` / `blocked` 状态及具体阻塞原因：

| 规则字段 | 等待时查看什么 | 如何判断 |
| --- | --- | --- |
| 卡数 | 已就绪卡数 / 所需卡数 | 所需数量的 GPU 必须同时满足全部条件，并且可分配；`candidates` 只表示候选卡数 |
| 每卡空闲 GiB | 每张卡的 `free memory` 当前值与最低要求 | 每张所需卡都必须达到显存要求 |
| 最低 GPU 空闲率 % | 每张卡的 `idle` 当前值与最低要求 | `idle = 100 - utilization`；利用率 93% 就是空闲率 7%，要求空闲率 100% 则必须是利用率 0% |
| 连续满足秒数 | `stable` 已连续达标秒数 / 要求秒数 | 达到显存和空闲率要求后累计；阈值失守、指标缺失或采样中断时重置 |
| 最长等待小时 | `Wait` 已排队时长 / 超时上限及剩余时间 | `ready` 表示尚未超时；到期仍未就绪则超时，不限制任务执行时长；`0` 表示无限等待 |

未采集到 GPU 指标、不在 `CUDA_VISIBLE_DEVICES` 可见范围内，或已被同一工作区的其他任务预留，
都会显示对应原因。缺失的指标不会当成空闲；同一张卡的多个阻塞项会一起显示。
达到显存要求但空闲率不足，或两项均达标但 `stable` 时间不足，都仍需等待。
被其他任务预留的 GPU 可以显示 `stable 15/15 s [ready]`，同时因无法分配而显示 `blocked`。

在终端中，等待状态会原位刷新。重定向到文件或管道时保留普通文本。第一轮结束后，若要按相同条件重跑，用 `pyr -w shell run gpu-train --gpu-queue 2-20-70-15-2`。

## 6. 添加配置任务：`add`

`add` 只用于 script workspace。它读取 YAML、展开 batch 语法，并把每个配置保存成独立任务快照：

```bash
pyr -w train add configs/quick.yaml
pyr -w train add configs/sweep.yaml --name ablation
```

它完全非交互，不打开编辑器。成功后逐行输出实际创建的任务名；`--json` 返回对象，`created` 数组列出新任务。用 `created[].name` 取得实际名称，特别是批量展开或重名时。

## 7. 运行现有任务：`run`

按精确任务名运行：

```bash
pyr -w train run baseline
pyr -w train run seed1 seed2 seed3 --jobs 3
```

`-j/--jobs` 只控制同时运行的任务数。Pyruns 用线程协调这些任务，每个任务仍在
独立子进程中执行，因此 Python 训练、Shell 命令和外部程序都可以正常并行：

```bash
pyr -w train run seed1 seed2 --jobs 2
```

多个任务要依次使用同一组 GPU，可一次提交任务名并设 `-j 1`。例如下面三个任务按参数顺序接力使用 GPU 1、3。首项等待 GPU 时，后续任务保留队列顺序。前项失败或被取消后，队列仍会继续。

```bash
pyr -w train run seed1 seed2 seed3 -j 1 --gpu-queue device=1,3-8-70-0-0
```

要从 YAML 创建并运行新任务，先预览候选名称和并发数，确认后再去掉 `--dry-run`。已有同名任务时，以实际创建的名称为准。

```bash
pyr -w train run --config configs/quick.yaml --name trial --dry-run --json
pyr -w train run --config configs/quick.yaml --name trial
```

这里的 `--dry-run` 只适用于 `run --config CONFIG`；它会读取并验证 YAML，但不会创建或运行任务。`run EXISTING --dry-run` 会作为用法错误拒绝，避免让“预览重跑”产生含糊语义。

约束如下：

- 不能同时传位置任务名和 `--config`。
- `--name` 只与 `--config` 一起使用。
- 默认等待所有任务进入最终状态。
- 任一任务失败，批量命令返回 `1`。
- 前台等待时按 Ctrl+C，会向这次 `run` 接受的任务请求取消并返回 `130`。
- `--detach` 在 runner 接受全部任务后返回。
- `-j/--jobs` 不会超过实际选择的任务数量。
- runner 只接收部分任务时会列出 `claimed` / `unclaimed` 名称并返回 `1`，不会伪报整批成功。

## 8. 查询：`ls`、`status`、`show`

列出任务：

```bash
pyr -w train ls
pyr -w train ls loss
pyr -w train ls --status failed --limit 20
pyr -w train ls --status running --status queued
pyr -w train ls --sort name --reverse
pyr -w train ls --trash
```

正常任务列表会显示 `PIN` 标记，并在 JSON 摘要中提供 `pinned` 布尔值。置顶任务在所有排序方式下始终位于普通任务之前；`--reverse` 只反转置顶组和普通组各自内部的顺序。

`QUERY` 不区分大小写，匹配任务名、备注以及保存的配置或命令正文；`--trash` 仅匹配名称。需要搜索日志内容时使用 Web UI 检索。

查看工作区汇总：

```bash
pyr -w train status
pyr -w train status --json
```

查看一个精确任务：

```bash
pyr -w train show baseline
pyr -w train show baseline --json
pyr -w train show baseline@2
pyr -w train show baseline --run 2
```

`pyr show TASK@RUN` 显示所选运行的状态、耗时、退出码和非空 Record，以及任务的手写笔记和按轮次标注的脚本记录。`TASK --run RUN` 同样可以选择运行。需要结构化输出和完整曲线时使用 `show TASK@RUN --json`。在训练脚本里用 `pyruns.record("epoch", epoch, "score", score, accuracy=score)` 将字符串和变量拼成一条笔记，同时更新本轮摘要的 `accuracy`。运行 `pyr help record` 可查看完整脚本和读取结果的命令。

在循环里直接写 `pyruns.track(step=step, loss=loss)`，Pyruns 会在后台自动分批写入。运行 `pyr help track` 查看示例，或查阅 [track 接口、横坐标和批量导入](./api-reference.md#track)。在 `pyr ui shell` 的日志监控页点击「图表」，即可同时查看多条曲线、改名和保存 PNG。

Python 任务使用启动时捕获的配置，并保存该次配置、工作目录、环境覆盖值与启动参数。Bash 任务直接执行当前的 `config.sh`。
`show TASK@RUN --json` 的 `selected_run.input` 返回该次快照，也支持旧 Shell 运行保存的快照。Shell 新运行及其他缺少快照的记录返回 `null`。

```bash
pyr -w train diff baseline@1 baseline@2
pyr -w train diff baseline@1 candidate@1 --json
```

`diff` 默认比较两轮的输入快照。成功比较返回 `0`（包含有差异的情况），缺少快照返回 `1`。新 Shell 任务各轮共用当前脚本，即使用了 `--stdin` 也没有逐轮正文快照。
输入差异最多展示 256 KiB 或 4000 行。截断时终端会提示，JSON 返回 `truncated=true`，完整输入仍可通过 `show TASK@RUN --json` 读取。
快照不复制外部脚本、数据集或全部继承环境；`-c "bash train.sh"` 记录该命令，`--stdin < train.sh` 才保存脚本正文。

要对比参数和成绩，在脚本中写 `pyr.record(lr=lr, score=score)`，再运行以下命令。Shell 和 Python 任务都支持，也可以对比同一任务的两轮。

```bash
pyr -w shell diff baseline@1 candidate@1 --results
pyr -w shell diff baseline@1 candidate@1 --results --json
```

`--results` 读取两轮摘要中出现过的所有字段，跳过输入快照和曲线。数值差值为右侧减左侧。两轮都没有命名字段时返回 `1`，只有一轮缺失时仍可比较。JSON 中的 `metric_rows` 按字段列出两边的显示文本和差值，`Not recorded` 表示未记录，`null` 表示记录了空值。`changed_fields` 列出有变化的字段名。

## 9. 日志：`log`

打印最新一次运行日志：

```bash
pyr -w train log baseline
```

持续跟随当前运行：

```bash
pyr -w train log baseline --follow
pyr -w train log baseline --tail 100 -f
pyr -w train log baseline --tail 0 -f
```

默认输出完整日志。`--tail N` 从最后 N 行开始，`--tail 0 -f` 只看新增内容。历史运行也支持 `--tail`，但不能与 `--path` 组合。

已排队或正在运行的任务还没有产生日志时，`-f` 会等待文件出现。排队结束后自动接到本轮运行日志。检测到文件被替换、截短或等长重写时，从头读取当前文件。按 Ctrl+C 只停止跟随，任务继续运行。

查看历史 run 或只获取路径：

```bash
pyr -w train log baseline@2
pyr -w train log baseline --run 2
pyr -w train log baseline --path
pyr -w train log baseline@2 --path --json
pyr -w train log baseline --path --json
```

`TASK@RUN` 是 `show` 和 `log` 的历史运行短语法，等价于 `TASK --run RUN`。`RUN` 必须是已有的正整数运行编号；`TASK@RUN` 不能再和 `--run` 组合，历史日志也不能 `--follow`。`@` 因此是保留分隔符，不能用于新任务名。

`log -f` 持续向标准输出写入日志，按 Ctrl+C 返回 `130`。原始日志模式不能与 `--json` 混用。需要机器可读数据时先取 `--path`。日志尚不存在时 `log --path` 返回失败。

## 10. 等待和停止：`wait`、`stop`

等待已提交任务，或读取已结束任务的结果：

```bash
pyr -w train wait baseline
pyr -w train wait seed1 seed2 --timeout 600
```

`timeout=0` 表示无限等待。已结束任务立即返回记录的结果。pending 任务尚未交给 runner，因此 `wait` 会拒绝它。正数超时或 Ctrl+C 都只停止等待，不会停止任务；需要取消任务时使用 `stop`。

向真正拥有任务的 runner 请求取消：

```bash
pyr -w train stop baseline
pyr -w train stop seed1 seed2 --timeout 15
```

取消请求写入任务元数据，拥有任务的 runner 读取请求并终止对应任务。成功停止后的终态是 `cancelled`，取消后的任务仍可用 `run TASK` 重跑。默认 15 秒覆盖工作区查找、取消请求写入及等待停止。`stop --timeout 0` 表示无限等待。若超时，已写入的取消请求仍可能生效，重试前可先查看任务状态。

本机 runner 心跳过期时，`stop` 会核验记录中的 PID 和进程创建时间，确认整个进程树退出后才将任务标为 `cancelled`。远程任务或无法核验进程身份的任务会保留停止请求和运行状态，等待所属 runner 处理；等待超时只结束当前等待。

## 11. 生命周期：`rm`、`restore`、`mv`、`pin`

```bash
pyr -w train mv baseline baseline-lr1e3
pyr -w train pin baseline-lr1e3
pyr -w train pin baseline-lr1e3 --off
pyr -w train rm baseline-lr1e3
pyr -w train ls --trash
pyr -w train restore baseline-lr1e3
```

`rm` 不显示确认提示，直接把任务移动到 workspace trash，并不永久删除。脚本、CI、AI agent 和人使用完全相同的行为。

### 任务结束通知

默认不发送通知。若已有接收 JSON 的 HTTPS Webhook，可在执行等待的终端临时设置 `PYRUNS_WEBHOOK_URL`，再执行 `pyr -w shell wait demo --notify`。不要在任务的环境配置、命令正文或代码仓库保存这个地址。全部指定任务结束后只发送一次 POST，请求体示例如下。

```json
{"runs":[{"task":"demo","run":1,"status":"completed","warnings":[]}]}
```

通知不包含日志、模型路径、环境或成绩。请求不跟随重定向，网络操作超时为 3 秒。发送失败只向标准错误提示，不改变 `wait` 的结果。等待超时或按 Ctrl+C 退出等待时不发送。网页提醒独立设置，见 [UI 指南](./ui-guide.md#run-alerts)。

## 12. 导出：`export`

默认把 CSV 写 stdout：

```bash
pyr -w train export
pyr -w train export --format csv
```

选择任务、状态、格式和文件：

```bash
pyr -w train export baseline --format json
pyr -w train export --status completed --output reports/results.csv
pyr -w train export --format json --output -
pyr -w shell export --tracks demo@1 -o curves.csv
```

**导出原始曲线**时用 `--tracks TASK@RUN`，只支持单轮 CSV。每行一项原始观测，列为 `metric,sample,value,elapsed_seconds`。例如 `loss,2,0.5,1.25` 表示第二个损失值为 0.5，采样时间距该轮首个实时点 1.25 秒。每个指标的 `sample` 独立从 1 开始，训练步数另存为 `step` 行。用 `val_step` 与 `val_loss` 的采样序号配对，不要将低频验证与每步训练强行逐行拼接。缺失值及未记录的时间留空。导出时不做抽样或平滑。字符串以公式字符起始时会加单引号保护。

这里的 `--output -` 明确表示 stdout。记录格式只由 `--format` 选择，输出文件名后缀不会隐式改变格式。
CSV 和 JSON 每轮一条记录，包含运行时间、退出码、PID 和 `pyr.record()` 的命名字段。使用 `pyr -w shell export demo -f json` 导出本页开头的示例，得到一个 JSON 数组。每个元素的 `name`、`run`（从 1 开始）和 `final_loss` 在同一层，直接读 `row["final_loss"]`。与 `name`、`status`、`run` 等内置列同名时，导出保留内置列。完整曲线和笔记用 `show TASK@N --json` 查看。

选中任务的元数据缺失、损坏或无法读取时，导出会失败并指出任务名称。指定 `--output` 文件时，已有文件会保留，修复任务数据后可重新导出。

## 13. 配置：`config`

```bash
pyr config list
pyr config get monitor_scrollback
pyr config set monitor_scrollback 200000
pyr config set task_storage local
pyr config unset monitor_scrollback
pyr config path
```

`config set` 将值解析为 YAML，并根据已知配置项的类型验证。未知 key 或类型错误不会静默写入。

`task_storage` 控制新任务保存位置。默认 `shared` 写入 `tasks/`；使用 `local` 写入本机专属的同级目录。两种模式下 `pyr ls` 均可查看通用任务和本机任务。
批量运行的并发数不是项目配置；需要时在每次运行中用 `run -j/--jobs` 显式指定。

## 14. 系统快照：`metrics`

`metrics` 不需要工作区：

```bash
pyr metrics
pyr metrics --json
```

默认输出一次 CPU、内存和 GPU 快照并退出。使用 `pyr metrics --record night.csv --interval 60` 可在无网页的情况下按分钟记录本机资源。为避免覆盖历史，目标文件必须是新文件。录制到 Ctrl+C 为止；加 `--count 480` 可在第 480 个采样后退出。记录可在 Home → 主机 → 主机负载历史中打开。

安装或运行异常时可执行一次诊断：

```bash
pyr doctor
pyr doctor --json
pyr -w shell doctor
```

`doctor` 检查依赖及运行模块导入、Shell、ripgrep 和可选 NVIDIA GPU；不需要先初始化项目。
已有工作区使用临时文件检查读写、原子替换和文件锁，不改写任务或配置。缺少 GPU 不判定安装失败；必要检查失败返回 `1`，输出修复提示。

## 15. 显式 Web 入口：`ui`、`dev`

```bash
pyr ui                                  # 打开 workspace launcher
pyr ui train.py                         # 打开 script workspace
pyr ui train.py --config config.yaml    # 导入模板后打开
pyr ui shell                            # 打开当前项目 shell workspace
pyr ui shell --no-browser               # headless server
pyr dev train.py                        # 热更新开发模式
```

UI 只监听本机回环地址，并为每次启动生成新的随机访问令牌。自动打开浏览器时会完成
令牌到持久 `HttpOnly` 会话 cookie 的交换。会话在使用时续期，并可跨同一主机、端口和
工作区的正常更新或重启保留；清除浏览器数据或本地 `~/.pyruns/sessions` 状态后需要重新
打开最新 URL。使用 `--no-browser` 时必须复制终端打印的完整 URL。不要共享该 URL；
Web UI 不是远程多用户服务。

在服务器的项目目录运行 `pyr ui shell --no-browser --port 10070`。在自己电脑上运行 `ssh -N -L 127.0.0.1:10070:127.0.0.1:10070 user@server`，保持连接并打开服务打印的完整地址。请替换用户名、主机及端口。共享盘上也能直接查看同一工作区，复制或 Git 同步得到的任务只反映最近一次同步。停止前在执行主机用 `pyr -w shell show TASK --json` 核对任务名、主机和当前轮次，再运行 `pyr -w shell stop TASK`。

`ui` 和 `dev` 才负责启动 Web 服务。裸 `pyr` 与 `pyruns` 永远只显示帮助。UI 的目标直接写在 `ui` 后面；`-w` 只用于 `ls`、`run`、`show` 等任务工作区命令。长时间运行的 UI 命令不接受 `--json`。

## 16. JSON 契约

推荐自动化调用：

```bash
pyr -w shell ls --json
pyr -w shell status --json
pyr -w shell show smoke --json
pyr -w shell log smoke --path --json
pyr config list --json
pyr metrics --json
```

JSON 只写 stdout；用户可读错误仍写 stderr，并由退出码表示成功或失败。YAML 日期和时间戳转换为 ISO 8601 字符串；不支持的对象、NaN 和 Infinity 会明确失败，不会被任意字符串化。不要通过解析彩色表格判断状态。

## 17. 退出码

```text
0    命令成功，且请求等待的任务全部成功
1    工作区、目标、运行时或任务失败
2    命令行用法错误
130  命令被 Ctrl+C 中断
```

例如，批量 `run` 中一个任务成功、一个失败，整体仍返回 `1`；这使 CI 无需额外解析输出。

## 18. Agent 与 CI 的提交回执和结果核验 {#automation}

只安装了 Pyruns 时，用 `pyr help agent` 查看流程。单条命令用 `-c`，多行脚本用 `--stdin`。不要使用 `pyr exec -- PROGRAM ARGS`。下面的 Bash 示例可在空目录运行。先解析每一步的标准输出，再决定是否继续。

```bash
pyr exec -n ci-check -d --json --stdin <<'SH'
set -eu
python -V
SH
```

| 步骤 | 命令 | 判断依据 |
| --- | --- | --- |
| 1. 确认提交 | 上面的 `exec -d --json` | `submission_status` 为 `accepted`。读取 `claimed[0]` 中的精确名称和 `tasks[0].payload` 中的脚本路径 |
| 2. 等待结束 | `pyr -w shell wait ci-check --timeout 600 --json` | 检查 `tasks[0].status`、`run_index`、`exit_code` 和 `exit_code_source`。本例应为 `completed`、`1`、`0` 和 `selected_run` |
| 3. 核对这一轮 | `pyr -w shell show ci-check@1 --json` | 读取 `selected_run.status`、`exit_code` 和 `log`。训练任务还要核对 `record`、`track`、`metric_warnings` 和实际产物 |
| 4. 查日志 | `pyr -w shell log ci-check@1 --tail 20` | 本例能看到 Python 版本。只需文件路径时改用 `log ci-check@1 --path --json` |

换成已有脚本时，用 `pyr exec -nt train -d --json --stdin < train.sh`。后续把 `ci-check` 替换成 **`claimed[0]` 返回的全名**，把 `@1` 换成 `wait` 返回的轮次。比如 `run_index` 为 `3` 时用 `show TASK@3 --json`。省略轮次的 `show TASK --json` 没有 `selected_run`。

**异常处理**

- **没有拿到有效回执**时，先用 `pyr -w shell ls --json` 和 `show` 核对是否已创建或启动任务，避免重复提交。
- **批量提交只接受一部分**时，命令返回 `1`。只跟踪 `claimed` 中的任务，单独报告 `unclaimed`，不要整批重试。
- **等待超时**时，任务可能仍在运行。先 `show`，再按需继续 `wait`。任务失败或被取消时也会返回 `1`，结合标准错误和任务状态判断。
- **缺少退出码**时，`exit_code_source` 可能为 `unavailable`，例如旧任务未启动就结束。`null` 不能当作 `0`。若没有有效的运行记录，先查任务级 `show`，不要假设已有 `@1`。

汇报时附上任务名、轮次、状态、原始退出码、脚本和日志路径，再列出关键结果、产物路径和指标警告。

## 19. 磁盘结构

```text
<project>/_pyruns_/
├── _pyruns_settings.yaml
├── _shell_/
│   ├── script_info.json
│   └── tasks/<task>/
│       ├── task_info.json
│       ├── config.sh | config.ps1 | config.cmd
│       ├── run_logs/runN.log
│       └── artifacts/runN/      调用 artifact_dir() 时创建
└── <script>/
    ├── script_info.json
    ├── config_default.yaml
    └── tasks/<task>/
        ├── task_info.json
        ├── config.yaml
        ├── run_logs/runN.log
        ├── run_logs/runN.input.json
        └── artifacts/runN/      调用 artifact_dir() 时创建
```

CLI 和 Web UI 读取同一份磁盘状态，因此可以用 CLI 提交任务，再在 UI 中观察；也可以在 UI 创建任务后用 CLI 查询、等待、取消和导出。
