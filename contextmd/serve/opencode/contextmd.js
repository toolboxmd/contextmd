/**
 * ContextMD serving for OpenCode: forwards each moment to the serving module of
 * the Chromeria server that owns BASE and applies its reply. Written by
 * `contextmd-serve install opencode --base <dir>`, which replaces __BASE__. It
 * authenticates like the command hooks: the server URL from Chromeria's
 * server-runtime.json and the Chromeria session stored in hook-credential.
 *
 * One file serves both plugin APIs: OpenCode 1.x calls `server` (its plugin-module
 * entry, from 1.3.10), OpenCode 2.x calls `setup` (`@opencode/plugin`). Both send
 * the serving module the 1.x moments, so its `opencode` harness profile serves both.
 * The 2.x differences are described above `setup`.
 *
 * Served text reaches the model as part of the user's message, not as tool
 * output: OpenCode models doubted rules that arrived as tool output
 * (obedience test, 2026-10-12), and the canary (#5) proved a text part added in
 * `experimental.chat.messages.transform` is read before the next action. A deny
 * still throws in tool.execute.before to stop the call, with a short reason
 * that points at that part. The part is added again on every model call until
 * the next user message, because a transform is not saved. The plugin settles
 * a reply when it first adds its part, just before the model reads it, and
 * releases a reply it drops before that, so the reservation does not wait out
 * OpenCode's settle window (chromeria#221).
 * The Great Library pointer has a separate receipt and a saved, marked text
 * part. Native replay preserves its marker; each request keeps one owned copy.
 * Compaction processing is registered synchronously and awaited before the
 * continuation can save or reuse that part.
 * OpenCode has no before-done hook. Every failure is silent: the call proceeds
 * unserved.
 */
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { createHash, randomBytes } from "node:crypto";

const BASE = "__BASE__";
const MAX_OUTPUT = 4096;
const STOPPED =
  "ContextMD, the user's own rule store, stopped this call. The user's rule is in the latest user message; follow it, then run the same call again.";

function endpoint() {
  const dir = join(BASE, "userdata", "contextmd");
  if (existsSync(join(dir, "off"))) return null;
  try {
    const url = JSON.parse(readFileSync(join(BASE, "userdata", "server-runtime.json"), "utf8")).origin;
    const token = JSON.parse(readFileSync(join(dir, "hook-credential"), "utf8")).token;
    return url && token ? { url, token } : null;
  } catch {
    return null;
  }
}

async function moment(raw, { pointer: wantsPointer = false } = {}) {
  const ep = endpoint();
  if (!ep) return null;
  const delivery = randomBytes(12).toString("hex");
  const pointerDelivery = wantsPointer ? randomBytes(12).toString("hex") : null;
  try {
    const res = await fetch(`${ep.url}/contextmd/v1/moment`, {
      method: "POST",
      headers: {
        authorization: `Bearer ${ep.token}`,
        "content-type": "application/json",
        "x-contextmd-harness": "opencode",
        "x-contextmd-delivery": delivery,
        ...(pointerDelivery ? { "x-contextmd-pointer-delivery": pointerDelivery } : {}),
      },
      body: JSON.stringify(raw),
      // TEMPORARY (toolboxmd/chromeria#248): a user message gets 2.7 s, so it can wait up to 1.6 s
      // for Cue. Put back 2 s once Cue answers at least 98% of user messages within the old limit
      // (about 0.9 s) over one day on bestia and rocky.
      signal: AbortSignal.timeout(raw.hook === "chat.message" ? 2700 : 2000),
    });
    if (res.status !== 200) return null;
    const reply = await res.json();
    // "confirmed" (204), "refused" (the module released or never held it: stop showing it;
    // it serves the rule again if it still applies) or "retry" (network, timeout, 5xx).
    const post = (action) =>
      fetch(`${ep.url}/contextmd/v1/${action}/${delivery}`, {
        method: "POST",
        headers: { authorization: `Bearer ${ep.token}` },
        signal: AbortSignal.timeout(300),
      });
    const settle = () =>
      post("settle")
        .then((r) => (r.status === 204 ? "confirmed" : r.status >= 500 ? "retry" : "refused"))
        .catch(() => "retry");
    // A drop the server never hears about holds the reservation until the 120 s window.
    const release = () => post("release").then(() => undefined, () => undefined);
    const held = pointerDelivery && typeof reply.pointer === "string" && reply.pointer
      ? { ep, text: reply.pointer, delivery: pointerDelivery, state: "waiting",
          applyingSent: false, attempts: 0, part: null, next: null }
      : null;
    return { reply, settle, release, pointer: held };
  } catch {
    return null;
  }
}

// Per session: served texts waiting for, or already in, the current user message, and the
// turn they belong to. A reply that arrives after a new user message belongs to the old turn
// and is dropped.
const served = new Map();
const turns = new Map();
// Pointer receipts never enter `served`: a generic drop cannot refund a saved part.
const pointer = new Map();
const pending = new Map();

function ownedParts(messages) {
  return messages.flatMap((message) => message.info.role === "user"
    ? message.parts.filter((part) => {
      return part.type === "text" && part.synthetic === true && part.ignored !== true
        && typeof part.text === "string" && part.text.length > 0
        && validMark(part.metadata && part.metadata.contextmd);
    }) : []);
}

function keepOneCopyPerText(messages) {
  const owned = new Set(ownedParts(messages));
  const seen = new Set();
  // Native replay follows the retained tail. Keep its copy in this request only.
  for (let i = messages.length - 1; i >= 0; i--) {
    const kept = [];
    for (let j = messages[i].parts.length - 1; j >= 0; j--) {
      const part = messages[i].parts[j];
      if (owned.has(part)) {
        if (seen.has(part.text)) continue;
        seen.add(part.text);
      }
      kept.push(part);
    }
    messages[i].parts = kept.reverse();
  }
}

const pointerCall = (held, action, reason) =>
  fetch(`${held.ep.url}/contextmd/v1/pointer/${action}/${held.delivery}` +
        (reason ? `?reason=${encodeURIComponent(reason)}` : ""), {
    method: "POST",
    headers: { authorization: `Bearer ${held.ep.token}` },
    signal: AbortSignal.timeout(300),
  }).then((res) => res.status, () => 0);

async function finishHeld(sessionID, held, action, reason) {
  const status = await pointerCall(held, action, reason);
  if (status === 204 || status === 409) {
    if (pointer.get(sessionID) === held) pointer.delete(sessionID);
  } else held.next = { action, reason };
}

const settleHeld = (id, held) => finishHeld(id, held, "settle");
const releaseHeld = (id, held, reason) => finishHeld(id, held, "release", reason);

async function retireHeld(id, held) {
  if (held.next) return finishHeld(id, held, held.next.action, held.next.reason);
  if (held.attempts === 0) return releaseHeld(id, held, "epoch_closed");
  if (pointer.get(id) === held) pointer.delete(id);
  // A save may still commit. Its old-epoch charge remains owned by that delivery.
}

function pointerMark(held) {
  const headEnd = held.text.indexOf("\n\n");
  const line = headEnd < 0 ? held.text : held.text.slice(headEnd + 2);
  const version = createHash("sha256").update(line, "utf8").digest("hex").slice(0, 12);
  return { contextmd: { pointer: "great_library", delivery: held.delivery, version } };
}

const validMark = (mark) => !!mark && mark.pointer === "great_library"
  && typeof mark.delivery === "string" && /^[0-9a-f]{24}$/.test(mark.delivery)
  && typeof mark.version === "string" && /^[0-9a-f]{12}$/.test(mark.version);

function markedPart(held, message) {
  return { id: `prt_contextmdgl${held.delivery}`, sessionID: message.info.sessionID,
    messageID: message.info.id, type: "text", synthetic: true, text: held.text,
    metadata: pointerMark(held) };
}

function pushIntoOwnMessage(messages, part) {
  const own = messages.find((message) => message.info.id === part.messageID);
  if (own && !own.parts.some((existing) => existing.id === part.id)) own.parts.push(part);
}

function queue(sessionID, turn, text, settle, release) {
  if ((turns.get(sessionID) || 0) !== turn) {
    void release();
    return;
  }
  const list = served.get(sessionID) || [];
  list.push({ text, settle, release, state: "pending" });
  served.set(sessionID, list);
}

/** Show every queued text through `push`, settling each the first time it is shown. */
async function applyItems(sessionID, push) {
  const list = served.get(sessionID);
  if (!list || list.length === 0) return;
  if (endpoint() === null) {
    await drop(sessionID);
    return;
  }
  for (const item of list) {
    if (item.state === "refused") continue;
    item.shown = true;
    push(item.text);
    if (item.state === "pending") item.state = await item.settle();
    if (item.state === "retry") item.state = "pending";
  }
}

/** Forget queued text for a session, and free any reply the model has not been shown. */
async function drop(sessionID) {
  const list = served.get(sessionID) || [];
  served.delete(sessionID);
  for (const item of list) {
    // A failed settle puts a shown reply back to pending so the next call can retry.
    // That reply already reached the model, so the reservation stays until it settles
    // or the window expires.
    if (item.shown) continue;
    if (item.state !== "pending" && item.state !== "retry") continue;
    item.state = "dropped";
    await item.release();
  }
}

/** OpenCode 1.x: the hooks object its plugin-module `server` entry returns. */
async function server(ctx) {
  const directory = (ctx && (ctx.directory || ctx.worktree)) || process.cwd();
  const client = ctx && ctx.client;

  async function save(part) {
    try {
      // OpenCode supplies its root SDK client, whose configured transport owns auth,
      // directory and in-process fetch. That SDK has no public part-update method.
      const result = await client._client.patch({
        url: "/session/{sessionID}/message/{messageID}/part/{partID}",
        path: { sessionID: part.sessionID, messageID: part.messageID, partID: part.id },
        body: part, throwOnError: true, signal: AbortSignal.timeout(2000),
      });
      return result && result.data && result.data.id === part.id ? "stored" : "unknown";
    } catch (error) {
      const status = error && error.cause && error.cause.status;
      return status >= 400 && status < 500 ? "rejected" : "unknown";
    }
  }

  async function ensurePointer(sessionID, output) {
    keepOneCopyPerText(output.messages);
    await pending.get(sessionID);
    const held = pointer.get(sessionID);
    if (!held) return;
    if (held.next) return finishHeld(sessionID, held, held.next.action, held.next.reason);
    if (endpoint() === null)
      return held.attempts === 0 ? releaseHeld(sessionID, held, "serving_off") : undefined;
    const owned = ownedParts(output.messages);
    if (owned.some((part) => part.metadata.contextmd.delivery === held.delivery)
        || owned.some((part) => part.text === held.text)) return settleHeld(sessionID, held);
    if (held.state === "waiting") {
      if (typeof client?._client?.patch !== "function")
        return releaseHeld(sessionID, held, "transport_unavailable");
      held.applyingSent = true;
      const status = await pointerCall(held, "applying");
      if (status === 409) return void pointer.delete(sessionID);
      if (status !== 204) return; // The acknowledgement may be lost after commit.
      held.state = "applying";
      const last = [...output.messages].reverse().find((message) => message.info.role === "user");
      if (!last) return releaseHeld(sessionID, held, "no_user_message");
      held.part = markedPart(held, last);
    }
    held.attempts += 1;
    const outcome = await save(held.part);
    if (outcome === "rejected" && held.attempts === 1)
      return releaseHeld(sessionID, held, "save_rejected");
    pushIntoOwnMessage(output.messages, held.part);
    if (outcome === "stored") return settleHeld(sessionID, held);
    // Abort, 5xx, a wrong response id or a retry's 4xx can follow a committed save.
    // Keep the charge and retry the identical part until the request shows it.
  }

  return {
    "chat.message": async (input) => {
      await pending.get(input.sessionID);
      // A new user message: earlier served text belonged to the previous turn.
      const turn = (turns.get(input.sessionID) || 0) + 1;
      turns.set(input.sessionID, turn);
      await drop(input.sessionID);
      const old = pointer.get(input.sessionID);
      if (old && old.next) await finishHeld(input.sessionID, old, old.next.action, old.next.reason);
      else if (old && old.attempts === 0) await releaseHeld(input.sessionID, old, "turn_ended");
      const got = await moment({ hook: "chat.message", directory, input: { sessionID: input.sessionID } },
                               { pointer: true });
      const text = got && got.reply && got.reply.context;
      if (text) queue(input.sessionID, turn, text, got.settle, got.release);
      if (got && got.pointer) pointer.set(input.sessionID, got.pointer);
    },
    "experimental.chat.messages.transform": async (_input, output) => {
      const last = [...output.messages].reverse().find((m) => m.info.role === "user");
      if (last) await applyItems(last.info.sessionID, (text) => last.parts.push({
        id: `prt_contextmd${randomBytes(6).toString("hex")}`,
        sessionID: last.info.sessionID,
        messageID: last.info.id,
        type: "text",
        text,
        synthetic: true,
      }));
      if (last) await ensurePointer(last.info.sessionID, output);
    },
    "tool.execute.before": async (input, output) => {
      const turn = turns.get(input.sessionID) || 0;
      const got = await moment({
        hook: "tool.execute.before",
        directory,
        input: { tool: input.tool, sessionID: input.sessionID, callID: input.callID },
        output: { args: (output && output.args) || {} },
      });
      const text = got && got.reply && got.reply.deny;
      // A deny whose rule could not reach the model must not stop the call.
      if (!text || (turns.get(input.sessionID) || 0) !== turn) {
        if (got && got.reply) await got.release();
        return;
      }
      queue(input.sessionID, turn, text, got.settle, got.release);
      throw new Error(STOPPED);
    },
    "tool.execute.after": async (input, output) => {
      const turn = turns.get(input.sessionID) || 0;
      const out = output && typeof output.output === "string" ? output.output : "";
      const meta = (output && output.metadata) || {};
      // A cut read must stay partial (chromeria#225): OpenCode's own flag, or a line it clipped,
      // whose marker may fall outside the slice forwarded below.
      const truncated = meta.truncated === true || /\(line truncated to \d+ chars\)/.test(out);
      const got = await moment({
        hook: "tool.execute.after",
        directory,
        input: { tool: input.tool, sessionID: input.sessionID, callID: input.callID, args: input.args || {} },
        output: { metadata: { exit: meta.exit, truncated }, output: out.slice(-MAX_OUTPUT) },
      });
      const text = got && got.reply && got.reply.context;
      if (text) queue(input.sessionID, turn, text, got.settle, got.release);
      else if (got && got.reply) await got.release();
    },
    event: ({ event }) => {
      if (event && event.type === "session.compacted" && event.properties && event.properties.sessionID) {
        const id = event.properties.sessionID;
        // Registration is synchronous; the continuation waits for the whole reply processing.
        pending.set(id, (async () => {
          const got = await moment({ hook: "session.compacted", directory, input: { sessionID: id } },
                                   { pointer: true });
          const old = pointer.get(id);
          if (old) await retireHeld(id, old);
          if (got && got.pointer) pointer.set(id, got.pointer);
        })());
        return pending.get(id);
      }
    },
  };
}

// OpenCode 2.x renames tools the serving module keys on; send it the 1.x name and arguments.
function v1Call(tool, input) {
  const args = input && typeof input === "object" && !Array.isArray(input) ? { ...input } : {};
  if (tool === "read" && typeof args.path === "string" && args.filePath === undefined) {
    args.filePath = args.path;
    delete args.path;
  }
  return { tool: tool === "shell" ? "bash" : tool, args };
}

const textOf = (message) => typeof message.content === "string" ? message.content
  : Array.isArray(message.content)
    ? message.content.filter((p) => p && p.type === "text" && typeof p.text === "string").map((p) => p.text).join("")
    : "";

function pushText(message, text) {
  if (typeof message.content === "string") message.content = [{ type: "text", text: message.content }];
  message.content.push({ type: "text", text });
}

function appendToolText(input, text) {
  // A thrown call has a Tool.Error instead of a result.
  if (input.status === "error") {
    const message = toolErrorText(input.error) + "\n\n" + text;
    if (input.error && typeof input.error === "object") input.error.message = message;
    else input.error = message;
    return;
  }
  const result = input.result || {};
  const content = Array.isArray(result.content) ? [...result.content] : [];
  content.push({ type: "text", text });
  input.result = { ...result, content };
}

function toolErrorText(error) {
  const message = typeof error === "string" ? error : error?.message;
  return typeof message === "string" && message ? message : "Tool.Error";
}

function v1Output(input) {
  if (input.status === "error") {
    const error = toolErrorText(input.error).slice(-MAX_OUTPUT);
    return { metadata: { exit: 1, truncated: false }, error, output: error };
  }
  const result = input.result || {};
  const out = Array.isArray(result.content)
    ? result.content.filter((p) => p && p.type === "text" && typeof p.text === "string").map((p) => p.text).join("\n")
    : "";
  const meta = result.metadata || {};
  const exit = meta.exit ?? result.output?.exitCode;
  // A cut read must stay partial (chromeria#225), as in the 1.x hook.
  const truncated = meta.truncated === true || /\(line truncated to \d+ chars\)/.test(out);
  return { metadata: { exit, truncated }, output: out.slice(-MAX_OUTPUT) };
}

/** Saved pointer messages in a 2.x request: user messages whose stored metadata carries the mark. */
const ownedMessages = (messages) => messages.filter((m) => m.role === "user"
  && validMark(m.metadata && m.metadata.contextmd) && textOf(m).length > 0);

/**
 * OpenCode 2.x. Hooks and their 1.x equivalents (measured on 2.3.2):
 * - `session.hook("prompt")` is `chat.message`; `session.hook("context")` is the
 *   messages transform and runs before every model call.
 * - `tool.hook("execute.before")` sends the pre-tool moment, but a throw there does
 *   not stop the call. A deny stops it from `permission.hook("evaluate")`, which
 *   runs after it for the same call id and carries the rule text directly in its
 *   error message (stored once in session history, leaving earlier messages unchanged).
 *   A tool that skips the permission check gets its pre-tool rule appended to its
 *   completed tool result in `tool.hook("execute.after")`.
 * - `tool.hook("execute.after")` appends any post-tool rule text directly to
 *   `input.result.content` or `input.error.message` for a thrown call, at the
 *   end of the conversation instead of mutating earlier user messages.
 * - The pointer is a stored synthetic message (`session.synthetic`) instead of a
 *   patched part, saved from the prompt hook: it then lands before the user's
 *   message. Saved during a model call it would wake the session for another call
 *   after the final answer, so a pointer the prompt hook could not start saving
 *   waits for the next user message, as one after a compaction does. Only a save
 *   that may have committed is retried, with the same id, at each model call.
 * - Compaction arrives as the `session.compaction.ended` event.
 */
async function setup(ctx) {
  const directory = (ctx.location && ctx.location.directory) || process.cwd();
  const session = ctx.session;
  // Keep the call identity after a permission deny: execute.after reports that deny
  // as a Tool.Error too. Only pending rules still own a reservation.
  const denied = new Map();
  const callKey = (sessionID, id) => JSON.stringify([sessionID, id]);

  async function dropDenied(sessionID) {
    for (const [callID, item] of denied) {
      if (item.sessionID !== sessionID) continue;
      denied.delete(callID);
      if (!item.applied) await item.release();
    }
  }

  async function save(sessionID, held, delivery) {
    try {
      const stored = await session.synthetic({ sessionID, id: held.part.id, text: held.part.text,
        metadata: held.part.metadata, delivery, resume: false });
      return stored && stored.id === held.part.id ? "stored" : "unknown";
    } catch (error) {
      const status = error && (error.status ?? (error.cause && error.cause.status));
      return status >= 400 && status < 500 ? "rejected" : "unknown";
    }
  }

  async function savePointer(sessionID, delivery) {
    const held = pointer.get(sessionID);
    if (!held || held.state !== "waiting") return;
    if (typeof (session && session.synthetic) !== "function")
      return releaseHeld(sessionID, held, "transport_unavailable");
    held.applyingSent = true;
    const status = await pointerCall(held, "applying");
    if (status === 409) return void pointer.delete(sessionID);
    if (status !== 204) return; // Released or retried at the next user message.
    held.state = "applying";
    held.part = { id: `msg_contextmdgl${held.delivery}`, text: held.text, metadata: pointerMark(held) };
    held.attempts += 1;
    const outcome = await save(sessionID, held, delivery);
    if (outcome === "rejected") return releaseHeld(sessionID, held, "save_rejected");
    if (outcome === "stored") return settleHeld(sessionID, held);
    // An ambiguous save may have committed: keep the charge, show and retry the same id.
  }

  async function ensurePointer(sessionID, messages) {
    const seen = new Set();
    for (let i = messages.length - 1; i >= 0; i--) {
      if (!ownedMessages([messages[i]]).length) continue;
      if (seen.has(textOf(messages[i]))) messages.splice(i, 1);
      else seen.add(textOf(messages[i]));
    }
    await pending.get(sessionID);
    const held = pointer.get(sessionID);
    if (!held) return;
    if (held.next) return finishHeld(sessionID, held, held.next.action, held.next.reason);
    if (endpoint() === null)
      return held.attempts === 0 ? releaseHeld(sessionID, held, "serving_off") : undefined;
    const owned = ownedMessages(messages);
    if (owned.some((m) => m.metadata.contextmd.delivery === held.delivery)
        || owned.some((m) => textOf(m) === held.text)) return settleHeld(sessionID, held);
    if (held.state !== "applying") return;
    held.attempts += 1;
    const outcome = await save(sessionID, held, "steer");
    const last = [...messages].reverse().find((m) => m.role === "user");
    if (last) pushText(last, held.text);
    if (outcome === "stored") return settleHeld(sessionID, held);
  }

  await session.hook("prompt", async (input) => {
    const id = input.sessionID;
    await pending.get(id);
    const turn = (turns.get(id) || 0) + 1;
    turns.set(id, turn);
    await drop(id);
    await dropDenied(id);
    const old = pointer.get(id);
    if (old && old.next) await finishHeld(id, old, old.next.action, old.next.reason);
    else if (old && old.attempts === 0) await releaseHeld(id, old, "turn_ended");
    const got = await moment({ hook: "chat.message", directory, input: { sessionID: id } }, { pointer: true });
    const text = got && got.reply && got.reply.context;
    if (text) queue(id, turn, text, got.settle, got.release);
    if (got && got.pointer) {
      pointer.set(id, got.pointer);
      await savePointer(id, input.delivery === "queue" ? "queue" : "steer");
    }
  });

  await session.hook("context", async (input) => {
    const last = [...input.messages].reverse().find((m) => m.role === "user");
    if (last) await applyItems(input.sessionID, (text) => pushText(last, text));
    await ensurePointer(input.sessionID, input.messages);
  });

  await ctx.tool.hook("execute.before", async (input) => {
    const turn = turns.get(input.sessionID) || 0;
    const call = v1Call(input.tool, input.input);
    const got = await moment({
      hook: "tool.execute.before",
      directory,
      input: { tool: call.tool, sessionID: input.sessionID, callID: input.id },
      output: { args: call.args },
    });
    const text = got && got.reply && got.reply.deny;
    // A deny whose rule could not reach the model must not stop the call.
    if (!text || (turns.get(input.sessionID) || 0) !== turn) {
      if (got && got.reply) await got.release();
      return;
    }
    denied.set(callKey(input.sessionID, input.id), {
      sessionID: input.sessionID,
      turn,
      text,
      settle: got.settle,
      release: got.release,
    });
  });

  await ctx.permission.hook("evaluate", async (input) => {
    if (input.source?.type !== "tool") return;
    const call = callKey(input.sessionID, input.source.id);
    const deny = denied.get(call);
    if (!deny || deny.applied) return;
    denied.delete(call);
    // A new user message since dropped the rule; a stop without it must not happen.
    if ((turns.get(deny.sessionID) || 0) !== deny.turn || endpoint() === null) {
      await deny.release();
      return;
    }
    if (await deny.settle() === "refused") return;
    input.effect = "deny";
    input.message = deny.text;
    denied.set(call, { sessionID: input.sessionID, applied: true });
  });

  await ctx.tool.hook("execute.after", async (input) => {
    if (input.status === "pending" || input.status === "running") return;
    const key = callKey(input.sessionID, input.id);
    const pendingDeny = denied.get(key);
    denied.delete(key);
    if (pendingDeny?.applied) return;
    const failed = input.status === "error";
    if (!failed && input.status !== "completed") {
      if (pendingDeny) await pendingDeny.release();
      return;
    }
    const turn = turns.get(input.sessionID) || 0;
    const call = v1Call(input.tool, input.input);
    const got = await moment({
      hook: "tool.execute.after",
      directory,
      input: { tool: call.tool, sessionID: input.sessionID, callID: input.id, args: call.args },
      output: v1Output(input),
    });
    // A tool that skipped permission.evaluate still gets its pre-tool rule in its result.
    if (pendingDeny) {
      if (failed || (turns.get(pendingDeny.sessionID) || 0) !== pendingDeny.turn || endpoint() === null) {
        await pendingDeny.release();
      } else if (await pendingDeny.settle() !== "refused") {
        appendToolText(input, pendingDeny.text);
      }
    }
    const text = got && got.reply && got.reply.context;
    if (!text || (turns.get(input.sessionID) || 0) !== turn || endpoint() === null) {
      if (got && got.reply) await got.release();
      return;
    }
    if (await got.settle() !== "refused") appendToolText(input, text);
  });

  const events = ctx.event.subscribe({ types: ["session.compaction.ended"] })[Symbol.asyncIterator]();
  void (async () => {
    for (let next = await events.next(); !next.done; next = await events.next()) {
      const id = next.value && next.value.data && next.value.data.sessionID;
      if (!id) continue;
      // The next user message waits for this; it asks for the new epoch's pointer itself.
      pending.set(id, (async () => {
        await moment({ hook: "session.compacted", directory, input: { sessionID: id } });
        const old = pointer.get(id);
        if (old) await retireHeld(id, old);
      })());
    }
  })().catch(() => undefined);
  return async () => { await (events.return && events.return()); };
}

export default { id: "contextmd", server, setup };
