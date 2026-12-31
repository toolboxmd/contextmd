# contextmd
Local-first context and memory system for AI agents, built on Markdown.

## Serving

Serving gives an agent stored knowledge before its next decision, inside
Chromeria. Each harness hook (Claude Code, Codex, Grok Build, OpenCode, Antigravity)
forwards its raw event to the serving module of the local Chromeria server,
which matches it against the stores below, decides what to serve or deny, and
logs the moment. Serving state and the serving log live in Chromeria
(`<base>/userdata/contextmd.sqlite`); this repository holds the knowledge, the
store check and the hook installer. Sessions outside Chromeria are not served.
Requirements: Python 3.12, `curl`, and a Chromeria build with the serving
module.

### Library entries

A Library is one flat folder, with one Markdown file per entry. A joined
Chromeria thread discovers its checkout's `library/`, including when the
project is registered at a subdirectory or the thread uses a worktree.
A non-Git project uses its registered directory. The hook's cwd does not
choose the Library. Registered `exact_keys` and `cue` folders are also flat;
subfolders and `README.md` are skipped.

The header chooses exact-key serving (`command`, `path`, `write-path` or `error`), Cue
serving (`name` and `applies`), or both. The body holds the knowledge.
`docs/`, `GLOSSARY.md` and ADRs stay where they are; `target` can reference
one of those records, relative to the entry or with a leading `~/`.

New headers use a YAML 1.2 subset: plain strings, single-quoted strings,
JSON-style double-quoted strings, and one-line flow string lists for keys
(for example, `command: [git push, git fetch]`). Quote values containing
`: `, starting with a YAML indicator such as `*`, or looking like a number
or boolean. `must-know-before` takes a boolean. Repeated or unknown fields,
empty values, block lists, nested collections, anchors, tags, multiline
scalars and trailing comments are rejected. Command keys need at least one
word; error keys cannot consist only of whitespace. Validate new entries independently
of registered-store compatibility:

```sh
bin/contextmd-serve check --entry library/example.md
bin/contextmd-serve check --project /path/to/project
```

Both commands list errors with the file and reason and exit 1 on errors.
The first validates strictly, without reading serving configuration. The
second checks that project's discovered Library and configured Libraries.
Project entries load first; ids are unique per matcher, and an incoming
entry with both matchers is rejected wholly on either collision.

Bodies up to 1,800 UTF-8 bytes are served whole when the harness has room;
optional Cue display text shrinks first. Longer bodies remain in the file
and serve as `Read <entry file> in full.` An authored `target` is also named
when the body is omitted. A tight deny limit can require the same self-read
for a short body. If even a complete read instruction cannot fit, the log
records `cut_budget`.

During the reader transition, registered folders temporarily tolerate
repeated key fields and legacy unquoted colon text, reported in `legacy`.
Legacy warnings alone do not fail the store check. Project Libraries and
`check --entry` stay strict. While any intended reader of a shared Library
runs an older build, writers keep the old form: plain values, one matcher's
fields and a body at most 1,800 bytes, validated by the store check. Old
readers can misresolve quoted targets and cannot serve mixed headers,
flow lists or long bodies. Switch shared writers to strict YAML only after
every intended reader upgrades; then convert legacy files and retire the
temporary serving tolerance. Historical serve cards keep reading old bytes.

### Exact-key entries

For example:

```markdown
---
id: pr-template
command: gh pr create
must-know-before: true
---
Answer every prompt of the PR template before opening a PR.
```

- `command` matches wherever its words appear in that order in the shell
  command. Unquoted words and quoted words whose dequoted value has no whitespace
  count, including arguments and quoted file paths. Quoted prose and literal
  heredoc bodies do not match. Shell scripts passed to `sh -c` (also `bash`,
  `zsh`, `dash` and `ksh`), command substitutions and backticks contribute their
  commands. Shell invocations count in any word position, so printed invocations
  such as `echo bash -c '...'` also match. The first word may be an executable
  path (`/usr/bin/gh`).
- `path` is a glob on the repository-relative path of a file tool (`**` spans
  directories).
- `write-path` is a glob on the repository-relative path of a write tool or a
  shell command's written targets (output redirects and write-command targets).
- `error` matches a substring of the failure text or of the tool's output,
  compared lowercase with digits and whitespace collapsed. Output counts
  because agents often run `cmd; echo "exit=$?"`, so the call itself succeeds,
  and Codex reports no failure at all. A printed non-zero exit (`exit=1`,
  `exit code 2`) also marks the call failed.
- `target` on a short must-know-before entry makes a pointer rule: the deny names
  that file, relative to the entry, and the rule lifts once the agent is seen
  reading it in full. On Claude Code the deny carries the file's full text
  instead when it fits (see [What is served when](#what-is-served-when)).
  Without `target` a short rule that fits is in the deny itself.
- Keys take a string or a non-empty flow string list; any one match serves
  the entry.
- `id` defaults to the file name without `.md` and must stay within 120
  Unicode code points.
- The entry version is a hash of the file, so an edited entry counts as new.

### Cue entries

Cue serves knowledge whose moment has no trigger words, such as a research
procedure that applies whenever a request asks for facts beyond what is at
hand. Cue entries share the same flat Library as exact-key entries:

```markdown
---
id: agentsmd-research
name: Research
applies: 'The request asks a question whose answer is facts beyond what is at hand. Not: ...'
target: ../skills/operations/procedures/research/index.md
---
AgentsMD: follow the research procedure.
```

- Cue scores `<name>: <applies>`, so those texts must match what the deployed
  adapter was trained on; edit them only together with retraining (#4).
- An entry that scores at or above the adapter's threshold is served with its
  `applies` line first (at most 600 code points), so the agent can dismiss a
  wrong fire in one read, then the body and "Read `<target>` in full."
- `target` is optional and relative to the entry. The body, `id` and version
  follow the exact-key rules.

`bin/contextmd-serve check` loads both stores and lists bad entries for each.

### What is served when

| Moment | Served |
| --- | --- |
| Session start | The session-start files, outside the turn budgets (Claude Code). After compaction or `/clear` a new context epoch starts; the configured Great Library pointer is served first within the run budget (Claude Code, Codex). |
| User message | A new Chromeria run is a new turn: an 8,000-byte serve budget and a 2,000-byte deny budget. Cue scores the conversation and its fires are served at once (on Grok, at the next `PreToolUse`). |
| Before a tool call | A matching must-know-before entry denies the call. A record-pointer rule keeps denying until its target is read in full, or is shown whole inside a Claude Code deny, in this session and context epoch; an entry self-pointer needs a full read after that version's first deny. An inline rule lifts once the model was shown it whole. After 3 denies without that, the next call passes, logged `not_read_capped`. One deny carries every whole rule that fits; the rest deny their next matching call. On Claude Code the deny carries an unread target in full when it fits the remaining budget, and the retry then passes without a separate read once Chromeria has confirmed delivery. Otherwise the deny names the file to read. |
| Tool result or failure | Other matching entries and the Cue fires, first fit within the serve budget and 2,000 bytes per output. On Grok, which discards this output, they are printed at the next `PreToolUse`. |
| Before done | Logged only. |

When configured, the Great Library pointer reaches the first user message on
Claude Code, Codex and OpenCode, and the immediate continuation after compaction.
OpenCode saves it in native message history and keeps one owned copy in each
request, including native replay. Grok receives it in each new session's system
context and retains it through compaction. The pointer uses the run's 8,000-byte
serve budget; the log identifies it as `great_library`. Cursor and Antigravity
do not support this pointer yet.

Cue runs on the GPU serving host (see [Cue service](#cue-service)). A user
message or a failed call is scored at once. A failed call waits until about 0.9
s after Chromeria receives it, and a user message until 1.6 s. The longer wait
for user messages, and the hook cut-off of 2.7 s instead of 2 s that it needs,
are temporary. They are removed once Cue answers at least 98% of user messages
within the old limit (about 0.9 s) over one day on bestia and rocky
(toolboxmd/chromeria#248). Before a tool call Cue only starts scoring, and the
tool result collects the score, so a tool slower than Cue costs no wait. One
session in ten, fixed per session, is the holdout: Cue's fires there are logged
as `holdout` and never served. If the service refuses a connection, Chromeria
stops calling it for every session on that machine until a probe every 30
seconds sees it answer; a slow reply is a `timeout` for that call only. Exact
keys never wait for Cue.

Served text says it comes from the user's own ContextMD store. On OpenCode it is
added to the user's message rather than the tool output.

One OpenCode plugin file serves OpenCode 1.x (from 1.3.10) and 2.x. On 2.x a
deny stops a call at OpenCode's permission check, so a tool that skips that
check still runs, and its rule shows at the next model call. On 2.x the Great
Library pointer is a stored message just before the user's message, and after a
compaction it returns with the next user message rather than in the
continuation.

A target's full text goes into a deny only on Claude Code, whose deny reasons
were measured to arrive whole up to 20,014 characters. The whole deny must fit
20,000 bytes. The text is charged to the turn's 8,000-byte serve budget and
must leave 2,000 bytes of it, plus the Great Library pointer's size, for Cue
and Library cards. It is sent once per context epoch, or again if another
hook's deny hid it. The rule lifts as `delivered_inline` once Chromeria finds
the text in the call's recorded output. Otherwise, and for an entry served as
a pointer to itself, the deny names the file to read. On Codex, Grok and
OpenCode a rule with a `target` always names the file.

A deny counts as shown only with evidence. On Claude Code and Grok, Chromeria
records the text the model saw for a denied call; when another hook's deny
replaced this one, the rule stays armed and that deny does not count toward
the cap. Elsewhere, the hook confirming it wrote the reply is the evidence.

### Set up

The stores and session-start files are named in `~/.config/contextmd/serving.json`
(or the file in `CONTEXTMD_SERVING_CONFIG`, read by the Chromeria server):

```json
{
  "exact_keys": ["~/.local/share/contextmd/exact-keys"],
  "session_start": [{"path": "~/notes/PACK.md", "max_chars": 4000}],
  "cue": ["~/dev/toolboxmd/agentsmd/contextmd-cue"],
  "cue_url": "http://100.116.0.2:8710"
}
```

Cue runs when `cue_url` is set and a loaded Library has Cue entries; those
entries may come from the project's conventional Library or either configured
list. Add Cue configuration only once every Chromeria reader supports it:
an older server rejects unknown config keys and then serves nothing.

Install the hook per harness for the Chromeria base directory:

```sh
bin/contextmd-serve install claude --base ~/.t3     # also: codex, grok, opencode, antigravity
```

Install issues an ordinary Chromeria session for the hooks with Chromeria's
`t3 auth session issue` (subject `contextmd-hook`, scope `orchestration:read`,
365 days) and stores it in `<base>/userdata/contextmd/hook-credential`, mode
0600; installing again reuses it until 30 days before it expires, and
`--renew` replaces it at once. A replaced session is revoked; if that fails,
the install fails and the next one retries it. Install keeps other hooks, file
permissions and symlinks, and backs up each changed hook file as
`<file>.contextmd-backup`.

- Claude Code: each enabled Chromeria instance's `homePath` or `configDir`,
  defaulting to `$CLAUDE_CONFIG_DIR` or `~/.claude`.
- Codex: each enabled instance's Codex home, with trust hashes recorded where
  that instance reads them.
- Antigravity: only the `contextmd` namespace in `$GEMINI_HOME/config/hooks.json`
  (default `~/.gemini/config/hooks.json`). Serving requires the matching
  [Chromeria profile](https://github.com/toolboxmd/chromeria/issues/1591).
- OpenCode: the backup goes in `~/.config/opencode/`, outside the scanned
  `plugins/` directory.

The hook finds the server through
Chromeria's `<base>/userdata/server-runtime.json`. With the server down, the
hook gives up at once. A slow or unreachable server is cut off after 2.7 seconds
(4 for Grok; on OpenCode 2, or 2.7 for a user message), and the call runs
unserved. The 2.7 seconds are temporary and go back to 2 when the longer Cue
wait for user messages [is removed](#what-is-served-when).

To make shared and personal knowledge discoverable, add a `great_library`
index-file path to that configuration, for example:

```json
"great_library": "~/dev/promachos/library/README.md"
```

Before adding the key, verify that the **running** Chromeria build supports it,
update ContextMD to a supporting version, and reinstall its OpenCode plugin
with `bin/contextmd-serve install opencode --base ~/.t3`. Older Chromeria builds
reject unknown configuration keys and stop all serving. Then run
`bin/contextmd-serve check`: it must exit 0 and report an existing regular index
file. The path must be absolute or start with `~/`, contain no controls or line
separators, and fit 1,024 UTF-8 bytes after home expansion.

Removing the key stops new pointer deliveries and Grok installations. Copies
already delivered retain their native lifetime: until compaction on Claude
Code and Codex, in OpenCode's stored history, and for the life of a Grok session.
An existing Grok session cannot acquire a changed index path; start a new session.

### Off switch and log

`bin/contextmd-serve off --base ~/.t3` turns serving off for that Chromeria:
hooks then call nothing. `on` turns it back on; `status` shows the state and
the credential's expiry. `bin/contextmd-serve log --base ~/.t3 [--session ID]`
prints the serving log as JSON lines: per moment its run, epoch and status,
per entry its outcome. It never holds prompt, command or result text. Each
moment also records Cue's status (`ok`, `started`, `not_called`, `timeout`,
`connect_failed`, `overload`, `lost`, `rejected`, `error`), the adapter, the round trip
(`cue_ms`) and how long the moment waited for it (`cue_wait_ms`); each Cue
candidate records its score and an outcome such as `below_threshold`,
`holdout` or `injected`.

### Serve evidence report

`bin/contextmd-serve report --base ~/.t3 [--since 2026-10-13] [--json]` shows
what each served entry did, from the serving log and Agent Observer, with no
model. It covers every serve the hook settled (`injected`, `truncated`,
`unverified`, `awaiting_evidence`) and every deny whose text Chromeria's
check did not find in the call's recorded output (`hidden`). Per serve it
records:

- `shown`: `yes` when a Claude request record or Codex rollout proves context
  receipt followed by a response, or Chromeria found the deny text in the
  call's recorded output; `no` for a recorded negative; `unproven` without
  usable evidence. Grok and OpenCode context serves remain unproven;
- `lift`: how a deny's rule lifted (`read`, `delivered_inline`,
  `not_read_capped`), `open` when the session went on without that, or
  `pending` when nothing came after it yet;
- `late`: a must-know-before entry served after its own command ran, as
  context on its result or as a Grok carry selected there;
- `evidence`: `anchored` to the Observer event of the served call, or
  `not_imported`, `no_native_record` (Codex keeps no record of a denied call)
  or `observer_failed`.

Without `--json` it prints one short card per problem it finds: what happened,
why it matters, then the counts. Canary entries (`live-canary-*`) are left
out. The report changes nothing. It opens Agent Observer's ledger read-only
with SQLite, because Observer's `trace` command opens it read-write
(toolboxmd/agent-observer#73). The ledger path comes from `--observer-db`,
else `$AGENT_OBSERVER_DB`, else Observer's default
`~/.local/state/agent-observer/observer.db`. The report reads only ledger
schema 3 (Observer 1.0.1); with any other schema every serve is
`observer_failed`.

### Daily health check

`bin/contextmd-serve health --base ~/.t3 [--from DATE --to DATE] [--dry-run]`
rates one machine's serving log over the window since its last run. The
first run covers the last 24 hours, and an explicit slice never moves the
stored window. It files or updates one Issue per defect class in the
repository that owns it. It reads only stored values, read-only:

- **Moment statuses per harness.** It files a status other than `ok` when
  there are at least 10 such moments, they are over 5% of that harness's
  moments, and the harness has at least 100 moments. Statuses the server
  does not define are reported as unknown.
  `unjoined` rates only sessions that joined a Chromeria run at least once,
  because the hooks also post moments from sessions Chromeria never ran,
  such as outside Claude Code sessions and deploy smoke probes (#64).
- **Candidate outcomes.** It files `delivery_unverified`, `unverified`,
  `hidden`, `no_seam` and `carry_expired` at 10 rows. Every other outcome is
  reported only, including `failed_by_output`, `cut_budget`, `truncated` and
  `unsupported_key`.
- **Heartbeats.** An expected harness with no moments reads
  `no calls, coverage unknown` while the heartbeat is fresh, and
  `server stale` when it is not.
- **Cue, per harness and moment kind (#57).** For user messages, tool
  results and tool failures with a Cue status: *unavailable*
  (`not_called` or `connect_failed`) over all scored moments, then
  *timeout*, *lost* and *rejected* over the available ones, and the p50/p90 round trip
  of `ok` rows. Round trips leave out timeouts, so they understate the slow
  tail.
- **Server time and budget cuts.** p50/p90/max of the server's own time per
  kind, `over_budget` moments per harness, and served (200) replies the hook
  never settled.
- **Tool calls with no pre-tool row.** Agent Observer's ledger
  (`--observer-db`, default as for `report`), read-only, over the window two
  hours back. It judges tool calls (Codex: completed shell execs) between
  their session's first and last logged moment, in sessions whose every
  Observer source was imported at or after that session's served activity in
  the window (its last moment, or the window's end while it goes on) with no
  unread tail. A session with no Observer source is not judged. A call whose pre-tool row is `over_budget` is a server cut;
  a call with no pre-tool row is reported with its cause unknown. Calls it
  cannot judge are counted, never counted as lost. An unreadable ledger
  fails the run and keeps the stored window.

A Cue or tool-call rate is marked `*` at 10 or more events over 2%. It files
only when it got worse than the window of equal length just before: it
crossed 2%, or rose 5 points. Each harness and kind is judged on its own.
`cue/timeout` and `cue/lost` file in toolboxmd/chromeria, `cue/unavailable`,
`cue/rejected` and `moment/unlogged` here.

Each Issue carries a `ContextMD-Class:` line. A later window adds a comment.
Each post is identified by machine, class and window, so the same
observation is never posted twice, while another machine's report for the
same window still is. Bodies hold counts, rates,
the window and at most 10 ids; no reasons, keys, paths or session text.
Configuration lives in `~/.config/contextmd/health.json` (`machine`,
`expected_harnesses`, `seed` mapping a class to an existing Issue), and the
stored window in `~/.local/state/contextmd/health.json`. The daily launchd
job is described in [`deploy/health/README.md`](deploy/health/README.md).

### Serve card

`bin/contextmd-serve card --base ~/.t3 --candidate ID [--json]` shows one
served entry the way the outcome judge reads it:

- the rule as it was served, with its source: the entry file, the entry at the
  served version from its store's Git history, the deny text, or the reply
  that carried it;
- how it was delivered;
- the events from the served call up to the next prompt or interrupt a
  person sent into the session, or at most 60 events. A parent agent's
  message into a child session does not end the window yet
  (toolboxmd/agent-observer#73).

The first lines say what happened and why it matters, then give the facts.
The judge labels the card with
[`prompts/serve/label.md`](prompts/serve/label.md), using only the card's
`allowed_labels`. `ignored` is allowed only on a serve proven shown
(`shown = yes`), and a breach on any other serve stays unlabeled. For context,
the governed action must be marked `after_consumption`: strictly after the
first output of the consuming response, or the exact consuming call itself.
The card shows the native source, request reference and why receipt is
unproven. A window cut at 60 events still allows every label its events can
prove, except
`no_governed_action`, since the governed action may come after the cut. A card
the judge must not label names its gap under `no_evidence`:

- the report's evidence gap;
- `window_open`, when the session went on past what Observer has imported;
- `rule_text`, when the served text cannot be recovered.

The card reads Observer's ledger read-only, like the report, and gets tool
input and results from `agent-observer event show`, which is a read-only
command. Cards hold transcript text, so keep them on the machine.

Install the pinned OpenCode test SDK with
`npm ci --ignore-scripts --prefix tests/opencode-sdk`, then run the tests with
`python3 -m unittest discover -s tests -t .`. The pointer tests exercise that
SDK's configured transport; the SDK is not a runtime dependency. The contract
suite in `tests/test_contract.py` runs the real hook against a Chromeria dev
server when `CONTEXTMD_CHROMERIA` names a Chromeria checkout.
The standalone Library test compares the shared corpus copies without
starting a server:

```sh
CONTEXTMD_CHROMERIA=/path/to/chromeria python3 -B -m unittest tests.test_library
```

## Cue service

The Cue service runs on the GPU serving host (bestia, RTX 3090) as the user
unit `contextmd-cue.service`. It scores each request's window against the
entries the request names, one request at a time; a request still queued after
its deadline (1.5 s) is dropped with `503`. It builds the window from the
conversation items it receives, in the format the adapter was trained on
(`contextmd/cue/window.py`), and keeps windows only in memory. It binds only
after its warm-up, so while it starts, callers see a refused connection.

Variants are named in `~/.config/contextmd-cue/service.json` (template
[`deploy/cue/service.example.json`](deploy/cue/service.example.json)): base
model, adapter, quantization, compile and the variant's own threshold. One is
`active`, the one before it `previous`. Per variant, `attention` defaults to
`"sdpa"`. Set `"flex"` for block-sparse attention only after validating that
variant's threshold. Flex requires `"compile": true`, even for inactive
variants. Check the active backend at `/health`. Flex
warms several pack sizes and checks graph reuse before binding.
The unit sets `TORCHINDUCTOR_CACHE_DIR` and `TORCHINDUCTOR_FX_GRAPH_CACHE=1`
for restart reuse. The example config supplies the same defaults when
running manually. Keep the cache private to the service user (mode `0700`).

Requests whose entries carry a structured `card` take the V2 routing path
(`contextmd/cue/routing.py`, [#106](https://github.com/toolboxmd/contextmd/issues/106)).
The service is the only card renderer: it validates every entry, flattens and
redacts each field, renders the `<card>`, shrinks it to at most 90 wrapped
tokens and admits cards in the order received while the pack fits one
12,288-token sequence. A card request needs `"prefilter_top_k": 0` as a
literal integer (absent, `null` and `false` are refused there; without cards
`null` still means 0). A card request it cannot serve gets one HTTP 400
before the GPU gate. Wire errors come before any tokenization and name the
entry (`entry` id and `index`, `entry` null when the entry has no text id),
including the general entry rules such as a `doc` over 4,000 code points or
a non-boolean `pinned`. An oversized fixed pack (prefix plus pinned entries)
is refused before any card is built. Requests without cards are answered
exactly as before, and `/health` is unchanged.

The card reply adds `card_meta`, which covers every card in the request,
admitted or not. `scored_ids` shows which entries were scored (pinned
entries and admitted cards), and `cards_capped` counts only admitted cards
that had to be shortened. A card request with no pinned entries and no
admitted card answers 200 with `sequences: 0`, `entries_scored: 0` and
`scored_ids: []` without running a forward pass.

A variant may also set `stage2_contract` (for example `"cue-score/2"`) and
`policies` in `service.json`, always together: either one calibrated policy
tuple with exactly `policy_id`, `adapter`, `backend` (`sdpa` or `flex`),
`instruction_sha` (64 lowercase hex digits) and the finite numbers
`procedure_min`, `library_min`, `library_inline_min` and `runbook_min`
(`library_min` below `library_inline_min`), or a non-empty object of named
tuples. Any invalid value refuses the whole config when it loads; nothing is
coerced. Card replies then add `stage2_contract` and `policies` exactly as
configured. Replies to requests without cards, card replies of a variant
without them and `/health` do not change.

A variant may opt into a knowledge `cascade`
([#111](https://github.com/toolboxmd/contextmd/issues/111)), and `model` may
be `qwen3-0.6b` (`Qwen/Qwen3-Reranker-0.6B`, pinned revision) as well as
`qwen3-4b`. The cascade acts only on the admitted knowledge cards of card
requests: pinned entries are never gated, narrowed or capped, and requests
without cards are answered exactly as without it. Its keys are:

- `gate_variant`: another variant, without a cascade of its own, that scores
  the admitted knowledge cards first, in the same GPU slot. It needs
  `gate_min` and `top_m`. If the gate's maximum score is below `gate_min`,
  the variant scores only the pinned entries; otherwise it scores the pinned
  entries and the `top_m` best cards in one pass. `serve` loads and warms the
  gate model before binding, and the start line names it.
- Without `gate_variant` (one forward pass as usual), `gate_min` applies to
  the variant's own knowledge maximum; `top_m` is refused, and at least one of
  `gate_min` and `max_knowledge_cards` is required.
- `max_knowledge_cards`: keep at most this many of the best remaining
  knowledge cards.

Every rank breaks ties by received order. A dropped card is absent from
`scored_ids` and gets the pruned score. Card replies add `cascade_gate_open`,
`cascade_gate_max`, `cascade_gate_ms`, `cascade_promoted` and
`cascade_capped_out`. A gate model failure or a non-finite score answers 500,
and `contextmd-calibrate` refuses cascade variants.

The asks sidecar (`~/.local/share/contextmd/knowledge-sidecar.sqlite`,
`bin/contextmd-asks`) holds synthetic search asks per document version for
Stage 1. `seed` imports the audited P2 seed as `seed_v1_audited`;
`generate` writes `candidate` rows only, from a model server;
`export` writes a consistent `.backup` copy (`.new`) for sync. Sidecar files
and exports are never committed to a repository. By default the generator
endpoint is an `http` or `https` URL on `127.0.0.1`, `::1` or `localhost`,
given as the server root or its `/v1` base (`http://127.0.0.1:8000/v1`).
Requests never
use a proxy and never follow a redirect. Replies must be strict JSON (no code
fence). A document whose completion fails twice (refused output, timeout,
transport error, non-text reply) is logged by path and skipped, and the run
continues.

`bin/contextmd-asks generate` uses the original `v1` prompt by default. Choose
`--prompt-version v3` for shorter operational asks or `--prompt PATH` for a
custom UTF-8 template. For models that support it, `--no-thinking` sets
`chat_template_kwargs.enable_thinking` to `false`. Use `--max-tokens N` to
cap each completion at a positive number of tokens.

The first attempt always uses temperature 0 and `--seed` (default 0).
The single retry repeats those settings unless you override either with
`--retry-temperature F` (0 to 2 inclusive) or `--retry-seed N`. Use a new
`--generator-id` when you change the prompt bytes or generation settings.

Pass `--allow-remote-endpoint` to use a non-loopback `http` or `https`
endpoint (`http://100.77.241.44:8317/v1`). The rules on credentials, query,
fragment, proxy and redirect still apply. `--api-key-env NAME` sends the
value of environment variable `NAME` as `Authorization: Bearer`. A raw key is
never accepted on argv. The variable must be set, must not be blank and must
not contain CR or LF. Errors name only the variable. The key is never logged
or stored, and neither flag changes `generator.params_json`.

| Canonical source | Deployed copy on bestia | Mode |
| --- | --- | --- |
| `bin/contextmd-cue`, `contextmd/` | `~/.local/share/contextmd-cue/app/` | files `0644`, launcher `0755` |
| `deploy/cue/contextmd-cue.service` | `~/.config/systemd/user/contextmd-cue.service` | `0644` |
| `deploy/cue/requirements.txt` | `~/.local/share/contextmd-cue/venv` (Python 3.12) | |
| `deploy/cue/service.example.json` | `~/.config/contextmd-cue/service.json` | `0600` |

All owned by `luke:luke`. The adapter is copied to
`~/.local/share/contextmd-cue/adapters/` and checked by SHA-256.

- **Validate, then install or update:** check out the commit to deploy and run
  `python3 -m unittest discover -s tests -t .`; install only on a pass. Move
  the current `app/` to `app.previous/`, copy `bin/contextmd-cue` and
  `contextmd/` from that commit into a new `app/` (`install -m 0755` for the
  launcher, `0644` for the rest) and the unit with `install -m 0644`. Then
  `systemctl --user daemon-reload`, `systemctl --user restart contextmd-cue`,
  and wait for `curl -s http://100.116.0.2:8710/health` to answer `"ok": true`
  (a compiled variant warms up for 1.5 to 4 minutes). Record the deployed
  commit, the app tree hash, the unit and config hashes and the adapter's
  SHA-256 in the runbook's `bestia/CHANGES.md`.
- **Roll back the variant:** `bin/contextmd-cue rollback ~/.config/contextmd-cue/service.json`
  swaps `active` and `previous`, restarts the unit and appends the switch and
  the restart result to `~/.local/state/contextmd-cue/deployments.jsonl`;
  `deploy <id>` makes another variant active the same way. Every serving-log
  moment records the adapter that scored it.
- **Roll back the code:** swap `app/` and `app.previous/`, restart the unit,
  check `/health`, and record the restored commit in `bestia/CHANGES.md`.
- **Drift check (read-only):** compare `sha256sum` of each deployed file with
  the canonical file at the recorded commit.
- **Remove:** `systemctl --user disable --now contextmd-cue`, delete the unit
  and `~/.local/share/contextmd-cue`, `~/.config/contextmd-cue`,
  `~/.cache/contextmd-cue` and `~/.local/state/contextmd-cue`, then remove
  `cue` and `cue_url` from each machine's `serving.json`.

### Stage-2 calibration

`bin/contextmd-calibrate` ([#108](https://github.com/toolboxmd/contextmd/issues/108))
produces the `knowledge.json` `policy` block that Chromeria's `serve` mode
needs before Cue switches to `flex_w8a8`. It takes fresh live windows captured
by Chromeria's `log` mode, each with its V2 card request, the adjudicated
grade of every candidate and the delivery state at that hook (reads since the
last hook, blocked keys, exact-key bytes). The dataset holds transcript text:
keep it on the machine and never commit it. W4 dev and holdout data are never
inputs: a W4 marker (`w4`, `w4_dev`, `fromW4_dev`, `w-4_holdout`, fullwidth
forms; not `w40`) in any provenance or identity field, score-file metadata
(every record and every score entry, at any depth) or input path, as given or resolved through symlinks, is refused before the file
is read, as is any window received before `--log-start-ts`. Timestamps are
epoch seconds; one above `1e11` (milliseconds) is refused. An entry id names
one entry type in the whole dataset.

- `score --config SERVICE.json --flex-variant ID --ref-variant ID --dataset D.json --log-start-ts T --out-flex F.json --out-ref R.json`
  runs on the GPU host. It loads and warms both variants as `serve` does and
  scores every window as `/score` does, the flex variant inside
  `torch.compiler.set_stance("fail_on_recompile")`. Config, variants,
  requests and `set_stance` are checked before any model loads, and the
  variants load one at a time (the flex model is released before the
  reference loads). Every entry must be admitted and scored in one sequence.
  Each score file records its `--log-start-ts` and pins the variant,
  model, adapter, quantization, backend, compile, instruction SHA, recompiles
  and largest sequence count. Run it with the service venv
  (`~/.local/share/contextmd-cue/venv`) from a checkout of the deployed commit.
- `calibrate --dataset D.json --flex F.json --ref R.json --log-start-ts T --policy-id ID [--gate-profile release|pilot] [--out-policy P.json] [--report REPORT.json]`
  needs no GPU or third-party package. It checks that both score files saw
  identical inputs (Library and Runbook card digests, procedures without one)
  and were scored with this `--log-start-ts`, splits whole families into a
  calibration and a verification half (`half` on each window, or
  `--assign-halves`) and replays production delivery: procedures first, then score order; a fully read key
  (`target ?? self`) or a blocked key is skipped, a partial read is not, and
  each entry is delivered once per context epoch; 2,000 bytes per hook and
  8,000 per run, with an inline Library entry that does not fit downgraded to
  `Read <pointer> in full.` at its rank. It searches every tuple from -6 to 6
  in steps of 0.5 (library below inline) on the calibration half, skipping
  tuples that fail a gate there (including a replay byte violation, such as
  an early delivery that leaves later exact-key bytes over the run cap),
  replays the best exactly, requires every search counter to match that
  replay, and verifies it on the other half against both scorers.

Both profiles require at least 180 windows and 90 per half, family-disjoint
halves, at most 1% flex-vs-bf16 fire flips at each of the four boundaries on
each half (the inline boundary counts inline-eligible Library entries only), a
one-sided 95% Clopper-Pearson bound of at most 5% over all-negative control
families, zero recompiles, one sequence per window and no replay violation.
`release` (the default) adds, in each half, 100 families per boundary with
an eligible positive pair at the chosen tuple (after full-read, blocked-key
and once-per-epoch suppression) and 100 control families, precision and
recall of at least 0.90 (inline 0.95 and 0.70) and no undefined ratio. A
`pilot` policy id must contain `pilot` as a token delimited by `-`, `_` or `.`
(not `copilot`) and a release id must not, so a pilot block is never mistaken
for a release one. The report records drift and flips on both halves,
delivery metrics per boundary and per procedure, eligible support and every
failed gate. Exit 0 writes the policy file; exit 1 (a failed gate) and exit 2
(unusable input, with no traceback) write none. Outputs are never overwritten
and must be distinct files; paths that differ only in case collide. `--workers` spreads the search over processes with
identical results.
