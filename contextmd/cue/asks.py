"""The asks sidecar: synthetic search asks per knowledge document version, for Stage-1 retrieval (#106).

    contextmd-asks init   [--sidecar PATH]                  create the schema
    contextmd-asks seed   SEED_JSON [--sidecar PATH]        import the audited P2 seed as seed_v1_audited
    contextmd-asks generate DOCS_JSON --generator-id ID --model M --endpoint URL [--revision R] [--seed N]
                            [--allow-remote-endpoint] [--api-key-env NAME]
                                                            offline generation, candidate rows only; loopback
                                                            unless --allow-remote-endpoint
    contextmd-asks export [--sidecar PATH] [--dest PATH]    consistent ``.backup`` copy for sync (default PATH.new)

One writer (this generator on rocky); Chromeria opens the synced copy read-only. Card fields are derived per
request and never stored here. Status is explicit: the seed rows are ``seed_v1_audited`` (exactly the ask set
the audited P2 arm used), generated rows start as ``candidate`` and only the generator gate moves them to
``promoted`` or ``rejected``. Production serves only ``seed_v1_audited`` and ``promoted`` rows. Sidecar files
and their exports are never committed to a repository. Doc text and asks are never logged.
"""

from __future__ import annotations

import hashlib
import http.client
import inspect
import json
import math
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit, urlunsplit

from .routing import SECRET

DEFAULT_SIDECAR = Path("~/.local/share/contextmd/knowledge-sidecar.sqlite")
SEED_GENERATOR = "p2_v1_seed"
STATUSES = ("seed_v1_audited", "candidate", "promoted", "rejected")
PROMPT = Path(__file__).with_name("asks_prompt_v1.txt")
PROMPTS = {"v1": PROMPT, "v3": PROMPT.with_name("asks_prompt_v3.txt")}
MAX_BODY_CHARS = 6000
ASK_MIN, ASK_MAX = 12, 160
LEAK_WINDOW = 85
COUNTS = {"library": 5, "runbook": 4}  # asks per language; project libraries count as library
LOOPBACK = ("127.0.0.1", "::1", "localhost")
_HOSTNAME = re.compile(r"[a-z0-9._-]+")  # urlsplit lowercases hostname; bracketed IPv6 is checked by urlsplit
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PLACEHOLDER = re.compile(r"\{(n|source|rel_path|title|headings|body)\}")

SCHEMA = """
CREATE TABLE IF NOT EXISTS asks (source TEXT, rel_path TEXT, blob_sha TEXT, generator_id TEXT, asks_pl_json TEXT,
                   asks_en_json TEXT, created_at REAL,
                   status TEXT NOT NULL CHECK (status IN ('seed_v1_audited','candidate','promoted','rejected')),
                   PRIMARY KEY (source, rel_path, blob_sha, generator_id));
CREATE TABLE IF NOT EXISTS generator (generator_id TEXT PRIMARY KEY, model TEXT, revision TEXT, prompt_sha TEXT,
                        params_json TEXT, gate_json TEXT);
CREATE TABLE IF NOT EXISTS approved_applies (source TEXT, rel_path TEXT, blob_sha TEXT, applies TEXT NOT NULL,
                               reviewer TEXT NOT NULL, reviewed_at REAL NOT NULL,
                               PRIMARY KEY (source, rel_path, blob_sha));
CREATE INDEX IF NOT EXISTS asks_path_latest ON asks (source, rel_path, created_at);
CREATE INDEX IF NOT EXISTS asks_generator_status ON asks (generator_id, status);
"""

_PL_LETTERS = set("ąćęłńóśźż")
_PL_WORDS = {"jak", "czy", "co", "gdzie", "kiedy", "dlaczego", "czemu", "który", "która", "które", "jaki", "jaka",
             "jakie", "nie", "jest", "dla", "na", "po", "od", "przy", "oraz", "albo", "mam", "trzeba", "ten", "ta",
             "tego", "jego", "ich", "przez", "bez", "pod", "nad", "w", "z", "ze", "o", "u", "gdy", "mi", "mnie",
             "moje", "moja", "jeśli", "tylko", "tak", "ma", "mają", "aby", "bo", "jaką", "jakim", "czym", "kto",
             "ile", "mój", "się", "są", "że", "już", "też", "można", "należy", "mogę", "zrobić", "sprawdzić"}
# Words that are function words in both languages ("a", "i", "to", "do", "we") count for neither.
_EN_WORDS = {"the", "an", "how", "what", "when", "where", "which", "who", "why", "is", "are", "does",
             "did", "of", "for", "in", "on", "with", "should", "can", "could", "my", "it", "this",
             "that", "and", "or", "be", "if", "from", "by", "at", "about", "into", "without", "after", "before",
             "as", "not", "no", "has", "have", "was", "were", "there", "our", "your", "me", "you", "still", "but",
             "so", "than", "then", "only", "its", "find", "show", "list", "check", "get", "set", "during", "over"}


class AskError(ValueError):
    """Why one generated ask set was refused. Never carries doc or ask text."""


def connect(path: Path | str = DEFAULT_SIDECAR) -> sqlite3.Connection:
    path = Path(os.path.expanduser(str(path)))
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


# ---- eligibility and identity -------------------------------------------------------------------------

def split_doc_id(doc_id: str) -> tuple[str, str]:
    """``library/x.md`` -> (``library``, ``x.md``); ``runbook/rocky/OMLX.md`` -> (``runbook``, ``rocky/OMLX.md``)."""
    source, sep, rel = doc_id.partition("/")
    if not sep or source not in COUNTS or not rel:
        raise ValueError("doc_id must be library/<path> or runbook/<path>")
    return source, rel


def ineligible(source: str, rel_path: str) -> str | None:
    """The reason a path is outside the indexed universe (Stage A.3 section 3.1), or None."""
    p = PurePosixPath(rel_path)
    if p.suffix != ".md" or rel_path.startswith("/") or "\\" in rel_path:
        return "not_markdown"
    if p.name.casefold() == "changes.md":
        return "changes"
    if {"archive", "_archive"} & set(p.parts):
        return "archive"
    if any(part.startswith(".") for part in p.parts):
        return "dot_dir"
    if source == "library" and len(p.parts) != 1:
        return "nested_library"
    return None


# ---- validation ---------------------------------------------------------------------------------------

def normalize(s: str) -> str:
    return " ".join(s.casefold().split())


def leaked(ask: str, body: str) -> bool:
    """True iff any contiguous 85-code-point window of the normalized ask occurs in the normalized body.

    Exhaustive at stride 1 on both sides: ``str.__contains__`` tests every body offset.
    """
    ask, body = normalize(ask), normalize(body)
    return any(ask[i:i + LEAK_WINDOW] in body for i in range(len(ask) - LEAK_WINDOW + 1))


def _words(s: str) -> list[str]:
    return re.findall(r"[^\W\d_]+", s.casefold())


def language(s: str) -> str | None:
    """``pl`` or ``en`` when the ask clearly reads as that language, else None.

    A swap guard, not a classifier: Polish evidence is Polish function words plus words with Polish letters,
    English evidence is English function words. Proper nouns such as a Polish place name in an English ask
    weigh one word against the English grammar around them.
    """
    words = _words(s)
    pl = sum(w in _PL_WORDS or bool(_PL_LETTERS & set(w)) for w in words)
    en = sum(w in _EN_WORDS for w in words)
    return "pl" if pl > en else "en" if en > pl else None


def validate_asks(obj, kind: str, body: str) -> tuple[list[str], list[str]]:
    """The validated (asks_pl, asks_en) for one document, or AskError."""
    if not isinstance(obj, dict) or set(obj) != {"asks_pl", "asks_en"}:
        raise AskError("output must be exactly {asks_pl, asks_en}")
    want = COUNTS["runbook" if kind == "runbook" else "library"]
    seen: set[str] = set()
    out = {}
    for lang in ("pl", "en"):
        group = obj["asks_" + lang]
        if not isinstance(group, list) or not all(isinstance(a, str) for a in group):
            raise AskError(f"asks_{lang} must be a list of text")
        kept = []
        for raw in group:
            try:
                raw.encode("utf-8")
            except UnicodeEncodeError:
                raise AskError("ask is not valid UTF-8")
            ask = " ".join(raw.split())
            if not ASK_MIN <= len(ask) <= ASK_MAX:
                raise AskError(f"ask length outside {ASK_MIN} to {ASK_MAX}")
            key = normalize(ask)
            if key in seen:
                continue  # deduplicate across both languages, keeping the first
            seen.add(key)
            if language(ask) not in (lang, None):
                raise AskError(f"asks_{lang} has an ask in the other language")
            if SECRET.search(ask):
                raise AskError("ask matches SECRET")
            if leaked(ask, body):
                raise AskError(f"ask copies {LEAK_WINDOW} body code points")
            kept.append(ask)
        if len(kept) != want:
            raise AskError(f"asks_{lang} needs {want} distinct asks")
        out[lang] = kept
    return out["pl"], out["en"]


# ---- seed ---------------------------------------------------------------------------------------------

def _put_generator(conn, generator_id, model, revision, prompt_sha, params) -> None:
    row = (generator_id, model, revision, prompt_sha, json.dumps(params, sort_keys=True, separators=(",", ":")))
    old = conn.execute("SELECT generator_id, model, revision, prompt_sha, params_json FROM generator "
                       "WHERE generator_id = ?", (generator_id,)).fetchone()
    if old is None:
        conn.execute("INSERT INTO generator (generator_id, model, revision, prompt_sha, params_json) "
                     "VALUES (?, ?, ?, ?, ?)", row)
    elif tuple(old) != row:
        raise ValueError(f"generator {generator_id} exists with a different identity; use a new generator_id")


def import_seed(conn: sqlite3.Connection, seed_path: Path | str, now: float | None = None) -> dict:
    """Import ``asks_all_248.json`` as ``p2_v1_seed`` / ``seed_v1_audited``, skipping ineligible paths."""
    raw = Path(seed_path).read_bytes()
    items = json.loads(raw)
    if not isinstance(items, list) or not items:
        raise ValueError("seed must be a non-empty list")
    ids = [it.get("doc_id") for it in items if isinstance(it, dict)]
    if len(ids) != len(items) or len(set(ids)) != len(ids):
        raise ValueError("seed rows need unique doc_id values")
    created = time.time() if now is None else now
    rows, skipped = [], {}
    for it in items:
        if set(it) != {"doc_id", "blob_sha", "asks_pl", "asks_en"}:
            raise ValueError("seed rows have exactly doc_id, blob_sha, asks_pl, asks_en")
        source, rel = split_doc_id(it["doc_id"])
        if not re.fullmatch("[0-9a-f]{40}", it["blob_sha"]):
            raise ValueError("seed blob_sha must be a git blob OID")
        pl, en = it["asks_pl"], it["asks_en"]
        if not (isinstance(pl, list) and isinstance(en, list) and len(pl) == len(en) == COUNTS[source]
                and all(isinstance(a, str) and a for a in pl + en)):
            raise ValueError(f"seed asks must be {COUNTS[source]} + {COUNTS[source]} text for {source}")
        reason = ineligible(source, rel)
        if reason:
            skipped[reason] = skipped.get(reason, 0) + 1
            continue
        rows.append((source, rel, it["blob_sha"], SEED_GENERATOR, json.dumps(pl, ensure_ascii=False),
                     json.dumps(en, ensure_ascii=False), created, "seed_v1_audited"))
    with conn:
        _put_generator(conn, SEED_GENERATOR, None, None, None,
                       {"seed_sha256": hashlib.sha256(raw).hexdigest(), "seed_rows": len(items),
                        "note": "the ask set the audited P2 arm used; generation not independently audited"})
        inserted = 0
        for row in rows:
            old = conn.execute("SELECT asks_pl_json, asks_en_json, status FROM asks WHERE source = ? AND "
                               "rel_path = ? AND blob_sha = ? AND generator_id = ?", row[:4]).fetchone()
            if old is None:
                conn.execute("INSERT INTO asks VALUES (?, ?, ?, ?, ?, ?, ?, ?)", row)
                inserted += 1
            elif tuple(old) != (row[4], row[5], row[7]):
                raise ValueError("seed row differs from the stored row")
    return {"paths": len(rows), "inserted": inserted, "skipped": skipped}


# ---- offline generator --------------------------------------------------------------------------------

def _prompt_bytes(path_or_version: Path | str) -> bytes:
    if isinstance(path_or_version, Path):
        return path_or_version.read_bytes()
    if path_or_version not in PROMPTS:
        raise ValueError(f"unknown prompt version: {path_or_version}")
    return PROMPTS[path_or_version].read_bytes()


def prompt_template(path_or_version: Path | str = "v1") -> str:
    return _prompt_bytes(path_or_version).decode("utf-8")


def prompt_sha(path_or_version: Path | str = "v1") -> str:
    return hashlib.sha256(_prompt_bytes(path_or_version)).hexdigest()


def parts(rel_path: str, text: str) -> tuple[str, list[str], str]:
    """Title, heading list and body of a Markdown document (B.3 record() front matter and headings)."""
    front, body = "", text
    m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    if m:
        front, body = m[1], text[m.end():]
    fields = dict(re.findall(r"^(name|title):[ \t]*(.+)$", front, re.M))
    headings = [" ".join(h.split()) for h in re.findall(r"^#+ +(.+)$", body, re.M)]
    title = fields.get("name") or fields.get("title") or (headings or [PurePosixPath(rel_path).stem])[0]
    return " ".join(title.split()), headings, body


def render_prompt(source: str, rel_path: str, text: str, *, template: str | None = None) -> str:
    """The prompt for one document, filled in one pass: text inside a value is never expanded again."""
    title, headings, body = parts(rel_path, text)
    values = {"n": str(COUNTS["runbook" if source == "runbook" else "library"]), "source": source,
              "rel_path": rel_path, "title": title,
              "headings": "\n".join("- " + h for h in headings) or "(none)", "body": body[:MAX_BODY_CHARS]}
    return _PLACEHOLDER.sub(lambda m: values[m[1]], prompt_template() if template is None else template)


def chat_url(endpoint: str, *, allow_remote: bool = False) -> str:
    """``<endpoint>/v1/chat/completions`` for an http(s) endpoint; an endpoint ending in /v1 keeps it.

    The host must be loopback unless ``allow_remote`` is True. Either way the URL needs a host and a valid
    port, and takes no credentials, query, fragment, whitespace or control characters.
    """
    if not isinstance(allow_remote, bool):
        raise ValueError("--allow-remote-endpoint must be a boolean")
    if not isinstance(endpoint, str):
        raise ValueError("the generator endpoint must be text")
    u = urlsplit(endpoint)
    if u.scheme not in ("http", "https"):
        raise ValueError("the generator endpoint must be http or https")
    if not allow_remote and u.hostname not in LOOPBACK:
        raise ValueError("the generator endpoint must be loopback: doc text never leaves this host")
    if (u.username is not None or u.password is not None or u.query or u.fragment or "?" in endpoint
            or "#" in endpoint):
        raise ValueError("the generator endpoint takes no credentials, query or fragment")
    # urlsplit silently drops tab, CR and LF and strips leading spaces, so check the raw text.
    if any(c.isspace() or not c.isprintable() for c in endpoint):
        raise ValueError("the generator endpoint contains whitespace or control characters")
    if not u.hostname:
        raise ValueError("the generator endpoint needs a host")
    if ":" not in u.hostname and not _HOSTNAME.fullmatch(u.hostname):
        raise ValueError("the generator endpoint host is not a valid host name")
    try:
        u.port
    except ValueError:
        raise ValueError("the generator endpoint port is not valid") from None
    path = u.path.rstrip("/")
    path += "/chat/completions" if path.endswith("/v1") else "/v1/chat/completions"
    return urlunsplit((u.scheme, u.netloc, path, "", ""))


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse every 3xx: a redirect could carry the prompt (doc text) off loopback."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, fp)


def _opener() -> urllib.request.OpenerDirector:
    # ProxyHandler({}) replaces the default handler, so http_proxy, HTTPS_PROXY, ALL_PROXY and the macOS
    # system proxy are never consulted; the request goes straight to the loopback socket.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())


def _generation_options(max_tokens, no_thinking, retry_temperature, retry_seed) -> dict:
    """Only active options belong in the generator identity, including explicit zero retry settings."""
    options = {}
    if max_tokens is not None:
        if not isinstance(max_tokens, int) or isinstance(max_tokens, bool) or max_tokens <= 0:
            raise ValueError("--max-tokens must be a positive integer")
        options["max_tokens"] = max_tokens
    if not isinstance(no_thinking, bool):
        raise ValueError("--no-thinking must be a boolean")
    if no_thinking:
        options["no_thinking"] = True
    if retry_temperature is not None:
        if (not isinstance(retry_temperature, float) or not math.isfinite(retry_temperature)
                or not 0.0 <= retry_temperature <= 2.0):
            raise ValueError("--retry-temperature must be a finite float from 0 to 2")
        options["retry_temperature"] = retry_temperature
    if retry_seed is not None:
        if not isinstance(retry_seed, int) or isinstance(retry_seed, bool):
            raise ValueError("--retry-seed must be an integer")
        options["retry_seed"] = retry_seed
    return options


def _bearer_token(api_key_env: str | None) -> str | None:
    """The API key in environment variable ``api_key_env``, or None. Errors name the variable, never the value."""
    if api_key_env is None:
        return None
    if not isinstance(api_key_env, str) or not _ENV_NAME.fullmatch(api_key_env):
        # Never echo the given text: a raw key pasted in place of a variable name would leak to stderr.
        raise ValueError("--api-key-env must be an environment variable name ([A-Za-z_][A-Za-z0-9_]*)")
    raw = os.environ.get(api_key_env)
    if raw is None or not raw.strip():
        raise ValueError(f"environment variable {api_key_env} is unset or empty")
    token = raw.strip()
    # CR or LF anywhere (even trailing) is refused, as is any control, inner whitespace or non-ASCII character.
    if "\r" in raw or "\n" in raw or not all("\x21" <= c <= "\x7e" for c in token):
        raise ValueError(f"environment variable {api_key_env} contains invalid header characters")
    return token


def openai_chat(endpoint: str, model: str, seed: int, timeout: float = 600.0, *, max_tokens: int | None = None,
                no_thinking: bool = False, retry_temperature: float | None = None, retry_seed: int | None = None,
                allow_remote: bool = False, api_key_env: str | None = None):
    """A completion function for an OpenAI-compatible server (rocky's oMLX), temperature 0 on attempt 1.

    ``endpoint`` is the server root or its ``/v1`` base (``http://127.0.0.1:8000/v1``). It must be loopback
    unless ``allow_remote`` is True. With ``api_key_env``, the key is read from that environment variable now
    (fail closed before any request) and sent as ``Authorization: Bearer``; it is never stored, logged or put
    in an error. Never proxied, never redirected.
    """
    _generation_options(max_tokens, no_thinking, retry_temperature, retry_seed)
    url = chat_url(endpoint, allow_remote=allow_remote)
    headers = {"Content-Type": "application/json"}
    token = _bearer_token(api_key_env)
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    del token
    opener = _opener()

    def complete(prompt: str, attempt: int = 1) -> str:
        temperature = retry_temperature if attempt >= 2 and retry_temperature is not None else 0
        req_seed = retry_seed if attempt >= 2 and retry_seed is not None else seed
        payload = {"model": model, "temperature": temperature, "seed": req_seed,
                   "messages": [{"role": "user", "content": prompt}]}
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if no_thinking:
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        body = json.dumps(payload).encode()
        req = urllib.request.Request(url, data=body, headers=headers)
        with opener.open(req, timeout=timeout) as r:
            reply = json.loads(r.read())
        choices = reply.get("choices") if isinstance(reply, dict) else None
        if not isinstance(choices, list):
            raise AskError("completion choices must be a list")
        if not choices:
            raise AskError("IndexError")  # Preserve the logged reason for an empty choices list.
        msg = choices[0].get("message") if isinstance(choices[0], dict) else None
        if not isinstance(msg, dict):
            raise AskError("completion message is not an object")
        content = msg.get("content")
        if not isinstance(content, str):
            raise AskError("completion content is not text")
        return content

    return complete


def _reject_constant(name):
    raise AskError("output is not strict JSON")


def _no_duplicates(pairs):
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise AskError("output is not strict JSON")
    return dict(pairs)


def _parse(reply):
    """Strict JSON only: no code fence, no prose, no NaN or Infinity, no duplicate keys."""
    if not isinstance(reply, str):
        raise AskError("completion is not text")
    try:
        return json.loads(reply, parse_constant=_reject_constant, object_pairs_hook=_no_duplicates)
    except json.JSONDecodeError:
        raise AskError("output is not strict JSON") from None


# A failure of one completion: refused output, transport (timeouts are OSError), HTTP framing, a reply of the
# wrong shape or depth. One retry, then the doc is skipped and the run goes on.
COMPLETION_ERRORS = (AskError, OSError, http.client.HTTPException, ValueError, TypeError, AttributeError,
                     LookupError, RecursionError)


def _reason(exc: BaseException) -> str:
    """A skip reason that never carries doc, prompt or reply text."""
    return str(exc) if isinstance(exc, AskError) else type(exc).__name__


def _with_attempt(complete):
    """Adapt legacy one-argument callbacks once, without mistaking a completion failure for an arity error."""
    try:
        signature = inspect.signature(complete)
        attempt = signature.parameters.get("attempt")
        if attempt is not None and attempt.kind == inspect.Parameter.POSITIONAL_ONLY:
            signature.bind("", 1)
            return complete
        signature.bind("", attempt=1)
    except (TypeError, ValueError):
        return lambda prompt, attempt: complete(prompt)
    return lambda prompt, attempt: complete(prompt, attempt=attempt)


def generate(conn: sqlite3.Connection, docs, complete, generator_id: str, model: str, revision: str | None = None,
             seed: int = 0, now=time.time, log=None, *, prompt: Path | str | None = None, max_tokens: int | None = None,
             no_thinking: bool = False, retry_temperature: float | None = None, retry_seed: int | None = None) -> dict:
    """Generate asks for each doc ({source, rel_path, blob_sha, text}) and store them as ``candidate`` rows.

    Each doc gets one retry after any completion failure (``COMPLETION_ERRORS``: refused output, timeout,
    transport error, a reply that is not text); a second failure is logged by path and a sanitized reason and
    skipped, and the remaining docs are still processed. Existing rows for the same (path, blob, generator)
    are left untouched, whatever their status.
    """
    if generator_id == SEED_GENERATOR:
        raise ValueError(f"{SEED_GENERATOR} is reserved for the audited seed")
    log = log or (lambda rec: print(json.dumps(rec), file=sys.stderr))
    options = _generation_options(max_tokens, no_thinking, retry_temperature, retry_seed)
    # Pin and render the same snapshot even if a custom prompt file changes during the run.
    raw = _prompt_bytes("v1" if prompt is None else prompt)
    template = raw.decode("utf-8")
    complete_attempt = _with_attempt(complete)
    with conn:
        _put_generator(conn, generator_id, model, revision, hashlib.sha256(raw).hexdigest(),
                       {"temperature": 0, "seed": seed, "max_body_chars": MAX_BODY_CHARS,
                        "ask_chars": [ASK_MIN, ASK_MAX], "leak_window": LEAK_WINDOW, "counts": COUNTS, **options})
    stats = {"written": 0, "existing": 0, "skipped": 0}
    for d in docs:
        source, rel, blob, text = d["source"], d["rel_path"], d["blob_sha"], d["text"]
        key = (source, rel, blob, generator_id)
        if conn.execute("SELECT 1 FROM asks WHERE source = ? AND rel_path = ? AND blob_sha = ? AND "
                        "generator_id = ?", key).fetchone():
            stats["existing"] += 1
            continue
        reason = ineligible("library" if source.startswith("project:") else source, rel)
        if reason:
            log({"skipped": f"{source}/{rel}", "blob_sha": blob, "reason": reason})
            stats["skipped"] += 1
            continue
        kind = "runbook" if source == "runbook" else "library"
        body = parts(rel, text)[2]
        rendered = render_prompt(source, rel, text, template=template)
        result = None
        for attempt in (1, 2):
            try:
                result = validate_asks(_parse(complete_attempt(rendered, attempt)), kind, body)
                break
            except COMPLETION_ERRORS as exc:
                if attempt == 2:
                    log({"skipped": f"{source}/{rel}", "blob_sha": blob, "reason": _reason(exc)})
        if result is None:
            stats["skipped"] += 1
            continue
        pl, en = result
        with conn:
            conn.execute("INSERT INTO asks (source, rel_path, blob_sha, generator_id, asks_pl_json, asks_en_json, "
                         "created_at, status) VALUES (?, ?, ?, ?, ?, ?, ?, 'candidate') ON CONFLICT DO NOTHING",
                         (*key, json.dumps(pl, ensure_ascii=False), json.dumps(en, ensure_ascii=False), now()))
        stats["written"] += 1
    return stats


# ---- export -------------------------------------------------------------------------------------------

def export_backup(src: Path | str = DEFAULT_SIDECAR, dest: Path | str | None = None) -> Path:
    """A consistent copy of the sidecar through SQLite's online backup (the ``.backup`` command).

    The source is opened read-only. The copy is written beside ``dest``, checked with ``integrity_check``,
    flushed and only then renamed over ``dest``, so a reader never sees a partial file.
    """
    src = Path(os.path.expanduser(str(src))).resolve()
    dest = Path(os.path.expanduser(str(dest))) if dest else src.with_name(src.name + ".new")
    if dest.resolve() == src:
        raise ValueError("export destination must differ from the sidecar")
    tmp = dest.with_name(dest.name + f".tmp{os.getpid()}")
    source = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    try:
        if tmp.exists():
            tmp.unlink()
        target = sqlite3.connect(tmp)
        try:
            source.backup(target)
            if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RuntimeError("backup failed integrity_check")
        finally:
            target.close()
        with open(tmp, "rb") as fh:
            os.fsync(fh.fileno())
        os.replace(tmp, dest)
    except BaseException:
        if tmp.exists():
            tmp.unlink()
        raise
    finally:
        source.close()
    return dest


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="contextmd-asks")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("init", "seed", "generate", "export"):
        p = sub.add_parser(name)
        p.add_argument("--sidecar", type=Path, default=DEFAULT_SIDECAR)
    sub.choices["seed"].add_argument("seed_json", type=Path)
    g = sub.choices["generate"]
    g.add_argument("docs_json", type=Path, help="list of {source, rel_path, blob_sha, text}")
    g.add_argument("--generator-id", required=True)
    g.add_argument("--model", required=True)
    g.add_argument("--endpoint", required=True, help="OpenAI-compatible server, e.g. rocky's oMLX (loopback unless "
                   "--allow-remote-endpoint)")
    g.add_argument("--allow-remote-endpoint", action="store_true",
                   help="allow a non-loopback http(s) generator endpoint")
    g.add_argument("--api-key-env", metavar="NAME", help="read a Bearer API key from this environment variable")
    g.add_argument("--revision")
    g.add_argument("--seed", type=int, default=0)
    g.add_argument("--no-thinking", action="store_true", help="disable thinking in the model's chat template")
    g.add_argument("--max-tokens", type=int, metavar="N", help="positive completion token limit per attempt")
    g.add_argument("--retry-temperature", type=float, metavar="F", help="temperature from 0 to 2 on retry only")
    g.add_argument("--retry-seed", type=int, metavar="N", help="override the seed on retry only")
    prompts = g.add_mutually_exclusive_group()
    prompts.add_argument("--prompt-version", choices=PROMPTS, default="v1", help="bundled prompt (default: v1)")
    prompts.add_argument("--prompt", type=Path, metavar="PATH", help="custom UTF-8 prompt template")
    sub.choices["export"].add_argument("--dest", type=Path)
    ns = ap.parse_args(argv)
    if ns.cmd == "generate":
        try:
            options = _generation_options(ns.max_tokens, ns.no_thinking, ns.retry_temperature, ns.retry_seed)
        except ValueError as exc:
            g.error(str(exc))
    try:
        if ns.cmd == "export":
            print(json.dumps({"exported": str(export_backup(ns.sidecar, ns.dest))}))
            return 0
        if ns.cmd == "generate":
            # Endpoint and key checks fail closed before the sidecar is opened. Transport and auth are not part
            # of the generator identity: they never reach generate() or params_json.
            complete = openai_chat(ns.endpoint, ns.model, ns.seed, **options,
                                   allow_remote=ns.allow_remote_endpoint, api_key_env=ns.api_key_env)
        with closing(connect(ns.sidecar)) as conn:
            if ns.cmd == "init":
                out = {"sidecar": str(ns.sidecar)}
            elif ns.cmd == "seed":
                out = import_seed(conn, ns.seed_json)
            else:
                docs = json.loads(ns.docs_json.read_text())
                out = generate(conn, docs, complete, ns.generator_id, ns.model, ns.revision, ns.seed,
                               prompt=ns.prompt or ns.prompt_version, **options)
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(f"contextmd-asks {ns.cmd}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
