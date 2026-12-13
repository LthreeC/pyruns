# 用 pyr 自动等 GPU，跑完再对比两次实验的参数

GPU 利用率只有 2%，现在能开一个需要 20 GiB 显存的训练吗？

这次还得等。用 Pyruns 0.3.33 查一下任务，`pyr show baseline` 给出了原因。

```text
Status:     queued
GPU Queue:  1-20-70-15-2
Waiting:    GPU 0 free 15.4 GiB < 20 GiB
```

当时还差 4.6 GiB 显存。用 **Pyruns** 的命令行工具 `pyr`，可以提前提交训练，等显存和空闲率都达标再自动启动。回来后，用同一个任务名查进度、翻日志，或者重跑一次。

## 把现有的训练命令交给 pyr

在训练用的 Python 3.10+ 环境安装。下面使用 Bash，假设项目里的 `train.py` 已经能直接运行。

```bash
python -m pip install -U pyruns

pyr exec -n baseline -d --gpu-queue 1-20GiB-70%-15s-2h \
  -c "python train.py --lr 0.0003 --seed 42"
```

引号里就是原来的训练命令。`-n baseline` 给任务取名，`-d` 让它在后台排队、运行。收到提交回执后，就可以断开终端。

把 `1-20GiB-70%-15s-2h` 从左往右读，就是等 **1 张卡**，至少空出 **20 GiB** 显存，空闲率至少 **70%**（利用率不超过 30%），连续达标 **15 秒** 后启动。最多等 **2 小时**，训练本身可以跑得更久。

为什么要等 15 秒？两批数据之间，GPU 利用率可能短暂降到零。如果下一次采样又忙起来，连续达标时间会重新计算。

这次用本机 GPU 实测排队，演示脚本只打印启动参数和分配到的卡号。另一次测试把显存门槛设为 8 GiB，`pyr show` 先显示 `GPU 0 stabilizing 0.0/15s`。连续达标后脚本自动启动，收到 `CUDA_VISIBLE_DEVICES=0`，退出码为 0。

如果只允许用 1 号和 3 号卡，可以在 `-c` 前加 `-e CUDA_VISIBLE_DEVICES=1,3`，让队列从中选一张。训练脚本里如果又写死了卡号，会覆盖这次分配。

## 第二天回来，先看这次跑了什么

回到同一项目目录。下面假设项目里只有一个工作区。如果有多个，在子命令前加 `-w shell`，例如 `pyr -w shell show baseline`。

```bash
pyr show baseline               # 任务命令、状态，排队时还有等待原因
pyr log baseline --tail 20 -f   # 从最近 20 行开始跟随日志
pyr log baseline@1 --tail 20    # 单独看第一次运行的最后 20 行
```

在 `pyr log baseline -f` 里按 Ctrl+C 就能退出查看，后台任务继续跑。第一轮结束后，想按同样的条件等卡重跑，用一行就够了。

```bash
pyr run baseline -d --gpu-queue 1-20GiB-70%-15s-2h
```

第二轮有自己的 `baseline@2` 和 `run2.log`，第一轮的日志仍在。`--gpu-queue` 只对当次提交生效。

**那三天后还能找回当时的学习率吗？** 上面的 `-c` 把 `--lr 0.0003 --seed 42` 保存在任务命令里。如果命令只写了 `bash train.sh`，重跑会读取届时的 `train.sh`。想保存提交时的 Shell 正文，可以用 `pyr exec -n pipeline -d --stdin < train.sh`。脚本引用的外部文件仍按运行时的内容读取。

## 两次实验，哪个参数变了？ {#compare-runs}

假如两组结果差了一个数量级，队友问你「这两次到底改了什么？」这时打开今天的 YAML，看到的可能已经是第三版。Pyruns 会给 Python 配置任务保存**每次启动时的输入快照**，可以直接对比当时的参数。

下面的例子只用 CPU。从 `x = 0` 出发，做五步梯度下降，最小化 `(x - 1)²`。在一个空目录里把代码保存为 `fit.py`。

```python
import argparse
import pyruns as pyr

parser = argparse.ArgumentParser()
parser.add_argument("--lr", type=float, default=0.1)
args = parser.parse_args()

x = 0.0
for step in range(1, 6):
    x -= args.lr * 2 * (x - 1)
    loss = round((x - 1) ** 2, 6)
    pyr.track(step=step, loss=loss)

print("lr", args.lr, "loss", loss)
pyr.record("lr", args.lr, "loss", loss, lr=args.lr, final_loss=loss)
```

让 `pyr` 读取脚本的 `argparse` 参数。给两次实验取名 `slow` 和 `fast`，各跑一次。

```bash
pyr init fit.py
printf 'lr: 0.1\n' > slow.yaml
printf 'lr: 0.2\n' > fast.yaml

pyr -w fit run --config slow.yaml -n slow
pyr -w fit run --config fast.yaml -n fast
pyr -w fit diff slow@1 fast@1
```

`-w fit` 选中 `fit.py` 的工作区，`@1` 指各自的第一次运行。差异里可以看到这两行。

```diff
-lr: 0.1
+lr: 0.2
```

再把结果和参数放到一起看。

```bash
pyr -w fit show fast@1
pyr -w fit export -f csv -o runs.csv
```

从这次实际导出的 `runs.csv` 中选出四列，结果如下。

| 任务 | 运行编号 | 学习率 lr | 第五步的 final_loss |
| --- | ---: | ---: | ---: |
| slow | 1 | 0.1 | 0.107374 |
| fast | 1 | 0.2 | 0.006047 |

表里的 `lr` 和 `final_loss` 来自脚本最后一行的命名参数。同一次 `pyr.record` 调用还会把前面用逗号隔开的值拼成一句话，追加到任务笔记里，标上运行编号。

```text
[Run #1]
lr 0.2 loss 0.006047
```

要追踪中间五步，`pyr -w fit show fast@1 --json` 里的 `selected_run.track` 保存了 `pyr.track` 写入的序列。下次写脚本时，`pyr help record` 就能调出完整示例。

## 想直接试一下

手边没有训练脚本，也可以在空目录跑下面几行。两次执行同一个任务，再回头看第一次的日志。

```bash
python -m pip install -U pyruns
pyr exec -n demo -c "python -V"
pyr run demo
pyr log demo@1
```

命令、配置和运行日志都在项目的 `_pyruns_` 目录里。需要同时看多个任务时，运行 `pyr ui shell` 就能打开同一批 Shell 任务。

[GitHub 仓库](https://github.com/LthreeC/pyruns) · [PyPI 安装包](https://pypi.org/project/pyruns/) · [更多 CLI 用法](https://lthreec.github.io/pyruns/cli-guide)

<details>
<summary>查看同一批任务在 Web 界面中的样子</summary>

在 Home 查看 GPU 和任务概况。Generator 可以编辑 Shell 命令，也可以从 Python 参数生成配置。

![Home 的资源和任务概览](./assets/tab_home.png)

![Generator 的 Shell 编辑器](./assets/shell_generator.png)

![Generator 的 Python 参数表单](./assets/tab_generator.png)

在 Manager 筛选、置顶或批量运行任务，打开详情查看运行记录。

![Manager 任务列表](./assets/tab_manager.png)

![任务详情与运行记录](./assets/task_info.png)

在 Monitor 切换任务，查看实时输出和历史日志。

![Monitor 终端日志](./assets/tab_monitor.png)

![Shell 工作区的日志](./assets/shell_monitor.png)

[查看 Web 界面指南](./ui-guide.md)

</details>
