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
Use `pyr.record()` for notes and the final summary.

In **Monitor**, select the task and open **Charts**. Try `loss`, `val_accuracy`,
`val_loss` and `learning_rate`. Task details show messages in **Notes** and
summary fields under **Info → Run History**. For the terminal example, run
`pyr -w shell show classifier@1 --json` from the example folder to inspect the data.

To compare three seeds, run these commands from `examples/8_live_metrics`.

```bash
pyr exec -n seed-42 -c "python -u train.py --seed 42 --delay 0"
pyr exec -n seed-21 -c "python -u train.py --seed 21 --delay 0"
pyr exec -n seed-07 -c "python -u train.py --seed 7 --delay 0"
pyr ui shell
```

Open **Monitor → seed-42 → Charts**. In **Compare runs**, add the other two
seeds by clicking their rows. Try the following views.

- In **Parameters & results**, select **Show differences only** to hide the
  shared step count. In **Scatter plot**, plot `best_accuracy` against `seed`.
  In **Parallel coordinates**, add `final_loss` if needed and click a run name
  to inspect its values. Both plots use `record()` fields and export as SVG.
- Click **Apply**. Open **Chart settings** on `loss` and adjust smoothing.
  Click a legend entry to hide a run. Drag to zoom in and double-click to reset.
  Switch to **Histogram** to compare the share of loss samples in each bin.
- On the second chart select `val_accuracy` and enable **Mean ± SD at shared
  steps**. Both charts use the same three runs of `track()` data. Save either
  chart as a PNG with its download button.

For a local throughput comparison, install TensorBoard 2.20.0 in a test
environment with Pyruns and run `python benchmark.py --steps 10000 --repeats 3`.
It compares per-call commits, automatic `track()` batching, prepared batches and
TensorBoard. Each step writes three scalars, using one TensorBoard event per step. Timings include the final flush and close. Every value is read
back and checked outside the timed section.
