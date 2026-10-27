---
slug: s3-expiredtoken-long-run
status: resolved
trigger: "google-sync apply aborts mid-run with S3 PutObject ExpiredToken after ~1h — Cognito/STS creds never refreshed; misreported as account lockout"
created: 2026-10-21
updated: 2026-10-27
---

# Debug: S3 ExpiredToken on long google-sync apply runs

## Symptoms

- **Expected:** a long scheduled `pushframe google-sync "Nous" --frame "Cadre Salon" --apply --yes --scheduled` run (2555 items, paced by WriteBudget) keeps uploading for hours; the temporary AWS credentials obtained from the Cognito identity pool (S3Client / SQSClient via AWSClient.auth) are refreshed before/at expiry and the failed item is retried.
- **Actual:** run 2026-10-21T00:14:03+02:00 on host venus (pushframe 5.1.38) confirmed 1835 items in ~81 min, then aborted (rc=1, elapsed 4852s) through the "5 consecutive write failures" lockout breaker.
- **Error:** `google-sync failed: apply aborted: Aborted after 5 consecutive write failures -- this is the signature of an account lockout or a systemic cut-off (...) Last error: An error occurred (ExpiredToken) when calling the PutObject operation: The provided token has expired.` followed by the lockout advice "wait 60+ min from the abort ..." — which is wrong for this cause.
- **Timeline:** surfaces on any apply long enough to outlive the Cognito/STS credential lifetime (~1h). Short runs (nightly job, <1 min) never hit it.
- **Repro (offline):** fake an S3 client whose put_object raises botocore ClientError code `ExpiredToken` (or `ExpiredTokenException`/`RequestExpired`) after N calls; run the apply path; observe no re-auth and abort via the lockout breaker.

## Expected fix shape

- Refresh Cognito credentials (re-run AWSClient.auth / rebuild the boto3 client) proactively before the credential `Expiration`, and/or reactively on ExpiredToken, then retry that item once.
- ExpiredToken must never feed the consecutive-failure lockout breaker nor emit the account-lockout message.
- Same concern applies to SQSClient (frame-ack poll) — check it.
- Keep offline suite green: `uv run --extra dev pytest -q -m "not live"`.

## Current Focus

bug_class: Bohrbug (deterministic: any apply that outlives the Cognito credential lifetime)
known_pattern_candidate: "breaker-counts-per-item-errors — breaker fed by failures that carry no information about the account (sibling; seam classify_write_failure)"
hypothesis: AWSClient.auth() fetches Cognito credentials ONCE at construction and S3Client/SQSClient bake them as STATIC keys into boto3 clients; nothing tracks Credentials.Expiration or refreshes. After ~1h every put_object raises ClientError(ExpiredToken); execute_plan's prep loop classifies it FAILURE_SYSTEMIC (no rule matches) -> note_failure x5 -> ConsecutiveWriteFailureError + lockout advice.
status_note: FIX APPLIED + offline guardrail ACCEPTED (13/13 mutants killed, revert-and-reconfirm passed, 871 passed). Awaiting real-world confirmation: the next >1h scheduled google-sync apply on venus.
next_action: user/orchestrator confirms on venus (next long apply completes, journal shows 'Refreshing AWS temporary credentials' INFO lines or the 'AWS credentials renewed N time(s)' summary line, no 'consecutive write failures'); then archive_session (move to resolved/, append the drafted KB entry from Resolution.prevention)

reasoning_checkpoint:
  hypothesis: "S3Client/SQSClient bake the ONE set of Cognito temporary credentials fetched at construction into boto3 clients as STATIC keys and never read Credentials.Expiration, so ~1h after construction every put_object raises botocore ClientError(ExpiredToken). execute_plan's prep loop sends it through classify_write_failure, which has no rule for it -> FAILURE_SYSTEMIC -> note_failure; 5 such items in a chunk raise ConsecutiveWriteFailureError with the lockout wording, and gsync prints the 60-min anti-abuse advice. The SQS poll (same credential lifetime) would fail the same way, and because it sits inside the chunk try after select_asset, one poll error attributes ALL prepped items + feeds the breaker."
  confirming_evidence:
    - "code: awsclient.py auth() stores credentials once, never reads Expiration; s3client/sqsclient pass them as static aws_access_key_id/secret/session_token (botocore never refreshes static keys); no refresh method exists anywhere"
    - "scratchpad repro_expired.py: S3 fake raising ClientError(ExpiredToken) after 3 calls -> ABORT count=5, succeeded=0, message ends 'Last error: An error occurred (ExpiredToken) when calling the PutObject operation: The provided token has expired.' -- byte-identical to venus"
    - "scratchpad repro_expired.py: SQS receive_message raising ExpiredToken -> ABORT count=5 succeeded=0 AFTER select_asset was sent for all 12 items and batch_update never was"
    - "timeline: venus apply phase ~60 min (1835 items ~ 74 budget tokens = 30 burst + 0.75/min x 60) = Cognito default credential lifetime"
  falsification_test: "If, after the fix, an S3 fake that raises ExpiredToken until refresh_credentials() is called still yields ConsecutiveWriteFailureError (or any note_failure), or if an AWSClient whose Expiration is in the past/within the margin does not re-run Cognito auth before the next put_object/receive_message, the fix is wrong. Also wrong if a NON-expiry S3 ClientError (e.g. AccessDenied) stops tripping the breaker."
  fix_rationale: "Root cause is the absence of credential lifecycle management, made catastrophic by the breaker classifying expiry as systemic. Fix both layers: (1) AWSClient tracks Expiration and refreshes proactively before each S3/SQS call when within a margin (re-running the live-proven get_id + get_credentials_for_identity sequence and rebuilding the boto3 client via the subclass auth()); (2) the seam gains FAILURE_CREDENTIALS_EXPIRED (ClientError codes ExpiredToken/ExpiredTokenException/RequestExpired/TokenRefreshRequired) handled at the prep call site by refresh + ONE retry of the item, never note_failure; an expiry that survives the refresh (or a failing refresh) aborts with a typed AwsCredentialsError that names the real cause (clock/network) instead of the lockout advice; (3) the observational SQS poll is caught locally (never gates the chunk), refreshing SQS credentials on expiry."
  blind_spots: "Live Cognito Expiration parsing is assumed tz-aware (botocore timestamp shape) -- naive values are treated as UTC defensively. The exact SQS error code for an expired token under the JSON/awsQueryCompatible protocol is not live-observed (both ExpiredToken and ExpiredTokenException matched). Refresh re-runs get_id (a new unauthenticated identity per refresh, same as every run today) rather than reusing the IdentityId -- identity reuse is a live-API assumption not probed, deliberately not adopted. Not verified live: a real >1h apply on venus."
  candidate_causes:
    - "code: no credential refresh / Expiration tracking in AWSClient/S3Client/SQSClient (CONFIRMED, necessary)"
    - "code: classify_write_failure treats ExpiredToken as systemic -> breaker + lockout wording (CONFIRMED, turns a recoverable condition into a misreported abort)"
    - "config/environment: Cognito identity-pool credential lifetime (1h, server-side, not configurable by us) + WriteBudget pacing making applies last hours -- contributing condition we do not control"
    - "environment: host clock skew (would surface as RequestExpired) -- not indicated by the venus error (ExpiredToken, not RequestTimeTooSkewed/RequestExpired)"
  and_gate: "yes -- the abort needs (a) no refresh (code) AND (b) an apply longer than the credential lifetime (config/env: WriteBudget pacing x 2555 items). Fixing (a) removes the failure; reclassifying the breaker input removes the misreport for any residual expiry (clock skew, early revocation)."

## Evidence

- timestamp: 2026-10-21
  checked: knowledge-base.md (Phase 0)
  found: KB match breaker-counts-per-item-errors -> root cause was the breaker counting failures that carry no information about the account (local content errors); fix was the classify_write_failure seam (_FAILURE_RULES, first match wins, unknown = systemic). Why not caught: breaker tests only fed write-surface failures. Recurrence guard: tests/test_breaker_item_failures.py incl. test_s3_upload_failures_stay_systemic (explicitly notes "ExpiredToken gets its own class in the sibling session s3-expiredtoken-long-run"). Also KB select-asset-401-unauthorized: breaker is deliberately status-agnostic for anything that touched the write surface.
  implication: same class of defect (breaker fed by a non-lockout systemic-looking failure); extend the seam with a credential-expiry class rather than exempting all S3 errors (S3 failures must stay systemic).

- timestamp: 2026-10-21
  checked: pushframe/aws/awsclient.py, s3client.py, sqsclient.py (full)
  found: AWSClient.__init__ -> auth(pool_id): cognito.get_id + get_credentials_for_identity, stores self.credentials ONCE; Credentials.Expiration (Cognito 'timestamp' -> tz-aware datetime) is never read. S3Client.auth / SQSClient.auth build boto3 clients with STATIC aws_access_key_id/secret/session_token -- botocore cannot refresh static keys. No refresh method, no expiry check, no pool_id/identity_id kept. upload_file/receive_message/get_queue_url call the boto3 client directly.
  implication: credentials die at Expiration (Cognito default 1h) and every later S3/SQS call raises ClientError(ExpiredToken/ExpiredTokenException). Confirms the 'no refresh exists' half of the hypothesis by code reading.

- timestamp: 2026-10-21
  checked: callers -- gsync.run_google_sync L790-791, cli.run_sync L2035-2036, doctor L86-87, aura.upload_image L175/L194
  found: S3Client()/SQSClient() constructed ONCE per apply (gsync/cli/doctor) and injected into execute_plan for the whole run. Venus: elapsed 4852s total (download/staging precedes the apply), 1835 items confirmed (~37 chunks x 2 writes = ~74 budget tokens = 30 burst + 0.75/min x ~60 min) -> the apply phase ran ~60 min, matching the Cognito credential lifetime.
  implication: timeline consistent with credential expiry at construction + ~1h.

- timestamp: 2026-10-21
  checked: pushframe/sync.py execute_plan upload chunk (L940-1180) + seam (L170-221)
  found: (1) prep loop `except Exception` -> classify_write_failure(e): only ItemContentError is FAILURE_PER_ITEM; ClientError(ExpiredToken) -> FAILURE_SYSTEMIC -> upload_failures + note_failure. S3 prep precedes the SQS poll in each chunk, so the first 5 expired put_objects of a chunk trip the breaker (exactly venus' 'Last error: ... (ExpiredToken) when calling the PutObject operation'). (2) sqs_client.receive_message (documented 'Best-effort/observational poll only -- never gates success or failure (Pitfall 3)') sits INSIDE the chunk try AFTER select_asset: any poll exception lands in the chunk-level generic `except Exception` -> ALL prepped files attributed failed + note_failure each -> a 50-item chunk trips the breaker on one poll error, after select_asset was already sent and batch_update never was.
  implication: two call sites to fix: the per-file prep loop (refresh + retry once, never note_failure) and the SQS poll (catch locally -- it must not gate the chunk; refresh on expiry).

- timestamp: 2026-10-21
  checked: botocore 1.43.36 service models (cognito-identity GetCredentialsForIdentity Credentials shape; sqs metadata)
  found: Credentials.Expiration is a 'timestamp' (botocore returns a tz-aware datetime). SQS uses the JSON protocol with awsQueryCompatible -> an expired session token may surface as code 'ExpiredToken' (query-compat translated) or 'ExpiredTokenException' (raw JSON __type). S3 codes: 'ExpiredToken' ("The provided token has expired."), 'TokenRefreshRequired' ("The provided token must be refreshed."); SigV4 'RequestExpired'. botocore has no built-in retry/refresh for these codes on static credentials.
  implication: the expiry predicate must match {ExpiredToken, ExpiredTokenException, RequestExpired, TokenRefreshRequired} on botocore ClientError.response['Error']['Code'].

- timestamp: 2026-10-21
  checked: offline repro (scratchpad repro_expired.py) -- execute_plan, 12 JPEGs in one chunk, S3 fake raising ClientError(ExpiredToken) after 3 uploads; second scenario SQS receive_message raising ClientError(ExpiredToken)
  found: S3: ABORT ConsecutiveWriteFailureError count=5, succeeded=0, 8 S3 calls, message ends 'Last error: An error occurred (ExpiredToken) when calling the PutObject operation: The provided token has expired.' (byte-identical to venus). SQS: ABORT count=5 succeeded=0 -- select_asset already sent for all 12, batch_update never sent.
  implication: hypothesis CONFIRMED for both call sites; the SQS case is worse (orphan select_asset placeholders) though venus died on S3 first (S3 prep precedes the poll in each chunk).

- timestamp: 2026-10-21
  checked: RED run of tests/test_aws_credential_refresh.py before the fix
  found: 31 failed / 1 passed -- incl. 5x ConsecutiveWriteFailureError '... Last error: An error occurred (ExpiredToken) when calling the PutObject operation ...' (the venus message), the SQS-poll ExpiredToken/RuntimeError/NonExistentQueue cases tripping the breaker, missing CREDENTIAL_REFRESH_MARGIN / is_expired_credentials_error / AwsCredentialsError / clock seam. The one pre-fix pass is a guard (non-expiry AccessDenied S3 errors still trip the breaker).
  implication: the tests bite on the reported symptom.

- timestamp: 2026-10-21
  checked: fix applied + full offline suite + guardrail (mutants, revert-and-reconfirm)
  found: tests/test_aws_credential_refresh.py 32/32; `uv run --extra dev pytest -q -m "not live"` 871 passed (839 + 32 new), 0 warnings, no pre-existing test changed. 13 manual mutants at the fix sites all KILLED. Revert (git checkout -- pushframe/) -> 31 failed + repro aborts again; git apply -> 32 passed. Post-fix repro: S3 fake WITHOUT refresh_credentials -> AwsCredentialsError ('... The Pushd account is fine ... Last error: ... ExpiredToken ...'), SQS-poll expiry -> no abort.
  implication: fix verified offline; see Resolution.verification.

## Eliminated

## Resolution

live_verification: |
  2026-10-27, closed by user decision with the expiry path NOT exercised live. venus ran 5.1.40 from 2026-10-21:
  the SALON-CADRE catch-up completed on 2026-10-22 (rc=0, 1582 s: 544 uploaded / 193 hidden / 287 re-shown), and
  every nightly run 10-23..10-27 was rc=0. No run went past the 1 h credential lifetime, so no
  'Refreshing AWS temporary credentials' line has been observed yet. The fix is proven only by the offline
  guardrail (32 tests, 13/13 mutants killed). Reopen if ExpiredToken / AwsCredentialsError appears in a venus log.

root_cause: "Credential lifecycle gap AND misclassification. (1) code: AWSClient.auth() fetched the Cognito identity-pool temporary credentials ONCE at construction; S3Client/SQSClient baked them into boto3 clients as STATIC keys (botocore never refreshes those) and nothing read Credentials.Expiration or refreshed -- so ~1 h after S3Client() was constructed every put_object raised botocore ClientError(ExpiredToken). (2) code: execute_plan's prep loop sent that error through classify_write_failure, which had no rule for it -> FAILURE_SYSTEMIC -> note_failure; five expired puts in a chunk raised ConsecutiveWriteFailureError with the account-lockout wording and gsync printed the 60-min anti-abuse advice. (3) code, same lifetime: the best-effort SQS poll sat inside the chunk try after select_asset, so an SQS expiry attributed every prepped item as failed (batch_update never sent) and fed the breaker once per item. AND-gate: (code) no refresh + (config/env) a WriteBudget-paced apply (2555 items) lasting longer than the server-side 1 h credential lifetime."

fix: |
  1. pushframe/aws/awsclient.py: AWSClient keeps pool_id, exposes credentials_expiration (tz-aware; naive read as UTC;
     None when Cognito omits it), refresh_credentials() (re-runs the live-proven get_id + get_credentials_for_identity
     via self.auth(), so S3Client/SQSClient.auth rebuild their boto3 client) and ensure_fresh_credentials()
     (refresh when now >= Expiration - CREDENTIAL_REFRESH_MARGIN, 5 min). Injectable `clock`. Also hosts
     EXPIRED_CREDENTIAL_ERROR_CODES = {ExpiredToken, ExpiredTokenException, TokenRefreshRequired, RequestExpired}
     and is_expired_credentials_error(exc) (botocore ClientError only).
  2. s3client.py / sqsclient.py: PROACTIVE -- ensure_fresh_credentials() before put_object/head_object and
     get_queue_url/receive_message; `clock` kwarg forwarded.
  3. pushframe/sync.py seam: FAILURE_CREDENTIALS_EXPIRED + _FAILURE_RULES row (is_expired_credentials_error) after the
     ItemContentError row; unknown stays systemic. New AwsCredentialsError(AuraError) (last_error, result, refreshed,
     refresh_error) whose message names the real cause (refresh failure / clock skew) and carries none of the lockout
     advice. ExecutionResult.credential_refreshes counter.
  4. execute_plan REACTIVE call sites: prep loop uses prep_with_credential_retry(path) -> on FAILURE_CREDENTIALS_EXPIRED
     refresh s3_client ONCE (duck-typed refresh_credentials) and retry the item ONCE; never note_failure, never budget
     reconcile; an expiry surviving the refresh, a failing refresh, or a client without refresh -> AwsCredentialsError
     (re-raised past the generic prep branch). SQS poll moved into poll_frame_ack(): any exception is logged and
     ignored (it is documented best-effort and must not gate the chunk); an expiry there refreshes the SQS client.
  5. Reporting: gsync gets an `except AwsCredentialsError` branch ('google-sync failed: ...' = report subject, confirmed
     count, 'No wait is needed') before the generic lockout-advice branch; cli.run_sync gets the same branch; both
     summaries print 'AWS credentials renewed N time(s) mid-run ...' when N > 0.

verification:
  target_test: { result: pass, detail: "tests/test_aws_credential_refresh.py 32/32; RED before the fix 31 failed (incl. 5x the venus ConsecutiveWriteFailureError '... (ExpiredToken) when calling the PutObject operation'), 1 pre-fix pass = guard (non-expiry S3 errors still trip the breaker)" }
  mutation_check: { result: pass, reason_if_skipped: "no mutmut/Stryker in this repo -> 13 manual mutants, driving the target test file", mutant_killed: "M1 rule removed, M2 refresh-without-retry, M3 proactive refresh disabled, M4 margin > vs >=, M5 SQS poll re-raises, M6 AwsCredentialsError swallowed by generic prep branch, M7 refresh not counted, M8 refresh without client rebuild, M9 ExpiredTokenException missing, M10 retry expiry re-raised raw, M11 S3 put skips freshness check, M12 SQS receive skips freshness check, M13 naive Expiration not normalised -- all 13 KILLED" }
  no_op_deletion: { result: pass, deletion_justified_by_rca: true, detail: "diff is additive; the only removed lines are the inline receive_message/logger.debug (moved into poll_frame_ack) and the seam comment's 'to add a class (e.g. expired AWS credentials ...)' TODO now fulfilled" }
  adjacent_tests: { result: pass, suites_run: ["full offline suite -m 'not live': 871 passed, 0 warnings (DeprecationWarning=error); no existing test modified"] }
  revert_and_reconfirm: { result: pass, bug_returned_on_revert: true, fixed_on_reapply: true, detail: "git diff -- pushframe/ saved as a patch, checkout -> 31 failed + scratchpad repro aborts with the venus message; git apply -> 32 passed" }
  oracle_type: specified (symptom spec: expiry refreshed + item retried once, never the breaker/lockout wording; non-expiry S3 errors still trip at exactly MAX), boundary neighbours: refresh margin -1s / exact / expired+1s; expiry cadence 1 / MAX-1 / MAX / MAX+1 uploads over a 2*MAX+2-item chunk
  guardrail_verdict: accepted

commit: 90bfb15 (fix(aws): refresh Cognito credentials on long runs; ExpiredToken never feeds the lockout breaker)

files_changed:
  - pushframe/aws/awsclient.py
  - pushframe/aws/s3client.py
  - pushframe/aws/sqsclient.py
  - pushframe/sync.py
  - pushframe/gsync.py
  - pushframe/cli.py
  - tests/test_aws_credential_refresh.py

prevention: |
  Draft KB entry (append at archive time):
  ## s3-expiredtoken-long-run — long paced apply outlives the 1 h Cognito AWS credentials; ExpiredToken misreported as an account lockout
  - Error patterns: ExpiredToken, The provided token has expired, PutObject, ReceiveMessage, ExpiredTokenException, RequestExpired, TokenRefreshRequired, botocore ClientError, Aborted after 5 consecutive write failures, account lockout message, wait 60+ min, google-sync apply aborted, long run, ~1h, Cognito, temporary credentials, S3Client, SQSClient, AWSClient.auth
  - Root cause(s): AWSClient fetched Cognito temporary credentials once and S3Client/SQSClient baked them as static boto3 keys with no Expiration tracking/refresh; classify_write_failure had no rule for ExpiredToken (-> systemic -> breaker -> lockout wording); the best-effort SQS poll inside the chunk try failed the whole chunk on any error; AND (config/env) WriteBudget-paced applies last longer than the 1 h credential lifetime
  - Fix: proactive refresh in AWSClient.ensure_fresh_credentials (5-min margin) before every S3/SQS call; seam class FAILURE_CREDENTIALS_EXPIRED handled in execute_plan by ONE refresh + ONE retry per item (never note_failure / budget reconcile), unrecoverable -> typed AwsCredentialsError with the real cause; SQS poll caught locally (poll_frame_ack); gsync/cli report it without lockout advice
  - Why not caught: no gate existed for this class -- the AWS clients had zero tests (every suite injects duck-typed S3/SQS fakes), no test ran a "long" apply with a clock, and the breaker's S3 test (test_s3_upload_failures_stay_systemic) deliberately left ExpiredToken to this session
  - Recurrence guard: tests/test_aws_credential_refresh.py (test_s3_upload_refreshes_proactively_within_the_margin[margin-1s/margin/expired+1s], test_long_run_keeps_refreshing_every_lifetime, test_expired_token_mid_run_refreshes_and_retries_the_item[1,4,5,6], test_expiry_surviving_the_refresh_aborts_with_a_credentials_error, test_non_expiry_s3_client_errors_still_trip_the_breaker, test_any_failing_sqs_poll_never_gates_the_chunk, test_google_sync_credentials_abort_names_the_cause_not_a_lockout); key lesson: any credential with an expiry must be tracked where it is minted -- a static-key boto3 client is a time bomb in a process that can run for hours

out_of_scope_findings:
  - "Pre-existing, all gsync abort branches (TripDetected/generic/now credentials): confirmed items' manifest entries are NOT persisted on abort; the next run re-derives them from the frame md5 -- true for passthrough JPEG/PNG/HEIC, but a reduced container (GIF/MPO, first frame re-encoded) has a frame md5 != staged md5, so after an abort it would be planned for upload again (duplicate on the frame). The 'will NOT upload them twice' wording is therefore not exact for GIF/MPO items confirmed before an abort."
  - "Refresh re-runs get_id (a new unauthenticated Cognito identity per refresh, ~1 per hour of apply), same as every construction today. Reusing the IdentityId (what the Android SDK's caching provider does) is a live-API assumption not probed -- deliberately not adopted; candidate for a disposable probe."
  - "doctor's write probe: an AwsCredentialsError there still prints 'VERDICT: NO-GO — writes are refused from this machine' (the recorded detail carries the real message). Doctor runs with freshly-minted credentials, so this is near-unreachable; not changed."
  - "Per-account flock around whole google-sync/sync runs: explicitly out of scope (follow-up quick task)."
  - "CHANGELOG.md [Unreleased] entry not written (this repo commits changelog entries separately)."

## Specialist Review

- specialist_hint: python (target skill python-expert-best-practices-code-review). The Skill tool was not available in the session-manager context, so the skill was not run.
- Manual check by the session manager instead: the default clock is UTC-aware and a naive Expiration is normalised to UTC, so the expiry comparison cannot raise TypeError. refresh_credentials() re-runs the same unsigned Cognito get_id + get_credentials_for_identity sequence used at construction, and S3Client/SQSClient.auth rebuild their boto3 clients from it. The queue URL is a plain string and stays valid across a refresh. Offline suite re-run by the manager: 871 passed, 8 deselected. Verdict: LOOKS_GOOD; no change suggested.
