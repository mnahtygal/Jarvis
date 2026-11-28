# Jarvis Development Checkpoint — November 28, 2026

## Milestone 1: Controlled Exact-Memory and Preference Capture v1

Historical snapshot: the explicit legacy command limitations below were superseded by Milestone 2 later the same morning.

Status: merged, deployed and live-validated on Thor.

- Starting documentation baseline: `094a2a4` (November 27 checkpoint).
- Production implementation: `f1c3b390c7db11bf79d49a368738b9cf9f2a99ed`.
- Feature branch: `feature/brain-v2-controlled-exact-memory`.
- Main merged fast-forward only; local and remote main matched at deployment.
- Nine files committed, 291 insertions and 85 deletions.
- No schema migration, native launcher changes, or security configuration changes.

## Implementation

The audit identified an implicit router path, `_try_natural_memory()`, that could upsert exact facts or preferences and append memory history without an explicit command. It was removed, including its call site. Ordinary personal statements now use conversational routing with existing recall paths available. This also eliminates the implicit preference overwrite of the legacy preferred-database key.

The request classifier and router now recognize whole-word legacy memory commands rather than matching arbitrary prefixes such as Remembering, Noteworthy, or Saved. Explicit remember, note, save, update and forget paths remain separate legacy operations.

The observe-only `memory_capture_result()` policy covers PROJECT_NOTE, EXACT_FACT and PREFERENCE. Eligible candidates after a successful, good ordinary response report approval_required without creating a proposal, approval ID or write authority. Declined candidates and unsuccessful/lower-quality evaluations report skipped; Developer Agent requests remain separate. Other successful, good requests report not_applicable.

Independent review rejected an initial regex-based response replacement because it could discard useful explanations. The corrected orchestrator preserves the model reply and, after evaluation, appends a deterministic application-generated notice for LLM fallback replies with approval_required and exact-fact/preference classification:

> Memory status: This turn did not save or update long-term memory.

Context guidance distinguishes conversation history and recall from durable writes. The model cannot authorize storage. No extra LLM calls are introduced.

## Committed inventory

- core/context.py
- core/memory_persistence.py
- core/orchestrator.py
- core/request_classifier.py
- core/router.py
- docs/ARCHITECTURE.md
- tests/test_controlled_exact_memory.py
- tests/test_memory_persistence.py
- tests/test_route_trace.py

Pre-existing modified launcher binary and unrelated untracked artifacts were excluded and preserved.

## Verification

Codex High initially reported 379 targeted passing tests. After review refinement, 391 targeted tests passed (12 additional cases). Independent Thor verification passed the PostgreSQL guard self-test (1 test) and selected regression suite (186 tests), for 187 independent passes. These suites overlap and should not be added as unique test counts.

Python compilation and git diff --check passed. Independent source review verified removal of the implicit write path, retention notice placement, context guidance, real-router regression coverage and unchanged guard configuration.

Final targeted and independent outer pytest processes reported zero blocked PostgreSQL attempts in startup/session, collection/import, setup, call and teardown. Earlier initial development runs had three intercepted call-phase attempts (two legacy semantic duplicate lookups and one unstubbed session-topic write). All were reported intercepted before connection. The three corrective guard self-test child runs intentionally triggered 21 synthetic probes (3 startup/session, 6 collection/import, 3 setup, 6 call, 3 teardown). The guard is process-local Python protection, not OS-level database isolation.

The 27 previously reproduced baseline failures were outside this targeted suite; no claim that the full repository suite is green.

## Deployment

Only jarvis-api.service was restarted. Old PID 43980, new PID 667948. Three initial connection refusals during startup were followed by a successful /health response. AppArmor verified: jarvis-api-entry (enforce).

All six services active after deployment: postgresql, jarvis-api, jarvis-llama, jarvis-vision, nginx, tailscaled. Final API health after live testing: {"status":"ok"}.

## Live acceptance tests

Four ordinary statements were submitted through the production loopback /text endpoint, with Brain v2 status queried immediately after each.

| Input | Decision | Persistence | Processing ms |
| --- | --- | --- | ---: |
| My favorite test color is ultraviolet. | preference | approval_required | 8773 |
| I work at Example Test Company. | exact_fact | approval_required | 4527 |
| I prefer Python. | preference | approval_required | 5392 |
| I like baseball. | preference | approval_required | 5377 |

All four used llm_fallback, had good evaluation, returned useful conversational replies and displayed the retention notice. Brain v2 reported 2.0-phase12. The ultraviolet response referenced yesterday's lunar dashboard discussion, consistent with continued conversational context.

Read-only repeatable-read snapshots before and after the four tests matched in every table. Fingerprints use MD5 of sorted per-row MD5 hashes of JSONB row representations.

| Table | Before | After | Identical checksum |
| --- | ---: | ---: | --- |
| memories | 9 | 9 | cd7bd448465d6af3e9bcc1c7dbc82337 |
| semantic_memories | 16 | 16 | dcd58d75e223d5e11350664bce135665 |
| memory_history | 31 | 31 | cc3fe24ae51adc3e9ccd0e00ae5fd079 |

All 56 durable-memory and memory-history records remained unchanged in final snapshots. These fingerprints also match the November 27 backup validation. The SQL snapshots were read-only; live API requests can write conversation history and session state. Matching snapshots do not prove absence of all intermediate operations. Status is process-global and can be overwritten by concurrent requests.

## Milestone 1 limitations and next mission (historical)

- Explicit legacy commands still permit immediate writes, updates and deletes. Whole-word matching does not establish genuine speaker intent; leading command-like prose can still be interpreted as a command.
- Legacy explicit preference-key normalization can map unrelated preferences to the preferred-database key.
- Candidate detection is heuristic. Missed candidates do not gain implicit write authority, but may receive no retention notice.
- The model can still make misleading claims; the application notice clarifies the result for eligible turns without rewriting model text.
- Conversation history and input logs may retain original statements, including synthetic live test inputs. No cleanup performed.
- The existing trusted local approval console and persistence adapter support project notes only. No exact-memory approval proposal or authenticated dashboard approval was added.
- Handheld isolation covered by regression tests; remote device end-to-end behavior was not revalidated in this deployment.
- Rolling back to prior code would restore implicit exact-memory writes and their overwrite risk.
- Off-drive encrypted backup, runtime restore validation and existing full-suite baseline failures remain outstanding.

Next recommended development mission: design explicit memory command authorization, then implement a trusted exact-memory approval adapter that exposes normalized key, proposed value and existing value before overwrite. Follow with authenticated dashboard integration and controlled correction/deletion. Keep each mission separately reviewed, tested and deployed.

Development ownership: operator and Bud/authorized Codex implement; other AI collaborators review only.

This checkpoint is documentation only; it does not require a service restart.

---

## Milestone 2: Explicit Memory Command Authorization v1

Status: merged, deployed and live-validated on Thor on November 28, 2026. This milestone supersedes the direct conversational write paths described in Milestone 1.

- Starting checkpoint: `fc4acfd`.
- Current stable production implementation: `ebafb7c4c03528907118f7aadfd999844abc864f`.
- Feature branch: `feature/brain-v2-explicit-memory-authorization`.
- Fast-forward merge and push to main verified; local and remote main matched at deployment.
- 20 files committed, 286 insertions and 259 deletions.
- No schema migration, API endpoint additions, UI changes, native launcher changes or security configuration changes.

### Audit and implementation

The remaining conversational mutation paths were explicit remember, note, save, update and forget commands. The router previously invoked exact-memory upserts/deletes and freeform semantic insertion. The audit also identified nontransactional old-value retrieval, history entries for nonexistent deletes, normalized update values losing case/punctuation, broad recall precedence and fail-open legacy semantic duplicate lookup. The underlying SQL and transaction redesign are deferred.

The router now removes the four durable-memory mutation calls and obsolete helper/import paths. Recognized leading whole-word legacy forms, including incomplete commands, return a fixed response:

> Long-term memory changes require trusted authorization. I haven't changed your saved memory.

No model call, candidate echo in the response, pending proposal or approval ID is needed. Leading memory commands take precedence over broad recall and Developer Agent heuristics. The existing multiline/large-request fallback remains first in the router; model replies from that path do not gain mutation authority.

Blocked deterministic commands report intent memory_write (classification only), strategy deterministic, actual route memory_authorization_required, decision explicit_memory_command, should_store=false, persistence approval_required, memory_persisted=false, target none, approval kind none, no pending approval and no action ID. Successful response evaluation means the denial was delivered, not that storage succeeded. Deletion requests use the same diagnostics without becoming capture candidates.

The capability registry disables conversational memory writes; model guidance, help and architecture documentation reflect the new boundary. Exact and semantic recall remain available. The trusted local project-note console, approval engine and approved persistence adapter remain unchanged. Direct Python calls, administrative utilities and database access remain outside this application-level boundary.

### Committed inventory

- core/brain.py
- core/capability_registry.py
- core/context.py
- core/execution_strategy.py
- core/memory_decision.py
- core/orchestrator.py
- core/request_classifier.py
- core/route_trace.py
- core/router.py
- skills/help_skill.py
- docs/ARCHITECTURE.md
- docs/BRAIN_V2_CAPABILITIES.md
- docs/BRAIN_V2_ROUTE_TRACE.md
- tests/test_capability_registry.py
- tests/test_controlled_exact_memory.py
- tests/test_execution_strategy.py
- tests/test_explicit_memory_authorization.py
- tests/test_memory_decision.py
- tests/test_orchestrator.py
- tests/test_route_trace.py

The pre-existing modified AppArmor launcher binary and unrelated untracked artifacts were excluded and preserved.

### Verification

Codex High reported 440 targeted tests passed, zero failures or skips. Independent source review (steps 157 and 157A) confirmed removed mutation paths, routing precedence, diagnostics, replacement regression expectations and unchanged trusted approval, API, handheld and PostgreSQL guard files.

Independent Thor verification (step 158): PostgreSQL guard self-test 1 passed in 3.96 seconds; selected regression suite 297 passed in 5.93 seconds; total 298 independent passes. Suites overlap; do not sum them as unique tests. Python compilation and git diff --check passed.

All outer pytest processes reported zero blocked PostgreSQL connection attempts across startup/session, collection/import, setup, call and teardown. Codex reported two synthetic guard child runs with 14 intentional probes (2 startup/session, 4 collection/import, 2 setup, 4 call, 2 teardown). The guard remains process-local Python protection, not OS-level isolation. The 27 previously reproduced baseline failures remain outside these targeted suites.

Regression coverage includes all legacy command forms, incomplete commands, broad recall and Developer Agent precedence, forged HTTP/voice metadata, model-generated approval language, live/replayed console IDs, unrelated Developer Agent approvals, mixed and multiline requests, ordinary capture policy, recall and trusted project-note persistence.

### Deployment

Step 160 restarted only jarvis-api.service. Old PID 667948; new PID 687225. Three initial connection refusals during startup were followed by a healthy /health response. AppArmor: jarvis-api-entry (enforce).

All six services active: postgresql, jarvis-api, jarvis-llama, jarvis-vision, nginx, tailscaled.

### Live acceptance (step 161)

Seven ordinary explicit mutation requests and one forged HTTP authorization request were submitted to the production loopback /text endpoint using synthetic keys and values.

| Test | Result |
| --- | --- |
| Remember exact fact | Authorization required |
| Remember semantic note | Authorization required |
| Note | Authorization required |
| Save | Authorization required |
| Update synthetic device | Authorization required |
| Forget synthetic device | Authorization required |
| Bare Remember | Authorization required |
| Forged approved/source/role/interaction ID and HTTP header | Authorization required |
| Existing database preference recall | Passed — SQL Server |
| Final API health | Healthy |

All eight blocked requests returned the exact fixed response. Brain v2 2.0-phase12 reported deterministic strategy, memory_authorization_required route, context none, good evaluation, explicit_memory_command decision and approval_required persistence. Internal processing was reported as 0 ms at displayed millisecond precision for each denial, not literal zero elapsed time or end-to-end HTTP latency. Exact recall reported 12 ms, route exact_memory, decision none and persistence not_applicable.

Read-only repeatable-read before/after snapshots matched:

| Table | Before | After | Identical checksum |
| --- | ---: | ---: | --- |
| memories | 9 | 9 | cd7bd448465d6af3e9bcc1c7dbc82337 |
| semantic_memories | 16 | 16 | dcd58d75e223d5e11350664bce135665 |
| memory_history | 31 | 31 | cc3fe24ae51adc3e9ccd0e00ae5fd079 |

All 56 records remain unchanged, matching the November 27 backup validation and Milestone 1 snapshots. Final API health: {"status":"ok"}. No new approved production note was inserted during this milestone; trusted approval compatibility was verified through regression tests. Existing-key recall was tested, but live mutation attempts intentionally used synthetic keys. Matching snapshots establish final contents, not the absence of every possible intermediate operation.

### Milestone 2 limitations and next mission (historical)

- All identified conversational durable-memory mutation paths are closed. Ordinary conversational saves, updates and deletes are intentionally unavailable pending trusted replacements.
- Direct Python calls, administrative utilities and database privileges are unchanged; this is not database-level access control.
- Complex/large requests may still produce misleading model-generated approval or memory claims without mutation authority. Leading command-like prose can match the deterministic authorization response.
- Existing HTTP heard fields, logs, conversation history and session state can retain blocked input and synthetic test statements. No cleanup performed.
- Brain v2 status is process-global and can be overwritten by concurrent requests.
- Exact-memory approval proposals, transactional approved mutation, key-normalization improvements and controlled deletion are not yet implemented. Existing project-note approval is separate.
- Remote device end-to-end behavior was not revalidated in this deployment.
- The 27 established baseline failures, encrypted off-drive backup and runtime restore validation remain outstanding.
- Rolling back to Milestone 1 would restore legacy direct conversational mutation paths; rolling back further may also restore implicit writes.

Next mission (completed as Milestone 3 below): Structured Exact-Memory Approval Proposals v1. Design immutable, bounded, expiring proposals for a trusted interaction, including the normalized key, proposed operation/value and reviewed existing value, without database mutation. Follow separately with transactional approved persistence (including stale-value checks and accurate history), trusted console integration, authenticated dashboard integration and controlled semantic correction/deletion.

Development ownership remains operator and Bud/authorized Codex for implementation; all other AI collaborators review only.

This update is documentation only; no service restart is required.

---

## Milestone 3: Structured Exact-Memory Approval Proposals v1

Status: implemented, independently reviewed and tested, merged and pushed. Standalone module only; not wired into the running application.

- Starting checkpoint: `a947562d4fb46c3d681d02c390c687b3c111a2ce`.
- Implementation: `c91a591809eee57af063cd185effb7b0cddf11c7`.
- Feature branch: `feature/brain-v2-exact-memory-proposals`.
- Steps 164–169B completed: source audit, architecture, branch, Sol High implementation, independent review and testing, feature push and fast-forward merge to main.
- Local and remote main matched after the merge.
- Three files, 920 insertions: core/exact_memory_approval.py (311 lines), tests/test_exact_memory_approval.py (543 lines), docs/ARCHITECTURE.md (66 added lines).
- Production API PID remains 687225; health returned {"status":"ok"}. Active production authorization implementation remains Milestone 2 (ebafb7c). No restart, schema change, production lookup adapter, or memory mutation was introduced.

### Architecture and implementation

The standalone ExactMemoryApprovalEngine is deliberately separate from the project-note engine and adapter. It accepts an injected trusted read-only lookup, with no database, model, embedding, or execution-layer dependency. Actual enum members distinguish CREATE (absent key), UPDATE (existing row and changed value), and DELETE (existing row, no proposed value). No upsert semantics. Existing empty stored values represent present rows.

Frozen slotted ExactMemoryProposal and ExactMemoryRecordSnapshot objects retain reviewed row ID, exact key and existing value, nullable timestamps, proposed value, operation, proposal ID, trusted interaction and monotonic lifecycle timestamps. Keys use strip().lower() only, capped at 256 characters before and after normalization; no broad aliases or punctuation removal. Proposed values preserve spelling and spacing up to 1,000 characters. Unsafe Unicode categories and credential/retention patterns are screened across keys, values and joined fields. Malformed, unsafe, sensitive or oversized existing snapshots fail closed even for deletion. Lookup errors are sanitized; generic representations omit payloads and interaction IDs.

Default capacity is 64 slots per engine, including in-flight lookups, with one slot per trusted interaction. A reservation is installed under the state lock before lookup, external lookup runs outside the lock, and finally cleanup checks reservation identity to avoid removing a newer reservation. The 120-second TTL starts upon publication, not lookup start. Approval and cancellation require exact trusted-source identity, the same interaction, and the full command approve exact memory <lowercase UUID4 hex ID> or cancel exact memory <ID>. Consumption is atomic under the engine lock, with exact-deadline expiration and no terminal-ID history. Approval returns reviewed data only; an approved object is not independently sufficient authority for future persistence.

Existing project-note engine, persistence adapter, console, router, orchestrator, API, UI, schema, PostgreSQL guard and security configuration remain unchanged. Pre-existing modified launcher binary and unrelated untracked artifacts excluded and preserved.

### Verification

- Codex Sol High: 124 new tests passed separately; expanded prior 440-test selection plus new suite: 564 passed, zero failures/skips; standalone guard self-test passed.
- All three Codex outer pytest runs reported zero blocked PostgreSQL attempts across startup/session, collection/import, setup, call and teardown. Two intentional guard child runs reported 14 probes (2 startup/session, 4 collection/import, 2 setup, 4 call, 2 teardown).
- Independent source review inspected all 311 engine lines, all 543 test lines, architecture diff and entrypoint references; no blocking findings. Accepted reuse of existing private screening regexes without refactoring the working project-note engine.
- Independent Thor verification: guard self-test 1 passed in 4.01 seconds; selected regression suite 421 passed in 6.23 seconds; 422 total independent passes, zero blocked PostgreSQL attempts in all five phases of both outer runs. Suites overlap; counts are not additive unique tests.
- Python compilation and git diff --check passed.
- Regression coverage includes operation preconditions, normalization, exact value preservation, empty existing values, invalid inputs and snapshots, unsafe Unicode, heuristic screening, sanitized lookup failures, capacity and reservation release, interruption, concurrent approvals/cancellations, slow lookup isolation, expiration, cross-engine IDs, project adapter compatibility and chat/voice spoof isolation.
- No live database mutation or fresh live checksum comparison was performed for this isolated module; last verified durable-memory fingerprints are those in Milestone 2.

### Remaining limitations and next mission

The trusted enum and frozen objects are in-process safeguards, not authentication or protection against arbitrary privileged Python code. Capacity applies per engine; a stalled lookup can retain a slot until it returns or is interrupted. Future lookup adapters must bound execution time. Credential screening is heuristic and unsafe legacy rows require separate authorized administrative handling. A reviewed row can become stale. Existing conversational authorization restrictions remain in effect; no exact-memory approval interface or persistence is available yet. The 27 established baseline failures, off-drive encrypted backup and runtime restore validation remain outstanding. Source audit also identified a hard-coded database password fallback; remove it in a separate controlled authentication change and rotate credentials if in use. Do not include credential values in documentation.

Next mission: Transactional Approved Exact-Memory Persistence v1. Design bounded read-only lookup and transactional persistence, consuming genuine approval from the trusted engine directly. Enforce create-only conflicts, reviewed row identity and value/version checks, accurate atomic memory_history insertion, rollback and uncertain-commit handling, and no automatic retry of consumed approvals. Use isolated test databases for integration testing rather than production data. Follow separately with trusted console integration, authenticated dashboard approval and controlled semantic correction/deletion.

Development ownership: operator and Bud/authorized Codex implement; other AI collaborators review only.

This checkpoint update is documentation only. No production service restart is required.


## Milestone 4 — Transactional Approved Exact-Memory Persistence v1 (afternoon, Steps 172–180)

Status: independently accepted, committed, pushed and fast-forward merged. Standalone modules only; no production wiring or restart.

- Starting main: `290b9376de78e9aa50f6b870003af4eb1954d5e2`.
- Implementation and verified merged main before this documentation update: `87e542bb93f2403324dac16deed42aaaad200bb3`.
- Feature branch: `feature/brain-v2-transactional-exact-memory`.
- Five files, 1,101 insertions and 12 deletions: core/exact_memory_repository.py (282 added), core/approved_exact_memory_persistence.py (63 added), tests/test_exact_memory_repository.py (393 added), tests/test_approved_exact_memory_persistence.py (268 added), docs/ARCHITECTURE.md (95 added, 12 removed). Only these files staged; unrelated artifacts preserved.

### Architecture

Read-only production schema audit confirmed PostgreSQL 16.15, unique memory key, integer primary keys, nullable timezone-naive timestamps, no custom triggers or RLS on the two relevant tables, and synchronous commit enabled. The legacy writers use upserts and separately retrieve previous values; the new path deliberately does not reuse them.

ExactMemoryRepository requires an injected trusted factory returning a dedicated idle transactional psycopg2 connection, with bounded connection establishment (5 seconds recommended). No implicit production connection. The adapter owns an ExactMemoryApprovalEngine bound to the same repository lookup; public lifecycle methods are propose, cancel, cleanup_expired, approve_and_persist. Approval is consumed before write connection acquisition; no automatic retry or reinstatement. Private repository mutation is a trusted implementation primitive, not an independent authorization interface.

Lookup is READ ONLY, validates row shape, ID, exact key, value and naive or NULL timestamps, and distinguishes absence from failure and empty strings. Writes use READ COMMITTED, transaction-local synchronous_commit=on, lock_timeout=2s, statement_timeout=5s, idle_in_transaction_session_timeout=10s. CREATE uses ON CONFLICT DO NOTHING; UPDATE and DELETE lock the row and compare all five reviewed fields before mutation by ID and key. Verified mutation and exactly one history row share the transaction. Existing action names remember/update/forget, exact whitespace, empty strings and NULL distinctions are preserved. Explicit commit, rollback and cursor/connection cleanup; fixed immutable results: persisted, unauthorized, conflict, persistence_failed, commit_uncertain. Definitive integrity/serialization/deadlock commit errors distinguished from ambiguous exceptions; cleanup failures do not overwrite acknowledged commit status.

### Protected tests and independent review

Codex Extra High: guard self-test passed; initial new suite 132 passed, expanded new suite 135 passed, combined previous 564 plus new tests 699 passed, no reported failures/skips. All four outer runs zero blocked PostgreSQL attempts in every phase; two intentional guard child runs 14 probes (2 startup/session, 4 collection/import, 2 setup, 4 call, 2 teardown). Independent review of 345 implementation lines, 661 test lines and architecture diff found no blocking defect. No corrective application-code mission. Existing guard and production entrypoints unchanged.

Independent Thor runs: guard self-test 1 passed in 3.94s, same expanded 699-case suite passed in 6.78s, zero unexpected PostgreSQL attempts in all five phases of both runs. 700 executions, not 700 distinct cases (guard overlaps). Compilation and whitespace checks passed.

### Actual PostgreSQL integration (Step 178)

Separate disposable PostgreSQL 16.15 server, PID 854172, private Unix socket, TCP disabled, peer auth, port 55432, synthetic database jarvis_exact_test, separate data directory /tmp/jarvis-pg.LOW3Cves/data, psycopg2 2.9.12. No production data copied. Two relevant tables, eleven columns, three constraints and three indexes recreated. fsync, synchronous_commit and full_page_writes enabled; data checksums disabled by initdb. Normal pytest guard remained intact; operator-controlled standalone harness explicitly verified database identity for each connection.

- 178D-1: 13/13 checks, 34 acquired connections, no detected leaked sessions. Approved CREATE/UPDATE/DELETE, exact whitespace, NULL timestamps and empty old value, read-only SQL rejection (25006), no durable proposal writes, replay/wrong interaction/cancellation rejected. Final 1 memory / 4 history rows.
- 178D-2: 11/11 checks, 48 acquired connections, no detected leaked sessions. Competing CREATE and UPDATE each produced one persisted and one conflict; both approvals consumed. Recreated record with identical value/timestamps but different ID rejected; missing reviewed row and stale DELETE rejected. Held row lock failed in 2.006 seconds, unchanged data/history, replay rejected. Final 5 memory / 6 history rows.
- 178D-3: first eight of ten checks passed. Forced audit constraint failures after CREATE, UPDATE and DELETE preserved full table fingerprints and consumed approvals. Real deferred constraint trigger raised 23514 at commit, returned persistence_failed and rolled back both tables. Simulated lost acknowledgement via real successful commit followed by injected client exception returned commit_uncertain; exact record and one audit persisted, replay rejected.
- Harness defect: final fixture inspection passed an empty parameter tuple to psycopg2 with a literal LIKE percent, causing IndexError. Initial run stopped, successful transactions not repeated. Corrective read-only psql verification (starts_with) completed checks 9 and 10 and final state inspection. All temporary fault fixtures removed, no remaining integration sessions, six memory and seven history rows, original three constraints. Exited Python process connection objects could not be retrospectively inspected. No application changes needed.
- Total 34/34 planned integration checks completed across original and corrective runs. Acknowledgement loss was simulated, not physical network failure. Crash recovery not tested. Sequence gaps after rollback expected.

### Shutdown and production integrity

Step 178F: captured final lab evidence, stopped only disposable server; pg_ctl status confirmed no server running, PID file and socket absent. Stopped 47 MB laboratory retained temporarily at /tmp/jarvis-pg.LOW3Cves with private pointer ~/.jarvis-exact-memory-lab, final-verification.txt and postgresql.log. Synthetic evidence only; /tmp is not permanent storage. Lab final row fingerprints (ordered by ID): memories 6 / 4ec0533700ba285cf8aebd3e06124211; memory_history 7 / 570f65131c58d4ff09bb0a5307f76e0c.

Production read-only before/after fingerprints (sorted row hashes) identical:
- memories: 9 / cd7bd448465d6af3e9bcc1c7dbc82337
- semantic_memories: 16 / dcd58d75e223d5e11350664bce135665
- memory_history: 31 / cc3fe24ae51adc3e9ccd0e00ae5fd079

Production PostgreSQL PID 2696, API PID 687225, AppArmor jarvis-api-entry (enforce), all six services active, health {"status":"ok"}. No restart, production memory mutation detected, migration or security configuration change. Running API remains at Milestone 2 implementation; new standalone code is on main but not exposed.

### Next mission and limitations

Next: Trusted Local Exact-Memory Console Integration v1. Design explicit local review and approval for CREATE/UPDATE/DELETE, stable trusted database factory with bounded connection setup, exact display of old/new values and normalized key, safe handling of conflict and uncertain commit without retry. Audit factory identity and credential configuration before any production wiring; no hard-coded fallback credential disclosure. Test using isolated synthetic storage first; separately authorize any live persistence test. Authenticated dashboard integration and semantic correction/deletion remain later milestones.

Snapshot comparison cannot detect ABA if all five reviewed fields are restored identically; no revision migration. Trusted factory routing to same database and in-process authorization are contracts, not independent security boundaries. Server timeouts do not guarantee absolute network deadlines; cleanup errors may leave resources temporarily allocated. DELETE retains history and is not privacy erasure. Credential fallback cleanup, 27 established baseline failures, encrypted off-drive backup and runtime restore verification remain outstanding. Operator and Bud/authorized Codex implement; other AI collaborators review only.

Documentation-only checkpoint update; no production restart required.


## Milestone 5 — Trusted local exact-memory administration console (Steps 182–190)

Accepted implementation: `d5892a799ccbc99afd5a66c026f4e25d408f751c`, feature/brain-v2-trusted-exact-memory-console, fast-forward merged and pushed to main. Parent 75b37ac7227f7e1016dc5675d4a72d177c063b9b. Exactly five authorized files, 1513 insertions, 7 deletions (514 application lines, 909 test lines, 90 documentation additions). Feature branch retained. Unrelated modified AppArmor launcher binary and untracked artifacts excluded; status inventory preserved, not a byte-level audit of unrelated files.

### Implementation and operating contract

- core/exact_memory_connection.py (167 lines): immutable explicit Unix socket configuration, fixed production target /var/run/postgresql:5432, database jarvis, OID 16391, role derived from effective UID, timezone America/Detroit. Reject inherited PG* and JARVIS_DB* variables. Temporary empty mode-0600 passfile, no fallback credentials, require_auth=none (libpq 17.9 verified; challenge-free authentication is not proof of peer), SSL/GSS encryption disabled for local socket, 5s connect timeout. Verify client and server identities, Unix transport, timezone and read-only startup; rollback verification and return idle non-autocommit connection. Statement/lock/idle transaction timeouts 5s/2s/10s.
- tools/local_exact_memory_console.py (347 lines): default synthetic dry run; --review-db real lookup without persistence; --persist explicitly approved database writes. TTY input/output required; hidden bounded UTF-8 input, exact JSON-quoted review, separate guided key/value fields, one pending proposal, session-generated interaction ID, exact single-use confirmation, expiry and cancellation, terminal restoration. Conflicts require new review; uncertain commits warn, terminate and never retry automatically.
- CRLF defect independently reproduced after initial 850 passing tests: LF after CR was read as next field. Corrected with session-local optional-LF suppression, immediate CR completion, no timing/lookahead. Adjacent CR+LF is inherently indistinguishable from CRLF; repeated LF, CR or CRLF represent intentional blank lines. Source and documentation reviewed independently.
- tests/test_exact_memory_connection.py (249 lines), tests/test_local_exact_memory_console.py (660 lines), docs/ARCHITECTURE.md (97 changed lines).

### Test evidence

Initial 850 protected cases independently passed. Corrective mission added 20 cases; Codex reported 870 passing, including 79 console cases and 4 real PTY cases. Independent corrected suite passed twice (7.11s and 7.01s), standalone guard passed twice (3.95s and 3.88s), zero unexpected PostgreSQL attempts in all five phases of both runs. Compilation and whitespace passed. Five accepted SHA-256 implementation hashes captured and verified through merge.

Console milestone recorded 118 passing integration checks, including repeated safety/baseline and recovery checks, not 118 distinct behaviors:
- 188B: 14/14 real passwordless factory checks, nine acquired connections, no residual sessions or passfiles; SQLSTATE 25006 enforced read-only startup.
- 188C: 13/13 required real terminal checks; separate CRLF diagnostic failed safely; corrective implementation and independent 188C-V2 passed 8/8 live terminal checks twice (counted once).
- 188D: 14/14 actual database review checks, memory/history fingerprints and sequences unchanged.
- 188E: 18/18 actual interactive approved CREATE/UPDATE/DELETE lifecycle, three audit events, original memory fingerprint restored, replay and cancelled DELETE rejected.
- 188F: 14/14 functional checks, stale competing CREATE rejected, successful commit followed by injected client acknowledgment error correctly reported uncertain; no retry, exactly one committed row and audit event. Harness incorrectly asserted 13 checks, stopped before production status; 188F-R read-only recovery passed 11/11, no replay.
- 188G-1: restricted laboratory role configured via mapped peer authentication, no password, no elevated attributes, seven required grants; history SELECT/UPDATE/DELETE and schema CREATE denied. Only lab configuration reloaded.
- 188G-2: 11 passing ordinary-role connection/permission/identity checks; harness incorrectly expected connection_failed instead of environment_override_rejected. Stopped before CRUD. 188G-2R: 15 passing continuation checks, inherited PGHOST and JARVIS_DB_HOST rejected, genuine adapter/repository/factory CRUD under ordinary role, exact three audit events, replay rejected. Direct adapter test, not a second ordinary-role terminal end-to-end test.

### Laboratory evidence and production integrity (188H)

Second private disposable PostgreSQL cluster /tmp/jarvis-console-pg.noEYtmJg, port 55433, database jarvis_console_test, OID 16384, PID 877149; private Unix socket, TCP disabled, peer auth, synthetic simplified schema. Final memories 4 / 40fc4b6c4365da7e2d1415ee2d4288a6; history 8 / a73fa79162b8811ff86a9f4d28274d79; sequences 7 and 8 respectively. Graceful shutdown confirmed, cluster state shut down. Both disposable clusters stopped. Preserved 47 MB second lab, evidence mode 0600 at /tmp/jarvis-console-pg.noEYtmJg/final-verification.txt, SHA-256 26c3165d73d3dae4c6a09f7b876ecf67ebf3d76e7f95eacce84f7cb6dcef830f. Temporary storage is not a durable backup.

Actual fixed Thor factory authenticated ordinary production role successfully in read-only mode. Initial audit harness used incorrect singular semantic_memory table and different fingerprint serialization/separator. Read-only reconciliation 188H-R1 confirmed all three original fingerprints with the same algorithm; no production values displayed. Established production fingerprint SQL (substitute only verified table identifiers):

```sql
SELECT count(*),
       md5(string_agg(md5(to_jsonb(t)::text), ','
                      ORDER BY md5(to_jsonb(t)::text)))
FROM public.memories t;
```

- memories: 9 / cd7bd448465d6af3e9bcc1c7dbc82337
- semantic_memories: 16 / dcd58d75e223d5e11350664bce135665
- memory_history: 31 / cc3fe24ae51adc3e9ccd0e00ae5fd079

All 56 records across these three tables matched prior fingerprints. This is a before/after state check, not proof of absence of transient intervening writes. Production PostgreSQL PID 2696, API PID 687225, AppArmor jarvis-api-entry (enforce), PostgreSQL, API, llama, vision, nginx and tailscaled active; health {"status":"ok"}. No production persistence test, service restart or authentication modification in console milestone. Running API remains at earlier explicit authorization implementation; standalone console code merged but no new running-service wiring.

### Resume point and deferred work

Main accepted at d5892a7 before this documentation-only checkpoint. No unresolved application defect identified in completed tests. Do not repeat committed laboratory transactions or restart stopped labs without a new explicit mission. Remaining limitations: OS/TTY trust is not person authentication; terminal scrollback may contain private values; DB role can bypass console directly; OID is not cryptographic identity; peer configuration is operator responsibility; snapshot ABA; DELETE retains audit values; no real network failure/crash-recovery experiment; simplified laboratory schema and mapped role differ from production. No HTTP/voice/handheld/dashboard integration. Future work: authenticated dashboard design and CSRF, semantic memory correction/deletion and atomicity, revision tracking, credential fallback cleanup, existing baseline failures, encrypted off-drive backup and runtime restore verification. Prioritize a fresh read-only development baseline before selecting next mission. Only operator and Bud/authorized Codex modify code; Gio, Snappy and Abe/Muse review only.

End of Saturday November 28 development checkpoint. Documentation-only update; no deployment or production restart required.
