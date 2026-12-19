import io

from bmsearch.progress import Progress


class FakeStderr(io.StringIO):
    def __init__(self, tty: bool):
        super().__init__()
        self._tty = tty

    def isatty(self):
        return self._tty


def test_progress_disabled_when_not_tty():
    stream = FakeStderr(tty=False)
    with Progress(20.0, stream=stream, enabled=True):
        pass
    assert stream.getvalue() == ""


def test_progress_disabled_by_flag():
    stream = FakeStderr(tty=True)
    with Progress(20.0, stream=stream, enabled=False):
        pass
    assert stream.getvalue() == ""


def test_progress_no_percent_and_cleared():
    stream = FakeStderr(tty=True)
    p = Progress(20.0, stream=stream, enabled=True, delay_s=0.0)
    p._started = 0.0
    p._draw()
    text = stream.getvalue()
    assert "%" not in text
    assert "left" in text
    assert "Ctrl+C" in text
    p.clear()
    assert stream.getvalue().endswith("\r")


def test_progress_budget_text():
    stream = FakeStderr(tty=True)
    p = Progress(240.0, stream=stream, enabled=True, delay_s=0.0)
    p._started = 0.0
    p._draw()
    assert "/ 240s" in stream.getvalue()
