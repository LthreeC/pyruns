# API 参考

本文分两部分：

- 用户脚本可直接调用的 Python API
- Web UI 使用的 FastAPI 接口概览

## Python API

脚本用 `import pyruns as pyr` 即可。Shell 任务启动的 Python 和 Python 配置任务都能记录数据。直接在 Pyruns 任务外运行 Python 时，`record` 和 `track` 会直接返回，不会保存。

| 场景 | Python 写法 | `pyr -w shell show TASK@1 --json` 中的字段 |
| --- | --- | --- |
| 训练参数、最佳成绩、最终结果 | `pyr.record(seed=42, best_acc=0.93)` | `selected_run.record`，本轮同名字段更新 |
| 重要结论 | `pyr.record("Best accuracy", acc)` | `notes`，按轮次追加 |
| 训练过程 | `pyr.track(step=step, loss=loss)` | `selected_run.track`，按键追加数组 |
| 低频验证 | `pyr.track(val_step=step, val_loss=loss)` | `selected_run.track.val_step` 和 `val_loss` |

可在一次调用中同时写消息和结果，如 `pyr.record("Best accuracy", acc, best_acc=acc)`。连续调试输出用 `print` 写入日志。见[可直接运行的 Bash 示例](./cli-guide.md#agent-quickstart)。

### `pyruns.read(file_path=None)`

读取配置文件并初始化全局配置对象。

查找顺序：

1. 环境变量 `__PYRUNS_CONFIG__`
2. 显式传入的 `file_path`
3. `_pyruns_/<script>/config_default.yaml`

适用场景：

- 配置任务
- 直接在脚本里手动加载 YAML / JSON

注意：

- shell 任务不会设置 `__PYRUNS_CONFIG__`

示例：

```python
import pyruns

pyruns.read()
cfg = pyruns.load()
```

### `pyruns.load()`

返回 OmegaConf 的 `DictConfig` 或 `ListConfig`。

示例：

```python
cfg = pyruns.load()
print(cfg.lr)
print(cfg.model.name)
```

需要转换为普通 Python 字典或列表时，使用 OmegaConf 官方 API：

```python
from omegaconf import OmegaConf

data = OmegaConf.to_container(cfg, resolve=True)
```

### `pyruns.record(data=None, *values, **kwargs)`

在 Pyruns 启动的 Python 脚本中，可以像 `print` 一样将字符串和变量用逗号隔开。每个值经 `str()` 转成文本，值之间留一个空格，每次调用将整条消息追加到 Notes → 脚本记录，标注 `[Run #N]`。关键字参数更新本轮摘要。单独传一个字典也会更新摘要。若想把字典写进消息，可以用 `pyr.record("参数", params)`。

示例：

```python
import pyruns as pyr

epoch, loss = 3, 0.125
pyr.record("epoch", epoch, "loss", loss)  # Notes 中显示 epoch 3 loss 0.125
pyr.record(split="validation", acc=92.0)
```

特点：

- 以上两次调用留下一个笔记段落，本轮摘要为 `{"split": "validation", "acc": 92.0}`。再次传文本会追加新段落；同名摘要字段取本轮最后一次写入的值。
- 文本和手写笔记共同保存在任务目录 `task_info.json` 的 `notes` 字段中。Notes 总容量为 100 万字符，空间不足时保留原文、跳过整段并提示，同行的有效摘要字段仍会写入。适合实验结论和阶段备注，持续输出请用运行日志。
- 第 N 轮的摘要在 `records[N-1]`。Manager 或 Monitor 的任务详情 → Info → 运行历史可查看该轮的 Record；Notes 页上方可编辑「我的笔记」，下方按轮次查看脚本记录。在终端用 `pyr show TASK@1` 查看，或用 `pyr export TASK -f csv` 将各轮摘要导成表。
- 用 `pyr -w shell diff demo@1 demo@2 --results` 对比两轮的摘要。要让某个参数参与对比，请把它作为命名字段传给 `record`，例如 `pyr.record("训练完成", lr=lr, score=score)`。文本消息只写入笔记。
- 在非 Pyruns 环境下会静默返回
- 持久化失败会在任务日志中输出一次去重 warning，但不会终止用户实验

#### 将检查点与成绩关联

把模型实际写到任务目录，再在**同一次调用**中交给 `record` 路径、步数和成绩。下面用一个小文件演示，训练时可换成自己的模型保存函数。

```python
from pathlib import Path
import pyruns as pyr

path = Path(pyr.artifact_dir()) / "best.json"
path.write_text('{"weight": 0.5}', encoding="utf-8")
pyr.record("更新最佳模型", checkpoint=path, step=20, score=0.93)
pyr.record(step=30, score=0.89)
```

`pyr -w shell show demo@1 --json` 中的 `selected_run.record.score` 是 0.89，而 `selected_run.checkpoints[0].metrics` 仍保存第 20 步、0.93。网页在 **任务管理 → 运行结果 → 任务名** 查看和复制路径。Pyruns 只记录路径，模型文件由脚本管理。跨设备使用时需要对应节点能访问该路径。

**多组实验各自保存模型时，路径和成绩使用同一个前缀。** 只记摘要时用 `pyr.record(A_score=score)` 即可。需要把成绩和 A 的模型关联起来时，保存文件后在同一次调用中写入以下字段。

```python
from pathlib import Path
import pyruns as pyr

model = Path(pyr.artifact_dir()) / "A.json"
model.write_text('{"weight": 0.5}', encoding="utf-8")
pyr.record({"A/checkpoint": model, "A/step": 4, "A/score": 0.75})
```

`selected_run.record` 保留完整键名 `A/score`。在 `selected_run.checkpoints` 中，找到 `key` 为 `A/checkpoint`、路径匹配的条目，它的 `metrics` 是 `{"step": 4, "score": 0.75}`。`A_score` 和 `B/score` 都不会计入这个模型的成绩。

同一轮内同一个键、同一路径只保留最新一次关联，最多保留最近 64 个关联，每个取同次调用的前 64 个数值字段。路径最长 4096 个字符，字段名最长 512 个字符。

### `pyruns.track()` {#track}

**训练时用 `pyr.track(step=step, loss=loss)` 追加曲线点，用 `pyr.record(final_loss=loss)` 保存最终结果。** 两者都需要在 Pyruns 任务中运行。Shell 模式无需 YAML。`track()` 返回 `None`，在任务外调用会直接返回。

#### 跑一次，查看曲线

将下面的代码保存为 `train.py`。训练每步记录一次，验证只在第 2、4 步记录。

```python
import pyruns as pyr

for step in range(1, 5):
    loss = 1 / step
    pyr.track(step=step, loss=loss, title="训练损失")
    if step % 2 == 0:
        pyr.track(val_step=step, val_loss=2 / step)

pyr.record("最终损失", loss, final_loss=loss)
```

在同一目录运行以下命令。选定 `@1` 才会返回第 1 轮的 `selected_run`。

```sh
pyr exec -n training -c "python train.py"
pyr -w shell show training@1 --json
```

| 读取位置 | 这个例子的结果 |
| --- | --- |
| `selected_run.track.step` 和 `loss` | 横坐标为 `[1, 2, 3, 4]`，损失为 `[1.0, 0.5, 0.3333333333333333, 0.25]` |
| `selected_run.track.val_step` 和 `val_loss` | 横坐标为 `[2, 4]`，验证损失为 `[1.0, 0.5]` |
| `selected_run.track_titles.loss` | `训练损失` |
| `selected_run.record.final_loss` | `0.25` |

运行 `pyr ui shell`，在「日志监控 → [图表](./ui-guide.md#实时图表)」打开 `loss` 的图表设置，勾选 `val_loss` 即可叠加两条线并保存 PNG。终端里可随时用 `pyr help track` 查看示例。导出每轮摘要用 `pyr export`，读取完整曲线用 `show TASK@N --json`。

#### 一次调用传什么

```text
pyr.track(key=None, value=None, *, title=None, **kwargs) -> None
```

`key` 可传指标名、单行字典或多行数据。`value` 与单个指标名配对。`title` 设置图表标题。其余关键字参数是同一步的指标或坐标。若指标恰好叫 `key`、`value` 或 `title`，用字典传入。

| 用途 | 写法 |
| --- | --- |
| 同一步记录多个指标 | `pyr.track(step=step, loss=loss, acc=acc)` |
| 指标名保存在变量里 | `pyr.track(name, value, step=step)` |
| 指标名含斜杠或由代码生成 | `pyr.track({"train/loss": loss}, step=step)` |
| 分别给两张图命名 | `pyr.track(step=step, loss=loss, acc=acc, title={"loss": "损失", "acc": "准确率"})` |
| 一次导入多行 | `pyr.track(rows)`，每行是一个字典 |

- **同一步的指标放在一起**。每个键独立追加，缺失的键不补空值。分两次传 `step=1` 会得到 `step=[1, 1]`。单个字典表示一步，字典与关键字参数同名时取后者。画图请传有限的 Python 数值。
- **不同采样频率分别记横坐标**。`val_loss` 优先匹配 `val_step`、`val_epoch`，再找全局 `step`、`epoch`。`train/loss` 同理优先匹配 `train/step`。横坐标需等长、数值有效且单调不减，无法对齐时用从 1 开始的采样序号。上例每次验证都写 `val_step`，这样验证的两个点就落在第 2、4 步。
- **标题只改显示**。字符串标题用于首个非步数、非轮次的指标。每轮每个指标采用首个非空标题，最多 80 个字符，网页手动改名优先。[比较运行](./ui-guide.md#比较实验和多次运行)默认按指标键匹配，不同键可在图表设置中手动配对。

#### 一个脚本接连训练多组

`seed` 是普通参数。脚本需要区分两段实验时，显式给每条曲线和结果起名。下例中两条曲线各有三步，A 和 B 的最终分数分别保留。

```python
import pyruns as pyr

for group, start in [("A", 1.0), ("B", 0.6)]:
    for step in range(1, 4):
        loss = start / step
        pyr.track({f"{group}/step": step, f"{group}/loss": loss})
    pyr.record(group, "finished", **{f"{group}_score": 1 - loss})
```

`selected_run.track["A/loss"]` 和 `selected_run.track["B/loss"]` 分别匹配本组的 `step`。在 **图表设置 → 叠加当前运行的指标** 中把两条线画在一起。若需分别保存两组模型，参见[将检查点与成绩关联](#将检查点与成绩关联)。

若希望按多个 seed 统计同一指标的均值，建议每个 seed 单独提交一轮，使用相同字段名，以 `pyr.record(method=method, seed=seed, score=score)` 保存。打开 **运行结果**，按 `method` 分组。

#### 分布式训练与数值类型

- 同时存在合法的全局 `RANK` 和 `WORLD_SIZE>1` 时，默认只有全局 rank 0 写入消息、摘要和曲线。只设 `LOCAL_RANK` 不触发过滤。Pyruns 不做进程间平均，若要记录全局损失，请先用训练框架聚合。
- 在启动分布式命令前设置 `export PYRUNS_METRIC_RANKS=all`，则各进程分别写入 `rank0/step`、`rank0/loss`、`rank1/loss` 等，消息带有 `[rank0]` 等前缀。该开关只影响 `track` 和 `record`。模型保存仍应只由主进程执行，或自行使用不同文件名。
- 支持 Python 和 NumPy 的常用整数、浮点数、布尔值与字符串。曲线只画数值。Pyruns 不会主动对 Tensor 调用 `.item()`。请传入已经计算好的标量，避免每步强制等待 GPU。
- `NaN`、正负无穷或不支持的对象记成 `null`，保留同一步其他字段。脚本会在标准错误中发出一次同类提醒，图表留下断点。检查日志和 `selected_run.metric_warnings`。运行器从任务输出识别异常，重定向标准错误可能让它看不到提醒。保存失败不会把训练判成失败。


#### 已有多行数据时批量导入

重跑旧任务前，先把脚本中的 `pyr.track_many(rows)` 改成 `pyr.track(rows)`。旧函数已移除，未修改的脚本执行到该行时会报 `AttributeError`。如果用 `--stdin` 提交过内嵌 Python 的 Shell 脚本，请用 `pyr -w shell show TASK` 检查任务当前保存的脚本。

平时在循环中逐步调用即可，Pyruns 会自动分批写入。已有历史数据时，可将下面的示例作为另一份脚本运行。

```python
import pyruns as pyr

rows = [
    {"step": 1, "loss": 0.8},
    {"step": 2, "loss": 0.4},
]
pyr.track(rows, title="训练损失")
```

把字典列表或迭代器作为**第一个位置参数**，只可另传 `title=`。步数和指标都写在每一行里。`pyr.track(rows=rows)` 会把 `rows` 当作一个指标名，`pyr.track(loss=[0.8, 0.4])` 也不会拆成两个点。

每批最多 1,024 行、合计 16 MiB。空字典会跳过。每行必须是字典，键名必须是无空字符的字符串。结构错误、迭代异常或超限会整批跳过并提示。单个非有限值只影响该值。任务外调用不会消耗迭代器。

#### 何时能看到新数据

逐步调用时，Pyruns 会当场复制传入的值，后台按顺序合并写入。未满一批时，从首个点起约 0.5 秒后也会发起写入。实际可见时间还取决于存储和图表刷新。调用 `record()` 或 Python 正常退出时会尝试提交剩余点。强杀进程、断电或存储故障可能丢失未提交的数据。

::: details 存储位置、写入失败和 NFS 恢复

队列最多容纳一批待写数据，另有一批正在写入。存储持续阻塞时，队列满后最多等待约 3 秒，随后警告并跳过放不下的新点，写入恢复后继续接收。旧启动器未提供运行标识时仍逐次写入。

少量数据保存在 `task_info.json["tracks"]`。累计达到 1,024 个指标值或约 256 KiB
曲线 JSON 时，自动迁移到任务目录的 `tracks.sqlite3`，后续调用只追加新数据。
旧工作区无需手动迁移。用 `pyr show TASK@1 --json` 读取 `selected_run.track`，第 1 轮的各指标分别对应一个数组。`load_task_info()` 和默认任务详情 API 也返回完整曲线。
任务状态、`record()` 和摘要列表查询不会读取大曲线。

Web UI 的详情和任务操作请求使用 `include_tracks=false`，跳过当前界面不展示的曲线数据；
配置、记录、环境和运行历史仍完整返回。该参数只影响响应读取，不会修改已保存的指标。
普通 API 请求默认包含完整曲线。

持久化失败时会尽量报告问题，训练继续。单次追加最多 16 MiB。完整详情需要读取全部历史，耗时和内存随曲线长度增加。
大曲线会分批读取，在解析数据时允许继续追加指标；单次读取只包含读取开始时已有的点。

任务元数据通过文件系统原子发布，旧版的 `.task_info.json.lock.guard` 可原样保留。
大曲线迁移到 `tracks.sqlite3` 后，追加和读取由 SQLite 事务保证一致性。
本地工作区直接向任务目录提交各批数据。如果运行目录位于 Linux NFS 挂载或系统可见的本机 NFS 导出目录，
Pyruns 运行器为新任务启用本地暂存时，当前 SDK 会把 `record()` 和 `track()` 先写入节点本地日志，
再后台发布到任务目录。共享视图在发布后更新。只有已写入节点日志的内容可以重放。已经启动的任务继续使用启动时的 SDK。

设置 `nfs_log_spool: workspace` 或节点没有可用暂存目录时，SDK 直接写工作区。
共享盘迟迟未恢复或进程被杀后，本机暂存文件可能保留在所选暂存目录中，
文件名以 `pyruns-metrics-` 开头。待共享盘恢复后，在运行节点使用以下命令补传日志列出的 `.jsonl` 文件。
同一日志可以重放多次，已发布的曲线点不会重复追加，已更新的记录不会因重放旧内容而回退。

```sh
python -m pyruns.utils.metric_spool /var/tmp/pyruns-metrics-example/pyruns-metrics-example.jsonl
```

重命名或移入回收站会在任务元数据中标记目录迁移。目录进入迁移阶段后，
`record()` 和 `track()` 对旧目录的新写入会明确警告并放弃本次数据，
不会在迁移中的目录打开指标事务。移动任务前应先等待全部指标写入进程结束；
已继承旧任务路径的后台进程不会自动切换到新路径。

新版调度器会自动向子进程传递本次运行的独立标识，SDK 写入前核对该运行的归属。
旧目录被同名新任务复用时，旧进程的记录与指标写入会警告并放弃，避免污染新任务。
同一任务已完成运行的后台写入仍归入原运行槽位；无需手动设置标识。
升级前已启动且未携带标识的进程沿用旧行为，应先结束这些进程再移动任务或复用名称。

任务的 `completed` 状态表示被执行程序成功退出，并不证明每一次指标或记录写入都成功。
检查实验结果时还应检查任务日志中的持久化 warning；这些警告不会把退出码为 0 的任务改为失败。

:::

### `pyruns.get_task_dir()`

返回当前任务目录，里面包含 `task_info.json` 和 `run_logs/`。Shell 任务与 Python 配置任务都可用，任务外调用返回 `None`。

### `pyruns.get_run_index()`

返回从 1 开始的本轮编号。同一任务重跑时编号递增。任务外调用返回 `None`。

### `pyruns.artifact_dir()`

创建输出目录并返回路径字符串（`str`）。`N` 表示当前运行编号。

- Shell 和 Python 配置任务都使用 `<task_dir>/artifacts/runN`。带运行标识时会核对归属，目录已被其他任务复用则抛出 `RuntimeError`。
- 升级到 0.4.0 后，Shell 任务首次改用自己的产物目录。旧版生成的 `<工作目录>/artifacts/runN` 保留原位。若后续脚本曾硬编码旧路径，请改用该接口的返回值。脚本自行指定的输出路径不受影响。
- 在 Pyruns 任务外调用时，默认使用 `<当前工作目录>/artifacts/run1`。

已取得的路径不会自动跟随任务改名。

示例：

```python
import os
import pyruns

artifact_dir = pyruns.artifact_dir()
metrics_path = os.path.join(artifact_dir, "metrics.json")
with open(metrics_path, "w", encoding="utf-8") as f:
    f.write("{}")
```

## Web API 概览

这些接口是本机 Web UI 的内部控制面，不是公开远程 API。服务只监听 loopback；每次
`pyr ui` 启动会生成随机令牌，首个 tokenized URL 请求将其交换为 `HttpOnly`、
`SameSite=Strict` 的持久会话 cookie。该会话会在使用时续期，并在同一主机、端口和
工作区的 UI 更新或重启后继续有效。所有 `/api` HTTP 与 WebSocket 请求都必须携带该
会话。请求体、分页、批量任务数、环境变量数和日志读取量都有硬上限。

主入口：

- `GET /api/workspace`
- `POST /api/workspace/run-root`
- `POST /api/workspace/shell`

### Workspace

#### `GET /api/workspace`

返回当前工作区：

```json
{
  "run_root": ".../_pyruns_/main",
  "script_name": "main",
  "script_path": "D:/project/main.py",
  "workspace_kind": "script",
  "workspace_ready": true
}
```

#### `POST /api/workspace/shell`

切换并初始化 shell workspace。

返回：

```json
{
  "run_root": ".../_pyruns_/_shell_",
  "script_name": "_shell_",
  "script_path": "",
  "workspace_kind": "shell"
}
```

### Generator

#### `POST /api/generator/preview`

脚本工作区：

- `mode = "form"`：做 batch 预览
- `mode = "yaml"`：预览单任务

shell 工作区：

- `mode = "shell"`：预览单个 shell 任务

#### `POST /api/generator/create`

请求体字段：

- `name_prefix`
- `mode`
- `yaml_text`
- `shell_text`
- `template_value`
- `append_timestamp`

返回中包含：

- `count`
- `items`
- `task_kind`

### Tasks

#### `GET /api/results`

按任务分页，`offset` 和 `limit` 以任务计。响应中的 `items` 按运行轮次展开，用 `next` 获取下一页，达到 `total` 后停止。每行含任务名 `task`、轮次 `run`、状态 `status`、开始时间、耗时、`record`、`checkpoints` 和 `warnings`。查询 `?brief=true` 只返回每项任务的当前状态、轮次、名称和提醒。两者都不加载外部曲线或日志。

#### `GET /api/tasks/{task_name}/runs/{run_index}/tracks`

从 1 开始指定运行轮次，首次不传 `cursor`。后续传回上次响应的 `cursor`，按指标追加 `series`。收到 `reset=true` 时先清空旧数据，`more=true` 时继续读取。请求 `timed=true` 可取各指标的实际采样时间 `times`，单位为 Unix 微秒。缺少旧数据的采样时间时可能没有对应键，混合历史里的空时间为 `null`。切换到时间轴时要从第一页重新读取。

在相同 URL 后加 `.csv` 下载单轮完整曲线。导出以请求开始读取时已提交的数据为准，不受图表缩放或平滑影响。


#### `GET /api/tasks`

分页获取任务列表。

首次加载后，`refresh=true` 复用工作区共享的刷新结果，完整校验最短间隔为 4 秒；`refresh=false` 使用当前任务快照。实时订阅约每秒校对活动任务，每 4 秒发现任务目录，每 30 秒校对历史任务内容；已知变更按任务失效并及时校对。并发刷新合并，间隔从扫描完成后计算；手动刷新可传 `force_refresh=true` 立即完整校验。

#### `GET /api/tasks/{task_name}`

获取单个任务详情。`summary=true` 仅获取任务摘要，不加载历史曲线；适用于只需状态的轮询。默认返回完整详情，`refresh=false` 可复用当前任务快照。

任务摘要和详情中的 `task_identity` 是不透明的任务身份；编辑客户端应在载入草稿时保留它。

#### `GET /api/tasks/{task_name}/runs/{run_index}/input`

按需读取一次运行在启动前保存的输入。返回 `schema_version: 1`、任务名、运行编号和 `input`。新 Shell 运行以及其他缺少快照的运行返回 `input: null`。不存在的任务或运行返回 404。普通任务列表不附带历史正文。

#### `GET /api/tasks/{task_name}/runs/{run_index}/diff?other_run=RUN`

比较同一任务的两次历史输入，返回 `schema_version: 1`、`available`、`equal`、`changed_fields` 和 unified diff。缺少快照时 `available=false`、`equal=null`；不读取曲线数据。

`equal` 和 `changed_fields` 始终比较完整输入，保留 JSON 类型差异。diff 使用按行 Myers 算法和计算预算，复杂文本可能显示较大的改动块。
展示最多 256 KiB 或 4000 行；`truncated=true` 表示仅返回部分 diff，不能作为完整补丁使用。
完整输入可通过上面的 `/input` 接口或 `pyr show TASK@RUN --json` 获取。

#### `GET /api/tasks/{task_name}/runs/{run_index}/compare?other_run=RUN&other_task=TASK`

比较同一工作区中任意两次运行。`other_task` 省略时使用当前任务；`other_run` 指定基准运行。
返回 `schema_version: 1`、基准 `left`、当前 `right` 和 `input_diff`。两侧包含运行引用、状态、
起止时间、耗时、退出码、汇总记录 `record`、Git 来源 `source_state`、运行环境 `environment`
和输入是否存在的 `input_available`。

`metric_rows` 提供汇总指标的两侧显示文本、`changed` 和字符串差值 `delta`（不可计算时为 `null`），
避免浏览器舍入大整数后误判相同；原始 `record` 字段保留。

缺少输入快照不影响其余信息比较；不存在的任务或运行返回 404。只读取运行元数据与所选输入，
不读取训练曲线；两侧分别取得快照，正在运行的指标可能继续变化。

#### `POST /api/tasks/{task_name}/run`

运行单个任务。

#### `POST /api/tasks/{task_name}/cancel`

停止单个任务。

#### `POST /api/tasks/{task_name}/pin`

pin / unpin 任务。

#### `PATCH /api/tasks/{task_name}/notes`

更新 notes。请求必须同时提交编辑时读到的 `expected_notes`：

```json
{
  "notes": "needs review",
  "expected_notes": ""
}
```

任务详情的 `notes` 包含手写文本和脚本段落。`record_notes_start` 是手写文本的 Unicode 码点数，值为 0 表示只有脚本记录，缺失或为 null 时保留全部原文作为手写文本。网页只提交手写部分的 `expected_notes` 和 `notes`。服务端保留已有脚本记录及编辑期间追加的消息。直接使用 API 的客户端也应只提交手写部分，提交全文可能会改动已经读到的脚本记录。

网页保存时一并提交任务详情里的 `notes_revision` 作为 `expected_notes_revision`（首次为 `""`），并为本次编辑生成 `save_id`。API 客户端重试同一次保存时应复用这两个值，新编辑使用新的 `save_id`。脚本追加不改变手动编辑版本。如果其他用户修改了笔记，即使文字被改回原样，携带旧版本的请求也会收到 `409 Conflict`。这两个字段对旧客户端可选。

Notes 和 Env 更新还应提交草稿载入时的 `expected_task_identity`（来自 `task_identity`）。
原任务改名、移走后即使出现同名新任务且字段值相同，也会返回 `409`，避免写错对象。
该字段对旧客户端可选；新版 Web UI 自动携带。

#### `PATCH /api/tasks/{task_name}/env`

更新任务环境变量。请求必须同时提交编辑时读到的完整 `expected_env`：

```json
{
  "env": {"CUDA_VISIBLE_DEVICES": "0"},
  "expected_env": {}
}
```

如果环境变量已被其他客户端修改，接口返回 `409 Conflict` 且保留磁盘上的新内容。

#### `POST /api/tasks/{task_name}/rename`

重命名任务。操作期间若目录身份或操作归属发生变化，会中止并保留其他任务的目录和元数据。

如果失败回滚时原路径已被占用，或重命名后的目录已被替换、接管，接口返回 `400`，错误包含 `rollback incomplete`。此时请先核对原路径和目标路径中的任务，再决定后续操作。

### Logs

#### `GET /api/tasks/{task_name}/logs`

读取某个日志文件的历史内容。

`tail_lines=0` 只取得当前文件末尾游标，不读取正文。`log_identity` 与 `offset` 可用于安全续读；文件替换或截断时返回 `reset`。

#### `GET /api/tasks/{task_name}/logs/download`

通过 `log_file_name` 指定完整原始日志，可附带 `log_identity` 和 `expected_workspace` 防止下载到已替换的文件或其他工作区；不匹配返回 `409`。与其他 API 一样需要有效 UI 会话。

响应以 `任务名--日志名` 下载，包含 `X-Pyruns-Log-Identity`，按打开时文件大小分块读取；下载期间追加的输出不包含在本次文件中。使用已经校验的普通文件句柄，不支持 Range 续传（`Accept-Ranges: none`）。

#### `WS /api/tasks/{task_name}/logs/stream`

订阅日志增量。

成功读取日志状态后发送 `ready`；正常静默时发送健康 `heartbeat`。连续读取失败发送带 `detail` 的 `error`，随后以 `1013` 关闭，客户端可退避重连并使用增量 HTTP 读取。`chunk` 和 `reset` 含续读所需的 `offset`、`log_identity` 和 `log_file_name`。

消息示例：

```json
{
  "type": "chunk",
  "task_name": "task_001",
  "content": "epoch 1 done\n"
}
```

### Launcher

- `GET /api/launcher/scripts`
- `GET /api/launcher/configs`
- `GET /api/launcher/workspaces`
- `POST /api/launcher/open`
- `POST /api/launcher/pick-script`

用于启动器中的脚本发现、配置发现和工作区打开。
