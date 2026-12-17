from pathlib import Path


SCRIPT = Path(__file__).parents[1] / "install-task.ps1"


def test_main_task_rechecks_for_missed_sends_without_registering_health_task() -> None:
    source = SCRIPT.read_text(encoding="utf-8")

    assert "--wait --send --scheduled" in source
    assert "--wait --dry-run --scheduled" in source
    assert r".venv\Scripts\pythonw.exe" in source
    assert "$mainSettings = New-ScheduledTaskSettingsSet" in source
    assert "-StartWhenAvailable " in source
    assert "-RepetitionInterval $repeatInterval -RepetitionDuration $repeatDuration" in source
    assert "-AtLogOn -User $user" in source
    assert "$healthAction" not in source
    assert "$healthTrigger" not in source
    assert "Disable-ScheduledTask" in source
    assert source.count("Register-ScheduledTask -TaskName") == 1
    assert source.count("-AllowStartIfOnBatteries") == 1
    assert source.count("-DontStopIfGoingOnBatteries") == 1
