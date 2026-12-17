# Content Ops Balanced Rule AI Media Cleaning Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Upgrade content operations scanning from simple text ad deletion into a balanced rule + AI + media-aware cleaning flow that preserves valuable media, deletes pure text ads, and surfaces reusable rule candidates.

**Architecture:** Extend the existing `app/routers/content_ops.py` flow with structured Telegram message extraction, score-based rule evaluation, AI fallback for uncertain cases, and new action semantics. Keep V1.5 scoped to single messages and single media captions; defer OCR and media-group reconstruction to V2.

**Tech Stack:** FastAPI, Pydantic, Telethon, pytest/unittest, existing JSON/JSONL data files under `data/content_ops`.

---

## Tasks

1. Add structured message fields (`has_media`) to models used by screen/analyze/scan result.
2. Extract hidden links from Telegram entities and button URLs during scan fetch.
3. Upgrade rules to catch channel list CTA patterns (`频道 N + 点此加入`) and mention/bot-command signals.
4. Keep rules as strong first-pass, AI as second-pass fallback for uncertain cases.
5. Change sanitize behavior: media => keep media + clean caption; pure text ad => delete.
6. Add tests for new channel-list pattern matching.
7. Run verification (unit tests where env permits, plus syntax compile checks).
