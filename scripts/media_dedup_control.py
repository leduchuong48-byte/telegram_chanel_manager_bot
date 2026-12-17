"""Docker-local durable control only: never connects a Telegram session."""

from __future__ import annotations

import argparse
import json

from governance_control import runtime

from app.services.media_dedup_adapter import RuntimeMediaAdapter


class LedgerControlAdapter(RuntimeMediaAdapter):
    def enabled(self, chat):
        r = self.r
        return bool(
            r.settings.get("enabled")
            and chat in r.chat_ids
            and chat not in r.settings.get("exclude_chat_ids", [])
            and r.store.chat(r.account, chat)["capability"] in {"ready", "read_only"}
        )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "action",
        choices=[
            "preview",
            "execute",
            "status",
            "recover",
            "pause",
            "resume",
            "cancel",
            "approximate",
        ],
    )
    p.add_argument("--chat", type=int, required=True)
    p.add_argument("--run")
    p.add_argument("--rebuild-tags", action="store_true")
    p.add_argument("--watch", action="store_true")
    p.add_argument("--write-limit", type=int, default=0)
    p.add_argument(
        "--match-mode", choices=["approximate", "exact"], default="approximate"
    )
    args = p.parse_args()
    r = runtime("/app/config.json")
    r.media.io = LedgerControlAdapter(r)
    try:
        rid = args.run
        if args.action == "preview":
            rid = r.media.preview(
                args.chat,
                {
                    "rebuild_tags": args.rebuild_tags,
                    "watch": args.watch,
                    "write_limit": args.write_limit,
                    "match_mode": args.match_mode,
                },
            )
        elif args.action == "recover":
            r.media.recover(rid, chat_id=args.chat)
        elif args.action == "execute":
            r.media.execute(rid, chat_id=args.chat)
        elif args.action in {"pause", "resume", "cancel", "approximate"}:
            r.media.control(rid, args.action, chat_id=args.chat)
        if rid:
            value = r.media.report(rid)
            if value["chat_id"] != args.chat:
                raise ValueError("任务不属于指定群组")
        else:
            value = {"runs": r.media.list_runs(args.chat)}
        print(json.dumps(value, ensure_ascii=False))
    finally:
        r.db.close()


if __name__ == "__main__":
    main()
