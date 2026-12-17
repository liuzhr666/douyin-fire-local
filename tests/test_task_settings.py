from pathlib import Path


SCRIPT = Path(__file__).parents[1] / "install-task.ps1"


def test_task_runs_as_interactive_user_with_bounded_runtime_and_no_parallel_instances() -> None:
    source = SCRIPT.read_text(encoding="utf-8")

    assert "-LogonType Interactive -RunLevel Limited" in source
    assert "-MultipleInstances IgnoreNew" in source
    assert "-ExecutionTimeLimit (New-TimeSpan -Minutes 15)" in source
    assert "-RestartCount 0" in source
