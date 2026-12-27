# 配置说明

项目设置由各工作区共享。每个工作区管理自己的任务，同一个任务重跑时按编号保存历史。查找日志、笔记和曲线可直接看[工作区目录结构](#layout)。

![任务详情与配置语义示意](https://raw.githubusercontent.com/LthreeC/pyruns/main/docs/assets/task_info.png)

Pyruns 支持 OmegaConf 2.3 和 2.4，均保留 Pyruns 的批量范围、科学计数法和未解析插值语义。
OmegaConf 2.4 会拒绝同一映射中同时出现整数键 `1` 和字符串键 `"1"`；请为它们使用不重复的名称。
2.4 的 YAML 别名展开限制也会保留，具体变化见 [上游升级说明](https://omegaconf.cli.dev/docs/migration/2.4)。

## 1. 两个最重要的概念

### `workspace_kind`

表示当前打开的工作区是什么：

- `script`
- `shell`

### `task_kind`

表示任务实际保存和执行的内容是什么：

- `python`
- `shell`

这两个概念不要混淆：

- `workspace_kind` 影响页面能力和默认编辑模式
- `task_kind` 影响任务文件结构和执行方式

## 2. 工作区目录结构 {#layout}

一个项目共用一个 `_pyruns_/`。普通命令、现成脚本和 `python train.py` 都能直接用 Shell 工作区。需要从 YAML 生成一批参数组合时，再初始化 Python 配置工作区。两种工作区可以并存。

```text
<project>/_pyruns_/
├── _pyruns_settings.yaml          项目设置
├── _shell_/                       pyr exec 自动创建
│   ├── script_info.json           工作区信息
│   └── tasks/
│       └── demo/
│           ├── config.sh          保存的命令或脚本正文
│           ├── task_info.json     状态、历史、笔记和指标
│           ├── task_info.json.revisions/
│           ├── artifacts/         调用 artifact_dir() 时创建
│           │   └── run1/
│           └── run_logs/
│               ├── run1.log
│               └── run2.log       重跑后新增
└── train/                         pyr init train.py
    ├── script_info.json           入口脚本信息
    ├── config_default.yaml        默认配置
    └── tasks/
        └── baseline/
            ├── config.yaml        当前任务配置
            ├── task_info.json
            ├── task_info.json.revisions/
            └── run_logs/
                ├── run1.log
                └── run1.input.json
```

- 默认新任务放在 `tasks/`。设置 `task_storage: local` 后，新任务放在同级的 `tasks-<主机名>-<设备摘要>/`。已有任务重跑仍用原目录。软删除的任务移到所属任务根目录的 `.trash/`。
- 用 `pyr -w shell show demo@1 --json` 查看实际位置。`directory` 是任务目录，`payload` 是当前脚本或配置的路径，`selected_run.log` 是指定轮次的日志路径。脚本和 agent 可以直接读取这些字段。
- Shell 根据解释器保存 `config.sh`、`config.ps1` 或 `config.cmd` 其中一个。`--stdin` 保存收到的正文。`-c "bash train.sh"` 保存这条调用，重跑时再读取外部的 `train.sh`。

## 3. 任务目录里的数据

| 要查的内容 | 保存位置和读取方式 |
| --- | --- |
| 手写笔记、`record("结论", score)` | `task_info.json` 的 `notes` 包含跨轮次文本。网页的「我的笔记」和「脚本记录」分区显示。 |
| `record(seed=42, score=0.93)` | 按轮次保存在 `task_info.json` 的 `records`。用 `show TASK@N --json` 读取 `selected_run.record`。 |
| `track(step=step, loss=loss)` | 少量点放在 `task_info.json`，曲线较大时自动转存到 `tracks.sqlite3`。统一读取 `selected_run.track` 和 `selected_run.track_titles`。 |
| 日志 | 每次执行写 `run_logs/runN.log`。排队、失败或取消时还可能出现 `queue.log`、`error.log`。 |
| 运行输入 | Python 配置任务启动时写 `run_logs/runN.input.json`，可用 `selected_run.input` 读取当轮配置和启动参数。新 Shell 任务此字段为 `null`。 |
| 模型、图片等产物 | `pyr.artifact_dir()` 在当前任务目录下创建 `artifacts/runN/`。从 0.4.0 起，Shell 和 Python 配置任务都按任务和轮次隔离产物。旧版写到工作目录的文件保留原位。 |

### 内部恢复文件

`task_info.json.revisions/` 通常只有一个当前版本标记、一个 Git 忽略文件和最近一次退出回执 `last-result.json`。UI 保存备注和运行器写退出码同时发生时，后提交的一方据此重读并合并修改。编辑项目设置也可能产生 `_pyruns_settings.yaml.revisions/`。请保留这些目录。

任务结束时先临时保存 `.run-result-<摘要>.json`。确认 `task_info.json` 已写入本轮结果后，回执移至 `task_info.json.revisions/last-result.json`，替换上一份。写入异常时原文件留待恢复。查看任务和升级不会批量删除旧回执。

## 4. `script_info.json`

### Script Workspace 示例

```json
{
  "workspace_kind": "script",
  "script_name": "train",
  "script_path": "D:/project/train.py"
}
```

### Shell Workspace 示例

```json
{
  "workspace_kind": "shell",
  "script_name": "_shell_",
  "script_path": ""
}
```

## 5. `task_info.json`

无论是 Python 任务还是 shell 任务，都会保留统一的生命周期元信息。

典型字段如下：

```json
{
  "name": "task_001",
  "status": "pending",
  "progress": 0.0,
  "created_at": "2026-03-19_12-00-00",
  "task_kind": "python",
  "config_file": "config.yaml",
  "start_times": [],
  "finish_times": [],
  "pids": [],
  "records": [],
  "tracks": []
}
```

对于 shell 任务：

```json
{
  "task_kind": "shell",
  "config_file": "config.ps1"
}
```

`config_file` 也可能是 `config.cmd` 或 `config.sh`，取决于 shell runtime。

较大的 `track()` 历史保存在同目录的 `tracks.sqlite3`。此时 `task_info.json`
包含内部 `track_store` 版本和代次指针，`tracks` 只保留运行槽位。读取完整曲线请使用
`pyruns.load_task_info(task_dir)` 或 CLI `show`，不要仅解析 JSON 的 `tracks` 字段。
`records` 和生命周期字段继续存放在 JSON 中，16 MiB 元数据上限不再包含外置曲线。

备份和移动任务时应包含整个任务目录。为得到一致的备份，应先停止该任务及其写入进程。
数据库使用 SQLite 回滚日志和完整同步；任务重命名、移入回收站、恢复时会随目录移动。
已迁移的工作区需要使用 0.3.9 或更新版本读取曲线。

## 6. `_pyruns_settings.yaml`

位置：

```text
<project>/_pyruns_/_pyruns_settings.yaml
```

当前默认模板大致包含这些键：

```yaml
ui_port: 8099
header_refresh_interval: 3

monitor_chunk_size: 50000      # bytes per incremental log response
monitor_scrollback: 10000      # retained terminal rows and expanded history
monitor_log_activity_seconds: 90
nfs_log_spool: auto
monitor_sidebar_width_pct: 14

log_enabled: false
log_level: INFO

shell_mode: follow
shell_executable: ""

python_executable: ""
conda_env: ""
conda_executable: conda
global_env: {}

# GPU Queue defaults
gpu_scheduler_enabled: false
gpu_scheduler_task_mode: single
gpu_scheduler_selection_mode: auto
gpu_scheduler_gpus_per_task: 1
gpu_scheduler_device_ids: []
gpu_scheduler_min_free_memory_gb: 8
gpu_scheduler_min_idle_pct: 70
gpu_scheduler_stable_seconds: 15
gpu_scheduler_max_wait_seconds: 172800
gpu_scheduler_respect_cuda_visible_devices: true
gpu_scheduler_require_same_gpu_model: false
```

网页启动任务时，先继承 `pyr ui` 的进程环境，再依次应用 Runtime 的 `global_env` 和 Details 中的任务 Env。启用 GPU 队列后，本轮分配的 `CUDA_VISIBLE_DEVICES` 随启动环境传入脚本。脚本里的显式赋值在执行到该行时生效。

Env 编辑器支持 `KEY=value`、`export KEY=value`、单双引号和注释，变量值按字面保存。需要 Bash 默认值时，把 `export CUDA_VISIBLE_DEVICES="${CUDA_VISIBLE_DEVICES-4}"` 写在脚本里。只有外层完全未设置该变量时才使用 `4`，显式空值会保留。

直接使用 CLI 时，基础值来自调用终端。`pyr exec` 可用 `-e` 或 `--env-file` 覆盖同名变量。`pyr run` 重跑时应用该任务已保存的 Env。两者随后执行脚本。网页 Runtime 的 `global_env` 只用于网页启动的任务。

## 7. 重点配置项

### `header_refresh_interval`

- 控制 Dashboard/Header 的轮询刷新频率
- 单位秒
- 最小值实际会被钳制到 `1`

### `monitor_sidebar_width_pct`

- 控制 Monitor 左侧任务栏宽度百分比
- 当前前端直接按百分比使用
- 默认值现在是 `14`
- 不再额外做最小值 / 最大值限制

Manager 的并发数不是持久设置。CLI 在每次批量运行时用 `run -j/--jobs`
明确选择；Web UI 则在当次批量运行面板中填写 Workers。这样配置文件不会保留
一个与实际操作不一致的隐式并发策略。

### NFS 任务日志与 Monitor 活动条

在项目中执行 `pyr config path` 可查看生效的 YAML 路径。已有配置可以直接添加上面两个键。

- `nfs_log_spool: auto` 保留 Linux NFS 上的后台日志复制。启动前依次检查节点的 `TMPDIR`、`/var/tmp`、`/tmp`。暂存目录须位于节点本地、至少有 64 MiB 可用，并能实际创建和写入文件。候选位置都不可用时，新任务直接写入自己的 `run_logs/runN.log`。
- `nfs_log_spool: workspace` 让新任务直接写工作区，适合共享盘空间充足、节点系统盘紧张的环境。也可以填一个已存在的节点本地绝对路径，例如 `/scratch/ywl`，让运行器优先使用这块盘暂存，失败时直接写工作区。直接写入时，共享盘写入变慢可能使高输出量的任务等待。空间检查只在启动时执行，长任务应按预期日志总量选择磁盘。
- 后台复制只向共享日志写入新增字节。本地保留本轮的完整日志，共享文件写完并刷盘成功后自动清理。如果结束时等待 2 秒仍未确认，运行器会记录保留路径，供取回尚未传完的输出。多个并发任务的本地日志占用会相加。
- 供子进程导入的 Pyruns 副本使用启动进程的临时目录。NFS 任务遇到临时盘空间或配额不足时会尝试 Linux 的 `/dev/shm`。训练脚本的 checkpoint、Conda 和其他工具各自使用的临时目录由它们的配置决定。
- `monitor_log_activity_seconds: 90` 表示日志变化后活动条保持可见的秒数。设为 `0` 可关闭活动条及其专用轮询。编辑 YAML 后重新打开工作区或重启 UI 以载入显示设置。

### `shell_mode`

可选值：

- `follow`
- `custom`

语义：

- `follow`：默认，跟随调用 `pyr` 或启动 Web UI 时的当前终端
- `custom`：显式指定 `shell_executable`

### `shell_executable`

只有在 `shell_mode: custom` 时才会生效。

### GPU 队列

网页 GPU 队列的项目默认规则保存在项目的 `_pyruns_settings.yaml` 中，使用已有的 `gpu_scheduler_*` 键。任务卡片可以在 Manager → Details → GPU Queue 中单独覆盖它。

| 设置 | 作用与单位 |
| --- | --- |
| `gpu_scheduler_enabled` | `true` 时，后续从 UI 提交的任务等待 GPU；`false` 时直接按普通运行流程提交 |
| `gpu_scheduler_task_mode` / `gpu_scheduler_gpus_per_task` | 内部兼容字段；UI 用 `GPUs required` 统一表达一次任务需要的卡数 |
| `gpu_scheduler_selection_mode` / `gpu_scheduler_device_ids` | `auto` 自动选择，或 `specified` 配置固定的物理 GPU 编号列表 |
| `gpu_scheduler_min_free_memory_gb` | 每卡最低空闲显存，单位 GiB，默认 8 |
| `gpu_scheduler_min_idle_pct` | 每卡最低空闲率，单位百分比，默认 70；空闲率为 `100 - GPU utilization` |
| `gpu_scheduler_stable_seconds` | 连续达标时间，单位秒，默认 15；0 表示立即启动 |
| `gpu_scheduler_max_wait_seconds` | 最长排队时间，单位秒，默认 172800（48 小时）；0 表示不限时 |
| `gpu_scheduler_respect_cuda_visible_devices` | 是否尊重任务的 `CUDA_VISIBLE_DEVICES`，默认开启 |
| `gpu_scheduler_require_same_gpu_model` | 多 GPU 任务是否要求同型号，默认关闭 |

UI 保存后只影响之后从 UI 提交且选择「继承项目默认」的任务，不回溯修改已排队或运行中的任务，也不替 CLI 的一次性 `--gpu-queue` 规则。任务级规则保存在任务目录的 `task_info.json` 的 `gpu_queue` 字段中。`null` 或缺少该字段表示继承项目默认，`off` 表示该任务关闭队列，规范化的五段规则表示该任务的默认规则。

GPU Queue 的运行优先级是：本次 CLI `--gpu-queue` 覆盖 > 当前任务已保存的 GPU Queue 默认 > Web Runtime 项目默认 > 关闭。网页提交选择「继承项目默认」时使用项目规则，CLI 进程不会读取 Web Runtime 项目默认。普通环境变量仍按脚本或命令显式赋值 > Details Env > Runtime `global_env` > 启动 Pyruns 进程环境处理。Details Env 中的 `CUDA_VISIBLE_DEVICES` 先限制 GPU Queue 的候选范围，队列选中的卡只注入当前尝试；脚本随后显式赋值时仍按脚本语义生效。调度结果同时注入 `PYRUNS_ASSIGNED_GPUS`，不会改写任务保存的 Env。

旧配置中的利用率上限会迁移为空闲率下限；UI 不再显示 `tasks per GPU` 或 `GPU per task` 两个容易混淆的独立字段。

## 8. shell 任务执行约束

当前 shell 任务的执行规则非常明确：

- 任务正文直接来自 `config_file` 指向的 shell payload 文件
- 不读取 `config.yaml`
- 不注入 `__PYRUNS_CONFIG__`
- 继续继承当前 Python 进程环境

这意味着 shell 任务更接近：

> “在调用 `pyr` 或启动 Web UI 的那个终端里，再执行一次同样的命令文本”

### Windows

- 默认跟随 PowerShell 或 cmd
- 会用原生 wrapper 把 `config.ps1` 或 `config.cmd` 内容交给对应终端执行
- 后台 runner 和任务进程不会创建额外控制台窗口
- 不做 bash 语法模拟

### Linux / macOS

- 默认跟随当前 shell
- 直接按当前 shell 语义执行

## 9. Python 任务执行约束

Python 任务仍然是脚本工作区的主链路：

- 每个任务有自己的 `config.yaml`
- executor 会注入 `__PYRUNS_CONFIG__`
- `pyruns.load()` / `pyruns.read()` 读取的是该任务自己的配置文件

## 10. 搜索与过滤

Manager 和 Monitor 使用相同的搜索设置，交互和默认值参考 VS Code。

语义是：

- 默认按连续文本搜索，不区分大小写；字段默认 `All fields`，也可单独选择任务名、Notes、Env 或 Logs；Python 工作区额外显示 `Config`，Shell 工作区额外显示 `Shell script`
- `Config` 搜索解析后的配置键和值，嵌套字段显示为 `model.name: value`，空字典、`null`、布尔值和列表均可搜索；不搜索 YAML 注释和排版。`Shell script` 搜索 Shell 任务的脚本内容；不检索 Python 源代码
- `Env` 搜索任务自身设置的环境变量键和值（`KEY=value`），不包含服务器进程继承的环境或工作区全局 Env
- `Logs` 检索 `run_logs` 中完整的 `run*.log`、`error.log` 和 `queue.log`；选择其他单独字段时不会扫描日志
- `Aa` 区分大小写、`ab` 全词匹配、`.*` 正则表达式可以组合使用，并与字段选择组合；搜索框内支持 `Alt+C`、`Alt+W`、`Alt+R` 切换
- 结果按任务、字段或日志文件分组，显示匹配片段与高亮；日志结果附带行号，点击后按需读取附近内容

全局搜索直接读取磁盘日志，不受 Monitor 终端的 4 MB 加载上限或滚动缓冲区限制。终端内的 Ctrl+F 只查已加载的终端内容。

普通文本按原样匹配，保留空格和换行，默认不区分大小写。`Enter` 立即搜索，`Shift+Enter` 插入换行，也可以粘贴多行文本。多行查询匹配同一字段或同一个日志文件内的连续文本，不会把不同字段、不同历史日志拼接起来。普通文本和全词搜索使用 Unicode 单字符大小写折叠，`ß` 不会被展开为 `ss`。

正则支持分组、或条件及前后查找；实际换行及未转义的 `\n`、`\r`、`\W` 会启用多行搜索。全词模式参考 VS Code 的模式边界处理：在模式首尾为 ASCII 字母、数字或下划线时添加词边界。元数据使用 Python `regex`，完整日志使用 ripgrep，并在需要时启用 PCRE2。高级语法仍受引擎差异影响，例如日志不支持无限长度后向查找，字符类和后向查找内的换行也不会自动改写为 CRLF。

日志按原始 UTF-8 内容搜索，ANSI 颜色转义仅从预览中移除。无效表达式、读取失败或超出搜索处理限制会显示错误；单条匹配日志产生的 JSON 结果上限为 16 MiB，这不是整个日志文件的大小上限。

搜索框旁的筛选按钮用于选择字段和匹配方式。持久设置集中在侧栏底部的 `Preferences`，可按 `Ctrl/Cmd+,` 打开，也可从筛选面板的 `Search preferences…` 进入。外观与搜索设置自动保存在当前浏览器，Manager 与 Monitor 共用；输入延迟和匹配上限位于默认折叠的 `Advanced search`：

| 设置 | 默认值 | 作用 |
| --- | --- | --- |
| Search as you type | 开启 | 输入后自动搜索；关闭后按 Enter 搜索 |
| Typing delay (ms) | 300 | 连续输入结束后等待的毫秒数 |
| Match limit | 20,000 | 全部所选字段合计的匹配上限；留空表示不限制 |

两页均支持 `Ctrl/Cmd+Shift+F` 聚焦搜索，以及在输入首行/末行用 `↑`/`↓` 复用历史查询。最近 100 条非空查询去重后保存在浏览器本地，保留原始空格和换行；自动搜索的历史等待 2 秒再记录，按 Enter 则立即记录。`Preferences` 中的 `Clear search history` 可清空历史，`Reset search settings` 恢复上表默认值。

结果分批显示。达到匹配上限后会停止扫描并提示“可能还有结果”，可选择不限制数量重新搜索；此时任务总数仅代表已找到的任务。单个任务的预览数量另有限制，匹配计数可以大于预览数量。取消会停止当前搜索并保留已返回的结果。

搜索期间不再定时重扫当前查询；任务变化或日志追加后，可手动刷新搜索结果。Monitor 选中任务的状态和日志仍会正常更新。大日志首次搜索仍需读取文件；未变化日志可以复用缓存，但目录枚举和文件信息检查仍有开销，NFS 的实际速度取决于服务端与网络。

如果你要补一张“配置是怎么落到任务里的”展示图，最值得补的是：

- `Info` 与 Run History 详情面板截图
- `Config` 中的 `config.yaml` / shell payload 截图
- `Env` 面板截图
