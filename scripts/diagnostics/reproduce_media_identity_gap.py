"""Read-only, sanitized replay of the 1105/1277/1318 policy gap.

Exit 1 documents the present gap; this is a diagnostic, not a passing test.
No Telegram connection, production database, or real caption is used.
"""
from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tg_media_dedupe_bot.db import Database
from tg_media_dedupe_bot.source_cleanup_store import CleanupStore, same_content, unit


def example(mid: int, resource: int, tagged: bool):
    body = "示例视频说明"
    text = body + ("\n\n#剧情" if tagged else "")
    entities = []
    if tagged:
        data = {"_": "MessageEntityHashtag", "offset": len(body) + 2, "length": 3}
        entities.append(SimpleNamespace(to_dict=lambda: data))
    return unit([SimpleNamespace(
        id=mid, photo=None,
        document=SimpleNamespace(id=resource, mime_type="video/mp4"),
        message=text, entities=entities,
        date=datetime(2026, 10, 20, tzinfo=UTC),
        reply_to=None, fwd_from=None, noforwards=False, pinned=False,
        grouped_id=None, media=SimpleNamespace(spoiler=False),
    )])


def main() -> int:
    values = [example(1105, 6080352181238631062, True),
              example(1277, 6080352181238631062, False),
              example(1318, 6159096575499963243, True)]
    db = Database(":memory:")
    try:
        store = CleanupStore(db)
        for value in values:
            store.observe(8443414122, -1004435687749, value)
        decisions = []
        for value in values:
            canonical = store.canonical(8443414122, -1004435687749,
                                        value["signature"], content=value)
            decisions.append({"message": value["ids"][0],
                              "canonical": canonical["ids"] if canonical else [],
                              "duplicate": bool(canonical and canonical["key"] != value["key"])})
        gap = not decisions[1]["duplicate"]
        print(json.dumps({
            "same_resource_1105_1277": values[0]["signature"] == values[1]["signature"],
            "strict_same_content_1105_1277": same_content(values[0], values[1]),
            "same_caption_but_split_resource_1105_1318":
                values[0]["snapshots"][0]["text"] == values[2]["snapshots"][0]["text"]
                and values[0]["signature"] != values[2]["signature"],
            "current_planner": decisions,
            "verdict": "GAP: same-resource tag variants survive" if gap else "recognized",
            "third_message_content_hash": "unknown; different resource ID alone proves neither equality nor inequality",
        }, ensure_ascii=False, indent=2))
        return 1 if gap else 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
