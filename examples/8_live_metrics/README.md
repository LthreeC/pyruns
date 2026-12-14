# 用 CPU 试跑 Record 和 Track

在安装了当前仓库代码的 Python 环境里运行。只需 Pyruns 和 Python 标准库，不下载数据，也不申请 GPU。需要使用当前工作树的新功能时，可在仓库根目录运行 `python -m pip install -e .`，再用 `pyr help track` 核对接口。

## 一个任务内分开记录 A 和 B

在本目录执行下面的命令。若从 Python UI 打开 `groups.py`，请选 `groups.yaml`。Shell 模式无需 YAML。

```bash
pyr exec -n groups -c "python groups.py"
pyr -w shell show groups@1 --json
pyr -w shell export --tracks groups@1 -o curves.csv
```

`groups.py` 给每段显式命名。默认两组各跑 100 步，`selected_run.track` 有 `A/step`、`A/loss`、`B/step`、`B/loss` 四个数组，CSV 共 400 行数据。最终成绩在 `selected_run.record.A_score` 和 `B_score`。在 **日志监控 → 图表** 打开 `A/loss` 的 **图表设置**，勾选 `B/loss` 后点击 **应用** 即可叠加对比。两条线各自使用同组的步数。以后重复运行可用 `pyr -w shell run groups`，再查看 `groups@2`。

## 核对检查点和多轮结果

运行下方整组示例后，点击 **任务管理 → 运行结果**，在 `sampling` 列筛选 `dense`，在 **显示列** 保留 `best_accuracy`，按 `sampling` 分组可查看两次不同 seed 的最佳准确率均值和总体标准差。点击某一组的运行数选中两轮再比较。取消分组后点击 `loss-42-…` 的任务名，`best.json` 保存最佳验证步的三个实际模型权重和步数。`selected_run.checkpoints[0].metrics` 应与该步的验证准确率一致。


## 一次生成整组示例

在仓库根目录打开终端，执行以下命令。

```bash
cd examples/8_live_metrics
python run_examples.py
pyr ui shell
```

看到 `PASS: 5 tasks, 6 runs` 表示脚本已通过 `pyr -w shell show 任务名@轮次 --json` 回读并检查运行结果。界面操作可按下方步骤核对。每次执行都会生成新的六位后缀，在 Manager 和 Monitor 搜索这个后缀就能找到同组任务。数据保留在本目录的 `_pyruns_/_shell_/` 下。重复执行会新增一组，旧任务不受影响。

| 任务名前缀 | 脚本 | Python 模式配置 | 预期结果 |
| --- | --- | --- | --- |
| `loss-42`、`loss-7` | [train.py](train.py) | [demo.yaml](demo.yaml) | 两个种子各 480 个训练点、96 个验证点 |
| `cost-21` | [train_cost.py](train_cost.py) | [cost.yaml](cost.yaml) | 同一模型，每两步记录一次 `cost`，共 240 个训练点和 48 个验证点 |
| `notes` | [notes.py](notes.py) | [notes.yaml](notes.yaml) | 同一任务运行两次，每次 5 条消息和一份结果摘要 |
| `history` | [history.py](history.py) | [history.yaml](history.yaml) | 用 `track(rows)` 分批导入长曲线，共 20,000 个点 |

## 试试这几组操作

1. **保存笔记。** 打开 Manager → `notes` → 笔记。在「我的笔记」写几行文字，按 `Ctrl+S` 保存，再重新打开。展开下方两次运行，分别能看到 79%、92%、88%。清空手写区再保存，两轮记录应仍在。运行历史里 `last_accuracy` 为 0.88，`best_accuracy` 为 0.92。脚本中的字典只更新摘要，不会多出一条消息。
2. **看训练与验证曲线。** 在 Monitor 打开 `loss-42`，点击「图表」。第一张图是 `Training loss`。在图表设置中勾选 `val_loss`，验证点从第 5 步开始。悬停查看 X 和 Y，拖动平滑系数查看原值与平滑值。点铅笔改名，清空标题并回车可恢复脚本标题。
3. **比较三次训练。** 点击「比较运行」，加入 `loss-7` 和 `cost-21`。先看「参数与结果」，比较 `seed`、`best_accuracy` 和 `final_loss`，可切换散点图或平行坐标并导出 SVG。点「应用」后，两条 `loss` 自动叠加。第三条虽然标题也叫 `Training loss`，指标键却是 `cost`。点击缺失提示，在「对比指标」里为 `cost-21` 选择 `cost`。启用共同采样点的均值与标准差后，应有 240 个共同点，横坐标为 2、4、…、480。下载按钮可保存 PNG。
4. **核对长曲线。** 打开 `history`，框选尖峰附近区域，悬停或按左右方向键查看第 12,345 步，`loss` 应为 4。把横轴换成 `elapsed_seconds`，同一个尖峰应在 1,234.5 秒。双击恢复全图，切换直方图查看分布。

## 边运行边看

在本目录先运行 `pyr ui shell`。再开一个终端，进入同一目录，运行 `python run_examples.py --live`。先看 `loss-42` 的曲线增长，随后打开 `notes` 写草稿。每隔 8 秒脚本会追加一条准确率消息。等新消息到达后保存、刷新，检查草稿和脚本消息都在。

只测某个功能时，可在 Shell 的 Generator 输入下列任意一行，再点击「创建并运行」。同一批次的曲线建议放在同一个 Shell 工作区。

```bash
python -u train.py --seed 42
python -u train.py --seed 7
python -u train_cost.py --seed 21
python -u notes.py
python -u history.py
```

在普通终端单独运行以上脚本只会打印输出。要保留任务和曲线，使用例如 `pyr exec -nt notes -c "python -u notes.py"`。Python 模式可在启动页选择表中对应的脚本和 YAML，或运行 `pyr ui train.py --config demo.yaml`。不同 Python 入口各自有独立的任务列表。`run_examples.py` 是终端批量入口，`benchmark.py` 是可选性能测试，两者都无需在 Generator 中创建任务。
