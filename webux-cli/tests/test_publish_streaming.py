"""Publish helpers must stream ffmpeg/MoviePy progress safely.

A progress line is '\r'-terminated with no '\n'. Reading such a stream with
``StreamReader.readline()`` buffers the whole run and raises
``ValueError: Separator is not found, and chunk exceed the limit`` once a line
passes asyncio's 64 KiB limit — exactly what a long remove-silence job produces.
"""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

import pytest

from webux.long_publish import utils as long_utils
from webux.short_publish import utils as short_utils

_PROGRESS = (
    "import sys\n"
    "for i in range(20000):\n"
    "    sys.stderr.write('progress %d\\r' % i)\n"
    "sys.stderr.write('done\\n')\n"
)


@pytest.mark.parametrize("module", [short_utils, long_utils], ids=["short", "long"])
def test_run_handles_carriage_return_progress(module):
    job = SimpleNamespace(profile="test")
    step = SimpleNamespace(output="")

    rc, _ = asyncio.run(
        module._run(job, step, sys.executable, "-c", _PROGRESS)
    )

    assert rc == 0
    assert "done" in step.output
    assert "progress 19999" in step.output
