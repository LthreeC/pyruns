"""Create a fresh set of Shell tasks and verify their saved results through the CLI."""

import argparse
import inspect
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys

import pyruns as pyr


HERE = Path(__file__).resolve().parent


def cli(*args: str, capture: bool = False) -> str:
    # Run the CLI and the saved "python" commands in the environment of this script.
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    result = subprocess.run(
        [sys.executable, "-m", "pyruns.cli.app", "-w", "shell", *args],
        cwd=HERE, env=env, stdout=subprocess.PIPE if capture else None, encoding="utf-8",
    )
    if result.returncode:
        if result.stdout:
            print(result.stdout[-1500:], file=sys.stderr)
        raise SystemExit(f"pyr -w shell {args[0]} failed with exit code {result.returncode}")
    return result.stdout or ""


def check(ok: bool, message: str) -> None:
    if not ok:
        raise SystemExit("Check failed: " + message)


def read_run(name: str, index: int = 1) -> dict:
    ref = f"{name}@{index}"
    task = json.loads(cli("show", ref, "--json", capture=True))
    run = task["selected_run"]
    check(run["status"] == "completed" and run["exit_code"] == 0, f"{ref} did not complete")
    check(bool(run["log"]) and Path(run["log"]).is_file(), f"{ref} missing log")
    print(f"  {ref}  {run['log']}", flush=True)
    return task


def main(live: bool) -> None:
    check("title" in inspect.signature(pyr.track).parameters,
          "Install the current checkout with python -m pip install -e . from the repository root.")
    tag = secrets.token_hex(3)
    print(f"Shell workspace: {HERE}\nFilter tasks by {tag}", flush=True)
    for seed in (42, 7, 21):
        sparse = seed == 21
        key = "cost" if sparse else "loss"
        script = "train_cost.py" if sparse else "train.py"
        name = f"{key}-{seed}-{tag}"
        delay = 0.05 if live and seed == 42 else 0
        cli("exec", "-n", name, "-c", f"python -u {script} --seed {seed} --delay {delay}", capture=not live)
        run = read_run(name)["selected_run"]
        data, record = run["track"], run["record"]
        stride = 2 if sparse else 1
        check(data["step"] == list(range(stride, 481, stride)) and len(data[key]) == 480 // stride, name)
        check(data["val_step"] == list(range(5 * stride, 481, 5 * stride))
              and len(data[f"val_{key}"]) == len(data["val_accuracy"]) == 96 // stride, f"{name} validation")
        check(run["track_titles"][key] == "Training loss" and "title" not in data, f"{name} titles")
        check(record["seed"] == seed and record["best_accuracy"] == max(data["val_accuracy"])
              and record["final_loss"] == round(data[key][-1], 6), f"{name} summary")
        if not sparse:
            checkpoint, = run["checkpoints"]
            saved = json.loads(Path(checkpoint["path"]).read_text(encoding="utf-8"))
            check(saved["step"] == checkpoint["metrics"]["step"] and len(saved["weights"]) == 3, "model")
            check(checkpoint["metrics"]["best_accuracy"] == record["best_accuracy"], "best accuracy")
        check(not run["metric_warnings"], "unexpected metric warnings")

    name = f"history-{tag}"
    cli("exec", "-n", name, "-c", "python -u history.py", capture=True)
    run = read_run(name)["selected_run"]
    data = run["track"]
    check(data["step"] == list(range(1, 20001)) and len(data["loss"]) == 20000, f"{name} batches")
    check(run["track_titles"]["loss"] == "Loss history", f"{name} title")
    check(data["loss"][12344] == 4 and data["elapsed_seconds"][12344] == 1234.5, f"{name} spike")

    name = f"notes-{tag}"
    cli("exec", "-n", name, "-c", f"python -u notes.py --delay {8 if live else 0}", capture=not live)
    cli("run", name, capture=not live)
    for index in (1, 2):
        task = read_run(name, index)
        check(task["notes"].count(f"[Run #{index}]\n") == 5, f"{name}@{index} messages")
        record = task["selected_run"]["record"]
        check(record["last_accuracy"] == 0.88 and record["best_accuracy"] == 0.92
              and record["samples"] == 100, f"{name}@{index} summary")
    print(f"PASS: 5 tasks, 6 runs. Open pyr ui shell in {HERE} and search for {tag}.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Slow down loss-42 and notes for live UI testing")
    main(parser.parse_args().live)
