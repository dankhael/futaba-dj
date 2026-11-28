"""Guard yt-dlp's lazy PO Token provider against startup monkeypatches."""

from __future__ import annotations

import subprocess
import sys


def test_startup_keeps_ytdlp_bug_report_message() -> None:
    """Check the function after bot imports, in a fresh Python process."""
    code = """
import bot
import cogs.music
import services.track_source
import yt_dlp.utils
from yt_dlp.utils._utils import bug_reports_message as original
assert yt_dlp.utils.bug_reports_message is original
from yt_dlp.extractor.youtube.pot._provider import BuiltinIEContentProvider
assert BuiltinIEContentProvider.BUG_REPORT_MESSAGE
assert BuiltinIEContentProvider.BUG_REPORT_MESSAGE[0]
"""
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
