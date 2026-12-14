# Pyruns Examples

These examples are intentionally small and quick to run. They cover the main
ways a research project usually connects to Pyruns.

## 1_argparse_script

Basic `argparse` extraction. Start with:

```bash
pyr ui examples/1_argparse_script/main.py
```

## 2_pyruns_config

Scripts that read task YAML through `pyruns.load()`.

```bash
pyr init examples/2_pyruns_config/main1.py --config examples/2_pyruns_config/config1.yaml
pyr -w main1 run --config examples/2_pyruns_config/config1.yaml -n config1
```

## 3_hydra_script

Hydra is best launched from shell workspace tasks, because Hydra owns its own
CLI override grammar and output directory behavior.

Install the example dependencies before running this folder:

```bash
pip install "pyruns[examples]"
```

```bash
cd examples/3_hydra_script
pyr init
pyr exec -n hydra-smoke -c "python train.py model=small_net optimizer=adam train.epochs=2"
```

## 4_advanced_argparse

Advanced `argparse` coverage: positional args, `nargs`, append flags,
`BooleanOptionalAction`, `store_true`, `store_false`, negative defaults,
choices, `count`, and a small `artifacts/runN/summary.json` output.

```bash
pyr init examples/4_advanced_argparse/main.py --config examples/4_advanced_argparse/configs/quick.yaml
pyr -w main run --config examples/4_advanced_argparse/configs/quick.yaml -n quick
```

## 5_pyruns_load_nested

Nested YAML configs with metrics written by `pyruns.record()` and time series
written by `pyruns.track()`. The folder also includes an optional
`accelerate_train.py` example where training parameters come from nested YAML
and multi-GPU launch controls stay in environment variables.

```bash
pyr init examples/5_pyruns_load_nested/train.py --config examples/5_pyruns_load_nested/configs/base.yaml
pyr -w train run --config examples/5_pyruns_load_nested/configs/base.yaml -n base
```

## 6_shell_workspace

Copyable shell payloads for Bash, PowerShell, and cmd. This is useful when you
want Pyruns to manage commands rather than a single Python entrypoint.

```bash
cd examples/6_shell_workspace
pyr init
pyr exec -n bash-example -c "bash ./payloads/bash_or_wsl.sh"
```

## 7_multi_script_project

A small project with multiple entrypoints and config files, intended for the
launcher flow:

```bash
cd examples/7_multi_script_project
pyr ui
```

## 8_live_metrics

To give each phase its own keys inside one task, see [groups.py](8_live_metrics/groups.py).
Run `pyr exec -n groups -c "python groups.py"` from that directory or use [groups.yaml](8_live_metrics/groups.yaml).
The [training example](8_live_metrics/train.py) also links its best weights to the corresponding step and score.

For a complete comparison in one Shell workspace, start from the repository
root with the current checkout installed. Run the following commands.

```bash
cd examples/8_live_metrics
python run_examples.py
pyr ui shell
```

The [runner](8_live_metrics/run_examples.py) verifies five CPU tasks and six runs
through the CLI. Search for the printed suffix to find both training seeds,
the [sparse cost curve](8_live_metrics/train_cost.py), [two runs of notes](8_live_metrics/notes.py)
and a [20,000-point history](8_live_metrics/history.py) with a spike at step 12,345.
Use `python run_examples.py --live` in another terminal with the UI open to edit
notes during a run and watch the first chart grow. See the
[中文操作指南](8_live_metrics/README.md) for the expected values and YAML files.

### Run one classifier

Train a small classifier on synthetic data using only the CPU. Choose one way to
start it. Python and Shell keep separate task lists.

- **Python UI** — Select [train.py](8_live_metrics/train.py), then choose
  [demo.yaml](8_live_metrics/demo.yaml) or **Open without config**. Both start
  with the same defaults. Pyruns can read them from the script's `argparse`
  arguments. In **Generator**, click **Generate Tasks**, then **Run** in **Manager**.
- **Shell UI** — Open the `examples/8_live_metrics` folder, enter
  `python -u train.py` in **Generator** and click **Create & Run**.
  To save it for later, choose **Create Shell Task** instead. No YAML is needed.
- **Terminal** — Start a background Shell task from the repository root with
  the commands below.

```bash
cd examples/8_live_metrics
pyr exec -d -n classifier -c "python -u train.py"
pyr ui shell
```

The training loop calls `pyr.track()` directly. Pyruns batches writes automatically.
A title such as `pyr.track(step=step, loss=loss, title="Training loss")`
sets the default chart name. The example passes a title dictionary at the
first training step and again at the first validation step to name each group
of metrics once. Use `pyr.record()` for messages and the final summary.

In **Monitor**, select the task and open **Charts**. Try `loss`, `val_accuracy`,
`val_loss` and `learning_rate`. Task details group messages by run under **Notes → Script records**. Edit **My notes** separately. Find
summary fields under **Info → Run History**. For the terminal example, run
`pyr -w shell show classifier@1 --json` from the example folder to inspect the data.

To compare three seeds, run these commands from `examples/8_live_metrics`.

```bash
pyr exec -n seed-42 -c "python -u train.py --seed 42 --delay 0"
pyr exec -n seed-21 -c "python -u train.py --seed 21 --delay 0"
pyr exec -n seed-07 -c "python -u train.py --seed 7 --delay 0"
pyr ui shell
```

Open **Monitor → seed-42 → Charts**. Hover over the loss curve to see the
step and loss at that point. In **Compare runs**, click the other two seeds
to add them. Click **Apply** to overlay matching keys, or inspect their results first.
When runs use different names for the same metric, open **Chart settings → Compare metrics** and choose the corresponding key.

- In **Parameters & results**, select **Show differences only** to hide the
  shared step count. Switch **Table** to **Scatter plot** at the top right
  to plot `best_accuracy` against `seed`. In **Parallel coordinates**, add
  `final_loss` if needed and click a run name
  to inspect its values. Both plots use `record()` fields and export as SVG.
- Click **Apply**. Open **Chart settings** on `loss` and adjust smoothing.
  Hover to compare raw and smoothed values. Click a legend entry to hide a run. Drag to zoom in and double-click to reset.
  Switch to **Histogram** to compare the share of loss samples in each bin.
- On the second chart select `val_accuracy` and enable **Mean ± SD at shared
  steps**. Both charts use the same three runs of `track()` data. Save either
  chart as a PNG with its download button.

For a local throughput comparison, install TensorBoard 2.20.0 in a test
environment with Pyruns and run `python benchmark.py --steps 10000 --repeats 3`.
It compares per-call commits, automatic `track()` batching, prepared batches and
TensorBoard. Each step writes three scalars, using one TensorBoard event per step. Timings include the final flush and close. Every value is read
back and checked outside the timed section.
