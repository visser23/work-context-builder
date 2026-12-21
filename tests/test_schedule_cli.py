"""Changing the sync cadence: ``workctx schedule`` and the init wizard prompt."""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from workctx.cli import main
from workctx.config import load_config
from workctx.init_config import set_schedule_in_file

BASE = """\
# my project
version: 1
project:
  id: p
  name: P
  output_root: ./out
  state_dir: ./state

schedule:
  hour: 5
  minute: 30

# sync tuning
sync:
  overlap_minutes: 15   # keep me

sources: {}
"""


@pytest.fixture
def cfg_path(tmp_path):
    p = tmp_path / "workctx.yaml"
    p.write_text(BASE)
    return p


def test_set_schedule_rewrites_only_that_block(cfg_path):
    set_schedule_in_file(cfg_path, syncs_per_day=5, active_hours="7:00-20:00")
    text = cfg_path.read_text()
    assert "# my project" in text and "# sync tuning" in text and "# keep me" in text
    assert "hour: 5" in text  # legacy keys survive
    cfg = load_config(cfg_path)
    assert cfg.schedule.syncs_per_day == 5 and cfg.schedule.active_hours == "07:00-20:00"
    assert text.count("schedule:") == 1


def test_clearing_the_window_and_adding_a_block_when_absent(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("version: 1\nproject:\n  id: p\n  name: P\n  output_root: ./o\n  state_dir: ./s\n")
    set_schedule_in_file(p, syncs_per_day=3)
    assert load_config(p).schedule.syncs_per_day == 3
    set_schedule_in_file(p, active_hours="08:00-18:00")
    set_schedule_in_file(p, clear_active_hours=True)
    assert load_config(p).schedule.active_hours is None


def test_invalid_values_leave_the_file_untouched(cfg_path):
    before = cfg_path.read_text()
    with pytest.raises(ValueError):
        set_schedule_in_file(cfg_path, active_hours="nonsense")
    with pytest.raises(ValueError):
        set_schedule_in_file(cfg_path, syncs_per_day=99)
    assert cfg_path.read_text() == before
    assert not list(cfg_path.parent.glob("*.tmp"))


def test_flow_style_block_is_replaced(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text(
        "version: 1\nproject: {id: p, name: P, output_root: ./o, state_dir: ./s}\n"
        "schedule: {hour: 6, minute: 0}\nsync:\n  overlap_minutes: 20\n"
    )
    set_schedule_in_file(p, syncs_per_day=4)
    cfg = load_config(p)
    assert cfg.schedule.syncs_per_day == 4 and cfg.sync.overlap_minutes == 20


def test_cli_show_and_set(cfg_path):
    runner = CliRunner()
    out = runner.invoke(main, ["schedule", "-c", str(cfg_path)]).output
    assert "daily" in out
    res = runner.invoke(
        main, ["schedule", "-c", str(cfg_path), "--per-day", "5", "--active-hours", "07:00-20:00"]
    )
    assert res.exit_code == 0, res.output
    assert "5 times a day" in res.output and "07:00 and 20:00" in res.output
    assert "Restart the daemon" in res.output
    res = runner.invoke(main, ["schedule", "-c", str(cfg_path), "--all-day"])
    assert load_config(cfg_path).schedule.active_hours is None


def test_cli_rejects_bad_input_without_changing_anything(cfg_path):
    before = cfg_path.read_text()
    res = CliRunner().invoke(main, ["schedule", "-c", str(cfg_path), "--active-hours", "9-5"])
    assert res.exit_code == 1 and "Not changed" in res.output
    assert cfg_path.read_text() == before


def test_cli_interactive(cfg_path):
    res = CliRunner().invoke(
        main, ["schedule", "-c", str(cfg_path), "-i"], input="5\ny\n08:00-19:00\n"
    )
    assert res.exit_code == 0, res.output
    cfg = load_config(cfg_path)
    assert cfg.schedule.syncs_per_day == 5 and cfg.schedule.active_hours == "08:00-19:00"


def test_init_prompt_asks_for_frequency_not_a_clock_time():
    from workctx.init_config import prompt_schedule

    runner = CliRunner()

    @__import__("click").command()
    def cmd():
        print(prompt_schedule())

    res = runner.invoke(cmd, input="4\nn\n")
    assert "{'syncs_per_day': 4}" in res.output
    res = runner.invoke(cmd, input="\n")
    assert "{'syncs_per_day': 1}" in res.output  # default stays daily, no window question
