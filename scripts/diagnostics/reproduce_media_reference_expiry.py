"""Local-only diagnostic using test fixtures; default is red on the 4.5.2 gap.

--with-context is a controlled upstream experiment, not a production fix.
No network, sessions or production state are accessed.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import asyncio
import logging
import tempfile
from collections import defaultdict
from types import SimpleNamespace as N

from telethon import errors, types
from telethon.client.downloads import DownloadMethods

from app.services.media_dedup_adapter import RuntimeMediaAdapter
from tests.test_media_deduplication_unittest import Adapter
from tests.test_source_cleanup_unittest import message
from tg_media_dedupe_bot.db import Database
from tg_media_dedupe_bot.media_deduplication import MediaDeduplication


class Client(DownloadMethods):
    def __init__(self):
        self.session = N(dc_id=1)
        self._sender = N()
        self._log = defaultdict(lambda: logging.getLogger("repro"))
        self.calls = 0
        self.refreshes = 0

    async def _call(self, sender, request):
        self.calls += 1
        if self.calls == 1:
            raise errors.FileReferenceExpiredError(request=request)
        return types.upload.File(type=types.storage.FileMp4(), mtime=0, bytes=b"video")

    async def get_messages(self, chat, ids):
        self.refreshes += 1
        fresh = message(ids)
        fresh.document.file_reference = b"fresh"
        return fresh


async def main():
    client = Client()
    if "--with-context" in sys.argv:
        client.iter_download = lambda m, **kw: client._iter_download(
            m, msg_data=(m.peer_id, m.id), **kw
        )
    m = message(1)
    m.document.size = 5
    output = b""
    failure = ""
    try:
        async for part in RuntimeMediaAdapter(N(client=client)).stream(m):
            output += part
    except errors.FileReferenceExpiredError as exc:
        failure = type(exc).__name__
    print(
        {
            "actual_adapter_error": failure,
            "message_refreshes": client.refreshes,
            "bytes": len(output),
        }
    )
    with tempfile.TemporaryDirectory() as directory:
        db = Database(Path(directory) / "test.db")
        a = Adapter([message(1)])

        async def expired(m):
            raise errors.FileReferenceExpiredError(request=None)
            yield b""

        a.stream = expired
        module = MediaDeduplication(db, a)
        rid = module.preview(-123)
        for _ in range(4):
            await module.tick()
        report = module.report(rid)
        print({"actual_worker_status": report["status"], "failures": report["failed"]})
        db.close()
    assert output == b"video" and client.refreshes > 0, (
        "GAP: expired reference stops the real download adapter without refreshing"
    )


asyncio.run(main())
