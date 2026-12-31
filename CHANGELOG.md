# Changelog

## [1.12.1] - 2026-12-31

### Changed

- Cap TorchInductor compile workers, add opt-in Cue max_scored cap, eliminate O(N*M) report/log queries, and report SQLite freelist bloat

## [1.12.0] - 2026-12-31

### Added

- Add Antigravity hook installer and serving parity fixes (#125, #128)

## [1.11.2] - 2026-12-31

### Changed

- Document full-text must-know denies on Claude Code and their budget, in parity with Chromeria #1592

## [1.11.1] - 2026-12-25

### Changed

- Scope write-path shell matching to written segments and redirect targets in parity with Chromeria #1546, and document write-path (#121)

## [1.11.0] - 2026-12-24

### Added

- Add write-path exact-key support in parity with Chromeria #1531 (#119)

## [1.10.1] - 2026-12-23

### Changed

- Deliver OpenCode 2.x tool-hook rules through tool results and permission errors instead of patching earlier user messages (#117)

## [1.10.0] - 2026-12-22

### Added

- `contextmd-asks generate --allow-remote-endpoint` accepts a non-loopback `http` or `https` generator endpoint, such as a Tailscale CLIProxyAPI. URLs that have credentials, a query, a fragment, no host, an invalid port, whitespace or control characters are still refused. Requests still never use a proxy and never follow a redirect. `--api-key-env NAME` reads a key from that environment variable when the client is built and sends it as `Authorization: Bearer`. It fails closed if the name is invalid, or if the value is unset, blank or contains CR, LF or other non-header characters. Errors name only the variable. Neither flag reaches `generator.params_json`, and the key is never put on argv, logged or stored. The defaults stay loopback-only with no `Authorization` header. Endpoint and key errors now stop the run before the sidecar is opened (#115).

## [1.9.1] - 2026-12-22

### Added

- `contextmd-asks generate` can disable thinking, cap completion tokens, vary the retry temperature and seed, and use the bundled v3 prompt or a custom template. The generator records active options and the prompt hash. Defaults still use v1 (#113).

### Fixed

- A missing or null completion `content` now raises `AskError` with a safe reason for the retry and skip log (#113).

## [1.9.0] - 2026-12-22

### Added

- Cue can pin `qwen3-0.6b` (`Qwen/Qwen3-Reranker-0.6B` at `e61197ed`) and gives variants an opt-in knowledge `cascade`: a two-stage gate (a `gate_variant` scores admitted knowledge cards, `gate_min` opens the gate, `top_m` cards reach the primary model in one pass) or a single-model `gate_min`, plus a per-query `max_knowledge_cards` cap. Pinned entries are never gated or capped, ties go to the card received first, dropped cards are absent from `scored_ids`, and card replies add `cascade_gate_open`, `cascade_gate_max`, `cascade_gate_ms`, `cascade_promoted` and `cascade_capped_out`. Invalid or contradictory cascades refuse the config, a missing or unexpected gate scorer refuses startup, and calibration refuses cascade variants. Variants without a cascade and requests without cards are unchanged (#111)

## [1.8.0] - 2026-12-22

### Added

- bin/contextmd-calibrate chooses the four Stage-2 thresholds on fresh live windows, verifies flex_w8a8 against sdpa_bf16 on a family-disjoint half (at most 1% fire flips per boundary, zero recompiles, one sequence) and writes the knowledge.json policy block only when every gate passes: release support counts eligible positive families, the search skips tuples with replay byte violations and is re-checked against an exact replay, and flips are gated on both halves; Cue card replies echo a variant's optional stage2_contract and policies (#108)

## [1.7.0] - 2026-12-22

### Added

- Cue renders V2 routing cards itself for requests whose entries carry a `card`: whole-request validation, fixpoint secret redaction, the 90-token shrink and stateless admission into one 12,288-token sequence, with a single tokenizer lock. Requests without cards are unchanged. An asks sidecar adds the audited seed import, a candidate-only generator, an exhaustive leakage check and a backup export (#106)
- Card requests need `prefilter_top_k` to be the integer 0 and name the offending entry in every HTTP 400; the fixed pack is checked before any card is built, and in-gate scoring packs the planned token lists without encoding again. The asks generator never uses a proxy or follows a redirect, accepts a `/v1` endpoint, fills its prompt in one pass, takes strict JSON only and skips a document after any second completion failure (#106)

## [1.6.0] - 2026-12-21

### Added

- Cue variants can opt into FlexAttention with startup shape checks and persistent Inductor graph caching. SDPA remains the default.

## [1.5.0] - 2026-12-21

### Added

- Cue preserves Unicode, scores pinned entries outside the shortlist and reports scored IDs. The yes/no projection uses fp32 and judge cards separate deliveries from repository text.

## [1.4.1] - 2026-12-21

### Changed

- Bound tool moment windows

## [1.4.0] - 2026-12-16

### Added

- Fix MAX_ENTRIES=64 Cue outage with BM25 pre-filtering, eliminate CUDA CPU spin-wait and BrokenPipeError spam, surface cue/rejected health alerts, and optimize hook and SQLite health queries (#97)

## [1.3.2] - 2026-12-03

### Changed

- Contract tests expect the session and resolved store path that Chromeria records (#94)

## [1.3.1] - 2026-12-03

### Changed

- Give user messages up to 1.6 s for Cue, temporarily, until Cue answers at least 98% of them within the old limit (about 0.9 s) over one day on bestia and rocky (toolboxmd/chromeria#248)

## [1.3.0] - 2026-11-18

### Added

- Serve OpenCode 2.x from the same OpenCode plugin file, keeping 1.x

## [1.2.3] - 2026-11-18

### Changed

- Make four path tests agree with the resolved-root contract on macOS

## [1.2.2] - 2026-10-15

### Changed

- Redraw the feature map around the four-layer architecture in #84

## [1.2.1] - 2026-10-15

### Changed

- Use database import completeness for OpenCode health

## [1.2.0] - 2026-10-14

### Added

- Add an optional Great Library pointer and persist it in OpenCode native history

## [1.1.0] - 2026-10-14

### Added

- Require native context receipt before ignored labels

## [1.0.0] - 2026-10-14

### Changed

- Flat YAML Libraries replace recursive stores, derive exact-key and Cue membership from one header, preserve long knowledge as full-read pointers, and discover project Libraries by convention.

## [0.6.3] - 2026-10-14

### Changed

- Command keys keep unquoted words and single quoted tokens, skip quoted prose and literal heredoc bodies, and scan executed substitutions and dequoted shell scripts (toolboxmd/chromeria#232).

## [0.6.2] - 2026-10-14

### Changed

- The OpenCode plugin releases a reply it drops before the model sees it, so the reservation does not wait out the settle window. A reply already shown stays reserved until it settles.

## [0.6.1] - 2026-10-14

### Changed

- moment/unjoined rates only sessions that joined a Chromeria run, so outside Claude Code sessions and deploy-check probes no longer file false defects (#64, toolboxmd/chromeria#253)
- A filed moment status whose moments include rows with no kind (a cut before the body parsed) names them `unknown kind` instead of crashing the health run before it files or saves its window (rocky, 2026-10-14).

## [0.6.0] - 2026-10-13

### Added

- The daily health check reports Cue speed, timeouts, lost and unavailable Cue moments per harness and kind, server time, budget cuts, unsettled replies and tool calls with no pre-tool row from Agent Observer, and files a rate only when it got worse (#57).

## [0.5.7] - 2026-10-13

### Changed

- The serving hook waits up to 2 s (connect 1 s) and the OpenCode plugin 2 s while Cue is new, so slow moments are no longer cut (toolboxmd/chromeria#248).

## [0.5.6] - 2026-10-13

### Changed

- docs/map.md maps ContextMD's parts to their Issues and PRs for Chromeria's Map tab (toolboxmd/chromeria#235)

## [0.5.5] - 2026-10-13

### Changed

- Path keys match files a shell command names, in the Python matcher and a contract test (toolboxmd/chromeria#234).

## [0.5.4] - 2026-10-13

### Changed

- The Grok hook waits up to 4 s for serving, inside Grok's 5 s hook timeout, so a slow moment no longer loses a carry (toolboxmd/chromeria#230).

## [0.5.3] - 2026-10-13

### Changed

- Serve card: a window cut at the event cap allows every label its events prove except no_governed_action (#15)

## [0.5.2] - 2026-10-13

### Changed

- Cue entry examples point to AgentsMD's renamed procedures/ folder (toolboxmd/agentsmd#218)

## [0.5.1] - 2026-10-13

### Changed

- The OpenCode plugin forwards when a read was cut, so a clipped read no longer lifts a pointer rule (toolboxmd/chromeria#225).

## [0.5.0] - 2026-10-13

### Added

- Daily serving health check: rates the serving log per harness and files defects at their owners (#40)

## [0.4.0] - 2026-10-13

### Added

- Serve card and outcome-label prompt: one served entry as the outcome judge reads it (#15)

## [0.3.0] - 2026-10-13

### Added

- Serve evidence report: what each served entry did, shown, read, late and its Observer record, with no model (#15)

## [0.2.0] - 2026-10-13

### Added

- Cue entries and the Cue service: a separate Cue entry list and loader, and the GPU-host service that scores moments with the W8A8 compiled adapter, with deadline drops and one-step logged rollback (#13)

## [0.1.3] - 2026-10-13

### Changed

- Objective: a judge of real moments replaces the benchmark

## [0.1.2] - 2026-10-13

### Changed

- The claude hook stays silent inside Grok, which runs Claude Code's hooks too; Grok is served by its own hook (#32).

## [0.1.1] - 2026-10-13

### Changed

- The serving hook delivers its reply on Linux hosts that spawn hooks with socket stdio (#30).

## [0.1.0] - 2026-10-13

### Added

- Adopt repository versioning
