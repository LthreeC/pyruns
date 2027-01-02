# 快速开始

在一个空目录里跑两次同一条命令，再提交一段多行脚本，读回它的日志、曲线和最终成绩。只需 Python 3.10 或更高版本，无需 GPU、训练代码或 YAML。

已有训练项目可以直接看[后台等 GPU](./showcase.md)或[提交已有脚本](./cli-guide.md#通过标准输入提交多行脚本)。在写自动化脚本？运行 `pyr help agent` 查看[提交和核验步骤](./cli-guide.md#automation)。

## 1. 安装并运行第一条命令

先激活要运行实验的 Python 环境。下文使用 Bash，Windows 用户也可以在 WSL 中跟做，或参考 [PowerShell 和 cmd 写法](./cli-guide.md#exec-platform-notes)。

```bash
python -m pip install pyruns
pyr --version
pyr exec -n smoke -c "python -V"
```

终端会显示 Python 版本，最后一行是 `pyr: smoke completed`。`exec` 自动在当前目录创建 `_pyruns_`，用 `smoke` 作为任务名，把引号里的命令和本轮日志保存下来。

找不到 `pyr` 时，先用 `python -m pip show pyruns` 确认安装到了当前环境。`pyruns` 和 `pyr` 是等价入口。命令能启动但运行异常时，用 `pyr doctor` 检查依赖和 Shell。

## 2. 重跑，再看第一轮日志

```bash
pyr -w shell run smoke
pyr -w shell show smoke@2
pyr -w shell log smoke@1
```

`run` 给已有任务增加一轮。第二条命令的输出中应包含以下字段，第三条命令仍能读到第一轮的 Python 版本。

```text
Selected:   run 2
Run status: completed
Exit code:  0
```

- `-w shell` 选中命令工作区，写在子命令前。项目只有一个工作区时可以省略。
- `smoke@2` 指第 2 轮。`show smoke` 查看任务概况，`show smoke@2 --json` 才包含该轮的 `selected_run`。
- 想新建另一项实验时，用 `pyr exec -nt smoke -c "python -V"` 自动加时间戳。重复使用 `-n smoke` 会报重名。

## 3. 在后台记录一次实验

在同一目录复制下面整段。`--stdin` 保存脚本正文和换行，`-d` 让终端在后台进程接受任务后返回。引号里的 `SH` 让 Bash 保留脚本中的变量，结束标记要单独占一行。

```bash
pyr exec -n loss-demo -d --stdin <<'SH'
set -euo pipefail
python - <<'PY'
import pyruns as pyr

for step in range(1, 5):
    loss = 1 / step
    pyr.track(step=step, loss=loss)
pyr.record("Final loss", loss, final_loss=loss)
print("Final loss", loss)
PY
SH
```

**提交成功后，还要确认实验结果。** 回到同一目录执行以下命令。即使任务已经结束，`wait` 也能读到结果。

```bash
pyr -w shell wait loss-demo
pyr -w shell show loss-demo@1 --json
pyr -w shell log loss-demo@1 --tail 10
```

| 检查什么 | 预期结果 |
| --- | --- |
| 进程正常结束 | `selected_run.status` 为 `completed`，`exit_code` 为 `0` |
| `pyr.track` 记录的曲线 | `selected_run.track.step` 为 `[1, 2, 3, 4]`，`loss` 有四个点 |
| `pyr.record` 记录的成绩 | `selected_run.record.final_loss` 为 `0.25` |
| `print` 写入的日志 | 能看到 `Final loss 0.25` |

运行 `pyr ui shell`，在「日志监控 → 图表」查看曲线。网页服务会一直运行，按 Ctrl+C 退出。只需要数据时，用 `pyr -w shell export --tracks loss-demo@1 -o curves.csv` 导出原始点。

## 换成自己的训练任务

在项目目录选择一种方式。下表假设已有相应脚本。

| 想做什么 | 命令 |
| --- | --- |
| 记录一条训练命令 | `pyr exec -nt train -c "python train.py --epochs 10"` |
| 先看执行计划，不启动任务 | `pyr exec --dry-run --json --stdin < train.sh` |
| 保存整份 Bash 脚本并在后台执行 | `pyr exec -nt train -d --stdin < train.sh` |
| 后台等两张 GPU 同时达标 | `pyr exec -nt train -d --gpu-queue 2-20-70-15-2 --stdin < train.sh` |
| 从 YAML 创建 Python 配置任务 | 先运行 `pyr init train.py`，再运行 `pyr -w train run --config quick.yaml` |

GPU 示例要求两张卡各空闲至少 20 GiB、空闲率至少 70%，连续满足 15 秒，最多排队 2 小时。多卡训练仍需在脚本里使用合适的启动命令。详见 [GPU 队列](./cli-guide.md#gpu-queue)。

`--stdin` 保存收到的文本。若脚本调用 `python train.py`，重跑仍会读取当时磁盘上的 `train.py`。脚本正文和用 `-e`、`--env-file` 保存的变量都能被查看，请勿写入密钥。

## 常见问题

| 遇到的情况 | 下一步 |
| --- | --- |
| 忘了带时间戳的任务名 | 回到提交目录，运行 `pyr -w shell ls`，复制完整名称替换下方的 `TASK` |
| 任务还在排队 | 用 `pyr -w shell show TASK` 查看阻塞原因，用 `pyr metrics` 查看当前显存和利用率 |
| 等待超时或想退出日志跟随 | `wait --timeout` 超时、`wait` 或 `log -f` 中的 Ctrl+C 只停止观察，之后可以再次 `wait` |
| 想取消任务 | 用 `pyr -w shell stop TASK`。在前台 `exec` 或 `run` 中按 Ctrl+C 也会请求取消本次提交的任务 |

## 下一步

- [用 Python 配置任务比较两组学习率](./showcase.md#compare-runs) · [批量生成参数组合](./batch-syntax.md)
- [记录模型文件和成绩](./api-reference.md#将检查点与成绩关联) · [查看实时图表](./ui-guide.md#实时图表)
- [命令行指南](./cli-guide.md) · [工作区和文件布局](./configuration.md#layout)

## 从源码开发

```bash
git clone https://github.com/LthreeC/pyruns.git
cd pyruns
python -m pip install -e .
pyr --help
```

前端开发与构建要求 Node.js 20 或更高版本：

```bash
npm --prefix frontend install
npm --prefix frontend run dev
npm --prefix frontend run build
```
