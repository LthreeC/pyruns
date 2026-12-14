import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from omegaconf import OmegaConf

from pyruns._config import (
    CMD_CONFIG_FILENAME,
    POWERSHELL_CONFIG_FILENAME,
    RECORDS_KEY,
    RUN_LOGS_DIR,
    SHELL_CONFIG_FILENAME,
    TASK_INFO_FILENAME,
    TRACKS_KEY,
)
from pyruns.core.task_generator import TaskGenerator
from pyruns.launcher import bootstrap_shell_workspace, bootstrap_workspace, list_config_candidates, list_script_candidates
from pyruns.utils.batch_utils import count_batch_configs, generate_batch_configs
from pyruns.utils.config_utils import load_yaml
from pyruns.utils.info_io import load_task_info
from pyruns.utils.settings import save_setting_for_root
from pyruns.utils.shell_runtime import _probe_shell_executable
from pyruns.web.runtime import PyrunsRuntime


EXAMPLES_DIR = Path(__file__).resolve().parents[1] / "examples"


def _copy_example(tmp_path: Path, name: str) -> Path:
    target = tmp_path / name
    shutil.copytree(
        EXAMPLES_DIR / name,
        target,
        ignore=shutil.ignore_patterns("_pyruns_", "outputs", "__pycache__"),
    )
    return target


def _wait_for_task(runtime: PyrunsRuntime, task_name: str, timeout: float = 20.0) -> dict:
    deadline = time.time() + timeout
    task = None
    while time.time() < deadline:
        task = runtime.get_task(task_name, refresh=True)
        if task and task.get("status") in {"completed", "failed"}:
            return task
        time.sleep(0.1)
    raise AssertionError(f"Task {task_name!r} did not finish in time; last={task!r}")


def _task_info(task: dict) -> dict:
    info_path = Path(task["dir"]) / TASK_INFO_FILENAME
    return json.loads(info_path.read_text(encoding="utf-8"))


def _run_template_task(
    workspace: str,
    *,
    name_prefix: str,
    mode: str,
    yaml_text: str = "",
    shell_text: str = "",
    env: dict[str, str] | None = None,
) -> dict:
    runtime = PyrunsRuntime(workspace)
    try:
        created = runtime.create_tasks_from_template(
            name_prefix=name_prefix,
            mode=mode,
            yaml_text=yaml_text,
            shell_text=shell_text,
            append_timestamp=False,
        )
        task_name = created["items"][0]["name"]
        if env:
            runtime.update_task_env(task_name, env, {})
        runtime.start_task(task_name)
        return _wait_for_task(runtime, task_name)
    finally:
        runtime.shutdown()


def test_basic_argparse_example_runs_directly_and_through_runtime(tmp_path):
    example = _copy_example(tmp_path, "1_argparse_script")
    script = example / "main.py"
    arguments = "--lr 0.01 --epochs 1 --batch_size 16 --optimizer sgd".split()
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "ascii"
    env["PYTHONPATH"] = str(EXAMPLES_DIR.parent)

    direct = subprocess.run(
        [sys.executable, str(script), *arguments],
        cwd=script.parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert direct.returncode == 0, direct.stdout + direct.stderr

    workspace = bootstrap_workspace(str(script))
    task = _run_template_task(
        workspace,
        name_prefix="basic-argparse",
        mode="yaml",
        yaml_text="\n".join(
            [
                "lr: 0.01",
                "epochs: 1",
                "batch_size: 16",
                "optimizer: sgd",
                "",
            ]
        ),
    )

    assert task["status"] == "completed"
    log_text = (Path(task["dir"]) / RUN_LOGS_DIR / "run1.log").read_text(
        encoding="utf-8"
    )
    for marker in (
        "Starting training with SGD optimizer!",
        "Hyperparameters: LR=0.01, Batch Size=16",
        "Training complete.",
    ):
        assert marker in direct.stdout
        assert marker in log_text
    info = _task_info(task)
    assert len(info[TRACKS_KEY][0]["loss"]) == 1
    assert info[RECORDS_KEY][0]["last_loss"] == 1.0


@pytest.mark.parametrize(
    ("script_name", "config_name", "yaml_text"),
    [
        (
            "main1.py",
            "config1.yaml",
            "\n".join(
                [
                    "lr: 5e-3",
                    "epochs: 1",
                    "optimizer: sgd",
                    "batch_size: 64",
                    "dropout: 0.2",
                    "model: resnet50",
                    "",
                ]
            ),
        ),
        (
            "main2.py",
            "config2.yaml",
            "\n".join(
                [
                    "project:",
                    '  name: "DeepSense_Alpha"',
                    "  version: 1.2",
                    '  output_dir: "./results"',
                    "model:",
                    '  type: "Transformer"',
                    "  layers: 12",
                    "  dropout: 0.1",
                    "training:",
                    "  hyperparams:",
                    "    lr: 0.0005",
                    "    epochs: 1",
                    '    optimizer: "AdamW"',
                    "    batch_size: 32",
                    "  resources:",
                    '    device: "cpu"',
                    '    precision: "fp16"',
                    "    gpu_config:",
                    "      memory_frac: 0.8",
                    "      allow_growth: true",
                    "",
                ]
            ),
        ),
    ],
)
def test_pyruns_config_examples_run_through_runtime(tmp_path, script_name, config_name, yaml_text):
    example = _copy_example(tmp_path, "2_pyruns_config")
    script = example / script_name
    config = example / config_name

    workspace = bootstrap_workspace(str(script), str(config))
    save_setting_for_root(workspace, "gpu_scheduler_enabled", False)
    task = _run_template_task(
        workspace,
        name_prefix=script.stem,
        mode="yaml",
        yaml_text=yaml_text,
    )

    assert task["status"] == "completed"


def test_advanced_argparse_example_runs_directly_and_through_runtime(tmp_path):
    example = _copy_example(tmp_path, "4_advanced_argparse")
    script = example / "main.py"
    config = example / "configs" / "quick.yaml"
    env = os.environ.copy()
    env.update(
        {
            "PYTHONIOENCODING": "ascii",
            "PYTHONPATH": str(EXAMPLES_DIR.parent),
            "PYRUNS_EXAMPLE_ENV": "example-env-ok",
        }
    )
    direct = subprocess.run(
        [
            sys.executable,
            str(script),
            *(
                "toy --layers 32 64 128 --tag smoke --tag env-check "
                "--no-compile --use-amp --no-cache -vv --dropout -1.0 "
                "--device cpu --seed 7 --steps 3 --step-delay 0.005"
            ).split(),
        ],
        cwd=script.parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert direct.returncode == 0, direct.stdout + direct.stderr
    shutil.rmtree(script.parent / "artifacts", ignore_errors=True)

    workspace = bootstrap_workspace(str(script), str(config))
    save_setting_for_root(workspace, "gpu_scheduler_enabled", False)
    task = _run_template_task(
        workspace,
        name_prefix="advanced",
        mode="yaml",
        yaml_text=config.read_text(encoding="utf-8"),
        env={"PYRUNS_EXAMPLE_ENV": "example-env-ok"},
    )

    assert task["status"] == "completed"
    log_text = (Path(task["dir"]) / RUN_LOGS_DIR / "run1.log").read_text(
        encoding="utf-8"
    )
    for marker in (
        '"compile": false',
        '"env_marker": "example-env-ok"',
        '"steps": 3',
    ):
        assert marker in direct.stdout
        assert marker in log_text
    info = _task_info(task)
    record = info[RECORDS_KEY][0]
    tracks = info[TRACKS_KEY][0]
    assert record["layer_count"] == 3
    assert record["compile"] is False
    assert record["cache"] is False
    assert record["verbose"] == 2
    assert record["env_marker"] == "example-env-ok"
    assert len(tracks["loss"]) == 3
    assert len(tracks["throughput"]) == 3
    artifact_path = Path(task["dir"]) / "artifacts" / "run1" / "summary.json"
    artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
    assert artifact["run_index"] == 1
    assert artifact["final_loss"] == record["final_loss"]
    assert artifact["env_marker"] == "example-env-ok"


@pytest.mark.parametrize(
    ("config_name", "expected"),
    [
        (
            "base.yaml",
            {
                "seed": 13,
                "model": "mlp",
                "width": 64,
                "tokenizer": "whitespace",
                "precision": "fp32",
            },
        ),
        (
            "batch_grid.yaml",
            {
                "seed": 22,
                "model": "tiny-transformer",
                "width": 128,
                "tokenizer": "whitespace",
                "precision": "bf16",
            },
        ),
    ],
)
def test_pyruns_load_nested_example_runs_through_runtime(tmp_path, config_name, expected):
    example = _copy_example(tmp_path, "5_pyruns_load_nested")
    script = example / "train.py"
    config = example / "configs" / config_name

    workspace = bootstrap_workspace(str(script), str(config))
    task = _run_template_task(
        workspace,
        name_prefix="nested",
        mode="yaml",
        yaml_text=config.read_text(encoding="utf-8"),
        env={"PYRUNS_EXAMPLE_ENV": "nested-env-ok"},
    )

    assert task["status"] == "completed"
    info = _task_info(task)
    record = info[RECORDS_KEY][0]
    tracks = info[TRACKS_KEY][0]
    assert record["seed"] == expected["seed"]
    assert record["model"] == expected["model"]
    assert record["width"] == expected["width"]
    assert record["tokenizer"] == expected["tokenizer"]
    assert record["precision"] == expected["precision"]
    assert record["compile_enabled"] is False
    assert record["env_marker"] == "nested-env-ok"
    assert len(tracks["loss"]) == 3
    assert len(tracks["acc"]) == 3
    assert len(tracks["lr"]) == 3


def test_pyruns_load_nested_accelerate_example_runs_through_runtime(tmp_path):
    example = _copy_example(tmp_path, "5_pyruns_load_nested")
    script = example / "accelerate_train.py"
    config = example / "configs" / "accelerate.yaml"

    workspace = bootstrap_workspace(str(script), str(config))
    save_setting_for_root(workspace, "gpu_scheduler_enabled", False)
    task = _run_template_task(
        workspace,
        name_prefix="accelerate-nested",
        mode="yaml",
        yaml_text=config.read_text(encoding="utf-8"),
        env={
            "ACCEL_OFF": "1",
            "ACCEL_MP": "bf16",
            "ACCEL_PORT": "29501",
            "CUDA_VISIBLE_DEVICES": "",
            "PYRUNS_EXAMPLE_ENV": "accelerate-env-ok",
        },
    )

    assert task["status"] == "completed"
    info = _task_info(task)
    record = info[RECORDS_KEY][0]
    tracks = info[TRACKS_KEY][0]
    assert record["seed"] == 42
    assert record["model_width"] == 128
    assert record["batch_size_per_device"] == 8
    assert record["gradient_accumulation"] == 1
    assert record["samples"] == 128
    assert record["mixed_precision_env"] == "bf16"
    assert record["env_marker"] == "accelerate-env-ok"
    assert record["backend"] in {"torch_accelerate", "python_fallback"}
    assert len(tracks["loss"]) == 2
    assert len(tracks["lr"]) == 2
    artifact_path = Path(task["dir"]) / "artifacts" / "run1" / "summary.json"
    artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
    assert artifact["backend"] == record["backend"]
    assert artifact["final_loss"] == record["final_loss"]


def test_pyruns_load_nested_accelerate_example_is_discoverable_by_launcher():
    example = EXAMPLES_DIR / "5_pyruns_load_nested"

    scripts = list_script_candidates(str(example))
    script_labels = {item["label"] for item in scripts}
    assert "accelerate_train.py" in script_labels

    configs = list_config_candidates(str(example / "accelerate_train.py"))
    config_labels = {item["label"] for item in configs}
    assert "configs/accelerate.yaml" in config_labels


def test_multi_script_example_is_discoverable_by_launcher(tmp_path):
    example = _copy_example(tmp_path, "7_multi_script_project")

    scripts = list_script_candidates(str(example))
    script_labels = {item["label"] for item in scripts}
    assert {"train.py", "evaluate.py"} <= script_labels

    train_configs = list_config_candidates(str(example / "train.py"))
    train_labels = {item["label"] for item in train_configs}
    assert "configs/train_cpu.yaml" in train_labels
    assert "configs/train_grid.yaml" in train_labels

    eval_configs = list_config_candidates(str(example / "evaluate.py"))
    eval_labels = {item["label"] for item in eval_configs}
    assert "configs/eval.yaml" in eval_labels


@pytest.mark.parametrize("script, config", [
    ("train", "demo"), ("train_cost", "cost"), ("notes", "notes"), ("history", "history"), ("groups", "groups"),
])
def test_live_metrics_python_examples(tmp_path, script, config):
    example = _copy_example(tmp_path, "8_live_metrics")
    path = example / f"{script}.py"
    config_path = example / f"{config}.yaml"
    assert config_path.name in {item["label"] for item in list_config_candidates(str(path))}
    workspace = bootstrap_workspace(str(path), str(config_path))
    # Remove demo pauses and exercise a final step between two regular samples.
    values = load_yaml(str(config_path))
    if "delay" in values:
        values.delay = 0.0
    if script in {"train", "train_cost"}:
        values.steps = 11
    task = _run_template_task(workspace, name_prefix="example", mode="yaml", yaml_text=OmegaConf.to_yaml(values))
    assert task["status"] == "completed"
    info = load_task_info(task["dir"], raise_error=True)
    record = info["records"][0]
    if script == "notes":
        assert info["notes"].count("[Run #1]\n") == 5
        assert "开始验证 📝" in info["notes"]
        assert record["last_accuracy"] == 0.88 and record["best_accuracy"] == 0.92
        return
    data = info["tracks"][0]
    if script == "groups":
        assert data["A/step"] == data["B/step"] == list(range(1, 101))
        assert data["A/loss"] != data["B/loss"]
        assert record["A_seed"] == 42 and record["B_seed"] == 43
        assert record["A_score"] > 0 and record["B_score"] > 0
        return
    if script == "train":
        checkpoint, = info["checkpoints"]["1"]
        assert Path(checkpoint["path"]).resolve() == (Path(task["dir"]) / "artifacts/run1/best.json").resolve()
        assert checkpoint["metrics"]["best_accuracy"] == record["best_accuracy"]
    if script == "history":
        assert data["step"] == list(range(1, 20001))
        assert data["loss"][12344] == 4.0
        assert data["elapsed_seconds"][12344] == 1234.5
        return
    key, stride = ("loss", 1) if script == "train" else ("cost", 2)
    assert info["track_titles"]["1"][key] == "Training loss"
    assert data["step"] == [*range(stride, 11, stride), 11]
    assert data["val_step"] == [*range(5 * stride, 11, 5 * stride), 11]
    assert record["best_accuracy"] == max(data["val_accuracy"])
    assert record["final_loss"] == round(data[key][-1], 6)


def test_multi_script_project_train_and_eval_run_through_runtime(tmp_path):
    example = _copy_example(tmp_path, "7_multi_script_project")

    train_workspace = bootstrap_workspace(
        str(example / "train.py"),
        str(example / "configs" / "train_cpu.yaml"),
    )
    train_task = _run_template_task(
        train_workspace,
        name_prefix="multi-train",
        mode="yaml",
        yaml_text=(example / "configs" / "train_cpu.yaml").read_text(encoding="utf-8"),
    )

    assert train_task["status"] == "completed"
    train_info = _task_info(train_task)
    assert train_info[RECORDS_KEY][0]["model"] == "small"
    assert train_info[RECORDS_KEY][0]["seed"] == 17
    assert len(train_info[TRACKS_KEY][0]["loss"]) == 3

    eval_workspace = bootstrap_workspace(
        str(example / "evaluate.py"),
        str(example / "configs" / "eval.yaml"),
    )
    eval_task = _run_template_task(
        eval_workspace,
        name_prefix="multi-eval",
        mode="yaml",
        yaml_text=(example / "configs" / "eval.yaml").read_text(encoding="utf-8"),
    )

    assert eval_task["status"] == "completed"
    eval_info = _task_info(eval_task)
    assert eval_info[RECORDS_KEY][0]["split"] == "validation"
    assert eval_info[RECORDS_KEY][0]["score"] == 0.69
    assert len(eval_info[TRACKS_KEY][0]["score"]) == 3


def test_shell_workspace_runs_task_with_env_inherited_by_subprocess(tmp_path):
    if os.name == "nt":
        shell_executable = shutil.which("pwsh") or shutil.which("powershell")
        shell_text = 'Write-Output "shell_env_marker=$env:PYRUNS_EXAMPLE_ENV"\n'
    else:
        shell_executable = shutil.which("sh") or shutil.which("bash")
        shell_text = 'echo "shell_env_marker=$PYRUNS_EXAMPLE_ENV"\n'

    if not shell_executable:
        pytest.skip("No supported shell executable is available for this platform.")

    workspace = bootstrap_shell_workspace(str(tmp_path / "_pyruns_"))
    settings_path = Path(workspace).parent / "_pyruns_settings.yaml"
    settings_path.write_text(
        "shell_mode: custom\n"
        f"shell_executable: {json.dumps(shell_executable)}\n",
        encoding="utf-8",
    )
    task = _run_template_task(
        workspace,
        name_prefix="shell-env",
        mode="shell",
        shell_text=shell_text,
        env={"PYRUNS_EXAMPLE_ENV": "shell-env-ok"},
    )

    assert task["status"] == "completed"
    log_text = (Path(task["dir"]) / RUN_LOGS_DIR / "run1.log").read_text(encoding="utf-8")
    assert "shell_env_marker=shell-env-ok" in log_text


@pytest.mark.parametrize(
    ("kind", "candidates", "payload_name", "expected_markers"),
    [
        (
            "powershell",
            ("pwsh", "powershell"),
            "powershell.ps1",
            ("shell=powershell", "python_env_marker=shell-payload-ok"),
        ),
        (
            "cmd",
            ("cmd",),
            "cmd.cmd",
            ("shell=cmd", "python_env_marker=shell-payload-ok"),
        ),
        (
            "bash",
            ("bash", "sh"),
            "bash_or_wsl.sh",
            ("shell=bash", "python_env_marker=shell-payload-ok"),
        ),
    ],
)
def test_shell_workspace_payload_examples_run_through_runtime(
    tmp_path,
    kind,
    candidates,
    payload_name,
    expected_markers,
):
    shell_executable = next((path for name in candidates if (path := shutil.which(name))), "")
    if not shell_executable:
        pytest.skip(f"No {kind} executable is available.")
    if not _probe_shell_executable(shell_executable, kind):
        pytest.skip(f"{kind} executable exists but cannot start a no-op command.")

    workspace = bootstrap_shell_workspace(str(tmp_path / "_pyruns_"))
    settings_path = Path(workspace).parent / "_pyruns_settings.yaml"
    settings_path.write_text(
        "shell_mode: custom\n"
        f"shell_executable: {json.dumps(shell_executable)}\n",
        encoding="utf-8",
    )
    payload_text = (EXAMPLES_DIR / "6_shell_workspace" / "payloads" / payload_name).read_text(encoding="utf-8")

    task = _run_template_task(
        workspace,
        name_prefix=f"{kind}-payload",
        mode="shell",
        shell_text=payload_text,
        env={"PYRUNS_EXAMPLE_ENV": "shell-payload-ok"},
    )

    assert task["status"] == "completed"
    log_text = (Path(task["dir"]) / RUN_LOGS_DIR / "run1.log").read_text(encoding="utf-8")
    for marker in expected_markers:
        assert marker in log_text


def test_shell_workspace_payload_examples_create_runtime_specific_tasks(tmp_path):
    payloads = EXAMPLES_DIR / "6_shell_workspace" / "payloads"
    cases = [
        ("bash-task", payloads / "bash_or_wsl.sh", SHELL_CONFIG_FILENAME),
        ("powershell-task", payloads / "powershell.ps1", POWERSHELL_CONFIG_FILENAME),
        ("cmd-task", payloads / "cmd.cmd", CMD_CONFIG_FILENAME),
    ]

    generator = TaskGenerator(root_dir=str(tmp_path))
    for name, payload_path, config_file in cases:
        with patch(
            "pyruns.core.task_generator.get_shell_config_filename_for_workspace",
            return_value=config_file,
        ):
            task = generator.create_shell_task(name, payload_path.read_text(encoding="utf-8"))

        assert task["config_file"] == config_file
        written = Path(task["dir"]) / config_file
        assert written.exists()
        assert "PYRUNS_EXAMPLE_ENV" in written.read_text(encoding="utf-8")


def test_new_example_yaml_files_are_concrete_single_run_configs():
    config_paths = [
        EXAMPLES_DIR / "4_advanced_argparse" / "configs" / "quick.yaml",
        EXAMPLES_DIR / "4_advanced_argparse" / "configs" / "grid.yaml",
        EXAMPLES_DIR / "5_pyruns_load_nested" / "configs" / "base.yaml",
        EXAMPLES_DIR / "5_pyruns_load_nested" / "configs" / "batch_grid.yaml",
        EXAMPLES_DIR / "5_pyruns_load_nested" / "configs" / "accelerate.yaml",
        EXAMPLES_DIR / "7_multi_script_project" / "configs" / "train_cpu.yaml",
        EXAMPLES_DIR / "7_multi_script_project" / "configs" / "train_grid.yaml",
        EXAMPLES_DIR / "7_multi_script_project" / "configs" / "eval.yaml",
    ]

    for config_path in config_paths:
        config = load_yaml(str(config_path))
        assert count_batch_configs(config) == 1
        assert generate_batch_configs(config) == [config]


def test_new_examples_do_not_contain_ui_batch_pipe_syntax():
    roots = [
        EXAMPLES_DIR / "4_advanced_argparse",
        EXAMPLES_DIR / "5_pyruns_load_nested",
        EXAMPLES_DIR / "6_shell_workspace",
        EXAMPLES_DIR / "7_multi_script_project",
    ]
    checked_files = [
        path
        for root in roots
        for path in root.rglob("*")
        if path.is_file()
        and "_pyruns_" not in path.parts
        and path.suffix.lower() in {".md", ".py", ".yaml", ".yml", ".sh", ".ps1", ".cmd"}
    ]

    assert checked_files
    for path in checked_files:
        assert "|" not in path.read_text(encoding="utf-8"), f"Unexpected pipe in {path}"


def test_example_batch_templates_are_form_mode_only(tmp_path):
    example = _copy_example(tmp_path, "4_advanced_argparse")
    script = example / "main.py"
    quick_config = example / "configs" / "quick.yaml"

    workspace = bootstrap_workspace(str(script), str(quick_config))
    runtime = PyrunsRuntime(workspace)
    yaml_text = "\n".join(
        [
            "dataset: toy",
            "layers:",
            "  - 64",
            "  - 128",
            "tag: grid",
            "compile: true",
            "use_amp: false",
            "cache: true",
            'verbose: "0 | 1 | 2"',
            'dropout: "-1.0 | 0.1"',
            "device: cpu",
            'seed: "11 | 22"',
            "",
        ]
    )

    try:
        form_preview = runtime.preview_tasks_from_template(mode="form", yaml_text=yaml_text)
        assert form_preview["count"] == 12

        with pytest.raises(ValueError, match="YAML mode does not support batch syntax"):
            runtime.preview_tasks_from_template(mode="yaml", yaml_text=yaml_text)
    finally:
        runtime.shutdown()
