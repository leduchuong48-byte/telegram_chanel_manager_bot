# Channel Manager AI Runtime Upgrade Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Build a production-safe AI runtime path with validated settings, deterministic fallback routing, and observable request metrics without breaking the existing dedupe pipeline.

**Architecture:** Keep API contracts in routers, policy resolution in `app/services/runtime_policy.py`, and execution/fallback logic in a new `app/services/ai_router.py`. Persist all runtime evidence in existing SQLite tables (`providers`, `models`, `ai_request_events`) and reuse `ai_health` endpoints for visibility.

**Tech Stack:** FastAPI, Pydantic, sqlite3, unittest/pytest, existing `Database` abstraction.

---

### Task 1: Add AI Runtime Settings Contract (TDD)

**Files:**
- Modify: `app/routers/settings.py`
- Test: `tests/test_settings_llm_api_unittest.py`

**Step 1: Write the failing test**

```python
def test_update_llm_settings_persists_runtime_policy_fields(self) -> None:
    result = asyncio.run(
        settings_router.update_llm_settings(
            provider_key="local-ai",
            base_url="https://api.example.com/v1",
            api_key="your-token",
            model="gpt-5-mini",
            use_responses_mode="auto",
            enabled="1",
            timeout_ms="9000",
            retry_count="1",
            fallback_provider_keys="backup-a,backup-b",
            _="admin",
        )
    )
    self.assertTrue(result.success)

    config = manager.get_config()
    ai_runtime = config.get("ai_runtime", {})
    self.assertEqual(ai_runtime.get("timeout_ms"), 9000)
    self.assertEqual(ai_runtime.get("retry_count"), 1)
    self.assertEqual(ai_runtime.get("fallback_provider_keys"), ["backup-a", "backup-b"])
```

**Step 2: Run test to verify it fails**

Run: `PYTHONPATH=. ./.venv/bin/pytest tests/test_settings_llm_api_unittest.py::LlmSettingsApiTest::test_update_llm_settings_persists_runtime_policy_fields -q`
Expected: FAIL with unexpected keyword argument or missing `ai_runtime` persistence.

**Step 3: Write minimal implementation**

```python
# app/routers/settings.py (inside update_llm_settings)

def _coerce_int(value: str | None, default: int) -> int:
    try:
        return int(str(value or "").strip())
    except ValueError:
        return default


def _parse_csv(value: str | None) -> list[str]:
    if value is None:
        return []
    return [item.strip() for item in str(value).split(",") if item.strip()]

ai_runtime = config.setdefault("ai_runtime", {})
ai_runtime["timeout_ms"] = max(1000, _coerce_int(timeout_ms, 10000))
ai_runtime["retry_count"] = max(0, _coerce_int(retry_count, 1))
ai_runtime["fallback_provider_keys"] = _parse_csv(fallback_provider_keys)
config_manager.update_config(config)
```

**Step 4: Run test to verify it passes**

Run: `PYTHONPATH=. ./.venv/bin/pytest tests/test_settings_llm_api_unittest.py::LlmSettingsApiTest::test_update_llm_settings_persists_runtime_policy_fields -q`
Expected: PASS

**Step 5: Commit**

```bash
git add tests/test_settings_llm_api_unittest.py app/routers/settings.py
git commit -m "feat: persist ai runtime policy settings"
```

### Task 2: Implement Effective Policy Resolver for Fallback Chain (TDD)

**Files:**
- Modify: `app/services/runtime_policy.py`
- Test: `tests/test_runtime_policy_unittest.py`

**Step 1: Write the failing test**

```python
def test_resolve_provider_chain_prioritizes_primary_then_configured_fallbacks(self) -> None:
    chain = runtime_policy.resolve_provider_chain(
        primary_provider_key="openai-main",
        configured_fallbacks=["", "openai-main", "backup-a", "backup-b", "backup-a"],
    )
    self.assertEqual(chain, ["openai-main", "backup-a", "backup-b"])
```

**Step 2: Run test to verify it fails**

Run: `PYTHONPATH=. ./.venv/bin/pytest tests/test_runtime_policy_unittest.py::RuntimePolicyTest::test_resolve_provider_chain_prioritizes_primary_then_configured_fallbacks -q`
Expected: FAIL with attribute error for missing `resolve_provider_chain`.

**Step 3: Write minimal implementation**

```python
# app/services/runtime_policy.py

def resolve_provider_chain(*, primary_provider_key: str, configured_fallbacks: list[str]) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()

    def _push(value: str | None) -> None:
        key = str(value or "").strip()
        if not key or key in seen:
            return
        seen.add(key)
        ordered.append(key)

    _push(primary_provider_key)
    for item in configured_fallbacks:
        _push(item)
    return ordered
```

**Step 4: Run test to verify it passes**

Run: `PYTHONPATH=. ./.venv/bin/pytest tests/test_runtime_policy_unittest.py::RuntimePolicyTest::test_resolve_provider_chain_prioritizes_primary_then_configured_fallbacks -q`
Expected: PASS

**Step 5: Commit**

```bash
git add tests/test_runtime_policy_unittest.py app/services/runtime_policy.py
git commit -m "feat: add deterministic provider fallback chain resolver"
```

### Task 3: Add AI Router with Retry/Fallback + Event Recording (TDD)

**Files:**
- Create: `app/services/ai_router.py`
- Test: `tests/test_ai_router_unittest.py`

**Step 1: Write the failing test**

```python
def test_route_retries_and_fallbacks_then_records_event(self) -> None:
    db = Database(db_path)
    db.upsert_provider(provider_key="main", display_name="main", provider_type="openai_compatible", base_url="http://a", enabled=True, use_responses_mode="auto", default_model="m1")
    db.upsert_provider(provider_key="backup", display_name="backup", provider_type="openai_compatible", base_url="http://b", enabled=True, use_responses_mode="auto", default_model="m2")

    adapter = FakeAdapter(sequence=[TimeoutError("x"), {"text": "ok", "latency_ms": 140}])
    result = route_ai_request(
        db=db,
        adapter=adapter,
        provider_chain=["main", "backup"],
        model_key="main:m1",
        prompt="ping",
        retry_count=1,
    )
    self.assertEqual(result["provider_key"], "backup")
    metrics = db.get_ai_request_metrics_by_provider(since_ts=0)
    self.assertEqual(metrics["backup"]["request_count"], 1)
    self.assertEqual(metrics["backup"]["fallback_count"], 1)
```

**Step 2: Run test to verify it fails**

Run: `PYTHONPATH=. ./.venv/bin/pytest tests/test_ai_router_unittest.py::AiRouterTest::test_route_retries_and_fallbacks_then_records_event -q`
Expected: FAIL because router module/function does not exist.

**Step 3: Write minimal implementation**

```python
# app/services/ai_router.py

def route_ai_request(*, db, adapter, provider_chain, model_key, prompt, retry_count):
    last_error = None
    for idx, provider_key in enumerate(provider_chain):
        for attempt in range(retry_count + 1):
            try:
                payload = adapter.generate(provider_key=provider_key, model_key=model_key, prompt=prompt)
                db.record_ai_request_event(
                    provider_key=provider_key,
                    model_key=model_key,
                    success=True,
                    fallback_used=idx > 0,
                    downgrade_used=False,
                    latency_ms=int(payload.get("latency_ms") or 0),
                )
                return {"provider_key": provider_key, **payload}
            except Exception as exc:
                last_error = exc
                if attempt == retry_count:
                    db.record_ai_request_event(
                        provider_key=provider_key,
                        model_key=model_key,
                        success=False,
                        fallback_used=idx > 0,
                        downgrade_used=False,
                        latency_ms=0,
                    )
    raise RuntimeError(f"all providers failed: {last_error}")
```

**Step 4: Run test to verify it passes**

Run: `PYTHONPATH=. ./.venv/bin/pytest tests/test_ai_router_unittest.py -q`
Expected: PASS

**Step 5: Commit**

```bash
git add tests/test_ai_router_unittest.py app/services/ai_router.py
git commit -m "feat: add ai router retry and fallback event logging"
```

### Task 4: Wire Router Into Provider Test/Probe Execution Path (TDD)

**Files:**
- Modify: `app/routers/providers.py`
- Modify: `tests/test_ai_metrics_summary_api_unittest.py`

**Step 1: Write the failing test**

```python
def test_provider_test_records_fallback_when_primary_fails(self) -> None:
    # Setup main+backup providers and inject adapter behavior
    # Expect metrics-summary to show fallback_count == 1 for backup provider
    summary = asyncio.run(ai_health_router.get_ai_metrics_summary(_="admin", window="1h"))
    backup = [item for item in summary.providers if item.provider_key == "backup"][0]
    self.assertEqual(backup.fallback_count, 1)
```

**Step 2: Run test to verify it fails**

Run: `PYTHONPATH=. ./.venv/bin/pytest tests/test_ai_metrics_summary_api_unittest.py::AiMetricsSummaryApiTest::test_provider_test_records_fallback_when_primary_fails -q`
Expected: FAIL because provider test path still hardcodes success on current provider only.

**Step 3: Write minimal implementation**

```python
# app/routers/providers.py
# replace static success recording in /test and /probe with ai_router.route_ai_request
# load fallback chain from config['ai_runtime']['fallback_provider_keys']
# call route_ai_request(...)
# keep API response contract unchanged
```

**Step 4: Run test to verify it passes**

Run: `PYTHONPATH=. ./.venv/bin/pytest tests/test_ai_metrics_summary_api_unittest.py -q`
Expected: PASS including fallback-related assertions.

**Step 5: Commit**

```bash
git add tests/test_ai_metrics_summary_api_unittest.py app/routers/providers.py
git commit -m "refactor: use ai router in provider test and probe flows"
```

### Task 5: Final Regression + Docs Update

**Files:**
- Modify: `README.md`
- Modify: `docs/plans/2026-04-16-channel-manager-ai-upgrade.md`

**Step 1: Write failing documentation check (manual gate)**

```text
Add a checklist item requiring docs to mention ai_runtime keys:
- timeout_ms
- retry_count
- fallback_provider_keys
```

**Step 2: Run targeted and broad verification**

Run: `PYTHONPATH=. ./.venv/bin/pytest tests/test_settings_llm_api_unittest.py tests/test_runtime_policy_unittest.py tests/test_ai_router_unittest.py tests/test_ai_metrics_summary_api_unittest.py -q`
Expected: PASS

Run: `PYTHONPATH=. ./.venv/bin/pytest tests/test_ai_health_api_unittest.py tests/test_providers_api_unittest.py tests/test_models_api_unittest.py -q`
Expected: PASS

**Step 3: Update docs with concrete examples**

```markdown
# README.md snippet
"ai_runtime": {
  "timeout_ms": 10000,
  "retry_count": 1,
  "fallback_provider_keys": ["backup-openai", "local-ollama"]
}
```

**Step 4: Re-run verification**

Run: `PYTHONPATH=. ./.venv/bin/pytest tests/test_settings_llm_api_unittest.py tests/test_runtime_policy_unittest.py tests/test_ai_metrics_summary_api_unittest.py -q`
Expected: PASS

**Step 5: Commit**

```bash
git add README.md docs/plans/2026-04-16-channel-manager-ai-upgrade.md
git commit -m "docs: document ai runtime fallback policy and validation"
```

## Notes for Executor

- Keep each task minimal and avoid cross-task scope creep.
- Do not modify unrelated failing tests in this branch.
- If contract changes are required, update tests first, then implement.
- If using subagents, require one code-review pass after each task commit.
