# Real Business Testing Checklist (Staging Pre-release)

## Phase 0: Metadata

- [ ] Executor identified.
- [ ] Environment identified (staging name/address).
- [ ] Test window and rollback owner confirmed.

## Phase 1: Deployment Smoke

- [ ] Docker container is running.
- [ ] Service port is reachable.
- [ ] `/login` page loads.
- [ ] Admin login succeeds.
- [ ] `GET /api/config` works with auth and blocks without auth.
- [ ] Data/session/config persistence paths are writable and retained across restart.

## Phase 2: Web Admin Acceptance

- [ ] Config loads correctly in Web Admin.
- [ ] Config save works and persists.
- [ ] Invalid config path returns clear error.
- [ ] LLM settings update persists runtime fields (`timeout_ms`, `retry_count`, `fallback_provider_keys`).

## Phase 3: AI Runtime Acceptance

- [ ] Primary provider success path works.
- [ ] Primary provider failure triggers fallback provider.
- [ ] Fallback success returns successful business result.
- [ ] Dual-provider failure returns clear and actionable error.
- [ ] `GET /api/ai/metrics-summary` reflects request/fallback/success changes in `1h` window.
- [ ] `GET /api/ai/metrics-summary` reflects expected totals in `24h` window.

## Phase 4: Telegram Bot Business Flow

- [ ] dry_run mode detects duplicates without deletion.
- [ ] delete mode removes duplicate messages in authorized target.
- [ ] pending delete queue can be flushed via `/flush`.
- [ ] unauthorized target keeps data safe and produces failure evidence.

## Phase 5: Failure and Recovery

- [ ] Bad AI config rollback restores healthy state.
- [ ] Provider timeout simulation and recovery verified.
- [ ] Bot permission restore verified.
- [ ] Post-recovery sanity checks pass.

## Phase 6: Observability and Evidence

- [ ] Business evidence collected for each critical flow.
- [ ] System evidence collected for each critical flow.
- [ ] Metrics snapshots captured for before/after key scenarios.
- [ ] Logs and timestamps archived.

## Phase 7: Release Decision

- [ ] P0 count assessed.
- [ ] P1 list has fix/mitigation owner.
- [ ] P2 list recorded.
- [ ] Final recommendation issued: GO / NO-GO.
