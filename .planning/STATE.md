---
gsd_state_version: "1.0"
milestone: v5.1
current_phase: 25
current_phase_name: passed
current_plan: 25-01 complete
status: Verified — v5.1 phases 23-25 complete
last_updated: "2026-12-05T06:19:23.989Z"
last_activity: 2026-12-05
last_activity_desc: "Completed quick task 261012-qwv: review quick fixes (B1, B2, S4, S5)"
state_head: 7a85d79f40607c76e344840dec51d72ddaffbfc6
progress:
  total_phases: 3
  completed_phases: 3
  total_plans: 3
  completed_plans: 3
milestone_name: "Operations: Config, Sessions, Multi-frame & Scheduling"
---

# pushframe — State

**Milestone:** v5.1 — Operations: Config, Sessions, Multi-frame & Scheduling
**Started:** 2026-09-29

## Current Position

Phase: 25 — VERIFIED (passed)
Current Plan: 25-01 complete
Total Plans in Phase: 1 (phase 25)
Status: Verified — v5.1 phases 23-25 complete

## Milestone Roadmap (v5.1, Phases 23-25)

- [x] Phase 23 — Config Wizard & Precedence (CFG-01..04)
- [x] Phase 24 — Token-First Sessions & Preflight Sweep (SEC-01..03, PRF-01..02)
- [x] Phase 25 — Multi-frame Mappings & systemd User Scheduling (MTF-01..03, TMR-01..03)

## Completed Milestones

- v4.0 — Local Google Photos Album Sync (2026-09-29)
- v5.0 — Distribution & Rename: pushframe packages (2026-09-29)

### Quick Tasks Completed

| # | Description | Date | Commit | Directory |
|---|-------------|------|--------|-----------|
| 261012-qwv | Review quick fixes: cache dir expanduser, private file permissions, STARTTLS fail-closed, report hashless visible frame assets | 2026-10-12 | 3de3782 | [261012-qwv-review-quick-fixes-cache-dir-expanduser-](./quick/261012-qwv-review-quick-fixes-cache-dir-expanduser-/) |
| 261014-e77 | Fail loud on truncated Google album listing: tokenless full page retry and metadata count gate | 2026-10-14 | 5445a3d | [261014-e77-fail-loud-on-truncated-google-album-list](./quick/261014-e77-fail-loud-on-truncated-google-album-list/) |
| 261014-nim | Review hardening batch 2: systemd unit quoting, pair-name and media-id path safety, manifest drift recovery, exact album match | 2026-10-14 | 2c2979a | [261014-nim-review-hardening-batch-2-systemd-unit-qu](./quick/261014-nim-review-hardening-batch-2-systemd-unit-qu/) |
| 261014-swa | Read the snAcKc continuation cursor structurally (inner[2]) - Google switched from AH_ to AKFE cursors | 2026-10-14 | 2206207 | [261014-swa-read-the-snackc-continuation-cursor-stru](./quick/261014-swa-read-the-snackc-continuation-cursor-stru/) |
| 261014-tlx | Detect Google wire-format drift: response fingerprint, failure diagnostics in reports, consecutive-failure escalation | 2026-10-14 | 7b234a0 | [261014-tlx-detect-google-wire-format-drift-response](./quick/261014-tlx-detect-google-wire-format-drift-response/) |
| 261018-dny | Fix crash: Frame.last_impression_at nullable in v5 .status traceback | 2026-10-18 | d3a7bc2 | [261018-dny-fix-crash-frame-last-impression-at-nulla](./quick/261018-dny-fix-crash-frame-last-impression-at-nulla/) |
| 261018-eh2 | google-album progress: per-page listing lines + tqdm on disk-weight measure | 2026-10-18 | 1d2cf9e | [261018-eh2-google-album-progress-per-page-listing-l](./quick/261018-eh2-google-album-progress-per-page-listing-l/) |
| 261018-evx | progress visibility sweep: frame/Google listing pages + SQS long-poll ticks (review A1-A3) | 2026-10-18 | 06a7775 | [261018-evx-progress-visibility-sweep-frame-google-l](./quick/261018-evx-progress-visibility-sweep-frame-google-l/) |
| 261021-c1k | per-account run lock for scheduled jobs | 2026-10-21 | 01849f8 | [261021-c1k-per-account-run-lock-for-scheduled-jobs](./quick/261021-c1k-per-account-run-lock-for-scheduled-jobs/) |
| 10 | deps: Pillow 13.0.0 + certifi 2026.10.19 (pip-audit clean) | 2026-10-21 | 7d75986 | — |
| 261203-98p | unattended runs: crash keeps footer and email; orphan cache sweep; real prune count | 2026-12-03 | 726fbd4 | [261203-98p-unattended-run-crash-report-and-cache-or](./quick/261203-98p-unattended-run-crash-report-and-cache-or/) |
| 261205-90i | google-sync hides only photos tracked from the album; --strict-mirror keeps the exact mirror | 2026-12-05 | 7e2ff84 | [261205-90i-google-sync-ne-masque-que-les-photos-sui](./quick/261205-90i-google-sync-ne-masque-que-les-photos-sui/) |
| 261205-9oc | Pre-release defect fixes: masked report emails, short-link refusal, doc corrections, distinct test JPEGs | 2026-12-05 | 7a85d79 | [261205-9oc-defauts-anterieurs-avant-5-1-42](./quick/261205-9oc-defauts-anterieurs-avant-5-1-42/) |

Last activity: 2026-12-05 - Completed quick task 261205-9oc: pre-release defect fixes
