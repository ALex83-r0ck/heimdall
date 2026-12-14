from heimdall.config import TrimConfig
from heimdall.trim import trim


def _log(n: int, error_at: int) -> str:
    lines = [f"INFO step {i}: doing routine work" for i in range(n)]
    lines[error_at - 1] = "Traceback (most recent call last):"
    lines[error_at] = '  File "app.py", line 3, in main'
    lines[error_at + 1] = "ZeroDivisionError: division by zero"
    return "\n".join(lines)


def test_500_line_log_trimmed_below_60_keeps_exception() -> None:
    res = trim(_log(500, 250))
    out = res.text.splitlines()
    assert res.trimmed
    assert res.original_lines == 500
    assert len(out) < 60
    assert "ZeroDivisionError: division by zero" in out
    assert "Traceback (most recent call last):" in out
    assert out[0] == "INFO step 0: doing routine work"
    assert out[-1] == "INFO step 499: doing routine work"


def test_trim_is_deterministic() -> None:
    log = _log(500, 100)
    assert trim(log) == trim(log)


def test_short_log_unchanged() -> None:
    res = trim("a\nb\nc")
    assert res.text == "a\nb\nc"
    assert not res.trimmed


def test_many_errors_respect_line_budget() -> None:
    log = "\n".join(f"E   AssertionError {i}" for i in range(1000))
    res = trim(log, TrimConfig(max_lines=30))
    lines = res.text.splitlines()
    assert len(lines) <= 30
    assert "E   AssertionError 991" in lines  # späteste Fehler vor dem Tail bevorzugt


def test_long_lines_clipped() -> None:
    res = trim("x" * 5000, TrimConfig(max_line_chars=100))
    assert len(res.text) == 100
