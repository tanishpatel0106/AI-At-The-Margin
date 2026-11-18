"""Progress bars: rendering, ETA from timed items only, plain lines when not a terminal."""

import io
import logging

from aimargin import progress
from aimargin.progress import Progress, ProgressAwareHandler, Steps, format_duration, track


def test_format_duration():
    assert format_duration(None) == "--:--"
    assert format_duration(65) == "01:05"
    assert format_duration(3725) == "1:02:05"


def test_bar_counts_eta_and_status(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(progress.time, "monotonic", lambda: clock[0])
    out = io.StringIO()
    with Progress(10, "collect A", "calls", stream=out, interactive=False, log_every_s=1e9) as bar:
        bar.advance(4, instant=True)  # already collected: counted, but not used for the rate
        clock[0] += 10.0
        bar.advance(2, spent="$0.0100")
        assert bar.eta_s() == 20.0  # 2 timed calls in 10 s, 4 calls left
        text = bar.render(width=120)
        assert "6/10 calls" in text and "60%" in text and "ETA 00:20" in text and "spent=$0.0100" in text
        bar.advance(4)
    lines = out.getvalue().strip().splitlines()
    assert len(lines) == 2 and "0/10" in lines[0] and "10/10" in lines[-1] and "done" in lines[-1]


def test_plain_output_is_periodic(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(progress.time, "monotonic", lambda: clock[0])
    out = io.StringIO()
    with Progress(100, "parse", stream=out, interactive=False, log_every_s=30) as bar:
        for _ in range(100):
            clock[0] += 1.0
            bar.advance()
    # start line, one line per 30 s (at 30, 60, 90) and the final line
    assert len(out.getvalue().strip().splitlines()) == 5


def test_disabled_by_env(monkeypatch):
    monkeypatch.setenv("AIM_PROGRESS", "0")
    out = io.StringIO()
    with Progress(3, "x", stream=out, interactive=True) as bar:
        bar.advance(3)
    assert out.getvalue() == ""


def test_track_and_steps(monkeypatch):
    monkeypatch.setattr(progress.sys, "stderr", io.StringIO())
    assert list(track([1, 2, 3], "t")) == [1, 2, 3]
    with Steps(["a", "b"], "pipeline") as steps:
        steps.start("a")
        steps.start("b")
    assert steps.bar.done == 2


def test_log_lines_print_above_a_live_bar():
    out = io.StringIO()
    inner = logging.StreamHandler(out)
    inner.setFormatter(logging.Formatter("%(message)s"))
    handler = ProgressAwareHandler(inner)
    with Progress(2, "bar", stream=out, interactive=True) as bar:
        bar.advance()
        handler.emit(logging.LogRecord("x", logging.WARNING, __file__, 1, "retrying", None, None))
    text = out.getvalue()
    # the bar is cleared, the record printed, then the bar redrawn
    assert "\r\033[2Kretrying\n\r\033[2Kbar [" in text


def test_load_dotenv(tmp_path, monkeypatch):
    from aimargin.utils import load_dotenv

    env = tmp_path / ".env"
    env.write_text(
        "# comment\n"
        "AIM_T_PLAIN=abc123          # inline comment\n"
        "export AIM_T_EXPORTED=xyz\n"
        "AIM_T_QUOTED=\"has # hash\"\n"
        "AIM_T_EMPTY=                # left blank\n"
        "AIM_T_SHELL=from-file\n"
        "not a variable line\n", encoding="utf-8")
    for name in ("AIM_T_PLAIN", "AIM_T_EXPORTED", "AIM_T_QUOTED", "AIM_T_EMPTY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AIM_T_SHELL", "from-shell")
    loaded = load_dotenv(env)
    import os
    assert sorted(loaded) == ["AIM_T_EXPORTED", "AIM_T_PLAIN", "AIM_T_QUOTED"]
    assert os.environ["AIM_T_PLAIN"] == "abc123" and os.environ["AIM_T_EXPORTED"] == "xyz"
    assert os.environ["AIM_T_QUOTED"] == "has # hash" and "AIM_T_EMPTY" not in os.environ
    assert os.environ["AIM_T_SHELL"] == "from-shell"  # the shell wins
    for name in loaded:
        monkeypatch.delenv(name)


def test_bar_keeps_ticking_while_waiting(monkeypatch):
    # Nothing finishes, yet the bar is redrawn so elapsed time keeps moving.
    import time as real_time

    out = io.StringIO()
    with Progress(5, "collect A", stream=out, interactive=True):
        real_time.sleep(2.3)
    assert out.getvalue().count("\r\033[2K") >= 3  # first draw, at least two ticks, final line
