"""Read the host's actual path faults to verify complete diagnostic output."""

import pytest


def mkdir_fault(path):
    with pytest.raises(OSError) as raised:
        path.mkdir(parents=True, exist_ok=True)
    return type(raised.value).__name__


def append_fault(path):
    with pytest.raises(OSError) as raised:
        with path.open("ab+"):
            pass
    return type(raised.value).__name__


def assert_sink_failures(stderr, attempts):
    actual = []
    for line in stderr.splitlines():
        component, _ = line.split(" unavailable ", 1)
        assert component.startswith("warning: filing-fetch ")
        assert line.endswith(")")
        actual.append((component.removeprefix("warning: filing-fetch "), line.rsplit(" (", 1)[1][:-1]))
    assert actual == list(dict.fromkeys(attempts))
