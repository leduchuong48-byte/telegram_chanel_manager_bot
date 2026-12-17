# Channel Manager Bot Real Business Testing Design (2026-04-17)

## 1. Goal

Validate release readiness in a staging environment using real accounts, real Telegram groups/channels, and real AI providers.

This design focuses on proving that the system is safe to release, not only that unit/integration tests pass.

## 2. Scope

### In scope
- Deployment availability and persistence.
- Web Admin authentication and configuration lifecycle.
- AI runtime primary/fallback behavior and observability.
- Telegram bot core business flow (dedupe/delete/flush).
- Failure and recovery behavior.
- Evidence capture and release blocking decision.

### Out of scope
- New feature development.
- Deep performance benchmarking.
- Cross-region disaster recovery drills.

## 3. Environment and Preconditions

- Staging environment must be deployment-compatible with production.
- Docker compose startup path must match production style.
- Web Admin credentials must be available.
- At least two Telegram test targets are required:
  - One where bot has delete permission.
  - One where bot lacks delete permission (negative path).
- At least two AI providers are required:
  - Primary provider (stable).
  - Fallback provider (available when primary fails).

## 4. Test Data Strategy

- Media samples:
  - exact duplicate sample set;
  - same-content different filename sample set;
  - non-duplicate control sample set.
- AI request samples:
  - normal success;
  - primary timeout;
  - fallback success;
  - full failure (both providers fail).
- Config samples:
  - valid config;
  - boundary config;
  - invalid config.

## 5. Execution Order

1. Deployment smoke checks.
2. Web Admin acceptance checks.
3. AI runtime acceptance checks.
4. Telegram bot business-flow checks.
5. Failure and recovery checks.
6. Observability and rollback validation.

The order intentionally moves from low-cost to high-cost flows to reduce wasted effort.

## 6. Evidence Requirements

Each test case must provide both:
- Business evidence (what user/operator sees).
- System evidence (API response, logs, DB state, or metrics).

Minimum evidence for high-severity issues:
- raw API JSON or log snippet;
- clear timestamp and environment label;
- blocker severity classification.

## 7. Release Blocking Policy

- P0: blocks release.
- P1: high risk; must be fixed or explicitly mitigated with owner and timeline.
- P2: non-blocking quality issues; can be deferred.

Release recommendation is only allowed when:
- P0 count is zero;
- P1 has resolution/mitigation and owner.

## 8. Deliverables

- Execution checklist document.
- Execution record template.
- Updated deployment verification script.
- Runbook pointers in README and WEB_ADMIN_README.
