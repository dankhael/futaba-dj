"""Guard yt-dlp's lazy PO Token provider against startup monkeypatches."""

from yt_dlp.extractor.youtube.pot._provider import BuiltinIEContentProvider
from yt_dlp.utils import bug_reports_message
from yt_dlp.utils._utils import bug_reports_message as original_bug_reports_message

import bot  # noqa: F401 - import the same entry point as production startup
import cogs.music  # noqa: F401 - load the music cog before the lazy provider
import services.track_source  # noqa: F401 - reproduce the former patch path


def test_startup_keeps_ytdlp_bug_report_message() -> None:
    """A solver failure must retain yt-dlp's own diagnostic message."""
    assert bug_reports_message is original_bug_reports_message
    assert BuiltinIEContentProvider.BUG_REPORT_MESSAGE
    assert BuiltinIEContentProvider.BUG_REPORT_MESSAGE[0]
